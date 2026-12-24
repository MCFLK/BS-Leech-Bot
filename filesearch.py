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


async def set_hint(chat, mid):
    """Remembers the highest known message id, so a scan never stops before reaching it."""
    if mid:
        await DB.meta.update_one({"_id": scan_key(chat)}, {"$max": {"hint": mid}}, upsert=True)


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
        hint = meta.get("hint", 0)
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
                if empty >= max_empty and cur + batch > hint:
                    break
            else:
                empty = 0
            cur += batch
            if top > meta.get("last", 0):             # checkpoint: a restart resumes from here
                await DB.meta.update_one({"_id": scan_key(chat)}, {"$set": {"last": top}}, upsert=True)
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
        reply_parameters={"message_id": m.id, "allow_sending_without_reply": True})


# ───────────────────────── callbacks ─────────────────────────
def link_blocks(entries, title):
    """Builds link messages that each stay under Telegram's 4096-char limit."""
    out, cur = [], f"🔗 <b>{title}</b>\n\n"
    for i, (fid, name, size) in enumerate(entries, 1):          # fid is a file token (see tok_of)
        deep = f"https://t.me/{BOT_USERNAME}?start=f_{fid}"
        block = f"{i}. <b>{escape(pretty(name))}</b> ({hsize(size)})\n📩 <a href=\"{deep}\">Get file</a>"
        if BASE_URL and str(fid).isdigit():                   # Watch/Download exist for BIN_CHANNEL files
            L = filelink.links(int(fid), name)
            block += (f" · ▶️ <a href=\"{escape(L['watch'])}\">Watch</a>"
                      f" · ⬇️ <a href=\"{escape(L['dl'])}\">Download</a>")
        block += "\n\n"
        if len(cur) + len(block) > 3800:
            out.append(cur)
            cur = ""
        cur += block
    out.append(cur)
    return out


async def on_cb(_, q):
    try:
        await _cb(q)
    except Exception:
        import traceback
        traceback.print_exc()
        try:
            await q.answer("Something went wrong. Please try again.", show_alert=True)
        except Exception:
            pass
    q.stop_propagation()          # raises StopPropagation, so it must be the last statement


async def _cb(q):
    d = q.data or ""
    kind, _, rest = d.partition(":")
    parts = rest.split(":")

    if kind == "noop":
        return await q.answer(f"Page {parts[0]} of {parts[1]}" if len(parts) > 1 else "")
    if kind == "edge":
        return await q.answer("You're on the first page." if parts[0] == "first" else "You're on the last page.")

    if kind == "st":
        return await _start_cb(q, parts[0])
    if kind == "ad":
        return await _admin_cb(q, parts)

    if kind == "fl":                         # Generate Links under a delivered file (PM)
        fid = parts[0]
        ref = parse_tok(fid)
        doc = await DB.files.find_one({"_id": key_of(*ref)}) if ref else None
        if not doc:
            return await q.answer("File no longer available.", show_alert=True)
        payload = dict(chat_id=q.message.chat.id, parse_mode="HTML",
                       text=link_blocks([(fid, doc["name"], doc.get("size", 0))], "Links for this film")[0],
                       link_preview_options={"is_disabled": True},
                       reply_parameters={"message_id": q.message.id, "allow_sending_without_reply": True})
        if BASE_URL.startswith("https") and fid.isdigit():
            L = filelink.links(int(fid), doc["name"])
            payload["reply_markup"] = {"inline_keyboard": [[btn("▶️ Watch", url=L["watch"], style="success"),
                                                            btn("⬇️ Download", url=L["dl"], style="primary")]]}
        r = await api_styled("sendMessage", **payload)
        if not r.get("ok") and "reply_markup" in payload:          # bad button URL -> send plain links
            payload.pop("reply_markup")
            r = await bot_api("sendMessage", **payload)
        if not r.get("ok"):
            return await q.answer("❌ " + str(r.get("description", "failed"))[:150], show_alert=True)
        await DB.deletes.insert_one({"chat_id": q.message.chat.id, "ids": [r["result"]["message_id"]],
                                     "at": time.time() + DELETE_AFTER})
        return await q.answer("Links generated ✅")

    sid = parts[0]
    s = SESS.get(sid) or await load_sess(sid)
    if not s:
        return await q.answer("This search expired. Please search again.", show_alert=True)
    if q.from_user.id != s["uid"]:
        return await q.answer("This is not your search 🙂", show_alert=True)
    chat_id, mid = q.message.chat.id, q.message.id

    if kind == "pg":
        text, kb = results_view(sid, int(parts[1]))
        await api_styled("editMessageText", chat_id=chat_id, message_id=mid, text=text,
                         parse_mode="HTML", reply_markup=kb)
        await q.answer()

    elif kind == "sg":                      # suggestion clicked -> real search
        term = s["sug"][int(parts[1])]
        items = await find(term)
        if not items:
            return await q.answer("No files for that title yet.", show_alert=True)
        s.update({"q": term.title(), "items": items, "t": time.time()})
        s.pop("sug", None)
        await save_sess(sid)
        text, kb = results_view(sid, 0)
        await api_styled("editMessageText", chat_id=chat_id, message_id=mid, text=text,
                         parse_mode="HTML", reply_markup=kb)
        await q.answer()

    elif kind == "sx":
        SESS.pop(sid, None)
        await q.message.delete()
        await q.answer()


