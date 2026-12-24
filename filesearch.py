"""
Film search + deep-link delivery for your own short-film library.

Flow
  1. Any video/document posted (or forwarded) in BIN_CHANNEL is indexed in MongoDB.
  2. Users type a name in PM or in a group -> paginated results (url buttons).
  3. Blue "Generate Links" button -> deep links (t.me/<bot>?start=f_<id>) + website watch links.
  4. Deep link -> force-join check -> file is copied to the user's PM -> deleted after DELETE_AFTER s.
  5. Wrong spelling -> "Did you mean ...?" (fuzzy match, optional Claude for hard cases).
"""
import os
import re
import json
import math
import time
import uuid
import asyncio
import difflib
import gc
import datetime
from html import escape

import aiohttp
from pymongo import UpdateOne
from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import filters
from pyrogram.enums import ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import FloodWait, UserNotParticipant
from pyrogram.handlers import MessageHandler, CallbackQueryHandler, InlineQueryHandler

import filelink
import streamer
import pyrogram.errors as perr

BOT_TOKEN = os.environ["BOT_TOKEN"]
BIN_CHANNEL = int(os.environ.get("BIN_CHANNEL", "0"))
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")

MONGO_URI = os.environ.get("MONGO_URI", "")
MONGO_DB = os.environ.get("MONGO_DB", "filmbot")

FORCE_SUB = [int(x) for x in os.environ.get("FORCE_SUB", "").replace(" ", "").split(",") if x]
FORCE_SUB_LINKS = [x.strip() for x in os.environ.get("FORCE_SUB_LINKS", "").split(",") if x.strip()]
JOIN_IMAGE = os.environ.get("JOIN_IMAGE", "")          # optional https URL of the join banner

def _ids(*names):
    out = set()
    for n in names:
        for x in os.environ.get(n, "").replace(" ", "").split(","):
            if x.lstrip("-").isdigit():
                out.add(int(x))
    return out


ADMINS = _ids("OWNER_ID", "OWNER_IDS")                       # only these users can use admin commands
INDEX_RAM_PCT = int(os.environ.get("INDEX_RAM_PCT", "50"))   # indexing may use at most this % of the RAM limit
INDEX_BATCH = int(os.environ.get("INDEX_BATCH", "100"))      # messages fetched per step while indexing
INDEX_PAUSE = float(os.environ.get("INDEX_PAUSE", "0.3"))    # seconds the indexer sleeps between steps
BRAND = os.environ.get("BRAND", "CineLK")
UPDATES_URL = os.environ.get("UPDATES_URL", "")        # channel link for the Updates button
SYNC_EVERY = int(os.environ.get("SYNC_EVERY", "30"))             # seconds between channel syncs
DELETE_AFTER = int(os.environ.get("DELETE_AFTER", "120"))     # seconds
PAGE_SIZE = int(os.environ.get("PAGE_SIZE", "10"))
MAX_RESULTS = 500

ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")       # optional "AI" typo helper
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")

APP = None
AUTH = lambda uid: False      # owner check, injected from bot.py
CHANNELS = {BIN_CHANNEL}      # every channel whose files are indexed (BIN_CHANNEL + any added with /index)


def is_admin(uid):
    return uid in ADMINS or bool(AUTH(uid))
BOT_USERNAME = ""
DB = None
JOIN_URLS = {}            # channel id -> invite url
SESS = {}                 # search id -> session
_http = None
_catalog = {"t": 0, "titles": []}
_sync_lock = asyncio.Lock()
_hint = {"saved": False}
_wake = asyncio.Event()
_seen = {"users": set(), "chats": set()}
START_T = time.time()
_DEAD = tuple(getattr(perr, n) for n in ("UserIsBlocked", "InputUserDeactivated", "PeerIdInvalid",
                                         "UserDeactivated", "UserDeactivatedBan", "ChatWriteForbidden")
              if hasattr(perr, n))
_SC = dict(zip("abcdefghijklmnopqrstuvwxyz", "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ"))


