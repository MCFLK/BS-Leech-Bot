"""
MP4/MOV sample-table reader. Reads only the `moov` box (KBs-MBs), never the media data.
Gives hlspack everything it needs to cut the file into fMP4 HLS segments with exact
keyframe boundaries - no re-encoding, no ffmpeg.
"""
import struct
from array import array


class Unsupported(Exception):
    pass


MAX_MOOV = 64 * 1024 * 1024


def boxes(buf, a=0, b=None):
    """Yield (type, payload_start, end, box_start) for the boxes in buf[a:b]."""
    b = len(buf) if b is None else b
    while a + 8 <= b:
        sz, typ = struct.unpack_from(">I4s", buf, a)
        hl = 8
        if sz == 1:
            if a + 16 > b:
                return
            sz = struct.unpack_from(">Q", buf, a + 8)[0]
            hl = 16
        elif sz == 0:
            sz = b - a
        if sz < hl or a + sz > b:
            return
        yield typ, a + hl, a + sz, a
        a += sz


def find(buf, a, b, t):
    for typ, x, y, s in boxes(buf, a, b):
        if typ == t:
            return x, y, s
    return None


async def read_moov(read, size):
    """`read(start, end_inclusive) -> bytes`. Walks top-level boxes until it hits moov."""
    pos = 0
    for _ in range(256):
        if pos + 8 > size:
            break
        hdr = await read(pos, min(pos + 15, size - 1))
        if len(hdr) < 8:
            break
        sz, typ = struct.unpack_from(">I4s", hdr, 0)
        hl = 8
        if sz == 1 and len(hdr) >= 16:
            sz = struct.unpack_from(">Q", hdr, 8)[0]
            hl = 16
        elif sz == 0:
            sz = size - pos
        if sz < hl:
            break
        if typ == b"moov":
            if sz - hl > MAX_MOOV:
                raise Unsupported("moov too large")
            return await read(pos + hl, pos + sz - 1)
        pos += sz
    raise Unsupported("no moov box (not an MP4/MOV)")


class Track:
    pass


def _u32s(buf, off, n):
    return struct.unpack_from(f">{n}I", buf, off)


def _edit_offset_seconds(moov, trak_a, trak_b, movie_ts, track_ts):
    """delay - media_time of the first real edit: how far the track's timeline is shifted."""
    edts = find(moov, trak_a, trak_b, b"edts")
    if not edts:
        return 0.0
    elst = find(moov, edts[0], edts[1], b"elst")
    if not elst:
        return 0.0
    a = elst[0]
    ver = moov[a]
    n = struct.unpack_from(">I", moov, a + 4)[0]
    p, delay, mt = a + 8, 0.0, 0.0
    for _ in range(min(n, 8)):
        if ver == 1:
            seg, med = struct.unpack_from(">Qq", moov, p)
            p += 20
        else:
            seg, med = struct.unpack_from(">Ii", moov, p)
            p += 12
        if med == -1:
            delay += seg / movie_ts
        else:
            mt = med / track_ts
            break
    return delay - mt


