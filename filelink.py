import os
import re
import json
import asyncio
import hmac
import hashlib
import mimetypes
from urllib.parse import quote

from aiohttp import web
from pyrogram import Client, filters
from pyrogram.handlers import MessageHandler
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

import hlspack
import mp4index
import players
import streamer

BOT_TOKEN = os.environ["BOT_TOKEN"]
BIN_CHANNEL = int(os.environ.get("BIN_CHANNEL", "0"))     # private storage channel id (-100...)
BIN_HASH = int(os.environ.get("BIN_CHANNEL_HASH", "0"))   # channel access hash (get it with /bininfo)
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")     # https://your-app.koyeb.app
PUBLIC_LINKS = os.environ.get("PUBLIC_LINKS", "0") == "1"  # 1 = anyone can use /genlink
PORT = int(os.environ.get("PORT", "8000"))

# ── speed knobs (all optional) ──
STREAM_WINDOW = int(os.environ.get("STREAM_WINDOW", "4"))   # max parallel 1 MB fetches per player stream
DL_WINDOW = int(os.environ.get("DL_WINDOW", "8"))           # ... per download connection
EXTRA_TOKENS = [t.strip() for t in os.environ.get("EXTRA_BOT_TOKENS", "").split(",") if t.strip()]
LITE_ENABLED = os.environ.get("DATA_SAVER", "0") == "1"     # server-side low-bitrate transcode
LITE_MAX = int(os.environ.get("DATA_SAVER_MAX", "1"))       # simultaneous transcodes
LITE_SEM = asyncio.Semaphore(LITE_MAX)
LITE_PROFILES = {  # height: (video kbps, audio kbps)
    "480": (800, 96), "360": (450, 64), "240": (250, 48)}

# ── HLS (m3u8) turbo mode: segments cut on keyframes, no re-encode ──
HLS_ENABLED = os.environ.get("HLS", "1") == "1"
HLS_SEGMENT = max(6, min(120, int(os.environ.get("HLS_SEGMENT", "30"))))   # steady-state segment length (s)
HLS_FIRST = [4, 8, 16]            # short first segments => playback starts fast even on a slow link
HLS_EXT = (".mp4", ".m4v", ".mov")
PLAN_CACHE = int(os.environ.get("PLAN_CACHE", "4"))

STREAMER = None
INDEX_HOOK = None                 # set by filesearch: indexes files copied by /genlink
DURATIONS = {}
PLANS = {}                        # mid -> hlspack.Package | Exception  (small LRU)

CORS = {"Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Range, Content-Length, Accept-Ranges"}


def sign(mid: int) -> str:
    return hmac.new(BOT_TOKEN.encode(), str(mid).encode(), hashlib.sha256).hexdigest()[:16]


def get_media(msg):
    return msg.document or msg.video or msg.audio or msg.animation or msg.voice


def links(mid, name):
    h, n = sign(mid), quote(name)
    return {
        "dl": f"{BASE_URL}/dl/{mid}/{n}?h={h}",
        "st": f"{BASE_URL}/stream/{mid}/{n}?h={h}",
        "watch": f"{BASE_URL}/watch/{mid}/{n}?h={h}",
        "hls": f"{BASE_URL}/hls/{mid}/index.m3u8?h={h}",
    }