# ───────────────────────── force join + delivery ─────────────────────────
async def missing_channels(uid):
    missing = []
    for ch in FORCE_SUB:
        try:
            mem = await APP.get_chat_member(ch, uid)
            if mem.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
                missing.append(ch)
        except UserNotParticipant:
            missing.append(ch)
        except Exception as e:                      # bot not admin / bad id -> don't lock users out
            print(f"[force-join] check failed for {ch}: {e}")
    return missing


async def send_join_gate(m, fid):
    retry = f"https://t.me/{BOT_USERNAME}?start=f_{fid}"
    rows, row = [], []
    for i, ch in enumerate(FORCE_SUB, 1):
        row.append(btn(f"🤍 Support {i}", url=JOIN_URLS.get(ch, "https://t.me")))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("Click to Download Files ⬇️", url=retry, style="success")])
    text = ("Hey friend! 👋\n\nPlease join <b>all the channels below</b>, then tap "
            "<b>Click to Download Files ⬇️</b> to get your film.\n\nThank you for your support 🚀")
    kb = {"inline_keyboard": rows}
    if JOIN_IMAGE:
        r = await api_styled("sendPhoto", chat_id=m.chat.id, photo=JOIN_IMAGE, caption=text,
                             parse_mode="HTML", reply_markup=kb)
        if r.get("ok"):
            return
    await api_styled("sendMessage", chat_id=m.chat.id, text=text, parse_mode="HTML", reply_markup=kb)


async def on_start_file(_, m):
    if m.from_user:
        await _deliver(m)
    m.stop_propagation()          # raises StopPropagation, so it must be the last statement


async def _deliver(m):
    try:
        tok = m.command[1][2:]
        if FORCE_SUB and await missing_channels(m.from_user.id):
            return await send_join_gate(m, tok)

        ref = parse_tok(tok)
        doc = await DB.files.find_one({"_id": key_of(*ref)}) if ref else None
        if not doc:
            return await m.reply_text("❌ That file is no longer available.")
        chat, mid = ref

        mins = max(1, round(DELETE_AFTER / 60))
        caption = (f"🎬 {pretty(doc['name'])}\n📦 {hsize(doc['size'])}\n\n"
                   f"⏳ Deleted in {mins} min - forward or save it now.")
        r = await api_styled(
            "copyMessage", chat_id=m.chat.id, from_chat_id=chat, message_id=mid, caption=caption[:1000],
            reply_markup={"inline_keyboard": [[btn("🔗 Generate Links", callback_data=f"fl:{tok}", style="primary")]]})
        if not r.get("ok"):
            desc = r.get("description", "copyMessage failed")
            if "not found" in desc.lower():            # file was deleted from the channel
                await DB.files.delete_one({"_id": key_of(chat, mid)})
                return await m.reply_text("❌ That file was removed from the library.")
            raise RuntimeError(desc)

        await bump("delivered")
        ids = [r["result"]["message_id"], m.id]
        n = await bot_api("sendMessage", chat_id=m.chat.id,
                          text=f"⏳ This file will be deleted in {mins} minute(s). Forward or save it now.")
        if n.get("ok"):
            ids.append(n["result"]["message_id"])
        await DB.deletes.insert_one({"chat_id": m.chat.id, "ids": ids, "at": time.time() + DELETE_AFTER})
    except Exception as e:
        import traceback
        traceback.print_exc()
        await m.reply_text(f"❌ Could not send the file:\n`{e}`\n\n"
                           "Owner: make sure the bot is an admin of the channel that holds the file.")


