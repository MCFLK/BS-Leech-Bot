"""
Fast file streaming from Telegram for Pyrogram 2.x.

Why this exists
---------------
Pyrogram's built-in `stream_media()` / `get_file()`:
  * opens a brand-new MTProto session (plus an auth-key handshake for foreign
    DCs) on EVERY call -> every HTTP Range request pays that cost;
  * requests one 1 MB chunk at a time, so speed = 1 MB / round-trip time;
  * is guarded by a semaphore of size 1, so two viewers/downloads queue up.

This module instead keeps long-lived media sessions per DC (several per DC),
keeps a window of GetFile requests in flight, and yields chunks in order.
The window is adaptive: it grows only while the network to Telegram is the
bottleneck, and stays small when the *client* (e.g. a slow phone) is the
bottleneck, so slow clients don't eat RAM.
"""
import asyncio
import os
import time
from collections import OrderedDict, deque

from pyrogram import raw
from pyrogram.errors import FileReferenceExpired, FloodWait, RPCError
from pyrogram.file_id import FileId
from pyrogram.session import Auth, Session

CHUNK = 1024 * 1024  # Telegram's maximum GetFile limit
PER_DC = max(1, int(os.environ.get("PER_DC_SESSIONS", "4")))
MAX_INFLIGHT = max(1, int(os.environ.get("MAX_INFLIGHT", "64")))
META_CACHE = 512
# Shared chunk cache: when many viewers watch the same film, each 1 MB chunk is fetched from Telegram ONCE.
CACHE_MB = int(os.environ.get("CHUNK_CACHE_MB", "128"))
# RAM budget for in-flight chunks across ALL streams; the per-stream window shrinks as viewers are added.
STREAM_MEM_MB = int(os.environ.get("STREAM_MEM_MB", "160"))

_inflight = asyncio.Semaphore(MAX_INFLIGHT)


def get_media(msg):
    if not msg or getattr(msg, "empty", False):
        return None
    return (msg.document or msg.video or msg.audio or msg.animation
            or msg.voice or msg.video_note)


# ───────────────────────── shared chunk cache ─────────────────────────
class ChunkCache:
    """LRU of 1 MB chunks + single-flight: concurrent requests for the same chunk share ONE Telegram fetch."""

    def __init__(self, max_bytes):
        self.max, self.size = max_bytes, 0
        self.d = OrderedDict()
        self.pending = {}
        self.hits = self.misses = self.joined = 0

    def _put(self, key, data):
        if self.max <= 0 or key in self.d:
            return
        self.d[key] = data
        self.size += len(data)
        while self.size > self.max and self.d:
            _, old = self.d.popitem(last=False)
            self.size -= len(old)

    async def get(self, key, loader):
        v = self.d.get(key)
        if v is not None:
            self.d.move_to_end(key)
            self.hits += 1
            return v
        fut = self.pending.get(key)
        if fut is None:
            self.misses += 1

            async def run():
                try:
                    data = await loader()
                    self._put(key, data)
                    return data
                finally:
                    self.pending.pop(key, None)
            fut = self.pending[key] = asyncio.ensure_future(run())
        else:
            self.joined += 1
        # shield: one viewer disconnecting must not cancel the fetch other viewers are waiting on
        return await asyncio.shield(fut)

    def stats(self):
        total = self.hits + self.misses + self.joined
        saved = self.hits + self.joined
        return {"mb": self.size // (1024 * 1024), "hit_pct": round(100 * saved / total) if total else 0}


CACHE = ChunkCache(CACHE_MB * 1024 * 1024)


# ───────────────────────── per-file metadata ─────────────────────────
class Meta:
    """Everything needed to fetch + describe one file through one worker."""

    def __init__(self, worker, chat_id, mid):
        self.worker, self.chat_id, self.mid = worker, chat_id, mid
        self.dc = self.loc = self.size = self.name = self.mime = None
        self.loaded = 0.0
        self._lock = asyncio.Lock()

    async def refresh(self, force=False):
        async with self._lock:
            # several chunk-fetches can hit an expired reference at once; only one refreshes
            if not force and time.time() - self.loaded < 2:
                return
            msg = await self.worker.client.get_messages(self.chat_id, self.mid)
            media = get_media(msg)
            if not media:
                raise FileNotFoundError(f"no media in message {self.mid}")
            fid = FileId.decode(media.file_id)
            self.dc = fid.dc_id
            self.loc = raw.types.InputDocumentFileLocation(
                id=fid.media_id, access_hash=fid.access_hash,
                file_reference=fid.file_reference, thumb_size=fid.thumbnail_size)
            self.size = int(media.file_size or 0)
            self.name = getattr(media, "file_name", None) or f"file_{self.mid}"
            self.mime = getattr(media, "mime_type", None)
            self.loaded = time.time()


# ───────────────────────── one Telegram client ─────────────────────────
class Worker:
    """Wraps one logged-in Pyrogram client with a pool of media sessions."""

    def __init__(self, client, label="main"):
        self.client, self.label = client, label
        self.active = 0                  # streams currently served (for load balancing)
        self._sessions = {}              # dc -> [Session]
        self._auth = {}                  # dc -> auth_key (shared by all sessions of that dc)
        self._locks = {}
        self._rr = {}

    async def _auth_key(self, dc):
        c = self.client
        test = await c.storage.test_mode()
        if dc == await c.storage.dc_id():
            return await c.storage.auth_key(), test, False
        if dc not in self._auth:
            self._auth[dc] = await Auth(c, dc, test).create()
            return self._auth[dc], test, True      # needs ExportAuthorization -> Import
        return self._auth[dc], test, False

    async def _new_session(self, dc):
        key, test, need_import = await self._auth_key(dc)
        s = Session(self.client, dc, key, test, is_media=True)
        await s.start()
        if need_import:
            exp = await self.client.invoke(raw.functions.auth.ExportAuthorization(dc_id=dc))
            await s.invoke(raw.functions.auth.ImportAuthorization(id=exp.id, bytes=exp.bytes))
        return s

    async def session(self, dc):
        lock = self._locks.setdefault(dc, asyncio.Lock())
        lst = self._sessions.setdefault(dc, [])
        if len(lst) < PER_DC:
            async with lock:
                if len(lst) < PER_DC:
                    if not lst:
                        # first one alone: it performs the one-time auth import
                        lst.append(await self._new_session(dc))
                    missing = PER_DC - len(lst)
                    if missing:
                        res = await asyncio.gather(
                            *[self._new_session(dc) for _ in range(missing)],
                            return_exceptions=True)
                        lst.extend(s for s in res if isinstance(s, Session))
        if not lst:
            raise ConnectionError(f"no media session for DC{dc}")
        i = self._rr.get(dc, 0)
        self._rr[dc] = i + 1
        return lst[i % len(lst)]

    async def drop(self, dc, s):
        lst = self._sessions.get(dc, [])
        if s in lst:
            lst.remove(s)
        try:
            await asyncio.wait_for(s.stop(), 5)
        except Exception:
            pass

    async def fetch(self, meta, offset):
        """One 1 MB chunk (shorter at EOF). Retries, rebuilds dead sessions."""
        last = None
        for attempt in range(5):
            try:
                s = await self.session(meta.dc)
            except Exception as e:
                last = e
                await asyncio.sleep(0.3 * (attempt + 1))
                continue
            try:
                async with _inflight:
                    r = await s.invoke(
                        raw.functions.upload.GetFile(location=meta.loc, offset=offset, limit=CHUNK),
                        sleep_threshold=30)
            except FileReferenceExpired as e:
                last = e
                await meta.refresh(force=True)
                continue
            except FloodWait as e:
                last = e
                if e.value > 20:
                    raise
                await asyncio.sleep(e.value)
                continue
            except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError) as e:
                last = e
                await self.drop(meta.dc, s)
                continue
            except RPCError as e:
                # stale auth / dead session -> rebuild once, anything else is real
                if getattr(e, "ID", "") in ("AUTH_BYTES_INVALID", "AUTH_KEY_UNREGISTERED",
                                            "CONNECTION_NOT_INITED"):
                    last = e
                    self._auth.pop(meta.dc, None)
                    await self.drop(meta.dc, s)
                    continue
                raise
            if isinstance(r, raw.types.upload.File):
                return r.bytes
            raise RuntimeError("Telegram answered with a CDN redirect (not supported)")
        raise last or RuntimeError("GetFile failed")