def register(app, web_app, authorized):
    # ───────────── /genlink ─────────────
    async def genlink(_, m):
        if not m.from_user:
            return
        if not (PUBLIC_LINKS or authorized(m.from_user.id)):
            return await m.reply_text("⛔ Not authorized.")
        if not BIN_CHANNEL or not BASE_URL:
            return await m.reply_text("⚠️ `BIN_CHANNEL` saha `BASE_URL` env variables set karanna.")

        r = m.reply_to_message
        media = get_media(r)
        if not media:
            return await m.reply_text("Document / video / audio file ekakata reply karala /genlink danna.")

        wait = await m.reply_text("⏳ Link eka hadanawa...")
        try:
            sent = await r.copy(BIN_CHANNEL)   # no re-upload, instant
        except Exception as e:
            return await wait.edit_text(
                f"❌ Storage channel ekata copy karanna beri una:\n`{e}`\n"
                "Bot eka channel eke **admin** da kiyala balanna.")

        if INDEX_HOOK:
            await INDEX_HOOK(sent)
        mid = sent.id
        name = media.file_name or f"file_{mid}"
        L = links(mid, name)
        size = media.file_size or 0
        await wait.edit_text(
            f"✅ **Link ready**\n\n📄 `{name}`\n"
            f"📦 {size / 1024 / 1024:.2f} MB\n\n"
            f"⬇️ `{L['dl']}`\n\n▶️ `{L['st']}`\n\n🎬 `{L['watch']}`"
            + (f"\n\n🌀 HLS (m3u8): `{L['hls']}`" if HLS_ENABLED and name.lower().endswith(HLS_EXT) else ""),
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬇️ Download", url=L["dl"]),
                 InlineKeyboardButton("▶️ Stream", url=L["st"])],
                [InlineKeyboardButton("🎬 Watch (choose player)", url=L["watch"])]]))

    app.add_handler(MessageHandler(genlink, filters.command("genlink") & filters.reply))

    async def bininfo(_, m):
        if not m.from_user or not authorized(m.from_user.id):
            return
        try:
            peer = await app.storage.get_peer_by_id(BIN_CHANNEL)
            await m.reply_text(f"`BIN_CHANNEL_HASH` = `{peer.access_hash}`")
        except KeyError:
            await m.reply_text("Channel eka cache wela na. Channel ekata message ekak danna, passe aye /bininfo.")

    app.add_handler(MessageHandler(bininfo, filters.command("bininfo")))

    # ───────────── helpers ─────────────
    async def open_meta(request):
        """Validate link, return (mid, worker, meta) or a web.Response error."""
        try:
            mid = int(request.match_info["mid"])
        except ValueError:
            return web.Response(status=404, text="Not found")
        if not hmac.compare_digest(request.query.get("h", ""), sign(mid)):
            return web.Response(status=403, text="Invalid link")
        if STREAMER is None:
            return web.Response(status=503, text="Starting up")
        w = STREAMER.pick()
        try:
            meta = await STREAMER.meta(w, mid)
        except Exception:
            return web.Response(status=404, text="File not found")
        return mid, w, meta

    def parse_range(header, size):
        """Single byte range -> (start, end) | None (=whole file) | False (=unsatisfiable)."""
        if not header:
            return None
        mt = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", header.split(",")[0])
        if not mt:
            return None
        s, e = mt.groups()
        if s == "" and e == "":
            return None
        if s == "":
            n = int(e)
            if n == 0:
                return False
            return max(size - n, 0), size - 1
        start = int(s)
        end = min(int(e), size - 1) if e else size - 1
        if start >= size or start > end:
            return False
        return start, end

    # ───────────── HTTP streaming ─────────────
    async def serve(request, inline):
        opened = await open_meta(request)
        if isinstance(opened, web.Response):
            return opened
        mid, worker, meta = opened

        size = meta.size
        name = meta.name
        mime = meta.mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
        if size <= 0:
            return web.Response(status=404, text="Empty file")

        rng = parse_range(request.headers.get("Range"), size)
        if rng is False:
            return web.Response(status=416, headers={"Content-Range": f"bytes */{size}", **CORS})
        start, end = rng if rng else (0, size - 1)
        length = end - start + 1

        dispo = "inline" if inline else "attachment"
        headers = {
            "Content-Type": mime,
            "Content-Length": str(length),
            "Accept-Ranges": "bytes",
            "Content-Disposition": f"{dispo}; filename*=UTF-8''{quote(name)}",
            "ETag": f'"{mid}-{size}"',
            "Cache-Control": "private, max-age=86400",
            **CORS,
        }
        status = 200
        if rng:
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"

        resp = web.StreamResponse(status=status, headers=headers)
        if request.method == "HEAD":
            await resp.prepare(request)
            return resp

        gen = STREAMER.stream(worker, meta, start, end, STREAM_WINDOW if inline else DL_WINDOW)
        try:
            # First chunk before headers: a Telegram error becomes a clear 502, not a hung 0 B/s download.
            try:
                first = await asyncio.wait_for(gen.__anext__(), timeout=60)
            except Exception as e:
                print(f"[filelink] first chunk error mid={mid} size={size}: {e!r}")
                return web.Response(status=502, text=f"Telegram stream error: {e!r}")
            await resp.prepare(request)
            await resp.write(first)
            async for chunk in gen:
                await resp.write(chunk)
            await resp.write_eof()
        except (ConnectionResetError, ConnectionError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[filelink] stream error mid={mid}: {e!r}")
        finally:
            await gen.aclose()
        return resp

    async def dl_handler(request):
        return await serve(request, inline=False)

    async def stream_handler(request):
        return await serve(request, inline=True)

    async def options_handler(_):
        return web.Response(status=204, headers={
            **CORS, "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
            "Access-Control-Allow-Headers": "Range, Content-Type", "Access-Control-Max-Age": "86400"})

    # ───────────── /watch page ─────────────
    async def watch_handler(request):
        opened = await open_meta(request)
        if isinstance(opened, web.Response):
            return opened
        mid, _w, meta = opened
        n, h = quote(meta.name), sign(mid)
        hls_ok = False
        if HLS_ENABLED:
            try:
                await asyncio.wait_for(get_package(mid, _w, meta), 12)
                hls_ok = True
            except Exception:
                hls_ok = False
        page = players.render(
            meta.name,
            stream=f"/stream/{mid}/{n}?h={h}", dl=f"/dl/{mid}/{n}?h={h}",
            lite=f"/lite/{mid}/{n}?h={h}", info=f"/info/{mid}/{n}?h={h}",
            mime=meta.mime, lite_on=LITE_ENABLED,
            hls=f"/hls/{mid}/index.m3u8?h={h}" if hls_ok else "")
        return web.Response(text=page, content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store"})

    # ───────────── data saver (optional, ffmpeg) ─────────────
    def local_url(mid, meta):
        return f"http://127.0.0.1:{PORT}/dl/{mid}/{quote(meta.name)}?h={sign(mid)}"

    async def info_handler(request):
        opened = await open_meta(request)
        if isinstance(opened, web.Response):
            return opened
        mid, _w, meta = opened
        if mid not in DURATIONS:
            d = 0.0
            if LITE_ENABLED:
                try:
                    p = await asyncio.create_subprocess_exec(
                        "ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", local_url(mid, meta),
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                    out, _ = await asyncio.wait_for(p.communicate(), 45)
                    d = float(out.decode().strip() or 0)
                except Exception:
                    d = 0.0
            DURATIONS[mid] = d
        return web.json_response({"duration": DURATIONS[mid], "size": meta.size, "name": meta.name},
                                 headers=CORS)

    async def lite_handler(request):
        if not LITE_ENABLED:
            return web.Response(status=404, text="Data saver is disabled (set DATA_SAVER=1)")
        opened = await open_meta(request)
        if isinstance(opened, web.Response):
            return opened
        mid, _w, meta = opened
        q = request.query.get("q", "360")
        if q not in LITE_PROFILES:
            q = "360"
        try:
            t = max(0, int(float(request.query.get("t", "0"))))
        except ValueError:
            t = 0
        if LITE_SEM.locked():
            return web.Response(status=503, text="Data saver busy, try again shortly")
        vb, ab = LITE_PROFILES[q]
        async with LITE_SEM:
            cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                   "-ss", str(t), "-i", local_url(mid, meta),
                   "-map", "0:v:0", "-map", "0:a:0?", "-sn",
                   "-vf", f"scale=-2:{q}:force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2",
                   "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                   "-profile:v", "main", "-pix_fmt", "yuv420p", "-b:v", f"{vb}k",
                   "-maxrate", f"{vb}k", "-bufsize", f"{vb * 2}k", "-g", "48",
                   "-c:a", "aac", "-b:a", f"{ab}k", "-ac", "2",
                   "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                   "-f", "mp4", "pipe:1"]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            resp = web.StreamResponse(status=200, headers={
                "Content-Type": "video/mp4", "Cache-Control": "no-store", **CORS})
            try:
                first = await asyncio.wait_for(proc.stdout.read(65536), 60)
                if not first:
                    return web.Response(status=502, text="Transcode failed")
                await resp.prepare(request)
                await resp.write(first)
                while True:
                    buf = await proc.stdout.read(65536)
                    if not buf:
                        break
                    await resp.write(buf)
                await resp.write_eof()
            except (ConnectionResetError, ConnectionError, asyncio.TimeoutError):
                pass
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                await proc.wait()
            return resp

    # ───────────── HLS (m3u8) ─────────────
    async def read_bytes(worker, meta, a, b):
        return b"".join([c async for c in STREAMER.stream(worker, meta, a, b, 4)])

    async def get_package(mid, worker, meta):
        """Parse moov once per file (cached). Raises mp4index.Unsupported for non-H.264/AAC MP4s."""
        if mid in PLANS:
            v = PLANS.pop(mid)
            PLANS[mid] = v                     # LRU touch
            if isinstance(v, Exception):
                raise v
            return v
        try:
            if not HLS_ENABLED or not meta.name.lower().endswith(HLS_EXT):
                raise mp4index.Unsupported("HLS needs an .mp4/.m4v/.mov file")
            moov = await mp4index.read_moov(lambda a, b: read_bytes(worker, meta, a, b), meta.size)
            movie = await asyncio.to_thread(mp4index.parse, moov)
            targets = HLS_FIRST + [HLS_SEGMENT]
            pk = await asyncio.to_thread(hlspack.Package, movie, targets)
        except mp4index.Unsupported as e:
            pk = e
        except Exception as e:
            print(f"[filelink] hls parse error mid={mid}: {e!r}")
            pk = mp4index.Unsupported(f"could not index file: {e!r}")
        PLANS[mid] = pk
        while len(PLANS) > PLAN_CACHE:
            PLANS.pop(next(iter(PLANS)))
        if isinstance(pk, Exception):
            raise pk
        return pk

    async def hls_common(request):
        opened = await open_meta(request)
        if isinstance(opened, web.Response):
            return opened
        mid, worker, meta = opened
        try:
            pk = await get_package(mid, worker, meta)
        except mp4index.Unsupported as e:
            return web.Response(status=415, text=f"HLS not available for this file: {e}", headers=CORS)
        return mid, worker, meta, pk

    async def hls_playlist(request):
        r = await hls_common(request)
        if isinstance(r, web.Response):
            return r
        mid, _w, _m, pk = r
        return web.Response(text=pk.playlist(f"?h={sign(mid)}"), content_type="application/vnd.apple.mpegurl",
                            headers={"Cache-Control": "no-cache", **CORS})

    async def hls_init(request):
        r = await hls_common(request)
        if isinstance(r, web.Response):
            return r
        return web.Response(body=r[3].init_segment(), content_type="video/mp4",
                            headers={"Cache-Control": "private, max-age=86400", **CORS})

    async def hls_segment(request):
        r = await hls_common(request)
        if isinstance(r, web.Response):
            return r
        mid, worker, meta, pk = r
        try:
            i = int(request.match_info["n"])
            if not 0 <= i < len(pk.segs):
                raise ValueError
            head, slices, total = pk.segment(i)
        except ValueError:
            return web.Response(status=404, text="No such segment", headers=CORS)
        except mp4index.Unsupported as e:
            return web.Response(status=415, text=str(e), headers=CORS)
        resp = web.StreamResponse(status=200, headers={
            "Content-Type": "video/mp4", "Content-Length": str(total),
            "Cache-Control": "private, max-age=86400", **CORS})
        if request.method == "HEAD":
            await resp.prepare(request)
            return resp

        async def pieces():
            """One sequential parallel-fetched read over the segment's byte span; yield only the samples."""
            lo, hi = slices[0][0], slices[-1][1]
            k, pos = 0, lo
            async for chunk in STREAMER.stream(worker, meta, lo, hi - 1, DL_WINDOW):
                end = pos + len(chunk)
                while k < len(slices) and slices[k][0] < end:
                    a, b = slices[k]
                    x, y = max(a, pos), min(b, end)
                    if y > x:
                        yield chunk[x - pos:y - pos]
                    if b <= end:
                        k += 1
                    else:
                        break
                pos = end

        gen = pieces()
        try:
            try:
                first = await asyncio.wait_for(gen.__anext__(), timeout=60)
            except Exception as e:
                print(f"[filelink] hls first chunk error mid={mid} seg={i}: {e!r}")
                return web.Response(status=502, text=f"Telegram stream error: {e!r}", headers=CORS)
            await resp.prepare(request)
            await resp.write(head)
            await resp.write(first)
            async for piece in gen:
                await resp.write(piece)
            await resp.write_eof()
        except (ConnectionResetError, ConnectionError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[filelink] hls stream error mid={mid} seg={i}: {e!r}")
        finally:
            await gen.aclose()
        return resp

    for path, h in (("/dl", dl_handler), ("/stream", stream_handler)):
        web_app.router.add_get(path + "/{mid}/{name}", h)
        web_app.router.add_route("OPTIONS", path + "/{mid}/{name}", options_handler)
    web_app.router.add_get("/watch/{mid}/{name}", watch_handler)
    web_app.router.add_get("/hls/{mid}/index.m3u8", hls_playlist)
    web_app.router.add_get("/hls/{mid}/init.mp4", hls_init)
    web_app.router.add_get(r"/hls/{mid}/seg{n:\d+}.m4s", hls_segment)
    web_app.router.add_route("OPTIONS", "/hls/{mid}/{tail:.*}", options_handler)
    web_app.router.add_get("/info/{mid}/{name}", info_handler)
    web_app.router.add_get("/lite/{mid}/{name}", lite_handler)


async def _inject(client):
    if BIN_HASH:
        try:
            await client.storage.update_peers([(BIN_CHANNEL, BIN_HASH, "channel", None, None)])
        except Exception as e:
            print(f"[filelink] hash inject una na: {e}")
    await client.get_chat(BIN_CHANNEL)


async def prepare(app):
    """Call after app.start(): make Pyrogram resolve the storage channel + build the fast streamer."""
    global STREAMER
    if not BIN_CHANNEL:
        return
    try:
        await _inject(app)
    except Exception as e:
        print(f"[filelink] BIN_CHANNEL resolve una na: {e}")
    STREAMER = streamer.Streamer(app, BIN_CHANNEL)

    # Optional helper bots: each has its own Telegram flood budget, so downloads scale further.
    # Every helper bot must be an ADMIN of BIN_CHANNEL too.
    for i, tok in enumerate(EXTRA_TOKENS, 1):
        try:
            c = Client(f"helper{i}", api_id=int(os.environ["API_ID"]), api_hash=os.environ["API_HASH"],
                       bot_token=tok, in_memory=True, no_updates=True)
            await c.start()
            await _inject(c)
            STREAMER.add_client(c, f"helper{i}")
            print(f"[filelink] helper bot {i} ready")
        except Exception as e:
            print(f"[filelink] helper bot {i} skipped: {e!r}")