# ───────────────────────── start menu ─────────────────────────
def home_text(u):
    name = escape(u.first_name or "friend")
    return (f"┌────── ⌜ {sc('information')} ⌟ ──────•\n"
            f"┊ ◍ {sc('hey')} <a href=\"tg://user?id={u.id}\">{name}</a>\n"
            f"┊ ◍ {sc('i am')} <a href=\"https://t.me/{BOT_USERNAME}\">{escape(BRAND)}</a>\n"
            "└─────────────────────•\n"
            f"» ✦ {sc('most powerful film bot')}\n"
            f"» ✦ {sc('fast search in pm and groups')}\n"
            f"» ✦ {sc('smart spelling suggestions')}\n"
            f"» ✦ {sc('download or watch online')}\n"
            "•─────────────────────•\n"
            f"❖ {sc('powered by')} »» <b>{escape(BRAND)}</b>")


def home_kb():
    upd = UPDATES_URL or next(iter(JOIN_URLS.values()), "")
    row2 = [btn(f"⌜ {sc('search')} ⌟", switch_inline_query_current_chat="", style="primary")]
    if upd:
        row2.append(btn(f"⌜ {sc('updates')} ⌟", url=upd, style="primary"))
    return {"inline_keyboard": [
        [btn(f"➕ {sc('add me in your group')} ➕", url=f"https://t.me/{BOT_USERNAME}?startgroup=true", style="success")],
        row2,
        [btn(f"⌜ {sc('help')} ⌟", callback_data="st:help", style="danger"),
         btn(f"⌜ {sc('about')} ⌟", callback_data="st:about", style="danger")],
    ]}


def sub_kb():
    return {"inline_keyboard": [[btn(f"⌜ {sc('back')} ⌟", callback_data="st:home", style="success"),
                                 btn("✖ Close", callback_data="st:close", style="danger")]]}


HELP_TEXT = ("🔎 <b>How to use</b>\n"
             "• Type a film name in this chat (PM or group)\n"
             "• Tap a green result to get the file in PM\n"
             "• Misspelled it? Tap one of the suggestions\n"
             "• Inline search: type the bot's @username + a film name in any chat\n"
             "• Under every file: <b>Generate Links</b> for Watch / Download\n"
             "• Files are deleted after 2 minutes, so save or forward them\n\n"
             "📋 <b>Commands</b>\n"
             "/start - main menu\n"
             "/stats - library and bot statistics\n\n"
             "🛡 <b>Admins</b>\n"
             "/admin - admin panel · /index - add a channel (reply to a forwarded file) · "
             "/broadcast · /deldb - delete all movies")


def about_text():
    return (f"ℹ️ <b>About {escape(BRAND)}</b>\n\n"
            f"🎬 A private film library bot.\n"
            f"⚡ Search in PM and groups, instant delivery, online streaming.\n"
            f"🔒 Files are auto-deleted from chats after {max(1, round(DELETE_AFTER / 60))} minutes.\n\n"
            f"❖ {sc('powered by')} »» <b>{escape(BRAND)}</b>")


async def on_start(_, m):
    if m.from_user:
        await api_styled("sendMessage", chat_id=m.chat.id, text=home_text(m.from_user), parse_mode="HTML",
                         reply_markup=home_kb(), link_preview_options={"is_disabled": True})
    m.stop_propagation()


async def _start_cb(q, action):
    chat_id, mid = q.message.chat.id, q.message.id
    if action == "search":
        return await q.answer("🔎 Just type a film name in this chat to search!", show_alert=True)
    if action == "close":
        await q.message.delete()
        return await q.answer()
    if action == "help":
        text, kb = HELP_TEXT, sub_kb()
    elif action == "about":
        text, kb = about_text(), sub_kb()
    else:
        text, kb = home_text(q.from_user), home_kb()
    await api_styled("editMessageText", chat_id=chat_id, message_id=mid, text=text, parse_mode="HTML",
                     reply_markup=kb, link_preview_options={"is_disabled": True})
    await q.answer()


