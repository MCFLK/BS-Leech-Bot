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
from html import escape

import aiohttp
from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import filters
from pyrogram.enums import ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import UserNotParticipant
from pyrogram.handlers import MessageHandler, CallbackQueryHandler

import filelink

BOT_TOKEN = os.environ["BOT_TOKEN"]
BIN_CHANNEL = int(os.environ.get("BIN_CHANNEL", "0"))
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")

MONGO_URI = os.environ.get("MONGO_URI", "")
MONGO_DB = os.environ.get("MONGO_DB", "filmbot")

FORCE_SUB = [int(x) for x in os.environ.get("FORCE_SUB", "").replace(" ", "").split(",") if x]
FORCE_SUB_LINKS = [x.strip() for x in os.environ.get("FORCE_SUB_LINKS", "").split(",") if x.strip()]
JOIN_IMAGE = os.environ.get("JOIN_IMAGE", "")          # optional https URL of the join banner

DELETE_AFTER = int(os.environ.get("DELETE_AFTER", "120"))     # seconds
PAGE_SIZE = int(os.environ.get("PAGE_SIZE", "10"))
MAX_RESULTS = 500

ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")       # optional "AI" typo helper
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")

APP = None
BOT_USERNAME = ""
DB = None
JOIN_URLS = {}            # channel id -> invite url
SESS = {}                 # search id -> session
_http = None
_catalog = {"t": 0, "titles": []}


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
async def index_message(msg):
    media = msg.video or msg.document or msg.audio
    if not media or not BIN_CHANNEL or msg.chat.id != BIN_CHANNEL:
        return
    first_line = (msg.caption or "").strip().splitlines()[:1]
    name = getattr(media, "file_name", None) or (first_line[0] if first_line else f"file_{msg.id}")
    await DB.files.update_one(
        {"_id": msg.id},
        {"$set": {"name": name, "title": norm(name), "base": base_title(name),
                  "size": media.file_size or 0, "added": time.time()}},
        upsert=True)
    _catalog["t"] = 0   # refresh fuzzy catalog


async def on_channel_post(_, m):
    await index_message(m)
    m.stop_propagation()


# ───────────────────────── search ─────────────────────────
async def find(query):
    tokens = norm(query).split()
    if not tokens:
        return []
    cond = {"$and": [{"title": {"$regex": re.escape(t)}} for t in tokens]}
    cur = DB.files.find(cond).sort("title", 1).limit(MAX_RESULTS)
    return [(d["_id"], d["name"], d.get("size", 0)) async for d in cur]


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


def results_view(sid, page):
    s = SESS[sid]
    items = s["items"]
    pages = max(1, math.ceil(len(items) / PAGE_SIZE))
    page = max(0, min(page, pages - 1))
    chunk = items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]

    text = (f"🔎 <b>RESULTS FOUND:</b> {escape(s['q'])}\n\n"
            "Tap a title to get the film in PM 📩\n"
            "Or tap <b>Generate Links</b> for download / stream / watch links.")
    rows = [[btn(f"{hsize(size)} - {name}"[:60],
                 url=f"https://t.me/{BOT_USERNAME}?start=f_{mid}")] for mid, name, size in chunk]
    rows.append([btn("🔗 Generate Links", callback_data=f"gl:{sid}:{page}", style="primary")])
    nav = []
    if page > 0:
        nav.append(btn("⏪ BACK", callback_data=f"pg:{sid}:{page - 1}"))
    nav.append(btn(f"🗓 {page + 1} / {pages}", callback_data="noop"))
    if page < pages - 1:
        nav.append(btn("NEXT ⏩", callback_data=f"pg:{sid}:{page + 1}"))
    rows.append(nav)
    return text, {"inline_keyboard": rows}


async def on_text(_, m):
    if not m.from_user or m.from_user.is_bot or not m.text:
        return
    q = re.sub(r"@\w+bot\b", "", m.text, flags=re.I).strip()
    if len(q) < 2 or len(q) > 80:
        return
    in_group = m.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)

    items = await find(q)
    if items:
        sid = new_sid()
        SESS[sid] = {"q": q, "items": items, "uid": m.from_user.id, "t": time.time()}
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
    rows = [[btn(f"🔍 {t.title()}", callback_data=f"sg:{sid}:{i}")] for i, t in enumerate(sug)]
    rows.append([btn("❌ Cancel", callback_data=f"sx:{sid}", style="danger")])
    await api_styled(
        "sendMessage", chat_id=m.chat.id, parse_mode="HTML",
        text=f'🔎 No exact results for <i>"{escape(q)}"</i>\n\nDid you mean one of these?\n'
             "<i>Click a suggestion to search:</i>",
        reply_markup={"inline_keyboard": rows},
        reply_parameters={"message_id": m.id, "allow_sending_without_reply": True})