# ───────────────────────── the ordered pipeline ─────────────────────────
async def iter_range(fetch, start, end, max_window, window0=3):
    """
    Yield bytes [start, end] (inclusive) of a file, in order.
    `fetch(offset) -> bytes` returns one aligned CHUNK (shorter at EOF).
    Keeps up to `window` fetches in flight; the window grows only while we have
    to wait on Telegram (network-bound) and never exceeds `max_window`.
    """
    first, last = start // CHUNK, end // CHUNK
    window = max(1, min(window0, max_window))
    nxt = first
    pending = deque()
    try:
        while True:
            while nxt <= last and len(pending) < window:
                pending.append((nxt, asyncio.ensure_future(fetch(nxt * CHUNK))))
                nxt += 1
            if not pending:
                return
            i, task = pending.popleft()
            if not task.done() and window < max_window:
                window += 1          # Telegram side is the bottleneck -> go wider
            data = await task
            a = max(start - i * CHUNK, 0)
            b = min(end - i * CHUNK + 1, len(data))
            if b > a:
                yield data[a:b] if (a or b < len(data)) else data
            if len(data) < CHUNK:    # EOF reached early
                return
    finally:
        for _, t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*[t for _, t in pending], return_exceptions=True)


# ───────────────────────── public facade ─────────────────────────
class Streamer:
    def __init__(self, main_client, chat_id):
        self.chat_id = chat_id
        self.workers = [Worker(main_client, "main")]
        self._meta = OrderedDict()
        self._meta_locks = {}

    def add_client(self, client, label):
        self.workers.append(Worker(client, label))

    def pick(self):
        return min(self.workers, key=lambda w: w.active)

    async def meta(self, worker, mid):
        key = (id(worker), mid)
        m = self._meta.get(key)
        if m:
            self._meta.move_to_end(key)
            return m
        lock = self._meta_locks.setdefault(key, asyncio.Lock())
        async with lock:
            m = self._meta.get(key)
            if not m:
                m = Meta(worker, self.chat_id, mid)
                await m.refresh(force=True)
                self._meta[key] = m
                while len(self._meta) > META_CACHE:
                    self._meta.popitem(last=False)
        self._meta_locks.pop(key, None)
        return m

    def active_streams(self):
        return sum(w.active for w in self.workers)

    async def stream(self, worker, meta, start, end, max_window):
        worker.active += 1
        try:
            # more viewers -> smaller per-stream window, so 50-60 streams never exhaust RAM
            cap = max(2, min(max_window, STREAM_MEM_MB // max(1, self.active_streams())))
            fetch = lambda off: CACHE.get((meta.mid, off // CHUNK), lambda: worker.fetch(meta, off))
            async for chunk in iter_range(fetch, start, end, cap):
                yield chunk
        finally:
            worker.active -= 1