# ───────────────────────── users / stats / broadcast ─────────────────────────
async def track(_, m):
    """Remembers every user who talks to the bot in PM, and every group it is used in (for /stats, /broadcast)."""
    try:
        if not m.chat:
            return
        if m.chat.type == ChatType.PRIVATE and m.from_user and not m.from_user.is_bot:
            await touch("users", m.from_user.id, {"name": m.from_user.first_name or ""})
        elif m.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            await touch("chats", m.chat.id, {"title": m.chat.title or ""})
    except Exception as e:
        print("[track]", e)


def hbig(b):
    b = float(b or 0)
    if b >= 1024 ** 4:
        return f"{b / 1024 ** 4:.2f} TB"
    if b >= 1024 ** 3:
        return f"{b / 1024 ** 3:.2f} GB"
    return f"{b / 1024 ** 2:.0f} MB"


def huptime(sec):
    d, r = divmod(int(sec), 86400)
    h, r = divmod(r, 3600)
    return f"{d}d {h}h {r // 60}m" if d else f"{h}h {r // 60}m"


async def stats_text():
    files = await DB.files.count_documents({})
    agg = await DB.files.aggregate([{"$group": {"_id": None, "s": {"$sum": "$size"}}}]).to_list(1)
    users = await DB.users.count_documents({})
    chats = await DB.chats.count_documents({})
    c = await DB.meta.find_one({"_id": "counters"}) or {}
    live = filelink.STREAMER.active_streams() if getattr(filelink, "STREAMER", None) else 0
    cache = streamer.CACHE.stats()
    return (f"📊 <b>{escape(BRAND)} Stats</b>\n\n"
            f"🎬 Films in library: <b>{files}</b>\n"
            f"💾 Library size: <b>{hbig(agg[0]['s'] if agg else 0)}</b>\n"
            f"🗂 Channels indexed: <b>{len(CHANNELS)}</b>\n"
            f"👥 Users: <b>{users}</b>\n"
            f"🏘 Groups: <b>{chats}</b>\n"
            f"🔎 Searches: <b>{c.get('searches', 0)}</b>\n"
            f"📤 Files delivered: <b>{c.get('delivered', 0)}</b>\n"
            f"📡 Streaming now: <b>{live}</b>  (cache hit {cache['hit_pct']}%)\n"
            f"⏱ Uptime: <b>{huptime(time.time() - START_T)}</b>")


async def cmd_stats(_, m):
    await m.reply_text(await stats_text(), parse_mode=ParseMode.HTML)
    m.stop_propagation()


async def cmd_broadcast(_, m):
    if not m.from_user or not is_admin(m.from_user.id):
        await m.reply_text("⛔ Admins only.")
    else:
        src = m.reply_to_message
        text = m.text.split(None, 1)[1] if len(m.command) > 1 else None
        if not src and not text:
            await m.reply_text("Reply to any message with /broadcast, or send /broadcast your text")
        else:
            asyncio.create_task(_broadcast(m, src, text))
    m.stop_propagation()


async def _broadcast(m, src, text):
    users = [d["_id"] async for d in DB.users.find({}, {"_id": 1})]
    status = await m.reply_text(f"📣 Broadcasting to **{len(users)}** users…")
    ok = gone = fail = 0
    for i, uid in enumerate(users, 1):
        for attempt in range(2):
            try:
                if src:
                    await APP.copy_message(uid, src.chat.id, src.id)
                else:
                    await APP.send_message(uid, text)
                ok += 1
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
                continue
            except _DEAD:
                gone += 1
                await DB.users.delete_one({"_id": uid})
            except Exception:
                fail += 1
            break
        await asyncio.sleep(0.05)                  # ~20 msgs/s, inside Telegram's limit
        if i % 100 == 0:
            try:
                await status.edit_text(f"📣 {i}/{len(users)} · ✅ {ok} · 🚫 {gone} · ❌ {fail}")
            except Exception:
                pass
    await status.edit_text(f"✅ Broadcast finished\n\n📨 Delivered: **{ok}**\n🚫 Blocked/removed: **{gone}**\n❌ Failed: **{fail}**")


# ───────────────────────── inline search ─────────────────────────
_icache = {}


