"""
Just-in-time fragmented-MP4 (CMAF) packager: turns the sample tables of a plain MP4 into an
HLS VOD playlist + init segment + media segments. Segments are cut on video keyframes, audio is
partitioned by time so there are no gaps/overlaps, and nothing is re-encoded.
"""
import bisect
import math
import struct

from mp4index import Unsupported


def box(t, *parts):
    p = b"".join(parts)
    return struct.pack(">I4s", 8 + len(p), t) + p


def fullbox(t, ver, flags, *parts):
    return box(t, struct.pack(">I", (ver << 24) | flags), *parts)


def _mvhd(next_id):
    return fullbox(b"mvhd", 0, 0, struct.pack(">IIII", 0, 0, 1000, 0), struct.pack(">IH", 0x10000, 0x100),
                   b"\0" * 10, struct.pack(">9i", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000),
                   b"\0" * 24, struct.pack(">I", next_id))


def _trak(t):
    video = t.handler == b"vide"
    mh = (fullbox(b"vmhd", 0, 1, b"\0" * 8) if video else fullbox(b"smhd", 0, 0, b"\0" * 4))
    dinf = box(b"dinf", fullbox(b"dref", 0, 0, struct.pack(">I", 1), fullbox(b"url ", 0, 1)))
    empty = [fullbox(b"stts", 0, 0, struct.pack(">I", 0)), fullbox(b"stsc", 0, 0, struct.pack(">I", 0)),
             fullbox(b"stsz", 0, 0, struct.pack(">II", 0, 0)), fullbox(b"stco", 0, 0, struct.pack(">I", 0))]
    stbl = box(b"stbl", t.stsd_raw, *empty)
    return box(b"trak", bytes(t.tkhd_raw),
               box(b"mdia", bytes(t.mdhd_raw), t.hdlr_raw, box(b"minf", mh, dinf, stbl)))


def _trex(t):
    return fullbox(b"trex", 0, 0, struct.pack(">IIIII", t.track_id, 1, 0, 0, 0))


SYNC, NONSYNC = 0x02000000, 0x01010000


class Package:
    def __init__(self, movie, targets):
        from mp4index import plan
        self.m = movie
        self.tracks = movie.tracks
        self.segs = plan(movie, targets)
        self.sizes = None

    # ---------- playlist / init ----------
    def seg_seconds(self, i):
        v = self.m.video
        a, b = self.segs[i]
        return (v.dts[b] - v.dts[a]) / v.ts

    def playlist(self, suffix):
        durs = [self.seg_seconds(i) for i in range(len(self.segs))]
        out = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{max(1, math.ceil(max(durs)))}",
               "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-INDEPENDENT-SEGMENTS",
               f'#EXT-X-MAP:URI="init.mp4{suffix}"']
        for i, d in enumerate(durs):
            out += [f"#EXTINF:{d:.5f},", f"seg{i}.m4s{suffix}"]
        out.append("#EXT-X-ENDLIST")
        return "\n".join(out) + "\n"

    def init_segment(self):
        ftyp = box(b"ftyp", b"iso5", struct.pack(">I", 512), b"iso5iso6mp41avc1")
        moov = box(b"moov", _mvhd(max(t.track_id for t in self.tracks) + 1),
                   *[_trak(t) for t in self.tracks], box(b"mvex", *[_trex(t) for t in self.tracks]))
        return ftyp + moov

    # ---------- media segments ----------
    def _ranges(self, i):
        """sample index range per track for segment i: [(track, first, end_exclusive)]"""
        v = self.m.video
        a, b = self.segs[i]
        out = [(v, a, b)]
        au = self.m.audio
        if au:
            def cut(vi):                       # video boundary -> first audio sample at/after it
                if vi >= v.n:
                    return au.n
                t = (v.dts[vi] + v.shift) / v.ts            # seconds on the shared timeline
                return bisect.bisect_left(au.dts, t * au.ts - au.shift, 0, au.n)
            out.append((au, 0 if i == 0 else cut(a), cut(b)))
        return out

    def segment(self, i):
        """-> (head_bytes, [(file_start, file_end_exclusive)...] slices in mdat order, total_length)"""
        runs = []                              # (file_off, length, track_index, i0, i1)
        for ti, (t, a, b) in enumerate(self._ranges(i)):
            s = a
            while s < b:
                e = s + 1
                while e < b and t.off[e] == t.off[e - 1] + t.size[e - 1]:
                    e += 1
                runs.append((t.off[s], t.off[e - 1] + t.size[e - 1] - t.off[s], ti, s, e))
                s = e
        if not runs:
            raise Unsupported("empty segment")
        for ti in range(len(self.tracks)):     # offsets must grow with decode order, else our trun order breaks
            mine = [r for r in runs if r[2] == ti]
            if any(mine[k][0] >= mine[k + 1][0] for k in range(len(mine) - 1)):
                raise Unsupported("samples are not stored in decode order")
        runs.sort()
        pos, mdat_pos = 0, {}
        for r in runs:
            mdat_pos[(r[2], r[3])] = pos
            pos += r[1]
        mdat_len = pos

        def build_moof(base):
            trafs = []
            for ti, (t, a, b) in enumerate(self._ranges(i)):
                if b <= a:
                    continue
                tfhd = fullbox(b"tfhd", 0, 0x020000, struct.pack(">I", t.track_id))
                tfdt = fullbox(b"tfdt", 1, 0, struct.pack(">Q", t.dts[a] + t.shift))
                truns = []
                for r in sorted(x for x in runs if x[2] == ti):
                    _, _, _, s, e = r
                    rows = []
                    for k in range(s, e):
                        dur = (t.dts[k + 1] - t.dts[k]) if k + 1 < t.n else (t.last_dur or (t.dts[k] - t.dts[k - 1] if k else 0))
                        sync = (ti == 1) or self._is_sync(t, k)
                        rows.append(struct.pack(">IIIi", dur, t.size[k], SYNC if sync else NONSYNC, t.cts[k]))
                    truns.append(fullbox(b"trun", 1, 0x000F01,
                                         struct.pack(">I", e - s), struct.pack(">i", base + 8 + mdat_pos[(ti, s)]),
                                         b"".join(rows)))
                trafs.append(box(b"traf", tfhd, tfdt, *truns))
            return box(b"moof", fullbox(b"mfhd", 0, 0, struct.pack(">I", i + 1)), *trafs)

        size0 = len(build_moof(0))
        moof = build_moof(size0)
        assert len(moof) == size0
        head = moof + struct.pack(">I4s", 8 + mdat_len, b"mdat")
        return head, [(r[0], r[0] + r[1]) for r in runs], len(head) + mdat_len

    @staticmethod
    def _is_sync(t, k):
        s = t.sync
        if s is None:
            return True
        if not hasattr(t, "_syncset"):
            t._syncset = set(s)
        return k in t._syncset