def sc(t):
    """small-caps text, e.g. 'search' -> 'ꜱᴇᴀʀᴄʜ' (plain text only, never inside HTML tags)"""
    return "".join(_SC.get(c.lower(), c) for c in t)


async def bump(field, n=1):
    try:
        await DB.meta.update_one({"_id": "counters"}, {"$inc": {field: n}}, upsert=True)
    except Exception:
        pass


async def touch(kind, id_, doc):
    if id_ in _seen[kind]:
        return
    _seen[kind].add(id_)
    await DB[kind].update_one({"_id": id_}, {"$set": doc, "$setOnInsert": {"joined": time.time()}}, upsert=True)


_peer_saved = set()


async def remember_peer(chat=None):
    """Store a channel's access hash in MongoDB so the bot can open the private channel after every restart."""
    chat = chat or BIN_CHANNEL
    if chat in _peer_saved:
        return True
    try:
        peer = await APP.storage.get_peer_by_id(chat)
        if chat == BIN_CHANNEL:
            await DB.meta.update_one({"_id": "bin"}, {"$set": {"hash": peer.access_hash}}, upsert=True)
        else:
            await DB.channels.update_one({"_id": chat}, {"$set": {"hash": peer.access_hash}}, upsert=True)
        _peer_saved.add(chat)
        print(f"[filesearch] channel {chat} access saved to the database")
        return True
    except Exception:
        return False


# ───────────────────────── small helpers ─────────────────────────
def hsize(b):
    b = float(b or 0)
    if b >= 1024 ** 3:
        return f"{b / 1024 ** 3:.2f}GB"
    return f"{b / 1024 ** 2:.0f}MB"