async def _inline(q):
    PER = 40
    query = (q.query or "").strip()
    offset = int(q.offset) if (q.offset or "").isdigit() else 0
    hit = _icache.get(query)
    if hit and time.time() - hit[0] < 30:
        items = hit[1]
    else:
        if query:
            items = await find(query)
        else:                                                   # empty query -> newest films
            cur = DB.files.find({}).sort("added", -1).limit(100)
            items = [(tok_of_doc(d), d["name"], d.get("size", 0)) async for d in cur]
        if len(_icache) > 200:
            _icache.clear()
        _icache[query] = (time.time(), items)
    page = items[offset:offset + PER]
    results = []
    for tok, name, size in page:
        results.append({
            "type": "article", "id": tok[:64],
            "title": pretty(name)[:100], "description": f"📦 {hsize(size)} · tap to share",
            "input_message_content": {"message_text": f"🎬 <b>{escape(pretty(name))}</b>\n📦 {hsize(size)}",
                                      "parse_mode": "HTML"},
            "reply_markup": {"inline_keyboard": [[btn("📩 Get file", url=f"https://t.me/{BOT_USERNAME}?start=f_{tok}",
                                                      style="success")]]},
        })
    payload = dict(inline_query_id=q.id, results=results, cache_time=5, is_personal=False,
                   next_offset=str(offset + PER) if offset + PER < len(items) else "")
    if not results:
        payload["button"] = {"text": "No films found - open the bot", "start_parameter": "search"}
    r = await bot_api("answerInlineQuery", **payload)
    if not r.get("ok") and "style" in json.dumps(results):     # colours rejected -> plain buttons
        for res in results:
            res["reply_markup"] = strip_style(res["reply_markup"])
        r = await bot_api("answerInlineQuery", **payload)
    if not r.get("ok"):
        print("[inline]", r.get("description"))


async def on_inline(_, q):
    try:
        await _inline(q)
    except Exception:
        import traceback
        traceback.print_exc()


# ───────────────────────── admin: channels, indexing, delete, panel ─────────────────────────
async def chan_title(chat):
    if chat == BIN_CHANNEL:
        return "Main file channel"
    d = await DB.channels.find_one({"_id": chat}) or {}
    return d.get("title") or str(chat)


async def scan_with_status(chat_id, chans):
    """Scans the given channels (full) and keeps ONE status message updated."""
    r = await bot_api("sendMessage", chat_id=chat_id, text="⏳ Starting the scan…")
    if not r.get("ok"):
        return
    mid = r["result"]["message_id"]
    state = {"t": 0.0}

    async def edit(text):
        await bot_api("editMessageText", chat_id=chat_id, message_id=mid, text=text, parse_mode="HTML")

    total, lines = 0, []
    for chat in chans:
        title = escape(await chan_title(chat))

        async def progress(top, found, title=title):
            if time.time() - state["t"] > 4:                    # edit at most every 4 s (flood safe)
                state["t"] = time.time()
                await edit(f"⏳ <b>{title}</b>\nscanned up to message {top} · {found} files\n"
                           f"🧠 RAM {ram_used() // 1048576} MB (limit for indexing {ram_budget() // 1048576} MB)")
        try:
            n = await sync_channel(chat, progress=progress, full=True)
            total += n
            have = await DB.files.count_documents(chan_filter(chat))
            lines.append(f"✅ <b>{title}</b> - {n} scanned, {have} in library")
        except Exception as e:
            lines.append(f"❌ <b>{title}</b> - {escape(str(e))[:200]}")
    await edit("🏁 <b>Indexing finished</b>\n\n" + "\n".join(lines) +
               f"\n\n📚 Total films: <b>{await DB.files.count_documents({})}</b>")


