import discord
from discord.ext import commands
import os
import json
from aiohttp import web
import asyncio
import aiohttp
import traceback
import re
import html
from datetime import datetime, timezone
from discord import app_commands

# ------------------------
# ENV / Konfiguráció
# ------------------------
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
TWITCH_CLIENT_ID = os.getenv("TWITCH_CLIENT_ID")
TWITCH_ACCESS_TOKEN = os.getenv("TWITCH_ACCESS_TOKEN")  # OAuth token vagy app token (ami nálad van)
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY")  # YouTube Data API kulcs

# Fájlnevek
ALLOWED_GUILDS_FILE = "Reaction.ID.txt"
REACTION_ROLES_FILE = "reaction_roles.json"
ACTIVATE_INFO_FILE = "activateinfo.txt"
TWITCH_FILE = "twitch_streams.json"  # <- ide írod a párosításokat
TWITCH_INTERNAL_FILE = "twitch_streams_state.json"  # opcionális belső állapotmentés (nem kötelező)
YOUTUBE_FILE = "youtube_streams.json"
YOUTUBE_INTERNAL_FILE = "youtube_streams_state.json"

# PREDB GAMES figyelő
PREDB_API_URL = "https://api.predb.net/"
PREDB_GUILD_ID = 419462004240285696
PREDB_CHANNEL_ID = 1583500224746492136
PREDB_POLL_SECONDS = 90
PREDB_STATE_FILE = "predb_games_seen.json"
PREDB_INITIAL_POST_COUNT = 10  # első induláskor ennyi legfrissebb bejegyzést tesz közzé
PREDB_CRACK_NOTIFY_USER_ID = 419451608485593089  # privát értesítés crack.txt találatnál

# Áttetszőség beállítás (0-100) a státusz oldalon
TRANSPARENCY = 100

# ------------------------
# Intents és Bot osztály
# ------------------------
intents = discord.Intents.default()
intents.message_content = True
intents.reactions = True
intents.guilds = True
intents.members = True

class MyBot(commands.Bot):
    async def setup_hook(self):
        # Indítsd itt aszinkron a watcher-t, így Render alatt nem lesz loop attribútum hiba
        self.loop.create_task(twitch_watcher())
        self.loop.create_task(youtube_watcher())
        self.loop.create_task(kick_watcher())
        self.loop.create_task(predb_games_watcher())
        # Ha akarsz még egyéb initet (pl. cogs), ide jöhet

bot = MyBot(command_prefix='!', intents=intents)

# ------------------------
# Helper: Engedélyezett szerverek betöltése
# ------------------------
def load_allowed_guilds():
    if not os.path.exists(ALLOWED_GUILDS_FILE):
        return set()
    with open(ALLOWED_GUILDS_FILE, "r", encoding="utf-8") as f:
        return set(int(line.strip()) for line in f if line.strip().isdigit())

allowed_guilds = load_allowed_guilds()

# ------------------------
# Jogosultság checkek
# ------------------------
# (Régi, már nem használt helper – maradhat kompatibilitás miatt)
def admin_or_role(role_name):
    async def predicate(ctx):
        try:
            has_admin = ctx.author.guild_permissions.administrator
            has_role = discord.utils.get(ctx.author.roles, name=role_name) is not None
            return has_admin or has_role
        except Exception:
            return False
    return commands.check(predicate)

# ÚJ: több rang + felhasználó ID-k támogatása minden parancshoz
# Példa ID-ket és 2 rangot adunk előre; szabadon bővíthető.
def admin_or_roles_or_users(roles: list[str] = None, user_ids: list[int] = None):
    roles = roles or []
    user_ids = user_ids or []

    async def predicate(ctx):
        try:
            # Admin mindig átmegy
            if ctx.author.guild_permissions.administrator:
                return True
            # Explicit engedélyezett felhasználó ID-k
            if ctx.author.id in user_ids:
                return True
            # Bármelyik megadott rang elég
            author_roles = [r.name for r in ctx.author.roles]
            if any(r in author_roles for r in roles):
                return True
            return False
        except Exception:
            return False

    return commands.check(predicate)

# ------------------------
# Reaction roles betöltése / mentése
# ------------------------
if os.path.exists(REACTION_ROLES_FILE):
    with open(REACTION_ROLES_FILE, "r", encoding="utf-8") as f:
        try:
            reaction_roles = json.load(f)
            # konvertáljuk szám típusra a kulcsokat (későbbi használathoz)
            reaction_roles = {
                int(gid): {int(mid): em for mid, em in msgs.items()}
                for gid, msgs in reaction_roles.items()
            }
        except json.JSONDecodeError:
            reaction_roles = {}
else:
    reaction_roles = {}

def save_reaction_roles():
    with open(REACTION_ROLES_FILE, "w", encoding="utf-8") as f:
        json.dump({
            str(gid): {str(mid): em for mid, em in msgs.items()}
            for gid, msgs in reaction_roles.items()
        }, f, ensure_ascii=False, indent=4)