# ───────────────────────── callbacks ─────────────────────────
async def on_cb(_, q):
    d = q.data or ""
    if d == "noop":
        await q.answer()
        return q.stop_propagation()
    kind, _, rest = d.partition(":")
    parts = rest.split(":")
    sid = parts[0]
    s = SESS.get(sid)
    if not s:
        await q.answer("This search expired. Please search again.", show_alert=True)
        return q.stop_propagation()
    if q.from_user.id != s["uid"]:
        await q.answer("This is not your search 🙂", show_alert=True)
        return q.stop_propagation()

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
            await q.answer("No files for that title yet.", show_alert=True)
        else:
            s.update({"q": term.title(), "items": items, "t": time.time()})
            text, kb = results_view(sid, 0)
            await api_styled("editMessageText", chat_id=chat_id, message_id=mid, text=text,
                             parse_mode="HTML", reply_markup=kb)
            await q.answer()

    elif kind == "sx":
        SESS.pop(sid, None)
        await q.message.delete()
        await q.answer()

    elif kind == "gl":                      # Generate Links for the current page
        page = int(parts[1])
        chunk = s["items"][page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        lines = [f"🔗 <b>Links for:</b> {escape(s['q'])}\n"]
        for i, (fid, name, size) in enumerate(chunk, 1):
            L = filelink.links(fid, name)
            deep = f"https://t.me/{BOT_USERNAME}?start=f_{fid}"
            lines.append(f"{i}. <b>{escape(name)}</b> ({hsize(size)})\n"
                         f"📩 <a href=\"{deep}\">Get file</a>"
                         + (f" · ▶️ <a href=\"{escape(L['watch'])}\">Watch</a>"
                            f" · ⬇️ <a href=\"{escape(L['dl'])}\">Download</a>" if BASE_URL else "")
                         + "\n")
        await bot_api("sendMessage", chat_id=chat_id, parse_mode="HTML",
                      text="\n".join(lines)[:4000],
                      link_preview_options={"is_disabled": True},
                      reply_parameters={"message_id": mid, "allow_sending_without_reply": True})
        await q.answer("Links generated ✅")
    q.stop_propagation()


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
    if not m.from_user:
        return
    fid = int(m.command[1][2:]) if m.command[1][2:].isdigit() else 0
    m.stop_propagation()
    if FORCE_SUB and await missing_channels(m.from_user.id):
        return await send_join_gate(m, fid)

    doc = await DB.files.find_one({"_id": fid})
    if not doc:
        return await m.reply_text("❌ That file is no longer available.")

    mins = max(1, round(DELETE_AFTER / 60))
    sent = await APP.copy_message(
        m.chat.id, BIN_CHANNEL, fid, parse_mode=ParseMode.DISABLED,
        caption=f"🎬 {doc['name']}\n📦 {hsize(doc['size'])}\n\n⏳ Deleted in {mins} min - forward or save it now.")
    note = await m.reply_text(f"⏳ This file will be deleted in {mins} minute(s). Forward or save it now.")
    await DB.deletes.insert_one({"chat_id": m.chat.id, "ids": [sent.id, note.id, m.id],
                                 "at": time.time() + DELETE_AFTER})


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
def register(app):
    global APP
    APP = app
    start_file = filters.create(
        lambda _, __, m: bool(m.command) and len(m.command) > 1 and m.command[1].startswith("f_"))
    # group -1 runs before the handlers in bot.py; stop_propagation() keeps them out of the way
    app.add_handler(MessageHandler(on_start_file, filters.command("start") & filters.private & start_file), group=-1)
    app.add_handler(CallbackQueryHandler(on_cb, filters.regex(r"^(pg|gl|sg|sx|noop)")), group=-1)
    app.add_handler(MessageHandler(on_channel_post,
                                   filters.chat(BIN_CHANNEL) & (filters.video | filters.document | filters.audio)),
                    group=-1)
    app.add_handler(MessageHandler(
        on_text, filters.text & ~filters.regex(r"^/") & (filters.private | filters.group)), group=1)

    filelink.INDEX_HOOK = index_message


async def prepare(app):
    global BOT_USERNAME, DB
    if not MONGO_URI:
        raise RuntimeError("MONGO_URI env variable is required")
    DB = AsyncIOMotorClient(MONGO_URI)[MONGO_DB]
    await DB.deletes.create_index("at")
    me = await app.get_me()
    BOT_USERNAME = me.username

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
    print(f"[filesearch] ready as @{BOT_USERNAME}, force-join channels: {len(FORCE_SUB)}")