async def cmd_index(_, m):
    """Admin: forward a file from a channel (bot must be admin there), reply to it with /index."""
    if not m.from_user or not is_admin(m.from_user.id):
        await m.reply_text("⛔ Admins only.")
    else:
        src = m.reply_to_message
        ch = getattr(src, "forward_from_chat", None) if src else None
        if not ch or ch.type != ChatType.CHANNEL:
            await m.reply_text("↩️ <b>How to add a channel</b>\n\n1) Make me an admin of the channel\n"
                               "2) Forward any file from it to me here\n3) Reply to that file with /index",
                               parse_mode=ParseMode.HTML)
        else:
            try:
                me = await APP.get_chat_member(ch.id, "me")
                ok = me.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
            except Exception:
                ok = False
            if not ok:
                await m.reply_text(f"⚠️ I am not an admin of <b>{escape(ch.title or str(ch.id))}</b>. "
                                   "Add me as admin first, then try again.", parse_mode=ParseMode.HTML)
            else:
                CHANNELS.add(ch.id)
                if ch.id != BIN_CHANNEL:
                    await DB.channels.update_one({"_id": ch.id}, {"$set": {"title": ch.title or str(ch.id)}},
                                                 upsert=True)
                await remember_peer(ch.id)
                await set_hint(ch.id, src.forward_from_message_id)
                await m.reply_text(f"🔍 Indexing <b>{escape(ch.title or str(ch.id))}</b> now. New posts in it are "
                                   "indexed automatically from here on.", parse_mode=ParseMode.HTML)
                asyncio.create_task(scan_with_status(m.chat.id, [ch.id]))
    m.stop_propagation()


async def cmd_count(_, m):
    if m.from_user and is_admin(m.from_user.id):
        n = await DB.files.count_documents({})
        await m.reply_text(f"📚 Indexed files: **{n}**\n📄 Pages of {PAGE_SIZE}: **{math.ceil(n / PAGE_SIZE)}**")
    m.stop_propagation()


async def cmd_indexall(_, m):
    """Optional manual full rescan of every indexed channel (indexing is already automatic)."""
    if m.from_user and is_admin(m.from_user.id):
        asyncio.create_task(scan_with_status(m.chat.id, list(CHANNELS)))
    m.stop_propagation()


async def cmd_link(_, m):
    """Admin forwards any file from the MAIN file channel -> bot saves channel access and indexes everything."""
    if m.from_user and is_admin(m.from_user.id):
        if await remember_peer():
            await set_hint(BIN_CHANNEL, m.forward_from_message_id)
            _wake.set()
            await m.reply_text("✅ File channel linked. Indexing every file in it now, automatically.\n"
                               "Send /count in a minute to see the total.")
        else:
            await m.reply_text("⚠️ I could not read that channel. Make sure I am an admin there.")
        m.stop_propagation()


def confirm_kb(yes_cb, yes_text):
    return {"inline_keyboard": [[btn(yes_text, callback_data=yes_cb, style="danger")],
                                [btn("❌ Cancel", callback_data="ad:home", style="success")]]}


async def cmd_deldb(_, m):
    if not m.from_user or not is_admin(m.from_user.id):
        await m.reply_text("⛔ Admins only.")
    else:
        n = await DB.files.count_documents({})
        await api_styled("sendMessage", chat_id=m.chat.id, parse_mode="HTML",
                         text=f"⚠️ <b>Delete ALL {n} films from the database?</b>\n\nThis cannot be undone. "
                              "Channels stay linked (new uploads are indexed again); the files in your Telegram "
                              "channels are NOT touched.",
                         reply_markup=confirm_kb("ad:delyes", "🗑 Yes, delete everything"))
    m.stop_propagation()


async def panel_text():
    files = await DB.files.count_documents({})
    users = await DB.users.count_documents({})
    chats = await DB.chats.count_documents({})
    return (f"🛠 <b>{escape(BRAND)} · Admin panel</b>\n\n"
            f"🎬 Films: <b>{files}</b>   🗂 Channels: <b>{len(CHANNELS)}</b>\n"
            f"👥 Users: <b>{users}</b>   🏘 Groups: <b>{chats}</b>\n"
            f"🧠 RAM: <b>{ram_used() // 1048576} MB</b> of {ram_limit() // 1048576} MB "
            f"(indexing limit {INDEX_RAM_PCT}%)")


def panel_kb():
    return {"inline_keyboard": [
        [btn("📊 Stats", callback_data="ad:stats", style="primary"),
         btn("🗂 Channels", callback_data="ad:chans", style="primary")],
        [btn("🔄 Rescan all", callback_data="ad:rescan", style="success"),
         btn("📣 Broadcast", callback_data="ad:bc", style="success")],
        [btn("🗑 Delete all movies", callback_data="ad:del", style="danger")],
        [btn("✖ Close", callback_data="ad:close", style="danger")],
    ]}