def norm(s):
    s = re.sub(r"\.(mkv|mp4|avi|mov|m4v|webm|ts)$", "", s.lower())
    s = re.sub(r"[._\-\[\]\(\)\{\}:;,!'\"/\\+]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_CUT = re.compile(r"\b(19|20)\d{2}\b|\b(480|576|720|1080|2160)p\b|\bs\d{1,2}(e\d{1,3})?\b", re.I)


def base_title(name):
    """'Annabelle.2014.1080p.BluRay.mkv' -> 'annabelle 2014' (name + year, no quality junk)."""
    n = norm(name)
    m = _CUT.search(n)
    if not m:
        return n
    head = n[:m.start()].strip()
    year = m.group(0) if re.fullmatch(r"(19|20)\d{2}", m.group(0)) else ""
    return f"{head} {year}".strip() or n


def score(q, t):
    return max(difflib.SequenceMatcher(None, q, t).ratio(),
               difflib.SequenceMatcher(None, q, t[:len(q) + 3]).ratio())


# A file is addressed by a short token: plain message id for the main BIN_CHANNEL (keeps old links alive),
# 'g<channel>_<id>' for files that live in any other indexed channel.
def tok_of(chat, mid):
    return str(mid) if chat == BIN_CHANNEL else f"g{str(abs(chat))[3:]}_{mid}"


def parse_tok(tok):
    if tok.isdigit():
        return BIN_CHANNEL, int(tok)
    m = re.fullmatch(r"g(\d+)_(\d+)", tok or "")
    return (int("-100" + m.group(1)), int(m.group(2))) if m else None


def key_of(chat, mid):
    return mid if chat == BIN_CHANNEL else f"{chat}:{mid}"


def tok_of_doc(d):
    chat = d.get("chat", BIN_CHANNEL)
    mid = d.get("mid", d["_id"] if isinstance(d["_id"], int) else 0)
    return tok_of(chat, mid)


def chan_filter(chat):
    """Mongo filter for the files of one channel (old docs without a 'chat' field belong to BIN_CHANNEL)."""
    if chat == BIN_CHANNEL:
        return {"$or": [{"chat": chat}, {"chat": {"$exists": False}}]}
    return {"chat": chat}


def ram_limit():
    for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            v = open(p).read().strip()
            if v.isdigit() and int(v) < 1 << 50:
                return int(v)
        except Exception:
            pass
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemTotal"):
                return int(line.split()[1]) * 1024
    except Exception:
        pass
    return 1 << 30


def ram_used():
    try:
        return int(open("/proc/self/statm").read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        return 0


def ram_budget():
    """Max RSS indexing may reach: INDEX_RAM_PCT of the RAM limit, but always at least +96 MB over where we are now."""
    return max(ram_limit() * INDEX_RAM_PCT // 100, ram_used() + 96 * 1024 * 1024)


async def ram_guard(budget):
    """Pause (and free memory) while the bot is above its indexing budget - keeps the bot responsive."""
    for _ in range(30):
        if ram_used() <= budget:
            return
        gc.collect()
        await asyncio.sleep(2)


def new_sid():
    if len(SESS) > 2000:
        for k in sorted(SESS, key=lambda k: SESS[k]["t"])[:1000]:
            SESS.pop(k, None)
    return uuid.uuid4().hex[:6]


# ───────────────────────── raw Bot API (needed for coloured buttons) ─────────────────────────
async def bot_api(method, **payload):
    global _http
    if _http is None:
        _http = aiohttp.ClientSession()
    try:
        async with _http.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                              json=payload, timeout=aiohttp.ClientTimeout(total=30)) as r:
            return await r.json()
    except Exception as e:
        return {"ok": False, "description": str(e)}


def strip_style(kb):
    return {"inline_keyboard": [[{k: v for k, v in b.items() if k != "style"} for b in row]
                                for row in kb["inline_keyboard"]]}


async def api_styled(method, **payload):
    """Call the Bot API; if the server rejects the button `style`, retry without colours."""
    r = await bot_api(method, **payload)
    if not r.get("ok") and "reply_markup" in payload and "style" in json.dumps(payload["reply_markup"]):
        d = (r.get("description") or "").lower()
        if "style" in d or "button" in d:
            payload["reply_markup"] = strip_style(payload["reply_markup"])
            r = await bot_api(method, **payload)
    return r


def btn(text, **kw):
    return {"text": text, **kw}


# ───────────────────────── indexing ─────────────────────────
def doc_fields(msg):
    media = msg.video or msg.document or msg.audio
    if not media:
        return None
    first_line = (msg.caption or "").strip().splitlines()[:1]
    name = getattr(media, "file_name", None) or (first_line[0] if first_line else f"file_{msg.id}")
    return {"name": name, "title": norm(name), "base": base_title(name), "size": media.file_size or 0,
            "chat": msg.chat.id, "mid": msg.id}


async def index_message(msg):
    """Instant indexing of one message (realtime channel post, or a file copied by /genlink)."""
    try:
        if not msg.chat or msg.chat.id not in CHANNELS:
            return False
        f = doc_fields(msg)
        if not f:
            return False
        await DB.files.update_one({"_id": key_of(msg.chat.id, msg.id)},
                                  {"$set": {**f, "added": time.time()}}, upsert=True)
        _catalog["t"] = 0
        return True
    except Exception as e:
        print("[index] failed:", e)
        return False


def scan_key(chat):
    return "scan" if chat == BIN_CHANNEL else f"scan:{chat}"


async def sync_channel(chat=None, progress=None, full=False):
    """
    Walks one channel by message id (after the last id already scanned) and bulk-indexes every video/document.
    First run scans everything; later runs only pick up new posts. RAM-friendly: small batches, a pause between
    batches so the bot stays responsive, and a guard that waits while memory is above INDEX_RAM_PCT of the limit.
    """
    chat = chat or BIN_CHANNEL
    async with _sync_lock:
        meta = await DB.meta.find_one({"_id": scan_key(chat)}) or {}
        last = 0 if full else meta.get("last", 0)
        max_empty = max(3, 600 // INDEX_BATCH) if last == 0 else 1
        top, found, empty, cur = last, 0, 0, last + 1
        budget = ram_budget()
        try:
            await APP.get_chat(chat)                 # make sure the channel peer is cached
        except Exception as e:
            raise RuntimeError(
                f"cannot open channel {chat} ({e}). Make sure the bot is an admin there; for the main channel "
                "forward any file from it to the bot in PM (or post a new file) - the bot remembers it afterwards.")
        while True:
            await ram_guard(budget)
            batch = INDEX_BATCH if ram_used() < budget * 0.8 else max(25, INDEX_BATCH // 4)
            ids = list(range(cur, cur + batch))
            try:
                msgs = await APP.get_messages(chat, ids)
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
                continue
            ops, present = [], 0
            for msg in msgs:
                if not msg or msg.empty:
                    continue
                present += 1
                top = max(top, msg.id)
                f = doc_fields(msg)
                if f:
                    ops.append(UpdateOne({"_id": key_of(chat, msg.id)},
                                         {"$set": {**f, "added": time.time()}}, upsert=True))
            del msgs
            if ops:
                await DB.files.bulk_write(ops, ordered=False)
                found += len(ops)
            del ops
            if present == 0:
                empty += 1
                if empty >= max_empty:
                    break
            else:
                empty = 0
            cur += batch
            if progress:
                await progress(top, found)
            await asyncio.sleep(INDEX_PAUSE)          # let searches / streams run between batches
        await DB.meta.update_one({"_id": scan_key(chat)}, {"$set": {"last": top}}, upsert=True)
        if found:
            _catalog["t"] = 0
        gc.collect()
        return found


async def auto_sync():
    await asyncio.sleep(5)
    while True:
        wait = SYNC_EVERY
        for chat in list(CHANNELS):
            try:
                n = await sync_channel(chat)
                if n:
                    print(f"[sync] {chat}: indexed {n} files")
            except Exception as e:
                print("[sync]", e)
                wait = max(SYNC_EVERY, 120)          # don't spam the log while a channel is unreachable
        try:
            await asyncio.wait_for(_wake.wait(), wait)
        except asyncio.TimeoutError:
            pass
        _wake.clear()


async def on_channel_post(_, m):
    await index_message(m)
    if m.chat.id not in _peer_saved and await remember_peer(m.chat.id):
        _wake.set()                       # channel is reachable now -> sync the old files right away
    m.stop_propagation()


# ───────────────────────── search ─────────────────────────
async def find(query):
    tokens = norm(query).split()
    if not tokens:
        return []
    cond = {"$and": [{"title": {"$regex": re.escape(t)}} for t in tokens]}
    cur = DB.files.find(cond).sort("title", 1).limit(MAX_RESULTS * 2)
    seen, out = set(), []
    async for d in cur:                       # same name + same size = the same file uploaded twice
        k = (d["title"], d.get("size", 0))
        if k not in seen:
            seen.add(k)
            out.append((tok_of_doc(d), d["name"], d.get("size", 0)))
    return out[:MAX_RESULTS]


async def catalog():
    if time.time() - _catalog["t"] > 60:
        _catalog["titles"] = [t for t in await DB.files.distinct("base") if t]
        _catalog["t"] = time.time()
    return _catalog["titles"]


async def ai_pick(q, titles):
    if not ANTHROPIC_KEY or not titles:
        return []
    global _http
    if _http is None:
        _http = aiohttp.ClientSession()
    prompt = (f'A user searched a film library for: "{q}" (probably misspelled).\n'
              "Library titles:\n" + "\n".join(titles[:300]) +
              "\n\nReply with ONLY a JSON array of up to 5 titles copied exactly from the list "
              "that the user most likely meant. Reply [] if none fit.")
    try:
        async with _http.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01"},
                json={"model": ANTHROPIC_MODEL, "max_tokens": 300,
                      "messages": [{"role": "user", "content": prompt}]},
                timeout=aiohttp.ClientTimeout(total=15)) as r:
            data = await r.json()
        text = "".join(b.get("text", "") for b in data.get("content", []))
        arr = json.loads(re.search(r"\[.*\]", text, re.S).group(0))
        return [t for t in arr if t in set(titles)][:5]
    except Exception:
        return []


async def suggest(q):
    titles = await catalog()
    nq = norm(q)
    ranked = sorted(((score(nq, t), t) for t in titles), reverse=True)
    out = [t for s, t in ranked if s >= 0.6][:5]
    if not out:
        out = await ai_pick(q, titles)
    return out


def pretty(name):
    return re.sub(r"\.(mkv|mp4|avi|mov|m4v|webm|ts)$", "", name, flags=re.I)


def results_view(sid, page):
    s = SESS[sid]
    items = s["items"]
    pages = max(1, math.ceil(len(items) / PAGE_SIZE))
    page = max(0, min(page, pages - 1))
    chunk = items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]

    text = (f"🎬 <b>{len(items)}</b> result(s) for <b>{escape(s['q'])}</b>\n"
            f"📄 Page <b>{page + 1}</b> of <b>{pages}</b>\n\n"
            "🟢 Tap a film to get it in PM 📩")
    # films = green, page controls = blue, close = red
    rows = [[btn(f"🎞 {hsize(size)} · {pretty(name)}"[:60],
                 url=f"https://t.me/{BOT_USERNAME}?start=f_{mid}", style="success")]
            for mid, name, size in chunk]
    if pages > 1:
        rows.append([
            btn("⏪ Previous", callback_data=f"pg:{sid}:{page - 1}" if page > 0 else "edge:first", style="primary"),
            btn(f"📄 {page + 1} / {pages}", callback_data=f"noop:{page + 1}:{pages}", style="primary"),
            btn("Next ⏩", callback_data=f"pg:{sid}:{page + 1}" if page < pages - 1 else "edge:last", style="primary"),
        ])
    else:
        rows.append([btn(f"📄 {page + 1} / {pages}", callback_data=f"noop:{page + 1}:{pages}", style="primary")])
    rows.append([btn("✖ Close", callback_data=f"sx:{sid}", style="danger")])
    return text, {"inline_keyboard": rows}


async def save_sess(sid):
    """Keep sessions in MongoDB too, so paging still works after a restart/redeploy."""
    s = SESS[sid]
    try:
        await DB.sessions.replace_one(
            {"_id": sid},
            {"q": s["q"], "uid": s["uid"], "sug": s.get("sug"), "at": datetime.datetime.utcnow()},
            upsert=True)
    except Exception as e:
        print("[sess]", e)


async def load_sess(sid):
    d = await DB.sessions.find_one({"_id": sid})
    if not d:
        return None
    s = {"q": d["q"], "uid": d["uid"], "t": time.time()}
    if d.get("sug"):
        s["sug"] = d["sug"]
    else:
        s["items"] = await find(d["q"])
    SESS[sid] = s
    return s


async def on_text(_, m):
    if not m.from_user or m.from_user.is_bot or not m.text or getattr(m, "via_bot", None):
        return
    q = re.sub(r"@\w+bot\b", "", m.text, flags=re.I).strip()
    if len(q) < 2 or len(q) > 80:
        return
    in_group = m.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
    await bump("searches")

    items = await find(q)
    if items:
        sid = new_sid()
        SESS[sid] = {"q": q, "items": items, "uid": m.from_user.id, "t": time.time()}
        await save_sess(sid)
        text, kb = results_view(sid, 0)
        await api_styled("sendMessage", chat_id=m.chat.id, text=text, parse_mode="HTML",
                         reply_markup=kb,
                         reply_parameters={"message_id": m.id, "allow_sending_without_reply": True})
        return

    sug = await suggest(q)
    if not sug:
        if not in_group:
            await m.reply_text("🔎 Nothing found. Check the spelling and try again.")
        return
    sid = new_sid()
    SESS[sid] = {"q": q, "sug": sug, "uid": m.from_user.id, "t": time.time()}
    await save_sess(sid)
    rows = [[btn(f"🔍 {t.title()}", callback_data=f"sg:{sid}:{i}", style="success")] for i, t in enumerate(sug)]
    rows.append([btn("❌ Cancel", callback_data=f"sx:{sid}", style="danger")])
    await api_styled(
        "sendMessage", chat_id=m.chat.id, parse_mode="HTML",
        text=f'🔎 No exact results for <i>"{escape(q)}"</i>\n\nDid you mean one of these?\n'
             "<i>Click a suggestion to search:</i>",
        reply_markup={"inline_keyboard": rows},
        reply_