# ------------------------
# Twitch streamerek betöltése / mentése (egyszerű párosítás)
# Formátum: [ { "username": "streamer1", "channel_id": 123..., "guild_id": 111... }, ... ]
# ------------------------
def load_twitch_streamers():
    if not os.path.exists(TWITCH_FILE):
        return []
    with open(TWITCH_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
            # Ha a fájl egy objektumot tartalmaz (korábbi formátum), támogassuk azt:
            if isinstance(data, dict) and "streamers" in data and isinstance(data["streamers"], list):
                return data["streamers"]
            if isinstance(data, list):
                return data
            return []
        except json.JSONDecodeError:
            return []

def save_twitch_streamers(list_obj):
    # Eredeti JSON mentése
    with open(TWITCH_FILE, "w", encoding="utf-8") as f:
        json.dump(list_obj, f, ensure_ascii=False, indent=4)
    # Ideiglenes állapot mentése webre (ez a fájl lesz elérhető a /twitch_streams_state.json útvonalon)
    try:
        with open(TWITCH_INTERNAL_FILE, "w", encoding="utf-8") as f:
            json.dump(list_obj, f, ensure_ascii=False, indent=4)
    except Exception as e:
        print(f"⚠️ Nem sikerült menteni {TWITCH_INTERNAL_FILE}: {e}")

# belső runtime állapot: guild_id (int or None) -> username.lower() -> {"channel_id": int, "live": bool}
# ezt minden indításkor újratöltjük a TWITCH_FILE alapján
def build_twitch_state_from_file():
    arr = load_twitch_streamers()
    state = {}
    for item in arr:
        try:
            uname = item.get("username", "").lower()
            cid = int(item.get("channel_id"))
            gid = item.get("guild_id")
            gid_val = None
            if gid is None:
                gid_val = None
            else:
                # támogassuk stringként tárolt ID-t is
                try:
                    if isinstance(gid, str) and gid.isdigit():
                        gid_val = int(gid)
                    elif isinstance(gid, int):
                        gid_val = gid
                    else:
                        gid_val = None
                except Exception:
                    gid_val = None
            if uname:
                if gid_val not in state:
                    state[gid_val] = {}
                state[gid_val][uname] = {"channel_id": cid, "live": False}
        except Exception:
            continue
    return state

# runtime állapot inicializálása
twitch_streams = build_twitch_state_from_file()

# Ha nincs még ideiglenes fájl, hozzuk létre egyszer (biztosítja, hogy a weben legyen mit olvasni)
try:
    if not os.path.exists(TWITCH_INTERNAL_FILE):
        save_twitch_streamers(load_twitch_streamers())
except Exception:
    pass

# ------------------------
# Twitch helper: lekérdezi, hogy él-e a streamer (helix streams endpoint)
# ------------------------
async def is_twitch_live(username):
    """Visszaad: (live: bool, stream_data: dict|None)"""
    if not TWITCH_CLIENT_ID or not TWITCH_ACCESS_TOKEN:
        return False, None
    url = f"https://api.twitch.tv/helix/streams?user_login={username}"
    headers = {
        "Client-ID": TWITCH_CLIENT_ID,
        "Authorization": f"Bearer {TWITCH_ACCESS_TOKEN}"
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=15) as resp:
                if resp.status != 200:
                    # opcionális: logoljuk a hibát
                    text = await resp.text()
                    print(f"[Twitch API] Nem 200 a válasz: {resp.status} - {text}")
                    return False, None
                data = await resp.json()
                if "data" in data and len(data["data"]) > 0:
                    return True, data["data"][0]
                return False, None
    except Exception as e:
        print(f"[Twitch API hiba] {e}")
        return False, None

# Ha szükséged van arra, hogy felhasználónévből user_id-t kérjen: (nem feltétlen kell jelen implementációhoz)
async def get_twitch_user_id(username):
    if not TWITCH_CLIENT_ID or not TWITCH_ACCESS_TOKEN:
        return None
    url = f"https://api.twitch.tv/helix/users?login={username}"
    headers = {
        "Client-ID": TWITCH_CLIENT_ID,
        "Authorization": f"Bearer {TWITCH_ACCESS_TOKEN}"
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=15) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                if "data" in data and len(data["data"]) > 0:
                    return data["data"][0].get("id")
                return None
    except Exception:
        return None

# ------------------------
# Twitch watcher (indul a setup_hook-ban)
# ------------------------
async def twitch_watcher():
    await bot.wait_until_ready()
    print("🔁 Twitch watcher elindult.")
    # rebuild állapot induláskor a fájlból (ha közben deploy-olsz, újra beolvas)
    global twitch_streams
    twitch_streams = build_twitch_state_from_file()

    while not bot.is_closed():
        try:
            # A twitch_streams most szerkezet: { guild_id_or_None: { username: {channel_id, live}, ... }, ... }
            for guild_id, users in list(twitch_streams.items()):
                for username, info in list(users.items()):
                    try:
                        live, stream_data = await is_twitch_live(username)
                        # stream_data tartalmaz: id, user_id, user_name, game_id, game_name, title, viewer_count, started_at, language, thumbnail_url, etc.
                        if live and not info.get("live", False):
                            # Stream újonnan élő -> küldj egyszeri SZÖVEGES üzenetet a channel_id-be
                            channel_id = info.get("channel_id")
                            channel = bot.get_channel(channel_id)
                            if channel:
                                title = stream_data.get("title", "Ismeretlen cím")
                                user_name = stream_data.get("user_name", username)
                                game_name = stream_data.get("game_name", "Ismeretlen játék")
                                # SZÖVEGES üzenet (nem embed)
                                msg = (
                                    f"🎥 **{user_name}** élőben van a Twitch-en!\n"
                                    f"📌 Mit streamel: {game_name}\n"
                                    f"🔗 https://twitch.tv/{user_name}\n"
                                    f"📝 Cím: {title}"
                                )
                                try:
                                    await channel.send(msg)
                                    print(f"➡️ Szöveges értesítés elküldve: {user_name} -> {channel_id} (guild: {guild_id})")
                                except Exception as e:
                                    print(f"⚠️ Nem sikerült értesítést küldeni {user_name} -> {channel_id}: {e}")
                            else:
                                print(f"⚠️ Nem található csatorna (ID: {channel_id}) a guildben (guild_id: {guild_id}).")
                            twitch_streams[guild_id][username]["live"] = True
                        elif not live and info.get("live", False):
                            # Stream lezárt -> állapot reset
                            twitch_streams[guild_id][username]["live"] = False
                        # runtime állapot, nem írjuk ideiglenes fájlba itt (a dbtwitch add/remove mentik a listát)
                    except Exception as inner:
                        print(f"[twitch_watcher belső hiba] {inner}")
                        traceback.print_exc()
            await asyncio.sleep(60)  # ellenőrzés gyakorisága (másodperc)
        except Exception as e:
            print(f"[twitch_watcher főhiba] {e}")
            traceback.print_exc()
            await asyncio.sleep(60)



# ------------------------
# YouTube watcher (automatikus értesítések)
# ------------------------

async def youtube_watcher():
    await bot.wait_until_ready()
    print("🔁 YouTube watcher elindult.")
    seen = {}

    while not bot.is_closed():
        try:
            for guild_id, users in list(youtube_channels.items()):
                for username, info in list(users.items()):
                    try:
                        live, title, url = await is_youtube_live_only(username)
                        if not live or not url:
                            continue

                        last_url = seen.get(guild_id, {}).get(username)
                        if last_url == url:
                            continue

                        channel_id = info.get("channel_id")
                        channel = bot.get_channel(channel_id)
                        if channel:
                            msg = f"🔴 **{username}** élőben a YouTube-on!\n📝 {title}\n🔗 {url}"
                            await channel.send(msg)

                            embed = discord.Embed(
                                title=f"{username} YouTube csatornája",
                                url=f"https://youtube.com/@{username}",
                                description=f"🔴 **ÉLŐ**: {title}",
                                color=discord.Color.red()
                            )
                            if "watch?v=" in url:
                                vid_id = url.split("watch?v=")[-1]
                                embed.set_image(url=f"https://img.youtube.com/vi/{vid_id}/maxresdefault.jpg")

                            await channel.send(embed=embed)

                        seen.setdefault(guild_id, {})[username] = url
                    except Exception as inner:
                        print(f"[youtube_watcher belső hiba] {inner}")

            await asyncio.sleep(60)  # 1 minute
        except Exception as e:
            print(f"[youtube_watcher főhiba] {e}")
            await asyncio.sleep(60)  # 1 minute

# ------------------------
# YouTube csatornák betöltése / mentése és állapot
# Formátum: [ { "username": "ytUser", "channel_id": 123..., "guild_id": 111... }, ... ]
# ------------------------
def load_youtube_channels():
    if not os.path.exists(YOUTUBE_FILE):
        return []
    with open(YOUTUBE_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
            if isinstance(data, list):
                return data
            return []
        except json.JSONDecodeError:
            return []

def save_youtube_channels(list_obj):
    # Eredeti JSON mentése
    with open(YOUTUBE_FILE, "w", encoding="utf-8") as f:
        json.dump(list_obj, f, ensure_ascii=False, indent=4)
    # Ideiglenes állapot mentése webre
    try:
        with open(YOUTUBE_INTERNAL_FILE, "w", encoding="utf-8") as f:
            json.dump(list_obj, f, ensure_ascii=False, indent=4)
    except Exception as e:
        print(f"⚠️ Nem sikerült menteni {YOUTUBE_INTERNAL_FILE}: {e}")

def build_youtube_state_from_file():
    arr = load_youtube_channels()
    state = {}
    for item in arr:
        try:
            uname = item.get("username", "").lower()
            cid = int(item.get("channel_id"))
            gid = item.get("guild_id")
            gid_val = None
            if gid is None:
                gid_val = None
            else:
                try:
                    if isinstance(gid, str) and gid.isdigit():
                        gid_val = int(gid)
                    elif isinstance(gid, int):
                        gid_val = gid
                    else:
                        gid_val = None
                except Exception:
                    gid_val = None
            if uname:
                if gid_val not in state:
                    state[gid_val] = {}
                state[gid_val][uname] = {"channel_id": cid}
        except Exception:
            continue
    return state

# runtime állapot inicializálása
youtube_channels = build_youtube_state_from_file()

# Ha nincs még ideiglenes fájl, hozzuk létre egyszer (biztosítja, hogy a weben legyen mit olvasni)
try:
    if not os.path.exists(YOUTUBE_INTERNAL_FILE):
        save_youtube_channels(load_youtube_channels())
except Exception:
    pass


# Új helper – csak élő stream ellenőrzés
async def is_youtube_live_only(username: str):
    """Visszaad: (live: bool, title: str | None, url: str | None)"""
    if not YOUTUBE_API_KEY:
        return False, None, None

    username = username.strip().lstrip('@').split('/')[-1]
    base = "https://www.googleapis.com/youtube/v3"

    # Csatorna ID keresés
    chan_url = f"{base}/channels"
    params = {"part": "id", "forUsername": username, "key": YOUTUBE_API_KEY}

    async with aiohttp.ClientSession() as session:
        async with session.get(chan_url, params=params, timeout=15) as resp:
            data = await resp.json()
            items = data.get("items") or []
            if not items:
                # ha nincs találat -> kereséssel
                search_url = f"{base}/search"
                s_params = {"part": "snippet", "q": username, "type": "channel", "maxResults": 1, "key": YOUTUBE_API_KEY}
                async with session.get(search_url, params=s_params, timeout=15) as s_resp:
                    s_data = await s_resp.json()
                    s_items = s_data.get("items") or []
                    if not s_items:
                        return False, None, None
                    channel_id = s_items[0]["id"]["channelId"]
            else:
                channel_id = items[0]["id"]

    # Élő keresés
    live_url = f"{base}/search"
    live_params = {"part": "snippet", "channelId": channel_id, "eventType": "live",
                   "type": "video", "maxResults": 1, "key": YOUTUBE_API_KEY}
    async with aiohttp.ClientSession() as session:
        async with session.get(live_url, params=live_params, timeout=15) as resp:
            l_data = await resp.json()
            l_items = l_data.get("items") or []
            if l_items:
                vid = l_items[0]["id"]["videoId"]
                title = l_items[0]["snippet"]["title"]
                return True, title, f"https://www.youtube.com/watch?v={vid}"

    return False, None, None


# ------------------------
# YouTube helper: élő-e vagy legutóbbi videó
# ------------------------
async def is_youtube_live_or_latest(username: str):
    """Visszaad: (live: bool, title: str | None, url: str | None)
    Megjegyzés: a `forUsername` csak legacy YouTube felhasználóneveknél működik. Ha @handle-t adsz meg,
    érdemes a `channels?forUsername` helyett handle feloldást is beépíteni később.
    """
    if not YOUTUBE_API_KEY:
        return False, None, None

    username = username.strip().lstrip('@').split('/')[-1]

    # 1) Csatorna ID feloldása legacy username alapján
    base = "https://www.googleapis.com/youtube/v3"
    chan_url = f"{base}/channels"
    params = {"part": "id,snippet,contentDetails", "forUsername": username, "key": YOUTUBE_API_KEY}

    async with aiohttp.ClientSession() as session:
        async with session.get(chan_url, params=params, timeout=15) as resp:
            data = await resp.json()
            items = data.get("items") or []
            if not items:
                # próbáljuk meg kereséssel (handle vagy custom URL esetén)
                search_url = f"{base}/search"
                s_params = {"part": "snippet", "q": username, "type": "channel", "maxResults": 1, "key": YOUTUBE_API_KEY}
                async with session.get(search_url, params=s_params, timeout=15) as s_resp:
                    s_data = await s_resp.json()
                    s_items = s_data.get("items") or []
                    if not s_items:
                        return False, None, None
                    channel_id = s_items[0]["id"]["channelId"]
            else:
                channel_id = items[0]["id"]

    # 2) Élő keresése
    live_url = f"{base}/search"
    live_params = {"part": "snippet", "channelId": channel_id, "eventType": "live", "type": "video", "maxResults": 1, "key": YOUTUBE_API_KEY}
    async with aiohttp.ClientSession() as session:
        async with session.get(live_url, params=live_params, timeout=15) as resp:
            l_data = await resp.json()
            l_items = l_data.get("items") or []
            if l_items:
                vid = l_items[0]["id"]["videoId"]
                title = l_items[0]["snippet"]["title"]
                return True, title, f"https://www.youtube.com/watch?v={vid}"

    # 3) Legfrissebb videó
    latest_url = f"{base}/search"
    latest_params = {"part": "snippet", "channelId": channel_id, "maxResults": 1, "order": "date", "type": "video", "key": YOUTUBE_API_KEY}
    async with aiohttp.ClientSession() as session:
        async with session.get(latest_url, params=latest_params, timeout=15) as resp:
            d = await resp.json()
            items = d.get("items") or []
            if items:
                vid = items[0]["id"]["videoId"]
                title = items[0]["snippet"]["title"]
                return False, title, f"https://www.youtube.com/watch?v={vid}"

    return False, None, None

# ------------------------
# Globális parancsellenőrzés (kivéve !dbactivate)
# ------------------------
@bot.check
async def guild_permission_check(ctx):
    if ctx.command and ctx.command.name == "dbactivate":
        return True
    return ctx.guild and ctx.guild.id in allowed_guilds

# ------------------------
# Bot ready
# ------------------------
@bot.event
async def on_ready():
    # Slash parancsok szinkronizálása – a meglévő bot parancsait is megtartja.
    if not getattr(bot, "_slash_commands_synced", False):
        try:
            synced = await bot.tree.sync()
            bot._slash_commands_synced = True
            print(f"✅ Slash parancsok szinkronizálva: {len(synced)}")
        except Exception as e:
            print(f"⚠️ Slash parancsok szinkronizálása sikertelen: {e}")
    print(f"✅ Bejelentkezett: {bot.user} (ID: {bot.user.id})")

# ------------------------
# AI: Gemini + OpenAI (AHOL CSAK A GEMINI RÉSZT MÓDOSÍTOTTUK)
# ------------------------
async def _gemini_generate(parts, model: str = "gemini-1.5-flash", system_instruction: str | None = None):
    """
    Stabilabb Gemini hívás a v1beta /generateContent végponttal.
    - parts: pl. [ { "text": "Szia" } ]
    - model: "gemini-1.5-flash" vagy "gemini-1.5-pro"
    """
    if not GEMINI_API_KEY:
        return "⚠️ Nincs GEMINI_API_KEY beállítva."
    base = "https://generativelanguage.googleapis.com/v1beta"
    url = f"{base}/models/{model}:generateContent?key={GEMINI_API_KEY}"
    headers = {"Content-Type": "application/json"}

    payload = {
        "contents": [{
            "role": "user",
            "parts": parts
        }]
    }
    if system_instruction:
        payload["systemInstruction"] = {"role": "system", "parts": [{"text": system_instruction}]}

    try:
        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                data = await resp.json(content_type=None)
                if resp.status != 200:
                    # részletes hibaüzenet
                    err_msg = None
                    if isinstance(data, dict):
                        err = data.get("error") or {}
                        err_msg = err.get("message") or err.get("status")
                    return f"⚠️ Gemini API hiba ({resp.status}): {err_msg or str(data)[:500]}"

                # sikeres válasz feldolgozása
                if isinstance(data, dict) and data.get("candidates"):
                    cand = data["candidates"][0]
                    # safety / block ellenőrzés
                    if "finishReason" in cand and cand["finishReason"] == "SAFETY":
                        return "⚠️ A választ biztonsági okból blokkolta a Gemini."
                    parts_out = cand.get("content", {}).get("parts", [])
                    texts = [p.get("text") for p in parts_out if isinstance(p, dict) and p.get("text")]
                    if texts:
                        return "\n".join(texts)

                # promptFeedback eset
                if isinstance(data, dict) and data.get("promptFeedback"):
                    pf = data.get("promptFeedback")
                    return f"⚠️ A kérést elutasította a Gemini: {pf.get('blockReason', 'ismeretlen ok')}"

                return f"⚠️ Váratlan Gemini válasz: {str(data)[:800]}"
    except asyncio.TimeoutError:
        return "⚠️ Gemini időtúllépés (timeout)."
    except Exception as e:
        return f"⚠️ Gemini hiba: {e}"

async def gemini_text(prompt):
    # csak a belső hívás logikája változott
    return await _gemini_generate(parts=[{"text": prompt}], model="gemini-1.5-flash")

async def gemini_image(prompt):
    # jelen implementáció szöveges választ ad vissza (leírás), képgenerálás helyett
    return await _gemini_generate(parts=[{"text": prompt}], model="gemini-1.5-flash")

# ------------------------
# OPENAI (változatlanul hagyva)
# ------------------------
async def gpt_text(prompt):
    if not OPENAI_API_KEY:
        return "⚠️ Nincs OPENAI_API_KEY beállítva."
    url = "https://api.openai.com/v1/chat/completions"
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {OPENAI_API_KEY}"}
    data = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": prompt}]}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=data, timeout=30) as resp:
                result = await resp.json()
                try:
                    return result["choices"][0]["message"]["content"]
                except:
                    return "⚠️ ChatGPT hiba történt."
    except Exception as e:
        return f"⚠️ OpenAI hiba: {e}"

async def gpt_image(prompt):
    if not OPENAI_API_KEY:
        return "⚠️ Nincs OPENAI_API_KEY beállítva."
    url = "https://api.openai.com/v1/images/generations"
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {OPENAI_API_KEY}"}
    data = {"model": "gpt-image-1", "prompt": prompt, "size": "1024x1024"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=data, timeout=30) as resp:
                result = await resp.json()
                try:
                    return result["data"][0]["url"]
                except:
                    return "⚠️ ChatGPT kép generálási hiba."
    except Exception as e:
        return f"⚠️ OpenAI hiba: {e}"

# ------------------------
# AI parancsok (változatlan interfésszel)
# Darky - 419451608485593089
# Jucus - 815969322346348606
# Martin - 647857851498233906
# ------------------------
@bot.command()
@admin_or_roles_or_users(
    roles=["LightSector G", "LightSector II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def g(ctx, *, prompt: str):
    if ctx.guild.id not in allowed_guilds:
        return await ctx.send("❌ Ez a parancs csak engedélyezett szervereken érhető el.")
    await ctx.send("⏳ Válasz készül...")
    response = await gemini_text(prompt)
    await ctx.send(response)

@bot.command()
@admin_or_roles_or_users(
    roles=["LightSector GPT", "LightSector II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def gpic(ctx, *, prompt: str):
    if ctx.guild.id not in allowed_guilds:
        return await ctx.send("❌ Ez a parancs csak engedélyezett szervereken érhető el.")
    await ctx.send("⏳ Kép készül...")
    response = await gemini_image(prompt)
    await ctx.send(response)

@bot.command()
@admin_or_roles_or_users(
    roles=["LightSector GPT", "LightSector II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def gpt(ctx, *, prompt: str):
    if ctx.guild.id not in allowed_guilds:
        return await ctx.send("❌ Ez a parancs csak engedélyezett szervereken érhető el.")
    await ctx.send("⏳ Válasz készül...")
    response = await gpt_text(prompt)
    await ctx.send(response)

@bot.command()
@admin_or_roles_or_users(
    roles=["LightSector GPT", "LightSector II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def gptpic(ctx, *, prompt: str):
    if ctx.guild.id not in allowed_guilds:
        return await ctx.send("❌ Ez a parancs csak engedélyezett szervereken érhető el.")
    await ctx.send("⏳ Kép készül...")
    image_url = await gpt_image(prompt)
    await ctx.send(image_url)

# ------------------------
# dbtwitch parancsok: add/remove/list (módosítják a twitch_streams.json fájlt)
# most már több rang + user ID is engedélyezhet
# ------------------------
@bot.command(name="dbtwitchadd")
@admin_or_roles_or_users(
    roles=["LightSector TWITCH", "LightSector II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def dbtwitchadd(ctx, channel_id: int, username: str):
    """!dbtwitchadd <twitch_username> <discord_channel_id>"""
    username = username.lower().strip().lstrip('@').split('/')[-1]
    guild_id = ctx.guild.id if ctx.guild else None

    arr = load_twitch_streamers()
    # ellenőrizzük, hogy nincs-e már ugyanabban a guildben
    for item in arr:
        if item.get("username", "").lower() == username and item.get("guild_id") is not None:
            try:
                item_gid = int(item.get("guild_id")) if isinstance(item.get("guild_id"), (int, str)) and str(item.get("guild_id")).isdigit() else None
            except Exception:
                item_gid = None
            if item_gid == guild_id:
                item["channel_id"] = channel_id  # frissítjük a csatorna ID-t
                save_twitch_streamers(arr)
                # frissítsük runtime állapot is
                if guild_id not in twitch_streams:
                    twitch_streams[guild_id] = {}
                twitch_streams[guild_id][username] = {"channel_id": channel_id, "live": False}
                await ctx.send(f"🔧 Frissítve: **{username}** → <#{channel_id}>")
                return
    # nincs ilyen bejegyzés ugyanabban a guildben -> hozzáadjuk újként
    new_item = {"username": username, "channel_id": channel_id, "guild_id": guild_id}
    arr.append(new_item)
    save_twitch_streamers(arr)
    if guild_id not in twitch_streams:
        twitch_streams[guild_id] = {}
    twitch_streams[guild_id][username] = {"channel_id": channel_id, "live": False}
    await ctx.send(f"✅ Twitch figyelés hozzáadva: **{username}** → <#{channel_id}> (szerver: {guild_id})")

@bot.command(name="dbtwitchremove")
@admin_or_roles_or_users(
    roles=["LightSector TWITCH", "LightSector II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def dbtwitchremove(ctx, username: str):
    username = username.lower().strip().lstrip('@').split('/')[-1]
    guild_id = ctx.guild.id if ctx.guild else None
    arr = load_twitch_streamers()
    new_arr = []
    removed = False
    for item in arr:
        try:
            item_un = item.get("username", "").lower()
            item_gid_raw = item.get("guild_id")
            item_gid = None
            if item_gid_raw is not None:
                if isinstance(item_gid_raw, str) and item_gid_raw.isdigit():
                    item_gid = int(item_gid_raw)
                elif isinstance(item_gid_raw, int):
                    item_gid = item_gid_raw
            # csak akkor töröljük, ha username és guild_id egyezik
            if item_un == username and item_gid == guild_id:
                removed = True
                continue
            new_arr.append(item)
        except Exception:
            new_arr.append(item)
    if not removed:
        await ctx.send("⚠️ Nincs ilyen figyelt streamer ebben a szerveren.")
        return
    save_twitch_streamers(new_arr)
    # runtime állapot frissítése
    try:
        if guild_id in twitch_streams and username in twitch_streams[guild_id]:
            del twitch_streams[guild_id][username]
            if not twitch_streams[guild_id]:
                del twitch_streams[guild_id]
    except Exception:
        pass
    await ctx.send(f"❌ Twitch figyelés törölve: **{username}** (szerver: {guild_id})")

@bot.command(name="dbtwitchlist")
@admin_or_roles_or_users(
    roles=["LightSector TWITCH", "LightSector II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def dbtwitchlist(ctx):
    """
    Most szerverenként listázza a twitch párosításokat.
    A twitch_streams.json-be te magad adhatod meg a 'guild_id' mezőt (int vagy string),
    ekkor csak az aktuális szerver bejegyzései jelennek meg.
    """
    arr = load_twitch_streamers()
    # szűrés: csak olyan bejegyzések, amelyek tartalmazzák a guild_id-t és az megegyezik az aktuális szerverrel
    guild_entries = []
    for item in arr:
        gid = item.get("guild_id")
        if gid is None:
            # ha nincs guild_id, kihagyjuk (te írod majd be kézzel a fájlba a guild_id mezőt)
            continue
        try:
            # támogassuk stringként tárolt ID-t is
            if isinstance(gid, str) and gid.isdigit():
                gid_val = int(gid)
            elif isinstance(gid, int):
                gid_val = gid
            else:
                continue
            if gid_val == ctx.guild.id:
                guild_entries.append(item)
        except Exception:
            continue

    if not guild_entries:
        await ctx.send("ℹ️ Jelenleg nincs figyelt Twitch csatorna ehhez a szerverhez.")
        return

    msg = "**Figyelt Twitch csatornák (szerverre szűrve):**\n"
    for item in guild_entries:
        uname = item.get("username") or item.get("twitch_username") or "Ismeretlen"
        cid = item.get("channel_id")
        msg += f"🎮 **{uname}** → <#{cid}>\n"
    await ctx.send(msg)

# ------------------------
# Egyszerű dbtwitch parancs (!dbtwitch <user>) – több rang + user ID
# ------------------------
@bot.command(name="dbtwitch")
@admin_or_roles_or_users(
    roles=["LightSector TWITCH II", "LightSector III"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def dbtwitch_cmd(ctx, username: str = None):
    """!dbtwitch <twitch_username> - küld egy Twitch linket előnézettel."""
    if not ctx.guild or ctx.guild.id not in allowed_guilds:
        return await ctx.send("❌ Ez a parancs csak engedélyezett szervereken érhető el.")

    if not username:
        return await ctx.send("⚠️ Add meg a Twitch felhasználónevet. Példa: `!dbtwitch shroud`")

    uname = username.strip().lstrip('@').split('/')[-1]

    # 1️⃣ Block üzenet
    await ctx.send(f"```Sziasztok! {uname} kicsapta a streamet! Gyertek lurkolni!```")

    # Twitch API lekérés az élő adatokhoz
    twitch_api_url = f"https://api.twitch.tv/helix/streams?user_login={uname}"
    headers = {
        "Client-ID": os.getenv("TWITCH_CLIENT_ID"),
        "Authorization": f"Bearer {os.getenv('TWITCH_ACCESS_TOKEN')}"
    }

    async with aiohttp.ClientSession() as session:
        async with session.get(twitch_api_url, headers=headers) as resp:
            try:
                data = await resp.json()
            except Exception:
                data = {}

    # 2️⃣ Embed panel
    embed = discord.Embed(
        title=f"{uname} Twitch csatornája",
        url=f"https://twitch.tv/{uname}",
        color=discord.Color.purple()
    )

    if data.get("data"):
        stream = data["data"][0]
        title = stream.get("title", "Nincs cím")
        game = stream.get("game_name", "Ismeretlen játék")
        viewers = stream.get("viewer_count", 0)
        preview_url = stream.get("thumbnail_url", "").replace("{width}", "1280").replace("{height}", "720")

        embed.add_field(name="🎯 Cím", value=title, inline=False)
        embed.add_field(name="🎮 Játék", value=game, inline=True)
        embed.add_field(name="👥 Nézők", value=str(viewers), inline=True)
        if preview_url:
            embed.set_image(url=preview_url)
        embed.set_footer(text="🔴 Jelenleg élőben!")
    else:
        embed.description = "⚪ Jelenleg offline."

    await ctx.send(embed=embed)



# ------------------------
# dbyoutube parancsok: add/remove/list/status
# ------------------------
@bot.command(name="dbyoutubeadd")
@admin_or_roles_or_users(
    roles=["LightSector YT", "LightSector YT II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def dbyoutubeadd(ctx, channel_id: int, username: str):
    """!dbyoutubeadd <dc_szoba_id> <youtube_user>"""
    username_n = username.strip().lstrip('@').split('/')[-1].lower()
    guild_id = ctx.guild.id if ctx.guild else None

    arr = load_youtube_channels()
    for item in arr:
        item_user = (item.get("username") or "").lower()
        item_gid = item.get("guild_id")
        try:
            if isinstance(item_gid, str) and item_gid.isdigit():
                item_gid_val = int(item_gid)
            elif isinstance(item_gid, int):
                item_gid_val = item_gid
            else:
                item_gid_val = None
        except Exception:
            item_gid_val = None

        if item_user == username_n and item_gid_val == guild_id:
            item["channel_id"] = channel_id
            save_youtube_channels(arr)
            if guild_id not in youtube_channels:
                youtube_channels[guild_id] = {}
            youtube_channels[guild_id][username_n] = {"channel_id": channel_id}
            await ctx.send(f"🔧 Frissítve: **{username_n}** → <#{channel_id}>")
            return

    new_item = {"username": username_n, "channel_id": channel_id, "guild_id": guild_id}
    arr.append(new_item)
    save_youtube_channels(arr)
    if guild_id not in youtube_channels:
        youtube_channels[guild_id] = {}
    youtube_channels[guild_id][username_n] = {"channel_id": channel_id}
    await ctx.send(f"✅ YouTube figyelés hozzáadva: **{username_n}** → <#{channel_id}> (szerver: {guild_id})")

@bot.command(name="dbyoutuberemove")
@admin_or_roles_or_users(
    roles=["LightSector YT", "LightSector YT II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def dbyoutuberemove(ctx, username: str):
    username_n = username.strip().lstrip('@').split('/')[-1].lower()
    guild_id = ctx.guild.id if ctx.guild else None

    arr = load_youtube_channels()
    new_arr = []
    removed = False
    for item in arr:
        item_user = (item.get("username") or "").lower()
        item_gid_raw = item.get("guild_id")
        if isinstance(item_gid_raw, str) and item_gid_raw.isdigit():
            item_gid = int(item_gid_raw)
        elif isinstance(item_gid_raw, int):
            item_gid = item_gid_raw
        else:
            item_gid = None

        if item_user == username_n and item_gid == guild_id:
            removed = True
            continue
        new_arr.append(item)

    if not removed:
        await ctx.send("⚠️ Nincs ilyen figyelt YouTube csatorna ebben a szerverben.")
        return

    save_youtube_channels(new_arr)
    try:
        if guild_id in youtube_channels and username_n in youtube_channels[guild_id]:
            del youtube_channels[guild_id][username_n]
            if not youtube_channels[guild_id]:
                del youtube_channels[guild_id]
    except Exception:
        pass

    await ctx.send(f"❌ YouTube figyelés törölve: **{username_n}** (szerver: {guild_id})")

@bot.command(name="dbyoutubelist")
@admin_or_roles_or_users(
    roles=["LightSector YT", "LightSector YT II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def dbyoutubelist(ctx):
    arr = load_youtube_channels()
    guild_entries = []
    for item in arr:
        gid = item.get("guild_id")
        try:
            if isinstance(gid, str) and gid.isdigit():
                gid_val = int(gid)
            elif isinstance(gid, int):
                gid_val = gid
            else:
                continue
            if gid_val == ctx.guild.id:
                guild_entries.append(item)
        except Exception:
            continue

    if not guild_entries:
        await ctx.send("ℹ️ Nincs figyelt YouTube csatorna ezen a szerveren.")
        return

    msg = "**Figyelt YouTube csatornák (szerverre szűrve):**\n"
    for item in guild_entries:
        uname = item.get("username") or "Ismeretlen"
        cid = item.get("channel_id")
        msg += f"▶️ **{uname}** → <#{cid}>\n"
    await ctx.send(msg)

@bot.command(name="dbyoutube")
@admin_or_roles_or_users(
    roles=["LightSector YT", "LightSector YT II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def dbyoutube(ctx, username: str):
    if not ctx.guild or ctx.guild.id not in allowed_guilds:
        return await ctx.send("❌ Ez a parancs csak engedélyezett szervereken érhető el.")

    uname = username.strip().lstrip('@').split('/')[-1]

    await ctx.send(f"```YouTube lekérdezés folyamatban: {uname}```")

    live, title, url = await is_youtube_live_or_latest(uname)

    embed = discord.Embed(
        title=f"{uname} YouTube csatornája",
        url=f"https://youtube.com/@{uname}",
        color=discord.Color.red()
    )

    if live:
        embed.description = f"🔴 **ÉLŐ**: {title}\n{url}"
    elif title and url:
        embed.description = f"🆕 Legutóbbi videó: {title}\n{url}"
    else:
        embed.description = "⚪ Nincs elérhető tartalom."

    await ctx.send(embed=embed)

# ------------------------
# Reakciós parancsok (addreaction, removereaction, listreactions)
# most már több rang + user ID is engedélyezhet
# ------------------------
@bot.command()
@admin_or_roles_or_users(
    roles=["LightSector ROLE", "LightSector II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def addreaction(ctx, message_id: int, emoji: str, *, role_name: str):
    guild_id = ctx.guild.id
    channel = ctx.channel
    if guild_id not in reaction_roles:
        reaction_roles[guild_id] = {}
    if message_id not in reaction_roles[guild_id]:
        reaction_roles[guild_id][message_id] = {}
    reaction_roles[guild_id][message_id][emoji] = role_name
    save_reaction_roles()
    try:
        message = await channel.fetch_message(message_id)
        await message.add_reaction(emoji)
    except Exception as e:
        await ctx.send(f"Hozzáadva, de nem sikerült reagálni: {e}")
    else:
        await ctx.send(f"🔧 {emoji} → {role_name} (üzenet ID: {message_id})")

@bot.command()
@admin_or_roles_or_users(
    roles=["LightSector ROLE", "LightSector II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def removereaction(ctx, message_id: int, emoji: str):
    guild_id = ctx.guild.id
    if (
        guild_id in reaction_roles and
        message_id in reaction_roles[guild_id] and
        emoji in reaction_roles[guild_id][message_id]
    ):
        del reaction_roles[guild_id][message_id][emoji]
        if not reaction_roles[guild_id][message_id]:
            del reaction_roles[guild_id][message_id]
        if not reaction_roles[guild_id]:
            del reaction_roles[guild_id]
        save_reaction_roles()
        await ctx.send(f"❌ {emoji} eltávolítva (üzenet: {message_id})")
    else:
        await ctx.send("⚠️ Nem található az emoji vagy üzenet.")

@bot.command()
@admin_or_roles_or_users(
    roles=["LightSector ROLE", "LightSector II"],
    user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906]
)
async def listreactions(ctx):
    guild_id = ctx.guild.id
    if guild_id not in reaction_roles or not reaction_roles[guild_id]:
        await ctx.send("ℹ️ Nincs beállított reakció ebben a szerverben.")
        return
    msg = ""
    for msg_id, emoji_map in reaction_roles[guild_id].items():
        msg += f"📩 Üzenet ID: {msg_id}\n"
        for emoji, role in emoji_map.items():
            msg += f"   {emoji} → {role}\n"
    await ctx.send(msg)

# ------------------------
# Reaction add/remove események
# ------------------------
@bot.event
async def on_raw_reaction_add(payload):
    if payload.user_id == bot.user.id:
        return
    if payload.guild_id not in allowed_guilds:
        return
    guild = bot.get_guild(payload.guild_id)
    if not guild:
        return
    emoji = str(payload.emoji)
    roles = reaction_roles.get(payload.guild_id, {}).get(payload.message_id)
    role_name = roles.get(emoji) if roles else None
    if role_name:
        role = discord.utils.get(guild.roles, name=role_name)
        member = guild.get_member(payload.user_id)
        if role and member:
            try:
                await member.add_roles(role)
                print(f"✅ {member} kapta: {role.name}")
            except Exception as e:
                print(f"⚠️ Nem sikerült szerepet adni: {e}")

@bot.event
async def on_raw_reaction_remove(payload):
    if payload.guild_id not in allowed_guilds:
        return
    guild = bot.get_guild(payload.guild_id)
    if not guild:
        return
    emoji = str(payload.emoji)
    roles = reaction_roles.get(payload.guild_id, {}).get(payload.message_id)
    role_name = roles.get(emoji) if roles else None
    if role_name:
        role = discord.utils.get(guild.roles, name=role_name)
        member = guild.get_member(payload.user_id)
        if role and member:
            try:
                await member.remove_roles(role)
                print(f"❌ {member} elvesztette: {role.name}")
            except Exception as e:
                print(f"⚠️ Nem sikerült szerepet eltávolítani: {e}")

# ------------------------
# dbhelp és dbactivate parancsok (eredeti logikával)
# ------------------------
@bot.command()
async def dbhelp(ctx):
    try:
        for i in range(1, 11):  # help1.txt .. help10.txt
            filename = f"help{i}.txt" if i > 1 else "help.txt"
            if not os.path.exists(filename):
                continue
            with open(filename, "r", encoding="utf-8") as f:
                help_text = f.read()
            if not help_text.strip():
                continue
            # darabolás biztonság kedvéért
            chunks = [help_text[j:j+1990] for j in range(0, len(help_text), 1990)]
            for chunk in chunks:
                await ctx.send(f"```{chunk}```")
    except Exception as e:
        await ctx.send(f"⚠️ Hiba történt a help futtatásakor: {e}")
@bot.command()
async def dbactivate(ctx):
    if not os.path.exists(ACTIVATE_INFO_FILE):
        await ctx.send("⚠️ Az activateinfo.txt fájl nem található.")
        return
    with open(ACTIVATE_INFO_FILE, "r", encoding="utf-8") as f:
        content = f.read()
    if not content.strip():
        await ctx.send("⚠️ Az activateinfo.txt fájl üres.")
        return
    await ctx.send(content)

# ========================
# KICK FUNKCIÓK
# ========================

# Fájlnevek bővítéshez (ha fentebb nincsenek)
KICK_FILE = "kick_streams.json"
KICK_INTERNAL_FILE = "kick_streams_state.json"

def load_kick_streamers():
    if not os.path.exists(KICK_FILE):
        return []
    with open(KICK_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
            if isinstance(data, list):
                return data
            return []
        except json.JSONDecodeError:
            return []

def save_kick_streamers(list_obj):
    with open(KICK_FILE, "w", encoding="utf-8") as f:
        json.dump(list_obj, f, ensure_ascii=False, indent=4)
    try:
        with open(KICK_INTERNAL_FILE, "w", encoding="utf-8") as f:
            json.dump(list_obj, f, ensure_ascii=False, indent=4)
    except Exception as e:
        print(f"⚠️ Nem sikerült menteni {KICK_INTERNAL_FILE}: {e}")

def build_kick_state_from_file():
    arr = load_kick_streamers()
    state = {}
    for item in arr:
        try:
            uname = item.get("username", "").lower()
            cid = int(item.get("channel_id"))
            gid = item.get("guild_id")
            gid_val = int(gid) if gid and str(gid).isdigit() else None
            if uname:
                if gid_val not in state:
                    state[gid_val] = {}
                state[gid_val][uname] = {"channel_id": cid, "live": False}
        except Exception:
            continue
    return state

kick_streams = build_kick_state_from_file()
try:
    if not os.path.exists(KICK_INTERNAL_FILE):
        save_kick_streamers(load_kick_streamers())
except Exception:
    pass

async def is_kick_live(username):
    url = f"https://kick.com/api/v2/channels/{username}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=15) as resp:
                if resp.status != 200:
                    return False, None
                data = await resp.json()
                if data.get("livestream"):
                    return True, data["livestream"]
                return False, None
    except Exception as e:
        print(f"[Kick API hiba] {e}")
        return False, None

async def kick_watcher():
    await bot.wait_until_ready()
    print("🔁 Kick watcher elindult.")
    global kick_streams
    kick_streams = build_kick_state_from_file()

    while not bot.is_closed():
        try:
            for guild_id, users in list(kick_streams.items()):
                for username, info in list(users.items()):
                    try:
                        live, stream_data = await is_kick_live(username)
                        if live and not info.get("live", False):
                            channel_id = info.get("channel_id")
                            channel = bot.get_channel(channel_id)
                            if channel:
                                title = stream_data.get("session_title", "Ismeretlen cím")
                                msg = (
                                    f"🎥 **{username}** élőben van a Kick-en!\n"
                                    f"📝 {title}\n"
                                    f"🔗 https://kick.com/{username}"
                                )
                                await channel.send(msg)
                            kick_streams[guild_id][username]["live"] = True
                        elif not live and info.get("live", False):
                            kick_streams[guild_id][username]["live"] = False
                    except Exception as inner:
                        print(f"[kick_watcher hiba] {inner}")
            await asyncio.sleep(60)
        except Exception as e:
            print(f"[kick_watcher főhiba] {e}")
            await asyncio.sleep(60)

@bot.command(name="dbkickadd")
@admin_or_roles_or_users(roles=["LightSector KICK", "LightSector KICK II"], user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906])
async def dbkickadd(ctx, channel_id: int, username: str):
    username = username.lower().strip().lstrip('@').split('/')[-1]
    guild_id = ctx.guild.id if ctx.guild else None
    arr = load_kick_streamers()
    for item in arr:
        if item.get("username", "").lower() == username and str(item.get("guild_id")) == str(guild_id):
            item["channel_id"] = channel_id
            save_kick_streamers(arr)
            if guild_id not in kick_streams:
                kick_streams[guild_id] = {}
            kick_streams[guild_id][username] = {"channel_id": channel_id, "live": False}
            await ctx.send(f"🔧 Frissítve: **{username}** → <#{channel_id}>")
            return
    new_item = {"username": username, "channel_id": channel_id, "guild_id": guild_id}
    arr.append(new_item)
    save_kick_streamers(arr)
    if guild_id not in kick_streams:
        kick_streams[guild_id] = {}
    kick_streams[guild_id][username] = {"channel_id": channel_id, "live": False}
    await ctx.send(f"✅ Kick figyelés hozzáadva: **{username}** → <#{channel_id}>")

@bot.command(name="dbkickremove")
@admin_or_roles_or_users(roles=["LightSector KICK", "LightSector KICK II"], user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906])
async def dbkickremove(ctx, username: str):
    username = username.lower().strip().lstrip('@').split('/')[-1]
    guild_id = ctx.guild.id if ctx.guild else None
    arr = load_kick_streamers()
    new_arr, removed = [], False
    for item in arr:
        if item.get("username", "").lower() == username and str(item.get("guild_id")) == str(guild_id):
            removed = True
            continue
        new_arr.append(item)
    if not removed:
        await ctx.send("⚠️ Nincs ilyen figyelt Kick csatorna ezen a szerveren.")
        return
    save_kick_streamers(new_arr)
    try:
        if guild_id in kick_streams and username in kick_streams[guild_id]:
            del kick_streams[guild_id][username]
            if not kick_streams[guild_id]:
                del kick_streams[guild_id]
    except Exception:
        pass
    await ctx.send(f"❌ Kick figyelés törölve: **{username}**")

@bot.command(name="dbkicklist")
@admin_or_roles_or_users(roles=["LightSector KICK", "LightSector KICK II"], user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906])
async def dbkicklist(ctx):
    arr = load_kick_streamers()
    guild_entries = [item for item in arr if str(item.get("guild_id")) == str(ctx.guild.id)]
    if not guild_entries:
        await ctx.send("ℹ️ Nincs figyelt Kick csatorna ezen a szerveren.")
        return
    msg = "**Figyelt Kick csatornák:**\n"
    for item in guild_entries:
        msg += f"▶️ **{item.get('username')}** → <#{item.get('channel_id')}>\n"
    await ctx.send(msg)

@bot.command(name="dbkick")
@admin_or_roles_or_users(roles=["LightSector KICK II", "LightSector III"], user_ids=[111111111111111111, 222222222222222222, 419451608485593089, 815969322346348606, 647857851498233906])
async def dbkick(ctx, username: str):
    if not ctx.guild:
        return await ctx.send("❌ Csak szerveren használható.")
    uname = username.strip().lstrip('@').split('/')[-1]
    await ctx.send(f"```Kick lekérdezés: {uname}```")
    live, data = await is_kick_live(uname)
    embed = discord.Embed(title=f"{uname} Kick csatornája", url=f"https://kick.com/{uname}", color=discord.Color.green())
    if live:
        embed.description = f"🔴 **ÉLŐ**: {data.get('session_title', 'Nincs cím')}\nhttps://kick.com/{uname}"
    else:
        embed.description = "⚪ Jelenleg offline."
    await ctx.send(embed=embed)


# ------------------------
# Web szerver (egyszerű status + reaction_roles.json + twitch state endpoint)
# ------------------------
async def handle(request):
    html_content = f"""
    <html>
    <head>
        <title>Darky Bot Status</title>
        <style>
            body {{
                background-color: transparent;
                text-align: center;
                margin-top: 50px;
            }}
            .container {{
                display: flex;
                justify-content: center;
                align-items: center;
                gap: 20px;
            }}
            .status-text {{
                font-size: 80px;
                font-weight: bold;
                color: white;
                text-shadow: 2px 2px 5px black;
            }}
            .status-image {{
                width: 128px;
                height: 128px;
                opacity: {TRANSPARENCY / 100};
            }}
        </style>
    </head>
    <body>
        <div class="container">
            <img class="status-image" src="https://kephost.net/p/MjAzODQ3OQ.png" alt="Bot Icon">
            <div class="status-text">Darky Bot: ONLINE</div>
        </div>
    </body>
    </html>
    """
    return web.Response(text=html_content, content_type='text/html')

async def get_json(request):
    if not os.path.exists(REACTION_ROLES_FILE):
        return web.json_response({}, status=200, dumps=lambda x: json.dumps(x, ensure_ascii=False, indent=4))
    with open(REACTION_ROLES_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError:
            data = {}
    return web.json_response(data, status=200, dumps=lambda x: json.dumps(x, ensure_ascii=False, indent=4))

async def get_twitch_state_json(request):
    if not os.path.exists(TWITCH_INTERNAL_FILE):
        return web.json_response([], status=200)
    with open(TWITCH_INTERNAL_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError:
            data = []
    return web.json_response(data, status=200)


async def get_dsapp_live_json(request):
    """DSAPP: az aktuális DarkSectorHT Twitch stream publikus adatai."""
    live, stream = await is_twitch_live("darksectorht")
    if not live or not stream:
        return web.json_response({"live": False, "username": "darksectorht"}, headers={"Cache-Control": "no-store"})
    return web.json_response({
        "live": True,
        "username": stream.get("user_name", "darksectorht"),
        "title": stream.get("title", ""),
        "game_name": stream.get("game_name", ""),
        "game_id": stream.get("game_id", ""),
        "started_at": stream.get("started_at", ""),
        "viewer_count": stream.get("viewer_count", 0),
        "language": stream.get("language", "hu"),
        "url": "https://www.twitch.tv/darksectorht"
    }, headers={"Cache-Control": "no-store"})

async def get_dsapp_game_json(request):
    """DSAPP játékadatlap: Steam Store adatkeresés kulcs nélkül; ha nincs találat, üres metaadatot ad."""
    name = (request.query.get("name") or "").strip()[:120]
    if not name:
        return web.json_response({"error": "missing_name"}, status=400)
    try:
        async with aiohttp.ClientSession() as session:
            search_url = "https://store.steampowered.com/api/storesearch/"
            async with session.get(search_url, params={"term": name, "l": "hungarian", "cc": "hu"}, timeout=12) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Steam search HTTP {resp.status}")
                search = await resp.json(content_type=None)
            items = search.get("items", []) if isinstance(search, dict) else []
            if not items:
                return web.json_response({"name": name, "cover": "", "developer": "", "publisher": "", "release_date": "", "description": "", "url": ""}, headers={"Cache-Control": "public, max-age=3600"})
            # A legpontosabb névegyezés előnyt kap.
            normalized = lambda x: " ".join(str(x or "").casefold().split())
            item = next((x for x in items if normalized(x.get("name")) == normalized(name)), items[0])
            appid = item.get("id")
            if not appid:
                return web.json_response({"name": item.get("name", name), "cover": item.get("tiny_image", ""), "developer": "", "publisher": "", "release_date": "", "description": "", "url": ""})
            details_url = "https://store.steampowered.com/api/appdetails/"
            async with session.get(details_url, params={"appids": appid, "l": "hungarian", "cc": "hu"}, timeout=12) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Steam details HTTP {resp.status}")
                wrapper = await resp.json(content_type=None)
            data = (wrapper.get(str(appid)) or {}).get("data") or {}
            desc = data.get("short_description") or data.get("about_the_game") or ""
            # Az about_the_game HTML-t tartalmazhat, ezért egyszerűen eltávolítjuk a tageket.
            import re
            desc = re.sub(r"<[^>]+>", " ", desc)
            desc = re.sub(r"\s+", " ", desc).strip()
            return web.json_response({
                "name": data.get("name") or item.get("name") or name,
                "cover": data.get("header_image") or item.get("tiny_image") or "",
                "developer": ", ".join(data.get("developers") or []),
                "publisher": ", ".join(data.get("publishers") or []),
                "release_date": (data.get("release_date") or {}).get("date", ""),
                "description": desc[:900],
                "url": f"https://store.steampowered.com/app/{appid}/"
            }, headers={"Cache-Control": "public, max-age=3600"})
    except Exception as e:
        print(f"[DSAPP game metadata] {e}")
        return web.json_response({"error": "lookup_failed", "name": name}, status=502, headers={"Cache-Control": "no-store"})

async def get_youtube_state_json(request):
    if not os.path.exists(YOUTUBE_INTERNAL_FILE):
        return web.json_response([], status=200)
    with open(YOUTUBE_INTERNAL_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError:
            data = []
    return web.json_response(data, status=200)

async def get_kick_state_json(request):
    if not os.path.exists(KICK_INTERNAL_FILE):
        return web.json_response([], status=200)
    with open(KICK_INTERNAL_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError:
            data = []
    return web.json_response(data, status=200)


app = web.Application()
app.router.add_get("/", handle)
app.router.add_get("/reaction_roles.json", get_json)
app.router.add_get("/twitch_streams_state.json", get_twitch_state_json)
app.router.add_get("/dsapp_live.json", get_dsapp_live_json)
app.router.add_get("/dsapp_game.json", get_dsapp_game_json)
app.router.add_get("/youtube_streams_state.json", get_youtube_state_json)
app.router.add_get("/kick_streams_state.json", get_kick_state_json)

async def start_webserver():
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", 8080)
    await site.start()
    print("🌐 Webserver elindítva: http://0.0.0.0:8080/")



# =====================================================================
# FORTNITE SZEZONFIGYELŐ – személyes, csak a parancsot kiadó által látható embed
# Csatorna ID: 999779676761366558
# Adatforrás: https://fortnite.gg/season-countdown
# Használat: /szezon
# =====================================================================

FORTNITE_SERVER_CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "visszaszamlalo_server.txt")
FORTNITE_SEASON_URL = "https://fortnite.gg/season-countdown"


def load_fortnite_server_channels():
    """Beolvassa a név + szerverazonosító | csatornaazonosító sorpárokat."""
    configs = set()
    try:
        with open(FORTNITE_SERVER_CONFIG_FILE, "r", encoding="utf-8-sig") as f:
            lines = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]
        i = 0
        while i + 1 < len(lines):
            name = lines[i]
            ids_line = lines[i + 1]
            if "|" in ids_line:
                guild_text, channel_text = (part.strip() for part in ids_line.split("|", 1))
                if guild_text.isdigit() and channel_text.isdigit():
                    configs.add((int(guild_text), int(channel_text)))
                else:
                    print(f"⚠️ Hibás szerver/csatorna ID a {FORTNITE_SERVER_CONFIG_FILE} fájlban: {ids_line}")
                i += 2
            else:
                print(f"⚠️ Hiányzó 'szerverID | csatornaID' sor a {FORTNITE_SERVER_CONFIG_FILE} fájlban a(z) {name} név után.")
                i += 1
    except FileNotFoundError:
        print(f"⚠️ Nem található a konfigurációs fájl: {FORTNITE_SERVER_CONFIG_FILE}")
    except Exception as e:
        print(f"⚠️ Szerver/csatorna konfiguráció olvasási hiba: {e}")
    return configs


def is_fortnite_season_location(guild_id, channel_id):
    return (int(guild_id or 0), int(channel_id or 0)) in load_fortnite_server_channels()


def fortnite_season_allowed_locations_text():
    configs = load_fortnite_server_channels()
    return ", ".join(f"szerver `{guild_id}` / csatorna <#{channel_id}>" for guild_id, channel_id in sorted(configs)) or "nincs érvényes beállítás a visszaszamlalo_server.txt fájlban"

async def fetch_fortnite_season_data():
    """Elsődleges és tartalék adatforrásból próbálja kiolvasni a szezon adatait."""
    sources = [
        (FORTNITE_SEASON_URL, "Fortnite.GG"),
        ("https://fortnitecountdown.gg/", "FortniteCountdown.gg"),
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    errors = []
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        for url, source_name in sources:
            try:
                async with session.get(url, allow_redirects=True) as response:
                    if response.status != 200:
                        errors.append(f"{source_name} HTTP {response.status}")
                        continue
                    page = await response.text()

                # A szezonadatok a látható szövegben vagy a beágyazott JSON/JavaScriptben is lehetnek.
                raw = html.unescape(page)
                visible = re.sub(r"(?is)<(style|noscript).*?>.*?</\1>", " ", raw)
                visible = re.sub(r"(?s)<[^>]+>", " ", visible)
                visible = re.sub(r"\s+", " ", html.unescape(visible)).strip()
                searchable = visible + " " + re.sub(r"\s+", " ", raw)

                season = None
                for pattern in (
                    r"\bChapter\s*\d+\s*Season\s*\d+\b",
                    r"\bChapter\s*\d+\s*[-:]\s*Season\s*\d+\b",
                ):
                    match = re.search(pattern, searchable, re.IGNORECASE)
                    if match:
                        season = match.group(0)
                        break

                end_date = None
                # A szezonvég dátumát keressük először.
                date_patterns = (
                    r"ends? on\s+(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+([A-Za-z]+\s+\d{1,2},?\s+\d{4})",
                    r"(?:season\s*(?:ends?|end date)|seasonEndDate|endDate).{0,80}?([A-Za-z]+\s+\d{1,2},?\s+\d{4})",
                    r"(?:season\s*(?:ends?|end date)|ends? on).{0,80}?(\d{1,2}\s+[A-Za-z]+\s+\d{4})",
                    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)",
                )
                for pattern in date_patterns:
                    match = re.search(pattern, searchable, re.IGNORECASE)
                    if match:
                        end_date = match.group(1).strip()
                        break

                progress = None
                for pattern in (
                    r"(?:season progress|progress(?: is)? at)[\"'\s:=]{0,20}(\d{1,3}(?:\.\d+)?)\s*%",
                    r"(\d{1,3}(?:\.\d+)?)\s*%\s*(?:complete|completed)",
                ):
                    match = re.search(pattern, searchable, re.IGNORECASE)
                    if match:
                        progress = max(0.0, min(100.0, float(match.group(1))))
                        break

                if season or end_date:
                    print(f"✅ Fortnite szezonadat frissítve: szezon={season}; dátum={end_date}; haladás={progress}")
                    return {
                        "season": season,
                        "end_date": end_date,
                        "progress": progress,
                        "page_text": visible,
                        "source_name": source_name,
                        "source_url": url,
                    }
                errors.append(f"{source_name}: az oldal elérhető, de a szezon nevét/dátumát nem találtam")
            except Exception as exc:
                errors.append(f"{source_name}: {type(exc).__name__}: {exc}")

    raise RuntimeError("Egyik Fortnite-adatforrásból sem sikerült adatot kiolvasni: " + " | ".join(errors))


def make_fortnite_season_embed(data):
    now = datetime.now(timezone.utc)
    season = data.get("season")
    end_date = data.get("end_date")
    end_dt = None

    if end_date:
        try:
            # ISO timestamp (if supplied by the page)
            parsed = datetime.fromisoformat(end_date.replace("Z", "+00:00"))
            end_dt = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        except (ValueError, TypeError):
            for fmt in ("%B %d, %Y", "%B %d %Y", "%d %B %Y"):
                try:
                    end_dt = datetime.strptime(end_date.replace(",", ""), fmt.replace(",", "")).replace(
                        hour=8, minute=0, second=0, microsecond=0, tzinfo=timezone.utc
                    )
                    break
                except ValueError:
                    continue

    source_name = data.get("source_name", "Fortnite adatforrás")
    source_url = data.get("source_url", FORTNITE_SEASON_URL)
    embed = discord.Embed(
        title="👑 BATTLE ROYALE • SZEZONFIGYELŐ",
        color=discord.Color.from_rgb(25, 210, 255),
        timestamp=now,
    )
    embed.description = (
        f"# {season}\n**A következő nagy kalandig…**"
        if season else "A szezon neve nem volt kiolvasható az adatforrásból."
    )

    if end_dt:
        seconds_left = max(0, int((end_dt - now).total_seconds()))
        days, rem = divmod(seconds_left, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, seconds = divmod(rem, 60)
        countdown = f"**{days} nap {hours} óra {minutes} perc {seconds} mp**"
        end_display = end_dt.strftime("%Y. %m. %d. %H:%M UTC")
        time_value = f"{countdown}\n**Várható szezonvég:** {end_display}\nDiscord-időbélyeg: <t:{int(end_dt.timestamp())}:R>"
    else:
        time_value = "A pontos szezonvégi időpontot az adatforrásból nem sikerült kiolvasni."

    embed.add_field(name="⏳ HÁTRALÉVŐ IDŐ A SZEZON VÉGÉIG", value=time_value, inline=False)
    progress = data.get("progress")
    if progress is not None:
        filled = round(progress / 10)
        bar = "🟦" * filled + "⬛" * (10 - filled)
        progress_value = f"**{progress:.0f}%**\n{bar}"
    else:
        progress_value = "A százalékos érték nem volt megbízhatóan kiolvasható az adatforrásból."
    embed.add_field(name="🌈 SZEZONELŐREHALADÁS", value=progress_value, inline=False)
    return embed


async def send_fortnite_live_panel(destination, data, *, reference_message=None, delete_reference_message=False):
    """Küld egy szezonpanelt, másodpercenként frissíti 60 másodpercig, majd törli."""
    panel = await destination.send(
        embed=make_fortnite_season_embed(data),
        view=FortniteSeasonView(),
        reference=reference_message,
        mention_author=False if reference_message else None,
    )

    async def update_for_one_minute():
        try:
            # A weboldalt csak egyszer kérjük le; a helyben tárolt szezonvégi dátumból
            # számoljuk újra a visszaszámlálót minden másodpercben.
            for _ in range(60):
                await asyncio.sleep(1)
                await panel.edit(embed=make_fortnite_season_embed(data), view=FortniteSeasonView())
        except (discord.NotFound, discord.Forbidden):
            return
        except Exception as exc:
            print(f"[Fortnite számláló frissítés] {type(exc).__name__}: {exc}")
        finally:
            try:
                await panel.delete()
            except (discord.NotFound, discord.Forbidden):
                pass
            except Exception as exc:
                print(f"[Fortnite panel törlés] {type(exc).__name__}: {exc}")

            # A !season parancsot tartalmazó eredeti üzenetet is töröljük,
            # ha ezt a hívó kifejezetten kérte.
            if delete_reference_message and reference_message is not None:
                try:
                    await reference_message.delete()
                except (discord.NotFound, discord.Forbidden):
                    pass
                except Exception as exc:
                    print(f"[Fortnite parancsüzenet törlés] {type(exc).__name__}: {exc}")

    asyncio.create_task(update_for_one_minute())
    return panel


class FortniteSeasonView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    @discord.ui.button(
        label="VISSZASZÁMLÁLÓ FRISSÍTÉSE",
        emoji="🔄",
        style=discord.ButtonStyle.primary,
        custom_id="fortnite_season_refresh",
    )
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_fortnite_season_location(interaction.guild_id, interaction.channel_id):
            await interaction.response.send_message(
                "Ez a panel nincs engedélyezve ezen a szerveren vagy csatornában.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        try:
            data = await fetch_fortnite_season_data()
            await interaction.message.edit(
                embed=make_fortnite_season_embed(data),
                view=FortniteSeasonView(),
            )
        except Exception as e:
            print(f"[Fortnite szezon frissítés] {e}")
            await interaction.followup.send(
                "⚠️ Most nem sikerült frissíteni a szezonadatokat. Próbáld újra később.",
                ephemeral=True,
            )


@bot.command(name="season")
async def fortnite_season_text_command(ctx: commands.Context):
    """!season parancsra nyilvános Fortnite-szezonpanelt küld."""
    if ctx.guild is None:
        await ctx.reply("Ezt a parancsot Discord-szerveren használd.", mention_author=False)
        return
    if not is_fortnite_season_location(ctx.guild.id, ctx.channel.id):
        await ctx.reply(
            "Ez a parancs nincs engedélyezve ezen a szerveren vagy csatornában. "
            f"Beállított helyek: {fortnite_season_allowed_locations_text()}",
            mention_author=False,
            delete_after=30,
        )
        return

    try:
        data = await fetch_fortnite_season_data()
        await send_fortnite_live_panel(
            ctx.channel, data, reference_message=ctx.message, delete_reference_message=True
        )
        print(f"🎮 !season panel elküldve: {ctx.author} ({ctx.author.id})")
    except Exception as e:
        print(f"⚠️ !season parancs hiba: {type(e).__name__}: {e}")
        await ctx.reply(
            "⚠️ Nem sikerült lekérni a szezonadatokat. Nézd meg a Render Logs naplót.",
            mention_author=False,
            delete_after=60,
        )


@bot.tree.command(name="szezon", description="Privát Fortnite szezon-visszaszámláló panel")
@app_commands.guild_only()
async def fortnite_szezon_command(interaction: discord.Interaction):
    # A parancsot csak a megadott csatornában engedjük.
    if not is_fortnite_season_location(interaction.guild_id, interaction.channel_id):
        await interaction.response.send_message(
            "Ez a parancs nincs engedélyezve ezen a szerveren vagy csatornában. "
            f"Beállított helyek: {fortnite_season_allowed_locations_text()}",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        data = await fetch_fortnite_season_data()
        await interaction.followup.send(
            embed=make_fortnite_season_embed(data),
            view=FortniteSeasonView(),
            ephemeral=True,
        )
    except Exception as e:
        print(f"[Fortnite szezon lekérés] {e}")
        await interaction.followup.send(
            "⚠️ Nem sikerült lekérni a szezonadatokat. "
            "Az oldal átmenetileg nem érhető el, vagy megváltozott a szerkezete.",
            ephemeral=True,
        )



# =====================================================================
# AUTOMATIKUS FORTNITE PANEL ÜZENETRE – ID-lista a visszaszamlalo.txt fájlból
# A fájl formátuma: DISCORD_USER_ID | megjegyzés / név
# A név csak megjegyzés; a bot kizárólag a sor elején álló ID-t használja.
# A botkód mellett lévő visszaszamlalo.txt fájlt olvassa.
# =====================================================================

FORTNITE_WATCH_IDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "visszaszamlalo.txt")
FORTNITE_WATCH_COOLDOWN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "visszaszamlalo_cooldowns.json")
FORTNITE_WATCH_COOLDOWN_SECONDS = 60 * 60  # felhasználónként óránként legfeljebb egy panel


def load_fortnite_watch_ids():
    """ID-k beolvasása a 'ID | megjegyzés' formátumú TXT-ből."""
    ids = set()
    try:
        with open(FORTNITE_WATCH_IDS_FILE, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                # A megjegyzés a | után van, nem vesz részt az ellenőrzésben.
                user_id_text = line.split("|", 1)[0].strip()
                if user_id_text.isdigit():
                    ids.add(int(user_id_text))
    except FileNotFoundError:
        print(f"⚠️ Nem található {FORTNITE_WATCH_IDS_FILE}. Hozd létre a bot mellett.")
    except Exception as e:
        print(f"⚠️ visszaszamlalo.txt olvasási hiba: {e}")
    return ids


def load_fortnite_watch_cooldowns():
    try:
        with open(FORTNITE_WATCH_COOLDOWN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    except Exception as e:
        print(f"⚠️ Visszaszámláló cooldown betöltési hiba: {e}")
        return {}


def save_fortnite_watch_cooldowns(data):
    try:
        with open(FORTNITE_WATCH_COOLDOWN_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ Visszaszámláló cooldown mentési hiba: {e}")


_fortnite_watch_cooldowns = load_fortnite_watch_cooldowns()
_fortnite_watch_lock = asyncio.Lock()


@bot.listen("on_message")
async def fortnite_season_auto_on_message(message: discord.Message):
    """A TXT-ben szereplő felhasználók üzenetére nyilvános szezonpanelt küld."""
    if message.author.bot or message.guild is None:
        return
    if not is_fortnite_season_location(message.guild.id, message.channel.id):
        return

    allowed_ids = load_fortnite_watch_ids()  # minden üzenetnél újraolvassa, így a TXT módosítása érvényesül
    if message.author.id not in allowed_ids:
        return

    now = datetime.now(timezone.utc).timestamp()
    user_key = str(message.author.id)

    async with _fortnite_watch_lock:
        last_sent = float(_fortnite_watch_cooldowns.get(user_key, 0) or 0)
        if now - last_sent < FORTNITE_WATCH_COOLDOWN_SECONDS:
            return
        # Előre mentjük, hogy pár gyors egymás utáni üzenet se küldjön több panelt.
        _fortnite_watch_cooldowns[user_key] = now
        save_fortnite_watch_cooldowns(_fortnite_watch_cooldowns)

    try:
        data = await fetch_fortnite_season_data()
        await send_fortnite_live_panel(message.channel, data, reference_message=message)
        print(f"🎮 Fortnite panel elküldve {message.author} ({message.author.id}) üzenetére.")
    except Exception as e:
        # Küldési hiba esetén visszaállítjuk a cooldown-t, hogy később újra próbálkozhasson.
        async with _fortnite_watch_lock:
            _fortnite_watch_cooldowns.pop(user_key, None)
            save_fortnite_watch_cooldowns(_fortnite_watch_cooldowns)
        print(f"⚠️ Automatikus Fortnite panel hiba: {e}")

# ========================
# PREDB GAMES FIGYELŐ
# ========================

def load_predb_seen():
    """A már közzétett PREDB rekordok azonosítóinak betöltése."""
    try:
        with open(PREDB_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(str(x) for x in data.get("seen_ids", []))
    except (FileNotFoundError, json.JSONDecodeError, AttributeError, TypeError):
        return set()


def save_predb_seen(seen_ids):
    """Állapotmentés, hogy bot-újraindítás után se legyen duplikált poszt."""
    temp_file = PREDB_STATE_FILE + ".tmp"
    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump({"seen_ids": list(seen_ids)[-2000:]}, f, ensure_ascii=False, indent=2)
    os.replace(temp_file, PREDB_STATE_FILE)


async def fetch_predb_games(session):
    """A PREDB hivatalos API-jából lekéri a legfrissebb GAMES bejegyzéseket."""
    params = {
        "section": "GAMES",
        "limit": 20,
        "order_by": "pretime",
        "sort": "DESC",
    }
    async with session.get(
        PREDB_API_URL,
        params=params,
        timeout=aiohttp.ClientTimeout(total=25),
    ) as response:
        if response.status != 200:
            body = await response.text()
            raise RuntimeError(f"PREDB API HTTP {response.status}: {body[:300]}")
        payload = await response.json(content_type=None)

    if payload.get("status") != "success":
        raise RuntimeError(f"PREDB API hiba: {payload.get('message') or 'ismeretlen válasz'}")

    return payload.get("data") or []


def load_predb_crack_keywords():
    """A crack.txt minden sorát kulcsszóként olvassa; módosítás után is frissül."""
    try:
        with open("crack.txt", "r", encoding="utf-8-sig") as f:
            return [line.strip().casefold() for line in f if line.strip()]
    except FileNotFoundError:
        return []
    except Exception as e:
        print(f"⚠️ crack.txt olvasási hiba: {e}")
        return []


def get_predb_title_type(name):
    """A cím alapján meghatározza a kiemelést; crack.txt találat az első."""
    title = name.casefold()
    crack_keywords = load_predb_crack_keywords()

    if any(keyword in title for keyword in crack_keywords):
        return "crack"
    if "update" in title:
        return "update"
    if "trainer" in title:
        return "trainer"
    return "default"


def get_predb_title_color(name, fallback_color=None):
    """A PREDB panel oldalsávjának színe a kért címprioritás szerint."""
    title_type = get_predb_title_type(name)
    colors = {
        "crack": discord.Color.from_rgb(231, 76, 60),      # piros
        "update": discord.Color.from_rgb(243, 156, 18),   # narancssárga
        "trainer": discord.Color.from_rgb(46, 204, 113),  # zöld
        "default": discord.Color.from_rgb(52, 152, 219),  # kék
    }
    return colors[title_type]


def make_predb_embed(release):
    """Modern Discord panel egy PREDB release-bejegyzéshez."""
    name = str(release.get("release") or "Ismeretlen kiadás")
    release_url = str(release.get("url") or "")
    if release_url.startswith("/"):
        release_url = "https://predb.net" + release_url
    elif not release_url.startswith("http"):
        release_url = "https://predb.net/"

    try:
        status = int(release.get("status", 0) or 0)
    except (TypeError, ValueError):
        status = 0

    status_labels = {
        0: ("🟢 Érvényes bejegyzés", discord.Color.from_rgb(46, 204, 113)),
        1: ("🔴 NUKE", discord.Color.from_rgb(231, 76, 60)),
        2: ("🟢 UNNUKED", discord.Color.from_rgb(46, 204, 113)),
        3: ("⚫ DELPRE", discord.Color.from_rgb(127, 140, 141)),
        4: ("🟢 UNDELPRE", discord.Color.from_rgb(46, 204, 113)),
    }
    status_text, color = status_labels.get(
        status, ("ℹ️ Ismeretlen státusz", discord.Color.blurple())
    )
    # A release címe határozza meg a panel színét, nem a PREDB státusz.
    title_type = get_predb_title_type(name)
    color = get_predb_title_color(name)
    title_marker = {
        "crack": "🔴",
        "update": "🟠",
        "trainer": "🟢",
        "default": "🔵",
    }[title_type]

    embed = discord.Embed(
        title=f"{title_marker} 🎮 {name[:240]}",
        url=release_url,
        description="Új játékkiadás került fel a PREDB GAMES adatbázisába.",
        color=color,
    )

    group = str(release.get("group") or "Nincs megadva")
    files_count = release.get("files")
    size_mb = release.get("size")
    embed.add_field(name="🏷️ Release csoport", value=f"`{group[:100]}`", inline=True)
    embed.add_field(
        name="📦 Fájlok",
        value=str(files_count) if files_count is not None else "N/A",
        inline=True,
    )

    try:
        size_text = f"{float(size_mb):,.1f} MB".replace(",", " ")
    except (TypeError, ValueError):
        size_text = "N/A"
    embed.add_field(name="💾 Méret", value=size_text, inline=True)
    embed.add_field(name="📊 Állapot", value=status_text, inline=False)

    reason = str(release.get("reason") or "").strip()
    if status != 0 and reason:
        embed.add_field(name="ℹ️ Megjegyzés", value=reason[:900], inline=False)

    try:
        pretime = int(release.get("pretime"))
        if pretime > 0:
            embed.timestamp = datetime.fromtimestamp(pretime, tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        pass

    embed.set_author(name="PREDB • GAMES RELEASE FIGYELŐ")
    embed.set_footer(text="Forrás: predb.net • Automatikus adatbázis-figyelés")
    return embed


async def predb_games_watcher():
    """Új GAMES bejegyzések figyelése és közzététele a megadott Discord-csatornában."""
    await bot.wait_until_ready()
    print("🔁 PREDB GAMES figyelő elindult.")

    seen_ids = load_predb_seen()
    first_run = not os.path.exists(PREDB_STATE_FILE)

    while not bot.is_closed():
        try:
            channel = bot.get_channel(PREDB_CHANNEL_ID)
            if channel is None:
                channel = await bot.fetch_channel(PREDB_CHANNEL_ID)

            if getattr(channel, "guild", None) is None or channel.guild.id != PREDB_GUILD_ID:
                raise RuntimeError(
                    "A PREDB csatorna nem a beállított Discord-szerverhez tartozik."
                )

            async with aiohttp.ClientSession(
                headers={"User-Agent": "DarkSectorDiscordBot/1.0"}
            ) as session:
                releases = await fetch_predb_games(session)

            # A legújabbakat visszafelé küldjük, így a csatornában időrendben jelennek meg.
            releases = sorted(
                releases,
                key=lambda item: int(item.get("pretime") or 0),
            )

            if first_run:
                releases = releases[-PREDB_INITIAL_POST_COUNT:]
                print(
                    f"ℹ️ PREDB első indítás: {len(releases)} legfrissebb bejegyzés közzététele."
                )

            for release in releases:
                release_key = str(release.get("id") or release.get("release") or "").strip()
                if not release_key or release_key in seen_ids:
                    continue

                try:
                    release_name = str(release.get("release") or "Ismeretlen kiadás")
                    await channel.send(embed=make_predb_embed(release))
                    seen_ids.add(release_key)
                    save_predb_seen(seen_ids)
                    print(f"🎮 PREDB bejegyzés közzétéve: {release_name}")

                    # Crack-találat esetén egyszeri privát értesítés a megadott felhasználónak.
                    if get_predb_title_type(release_name) == "crack":
                        try:
                            notify_user = bot.get_user(PREDB_CRACK_NOTIFY_USER_ID)
                            if notify_user is None:
                                notify_user = await bot.fetch_user(PREDB_CRACK_NOTIFY_USER_ID)
                            release_url = str(release.get("url") or "")
                            if release_url.startswith("/"):
                                release_url = "https://predb.net" + release_url
                            elif not release_url.startswith("http"):
                                release_url = "https://predb.net/"
                            await notify_user.send(
                                "🚨 **PREDB GAMES – crack.txt találat!**\n"
                                f"**Release:** `{release_name}`\n"
                                f"**Adatlap:** {release_url}"
                            )
                            print(f"📩 Crack értesítés elküldve: {PREDB_CRACK_NOTIFY_USER_ID}")
                        except Exception as dm_error:
                            print(f"⚠️ Crack privát üzenet küldése nem sikerült: {dm_error}")

                    await asyncio.sleep(1.2)  # Discord rate limit kímélése
                except Exception as send_error:
                    print(f"⚠️ PREDB panelküldési hiba ({release_key}): {send_error}")
                    # Küldési hiba esetén nem jelöljük látottnak, következő körben újrapróbálja.

            first_run = False
            if not os.path.exists(PREDB_STATE_FILE):
                save_predb_seen(seen_ids)

        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"⚠️ PREDB GAMES figyelő hiba: {e}")
            traceback.print_exc()

        await asyncio.sleep(PREDB_POLL_SECONDS)


# ------------------------
# Main indítás (Render kompatibilis)
# ------------------------
async def main():
    print("✅ Bot indítás folyamatban...")
    print("DISCORD_TOKEN:", "✅ beállítva" if DISCORD_TOKEN else "❌ HIÁNYZIK")
    # web szerver indítása
    try:
        await start_webserver()
    except Exception as e:
        print(f"⚠️ Hiba a webserver indításakor: {e}")
    # A bot elindítása (setup_hook fogja elindítani a twitch_watcher-t)
    try:
        await bot.start(DISCORD_TOKEN)
    except Exception as e:
        print(f"❌ Hiba a bot indításakor: {e}")

if __name__ == "__main__":
    # futtatás asyncio.run-nal -> elkerüljük a loop attribute hibát Renderen
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("🔌 Leállítás kézi megszakítással.")
    except Exception as e:
        print(f"❌ Fő hibakör: {e}")