def back_panel_kb(*extra_rows):
    return {"inline_keyboard": [*extra_rows, [btn("⬅️ Back", callback_data="ad:home", style="primary"),
                                              btn("✖ Close", callback_data="ad:close", style="danger")]]}


async def cmd_admin(_, m):
    if not m.from_user or not is_admin(m.from_user.id):
        await m.reply_text("⛔ Admins only.")
    else:
        await api_styled("sendMessage", chat_id=m.chat.id, text=await panel_text(), parse_mode="HTML",
                         reply_markup=panel_kb())
    m.stop_propagation()


async def _admin_cb(q, parts):
    if not is_admin(q.from_user.id):
        return await q.answer("⛔ Admins only.", show_alert=True)
    act = parts[0]
    chat_id, mid = q.message.chat.id, q.message.id

    async def show(text, kb):
        await api_styled("editMessageText", chat_id=chat_id, message_id=mid, text=text, parse_mode="HTML",
                         reply_markup=kb, link_preview_options={"is_disabled": True})

    if act == "close":
        await q.message.delete()
        return await q.answer()
    if act == "home":
        await show(await panel_text(), panel_kb())
    elif act == "stats":
        await show(await stats_text(), back_panel_kb())
    elif act == "bc":
        return await q.answer("Reply to any message with /broadcast (or send /broadcast your text).", show_alert=True)
    elif act == "chans":
        lines, rows = [], []
        for chat in sorted(CHANNELS):
            n = await DB.files.count_documents(chan_filter(chat))
            title = await chan_title(chat)
            lines.append(f"{'⭐' if chat == BIN_CHANNEL else '📁'} <b>{escape(title)}</b> - {n} files")
            if chat != BIN_CHANNEL:
                rows.append([btn(f"🗑 Remove {title[:22]}", callback_data=f"ad:rm:{abs(chat)}", style="danger")])
        await show("🗂 <b>Indexed channels</b>\n\n" + "\n".join(lines) +
                   "\n\nAdd one: forward a file from it to me and reply /index", back_panel_kb(*rows))
    elif act == "rm":
        chat = -abs(int(parts[1]))
        await show(f"⚠️ Remove <b>{escape(await chan_title(chat))}</b> and all of its files from the library?",
                   confirm_kb(f"ad:rmyes:{parts[1]}", "🗑 Yes, remove it"))
    elif act == "rmyes":
        chat = -abs(int(parts[1]))
        title = await chan_title(chat)
        await DB.files.delete_many({"chat": chat})
        await DB.channels.delete_one({"_id": chat})
        await DB.meta.delete_one({"_id": scan_key(chat)})
        CHANNELS.discard(chat)
        _peer_saved.discard(chat)
        _catalog["t"] = 0
        await show(f"✅ Removed <b>{escape(title)}</b> from the library.", back_panel_kb())
    elif act == "rescan":
        asyncio.create_task(scan_with_status(chat_id, list(CHANNELS)))
        return await q.answer("Rescan started 🔄")
    elif act == "del":
        n = await DB.files.count_documents({})
        await show(f"⚠️ <b>Delete ALL {n} films from the database?</b>\n\nThis cannot be undone. Channels stay linked; "
                   "your Telegram channels are NOT touched.", confirm_kb("ad:delyes", "🗑 Yes, delete everything"))
    elif act == "delyes":
        res = await DB.files.delete_many({})
        await DB.sessions.delete_many({})
        _catalog["t"] = 0
        _icache.clear()
        await show(f"✅ Deleted <b>{res.deleted_count}</b> films from the database.\n"
                   "New uploads are indexed again; use Rescan all to rebuild from your channels.", back_panel_kb())
    await q.answer()


async def sweeper():
    """Deletes due messages; survives restarts because jobs live in MongoDB."""
    while True:
        try:
            async for job in DB.deletes.find({"at": {"$lte": time.time()}}).limit(50):
                try:
                    await APP.delete_messages(job["chat_id"], job["ids"])
                except Exception:
                    pass
                await DB.deletes.delete_one({"_id": job["_id"]})
        except Exception as e:
            print("[sweeper]", e)
        await asyncio.sleep(10)