def _parse_track(moov, a, b, movie_ts):
    mdia = find(moov, a, b, b"mdia")
    if not mdia:
        return None
    hdlr = find(moov, mdia[0], mdia[1], b"hdlr")
    mdhd = find(moov, mdia[0], mdia[1], b"mdhd")
    minf = find(moov, mdia[0], mdia[1], b"minf")
    tkhd = find(moov, a, b, b"tkhd")
    if not (hdlr and mdhd and minf and tkhd):
        return None
    stbl = find(moov, minf[0], minf[1], b"stbl")
    if not stbl:
        return None
    t = Track()
    t.handler = bytes(moov[hdlr[0] + 8:hdlr[0] + 12])
    t.hdlr_raw = bytes(moov[hdlr[2]:hdlr[1]])
    v = moov[mdhd[0]]
    t.mdhd_raw = bytearray(moov[mdhd[2]:mdhd[1]])
    if v == 1:
        t.ts = struct.unpack_from(">I", moov, mdhd[0] + 20)[0]
        t.mdhd_raw[8 + 24:8 + 32] = b"\0" * 8
    else:
        t.ts = struct.unpack_from(">I", moov, mdhd[0] + 12)[0]
        t.mdhd_raw[8 + 16:8 + 20] = b"\0" * 4
    t.tkhd_raw = bytearray(moov[tkhd[2]:tkhd[1]])
    if moov[tkhd[0]] == 1:
        t.track_id = struct.unpack_from(">I", moov, tkhd[0] + 20)[0]
        t.tkhd_raw[8 + 28:8 + 36] = b"\0" * 8
    else:
        t.track_id = struct.unpack_from(">I", moov, tkhd[0] + 12)[0]
        t.tkhd_raw[8 + 20:8 + 24] = b"\0" * 4
    if t.ts <= 0:
        return None
    t.edit = _edit_offset_seconds(moov, a, b, movie_ts, t.ts)

    stsd = find(moov, *stbl[:2], b"stsd")
    stts = find(moov, *stbl[:2], b"stts")
    stsz = find(moov, *stbl[:2], b"stsz")
    stsc = find(moov, *stbl[:2], b"stsc")
    stco = find(moov, *stbl[:2], b"stco")
    co64 = find(moov, *stbl[:2], b"co64")
    if not (stsd and stts and stsz and stsc and (stco or co64)):
        raise Unsupported("incomplete sample tables")
    t.fourcc = bytes(moov[stsd[0] + 12:stsd[0] + 16])
    t.stsd_raw = bytes(moov[stsd[2]:stsd[1]])

    # decode times (+ sentinel at the end)
    n = struct.unpack_from(">I", moov, stts[0] + 4)[0]
    ent = _u32s(moov, stts[0] + 8, 2 * n)
    dts, tt = array("q"), 0
    for c, d in zip(ent[0::2], ent[1::2]):
        if d:
            dts.extend(range(tt, tt + c * d, d))
        else:
            dts.extend([tt] * c)
        tt += c * d
    dts.append(tt)
    t.n = len(dts) - 1
    t.dts = dts
    t.last_dur = ent[-1] if n else 0

    # sizes
    fixed, cnt = struct.unpack_from(">II", moov, stsz[0] + 4)
    if cnt != t.n:
        raise Unsupported("stts/stsz sample count mismatch")
    sizes = array("I", [fixed]) * cnt if fixed else array("I", _u32s(moov, stsz[0] + 12, cnt))

    # file offsets
    if stco:
        nc = struct.unpack_from(">I", moov, stco[0] + 4)[0]
        chunk_off = struct.unpack_from(f">{nc}I", moov, stco[0] + 8)
    else:
        nc = struct.unpack_from(">I", moov, co64[0] + 4)[0]
        chunk_off = struct.unpack_from(f">{nc}Q", moov, co64[0] + 8)
    ns = struct.unpack_from(">I", moov, stsc[0] + 4)[0]
    sc = _u32s(moov, stsc[0] + 8, 3 * ns)
    firsts, spcs = sc[0::3], sc[1::3]
    offs, si = array("Q"), 0
    for k in range(ns):
        last = (firsts[k + 1] - 1) if k + 1 < ns else nc
        for ci in range(firsts[k] - 1, last):
            o = chunk_off[ci]
            for _ in range(spcs[k]):
                if si >= cnt:
                    break
                offs.append(o)
                o += sizes[si]
                si += 1
    if len(offs) != cnt:
        raise Unsupported("chunk table does not cover all samples")
    t.size, t.off = sizes, offs

    # composition offsets
    t.cts = array("i", [0]) * cnt
    ctts = find(moov, *stbl[:2], b"ctts")
    if ctts:
        ver = moov[ctts[0]]
        m = struct.unpack_from(">I", moov, ctts[0] + 4)[0]
        p, i = ctts[0] + 8, 0
        for _ in range(m):
            c, o = struct.unpack_from(">Ii" if ver else ">II", moov, p)
            p += 8
            for j in range(i, min(i + c, cnt)):
                t.cts[j] = o
            i += c

    # sync samples (0-based)
    stss = find(moov, *stbl[:2], b"stss")
    if stss:
        m = struct.unpack_from(">I", moov, stss[0] + 4)[0]
        t.sync = array("I", [k - 1 for k in _u32s(moov, stss[0] + 8, m) if 0 < k <= cnt])
    else:
        t.sync = None
    return t


class Movie:
    pass


def parse(moov):
    mvhd = find(moov, 0, len(moov), b"mvhd")
    if not mvhd:
        raise Unsupported("no mvhd")
    movie_ts = struct.unpack_from(">I", moov, mvhd[0] + (20 if moov[mvhd[0]] == 1 else 12))[0] or 1000
    video = audio = None
    for typ, a, b, _s in boxes(moov):
        if typ != b"trak":
            continue
        t = _parse_track(moov, a, b, movie_ts)
        if not t:
            continue
        if t.handler == b"vide" and video is None:
            video = t
        elif t.handler == b"soun" and audio is None:
            audio = t
    if not video:
        raise Unsupported("no video track")
    if video.fourcc not in (b"avc1", b"avc3"):
        raise Unsupported(f"video codec {video.fourcc!r} is not H.264")
    if audio and audio.fourcc != b"mp4a":
        audio = None                       # unsupported audio: play video-only rather than fail
    if video.sync is None or len(video.sync) == 0 or video.sync[0] != 0:
        raise Unsupported("video does not start on a keyframe")
    tracks = [video] + ([audio] if audio else [])
    g = -min(0.0, *(t.edit for t in tracks))
    for t in tracks:                       # shift every track by >= 0 so tfdt never goes negative
        t.shift = round((t.edit + g) * t.ts)
    m = Movie()
    m.video, m.audio, m.tracks = video, audio, tracks
    m.duration = video.dts[video.n] / video.ts
    return m


def plan(movie, targets):
    """
    Segment boundaries as video sample indices that are keyframes.
    `targets` = desired length (s) of segment 0,1,2.. (last value repeats): a short first
    segment starts playback fast on a slow link; later ones are long (30-60 s).
    Returns [(first_sample, end_sample_exclusive), ...]
    """
    v = movie.video
    bounds = [0]
    for k in v.sync:
        if k == 0:
            continue
        tgt = targets[min(len(bounds) - 1, len(targets) - 1)]
        if (v.dts[k] - v.dts[bounds[-1]]) / v.ts >= tgt:
            bounds.append(k)
    if len(bounds) > 1 and (v.dts[v.n] - v.dts[bounds[-1]]) / v.ts < 1.0:
        bounds.pop()
    bounds.append(v.n)
    return [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]