# ───────────────────────── setup ─────────────────────────
def register(app, authorized=None):
    global APP, AUTH
    APP = app
    if authorized:
        AUTH = authorized
    start_file = filters.create(
        lambda _, __, m: bool(m.command) and len(m.command) > 1 and m.command[1].startswith("f_"))
    in_channels = filters.create(lambda _, __, m: bool(m.chat) and m.chat.id in CHANNELS)
    from_bin = filters.create(
        lambda _, __, m: bool(getattr(m, "forward_from_chat", None)) and m.forward_from_chat.id == BIN_CHANNEL)
    # group -2: bookkeeping only (never stops anything)
    app.add_handler(MessageHandler(track, filters.all), group=-2)
    # group -1 runs before the handlers in bot.py; each handler ends with stop_propagation()
    app.add_handler(MessageHandler(on_start_file, filters.command("start") & filters.private & start_file), group=-1)
    app.add_handler(MessageHandler(on_start, filters.command("start") & ~start_file), group=-1)
    app.add_handler(MessageHandler(cmd_stats, filters.command("stats")), group=-1)
    app.add_handler(MessageHandler(cmd_broadcast, filters.command("broadcast")), group=-1)
    app.add_handler(MessageHandler(cmd_admin, filters.command("admin")), group=-1)
    app.add_handler(MessageHandler(cmd_index, filters.command("index")), group=-1)
    app.add_handler(MessageHandler(cmd_deldb, filters.command(["deldb", "delmovies"])), group=-1)
    app.add_handler(InlineQueryHandler(on_inline), group=-1)
    app.add_handler(MessageHandler(cmd_count, filters.command("count")), group=-1)
    app.add_handler(MessageHandler(cmd_indexall, filters.command("indexall")), group=-1)
    app.add_handler(MessageHandler(cmd_link, filters.private & from_bin), group=-1)
    app.add_handler(CallbackQueryHandler(on_cb, filters.regex(r"^(pg|sg|sx|fl|st|ad|noop|edge)")), group=-1)
    app.add_handler(MessageHandler(on_channel_post,
                                   in_channels & (filters.video | filters.document | filters.audio)),
                    group=-1)
    app.add_handler(MessageHandler(
        on_text, filters.text & ~filters.regex(r"^/") & (filters.private | filters.group)), group=1)

    filelink.INDEX_HOOK = index_message


async def prepare(app):
    global BOT_USERNAME, DB, APP
    APP = app
    if not MONGO_URI:
        raise RuntimeError("MONGO_URI env variable is required")
    DB = AsyncIOMotorClient(MONGO_URI)[MONGO_DB]
    await DB.deletes.create_index("at")
    await DB.sessions.create_index("at", expireAfterSeconds=86400)
    me = await app.get_me()
    BOT_USERNAME = me.username

    if not filelink.BIN_HASH:                       # restore channel access saved on an earlier run
        d = await DB.meta.find_one({"_id": "bin"})
        if d:
            try:
                await app.storage.update_peers([(BIN_CHANNEL, d["hash"], "channel", None, None)])
                await app.get_chat(BIN_CHANNEL)
                _peer_saved.add(BIN_CHANNEL)
                print("[filesearch] file channel restored from the database")
            except Exception as e:
                print("[filesearch] saved channel access failed:", e)

    async for c in DB.channels.find({}):                # channels added earlier with /index
        CHANNELS.add(c["_id"])
        if c.get("hash"):
            try:
                await app.storage.update_peers([(c["_id"], c["hash"], "channel", None, None)])
                _peer_saved.add(c["_id"])
            except Exception as e:
                print(f"[filesearch] channel {c['_id']} restore failed:", e)
    if not ADMINS:
        print("[filesearch] WARNING: OWNER_ID / OWNER_IDS not set - nobody can use the admin commands")

    for i, ch in enumerate(FORCE_SUB):
        if i < len(FORCE_SUB_LINKS):
            JOIN_URLS[ch] = FORCE_SUB_LINKS[i]
            continue
        try:
            chat = await app.get_chat(ch)
            JOIN_URLS[ch] = chat.invite_link or (f"https://t.me/{chat.username}" if chat.username
                                                 else await app.export_chat_invite_link(ch))
        except Exception as e:
            print(f"[force-join] no invite link for {ch}: {e} (set FORCE_SUB_LINKS)")
    asyncio.create_task(sweeper())
    asyncio.create_task(auto_sync())
    print(f"[filesearch] ready as @{BOT_USERNAME}, force-join channels: {len(FORCE_SUB)}")
