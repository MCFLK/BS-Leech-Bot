"""
Smart filename metadata parser & multi-strategy file matcher ("File AI").

Parses raw Telegram release filenames like:
  Spider.Man.Brand.New.Day.2026.1080p.10bit.AMZN.WEBRip.English.DDP5.1.x265.HEVC.ESub.iP00L.mkv
into structured filterable attributes (resolution, encoding, quality_type, encoder,
audio, language, year, season, episode, clean_title), and matches EVERY indexed file
in MongoDB for a given TMDB movie or TV series title.

Optional AI disambiguation:
  Set GEMINI_API_KEY (recommended) or ANTHROPIC_API_KEY to let an LLM refine hard
  or misspelled / multi-language candidate lists. Without any AI key, the local
  multi-strategy fuzzy + token engine still runs automatically.
"""
import os
import re
import json
import difflib
import aiohttp

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5")

_EXT_RE = re.compile(r"\.(mkv|mp4|avi|mov|m4v|webm|ts|wmv|flv|mpg|mpeg)$", re.I)
_SEP_RE = re.compile(r"[._\-\[\]\(\)\{\}:;,!'\"/\\+|]+")
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_SE_RE = re.compile(r"\bs(\d{1,2})(?:e(\d{1,3}))?\b", re.I)
_EP_ONLY_RE = re.compile(r"\b(?:ep|episode)\s*(\d{1,3})\b", re.I)
_SEASON_WORD_RE = re.compile(r"\bseason\s*(\d{1,2})\b", re.I)
_RES_RE = re.compile(r"\b(2160p|4k|uhd|1080p|720p|576p|480p|360p|240p)\b", re.I)
_CUT_RE = re.compile(
    r"\b(?:19|20)\d{2}\b|\b(?:2160|1080|720|576|480|360|240)p\b|\b4k\b|\buhd\b|"
    r"\bs\d{1,2}(?:e\d{1,3})?\b|\bseason\s*\d{1,2}\b|\b(?:web[\s.\-]?dl|webrip|bluray|bdrip|"
    r"brrip|hdrip|dvdrip|hdtv|hdcam|camrip|predvd|remux|hq\s*hdrip)\b|"
    r"\b(?:x265|x264|h\.?265|h\.?264|hevc|av1|10bit|8bit|aac|ddp|atmos|eac3|ac3|dts)\b",
    re.I,
)

_QUALITY_PATTERNS = [
    ("WEB-DL", re.compile(r"\bweb[\s.\-]?dl\b", re.I)),
    ("WEBRip", re.compile(r"\bweb[\s.\-]?rip\b", re.I)),
    ("BluRay", re.compile(r"\b(?:blu[\s.\-]?ray|bd[\s.\-]?remux)\b", re.I)),
    ("Remux", re.compile(r"\bremux\b", re.I)),
    ("HDRip", re.compile(r"\b(?:hq\s*)?hd[\s.\-]?rip\b", re.I)),
    ("BDRip", re.compile(r"\b(?:bd|br)[\s.\-]?rip\b", re.I)),
    ("DVDRip", re.compile(r"\bdvd[\s.\-]?rip\b", re.I)),
    ("HDTV", re.compile(r"\bhdtv\b", re.I)),
    ("HDCAM", re.compile(r"\b(?:hd[\s.\-]?cam|cam[\s.\-]?rip|ts|hdts|telesync)\b", re.I)),
    ("PreDVD", re.compile(r"\b(?:pre[\s.\-]?dvd|dvdscr)\b", re.I)),
]

_LANGUAGES = [
    ("Dual Audio", re.compile(r"\bdual[\s.\-]?au(?:d(?:io)?)?\b", re.I)),
    ("Multi Audio", re.compile(r"\bmulti[\s.\-]?au(?:d(?:io)?)?\b", re.I)),
    ("English", re.compile(r"\b(?:english|eng)\b", re.I)),
    ("Malayalam", re.compile(r"\b(?:malayalam|mal)\b", re.I)),
    ("Tamil", re.compile(r"\b(?:tamil|tam)\b", re.I)),
    ("Hindi", re.compile(r"\b(?:hindi|hin)\b", re.I)),
    ("Telugu", re.compile(r"\b(?:telugu|tel)\b", re.I)),
    ("Kannada", re.compile(r"\b(?:kannada|kan)\b", re.I)),
    ("Sinhala", re.compile(r"\b(?:sinhala|sin)\b", re.I)),
    ("Korean", re.compile(r"\b(?:korean|kor)\b", re.I)),
    ("Japanese", re.compile(r"\b(?:japanese|jpn)\b", re.I)),
    ("Spanish", re.compile(r"\b(?:spanish|spa)\b", re.I)),
    ("French", re.compile(r"\b(?:french|fre|fra)\b", re.I)),
]

_KNOWN_ENCODERS = [
    "PSA", "KyoGo", "YTS", "YIFY", "Pahe", "GalaxyRG", "iP00L", "RARBG", "NTb",
    "FLUX", "QxR", "Vyndros", "ETRG", "EVO", "SPARKS", "Tigole", "MeGusta",
    "BONE", "CMRG", "NTG", "SYNCOPY", "MZABI", "RMTeam", "Joy", "HEVCBay",
    "CineVood", "Bolly4u", "1TamilMV", "TamilBlasters", "KMR", "Hon3y", "DDH",
]
_ENCODER_MAP = {e.lower(): e for e in _KNOWN_ENCODERS}

_STOP_WORDS = {"the", "a", "an", "of", "and", "in", "on", "to", "for", "at", "by", "with"}


def normalize_text(s: str) -> str:
    s = _EXT_RE.sub("", (s or "").lower())
    s = s.replace("&", " and ")
    s = _SEP_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def collapse_text(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def parse_file_meta(name: str, caption: str = "") -> dict:
    """Extract clean title, year, resolution, encoding, quality type, encoder, audio & language."""
    raw = _EXT_RE.sub("", name or "")
    spaced = _SEP_RE.sub(" ", raw)
    spaced = re.sub(r"\s+", " ", spaced).strip()

    # Year (prefer last plausible year outside leading numbers like "2001")
    years = _YEAR_RE.findall(spaced)
    year = ""
    if years:
        for y in years:
            idx = spaced.find(y)
            if idx > 0 or len(years) == 1:
                year = y
                break
        if not year:
            year = years[-1]

    # Season / episode
    season = episode = None
    is_series = False
    sm = _SE_RE.search(spaced)
    if sm:
        season = int(sm.group(1))
        episode = int(sm.group(2)) if sm.group(2) else None
        is_series = True
    else:
        sw = _SEASON_WORD_RE.search(spaced)
        if sw:
            season = int(sw.group(1))
            is_series = True
        epm = _EP_ONLY_RE.search(spaced)
        if epm:
            episode = int(epm.group(1))
            is_series = True

    # Resolution
    resolution = "Unknown"
    rm = _RES_RE.search(spaced)
    if rm:
        r = rm.group(1).lower()
        if r in ("2160p", "4k", "uhd"):
            resolution = "2160p"
        else:
            resolution = r

    # Encoding
    has_10bit = bool(re.search(r"\b10[\s.\-]?bit\b", spaced, re.I))
    if re.search(r"\b(?:x265|h\.?265|hevc)\b", spaced, re.I):
        encoding = "x265 / HEVC" + (" (10bit)" if has_10bit else "")
    elif re.search(r"\b(?:x264|h\.?264|avc)\b", spaced, re.I):
        encoding = "x264 / H.264" + (" (10bit)" if has_10bit else "")
    elif re.search(r"\bav1\b", spaced, re.I):
        encoding = "AV1"
    elif re.search(r"\bxvid\b", spaced, re.I):
        encoding = "XviD"
    elif has_10bit:
        encoding = "10bit"
    else:
        encoding = "Standard"

    # Quality type
    quality_type = "Other"
    for label, pat in _QUALITY_PATTERNS:
        if pat.search(raw) or pat.search(spaced):
            quality_type = label
            break

    # Audio
    audio_parts = []
    if re.search(r"\batmos\b", spaced, re.I):
        audio_parts.append("Atmos")
    elif re.search(r"\bddp\s*5\.?\s*1\b|\beac3\b", spaced, re.I):
        audio_parts.append("DDP5.1")
    elif re.search(r"\bddp\s*2\.?\s*0\b", spaced, re.I):
        audio_parts.append("DDP2.0")
    elif re.search(r"\bdts\b", spaced, re.I):
        audio_parts.append("DTS")
    elif re.search(r"\baac\b", spaced, re.I):
        audio_parts.append("AAC")
    elif re.search(r"\bac3\b", spaced, re.I):
        audio_parts.append("AC3")
    if re.search(r"\b6ch\b", spaced, re.I) and "5.1" not in " ".join(audio_parts):
        audio_parts.append("6CH")
    audio = " ".join(audio_parts)

    # Language
    langs = [label for label, pat in _LANGUAGES if pat.search(spaced)]
    language = langs[0] if langs else ""

    # Encoder / release group
    encoder = "Other"
    for tok in re.split(r"[\s.\-_\[\]\(\)]+", raw):
        low = tok.lower()
        if low in _ENCODER_MAP:
            encoder = _ENCODER_MAP[low]
            break
    if encoder == "Other":
        # Common trailing "-GROUP" pattern before extension
        gm = re.search(r"-([A-Za-z0-9]{2,14})$", raw)
        if gm and gm.group(1).lower() not in ("dl", "rip", "hd", "264", "265", "aac", "esub", "10bit"):
            encoder = gm.group(1)

    # Clean title
    cut = _CUT_RE.search(spaced)
    head = spaced[:cut.start()].strip() if cut and cut.start() >= 2 else spaced
    clean_title = re.sub(r"\s+", " ", head).strip().lower() or spaced.lower()

    # Subtitles flag
    has_sub = bool(re.search(r"\b(?:esub|esubs|msub|sub|subs|subtitle|subtitled)\b", spaced, re.I))

    return {
        "clean_title": clean_title,
        "year": year,
        "resolution": resolution,
        "encoding": encoding,
        "quality_type": quality_type,
        "encoder": encoder,
        "audio": audio,
        "language": language,
        "season": season,
        "episode": episode,
        "is_series": is_series,
        "has_sub": has_sub,
    }


def build_title_variants(title: str, original_title: str = "", alt_titles=None):
    raw_list = [title, original_title] + list(alt_titles or [])
    seen, out = set(), []
    for item in raw_list:
        if not item:
            continue
        n = normalize_text(item)
        if n and n not in seen:
            seen.add(n)
            out.append(n)
        # Split before ":" subtitle for broader franchise matches? No — add without trailing edition tags
        no_paren = normalize_text(re.sub(r"\(.*?\)", "", item))
        if no_paren and no_paren not in seen:
            seen.add(no_paren)
            out.append(no_paren)
    return out


def _significant_tokens(norm_title: str):
    toks = [t for t in norm_title.split() if len(t) >= 2 and t not in _STOP_WORDS]
    return toks or norm_title.split()


_SEQUEL_NUM_RE = re.compile(r"^(?:[2-9]|1\d|ii|iii|iv|v|vi|part)$")


def score_match(file_doc: dict, variants: list, target_year: str = "") -> float:
    """Return 0..1 similarity score between an indexed file and target TMDB title variants."""
    f_raw = file_doc.get("title") or normalize_text(file_doc.get("name", ""))
    f_base = file_doc.get("base") or f_raw
    f_clean = normalize_text(file_doc.get("clean_title") or re.sub(r"\b(?:19|20)\d{2}\b", "", f_base))
    f_year = str(file_doc.get("year") or "").strip()
    if not f_year:
        ym = _YEAR_RE.search(f_raw)
        if ym:
            f_year = ym.group(1)

    # Hard year gate: never show a movie from a clearly different year (e.g. 2015 vs 2026)
    target_year = str(target_year or "").strip()
    if target_year and f_year:
        try:
            if abs(int(target_year) - int(f_year)) >= 2:
                return 0.0
        except ValueError:
            pass

    f_clean_tokens = [re.sub(r"[^a-z0-9]", "", t) for t in f_clean.split() if t]
    f_clean_set = set(f_clean_tokens)
    f_compact = collapse_text(f_clean)
    f_raw_compact = collapse_text(f_raw)
    f_nums = {t for t in f_clean_tokens if _SEQUEL_NUM_RE.match(t)}

    best = 0.0
    for v in variants:
        v_tokens = [re.sub(r"[^a-z0-9]", "", t) for t in _significant_tokens(v) if t]
        v_compact = collapse_text(v)
        if not v_compact:
            continue

        # Sequel number guard (e.g. "Iron Man 2" must not match "Iron Man 3")
        v_nums = {t for t in v_tokens if _SEQUEL_NUM_RE.match(t)}
        if v_nums != f_nums and any(n not in f_nums for n in v_nums):
            continue

        # Exact compact match (handles "Spider-Man" == "Spiderman" == "Spider.Man")
        if f_compact == v_compact:
            s = 0.99
        elif (
            len(v_compact) >= 5
            and f_raw_compact.startswith(v_compact)
            and (len(f_compact) <= len(v_compact) + 2 or len(v_tokens) >= 2)
        ):
            s = 0.95
        elif len(v_compact) >= 7 and v_compact in f_raw_compact:
            s = 0.92
        elif len(v_tokens) >= 2:
            # Multi-word titles MUST match almost every significant token — prevents
            # "Avengers: Age of Ultron" matching "Avengers: Doomsday"!
            hits = sum(1 for t in v_tokens if t in f_clean_set or t in f_compact)
            recall = hits / len(v_tokens)
            missing = len(v_tokens) - hits
            if recall >= 0.85 or (len(v_tokens) >= 3 and missing == 0):
                extra = max(0, len(f_clean_tokens) - len(v_tokens))
                s = max(0.0, 0.92 - extra * 0.04)
            elif len(v_tokens) >= 4 and recall >= 0.75:
                s = 0.80
            else:
                s = 0.0
        else:
            # Single-word title (e.g. "Ramayana", "Predators")
            word = v_tokens[0]
            if word in f_clean_set and (f_clean_tokens[:1] == [word] or len(f_clean_tokens) <= 3):
                s = 0.97 if len(f_clean_tokens) == 1 else 0.88
            else:
                s = 0.0

        if s > best:
            best = s

    if best == 0.0:
        return 0.0

    # Year fine-tuning
    if target_year and f_year:
        try:
            diff = abs(int(target_year) - int(f_year))
            if diff == 0:
                best = min(1.0, best + 0.05)
            elif diff == 1:
                best = max(0.0, best - 0.02)
        except ValueError:
            pass
    elif target_year and not f_year and best < 0.92:
        best -= 0.10

    return best


async def _ai_filter_candidates(query: str, target_year: str, candidates: list):
    """Optional LLM refinement using Gemini or Anthropic when configured."""
    if not candidates or (not GEMINI_KEY and not ANTHROPIC_KEY):
        return None
    sample = candidates[:80]
    listing = "\n".join(f"{i}: {c['name']}" for i, c in enumerate(sample))
    prompt = (
        f'Target title: "{query}"' + (f" ({target_year})" if target_year else "") + "\n"
        "Select ONLY the indices from the file list below that belong to this EXACT movie or TV series.\n"
        "STRICT RULES:\n"
        "- Include all resolutions, languages, encoders, and episodes of this exact title.\n"
        "- NEVER include a different movie in the same franchise (e.g. do NOT match Age of Ultron for Doomsday).\n"
        "- NEVER include a release from a clearly different year (diff >= 2 years).\n"
        f"{listing}\n\n"
        "Return ONLY a JSON array of integer indices, e.g. [0, 2, 5]. Return [] if none match."
    )
    try:
        async with aiohttp.ClientSession() as session:
            if GEMINI_KEY:
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{GEMINI_MODEL}:generateContent?key={GEMINI_KEY}"
                )
                async with session.post(
                    url,
                    json={"contents": [{"parts": [{"text": prompt}]}]},
                    timeout=aiohttp.ClientTimeout(total=12),
                ) as r:
                    data = await r.json()
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                )
            else:
                async with session.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01"},
                    json={
                        "model": ANTHROPIC_MODEL,
                        "max_tokens": 300,
                        "messages": [{"role": "user", "content": prompt}],
                    },
                    timeout=aiohttp.ClientTimeout(total=12),
                ) as r:
                    data = await r.json()
                text = "".join(b.get("text", "") for b in data.get("content", []))

            m = re.search(r"\[[\d,\s]*\]", text or "")
            if not m:
                return None
            idxs = json.loads(m.group(0))
            keep = {i for i in idxs if isinstance(i, int) and 0 <= i < len(sample)}
            # Honor explicit [] from AI (all candidates rejected)
            return [sample[i] for i in sorted(keep)] + candidates[80:]
    except Exception:
        return None


def compute_facets(files: list) -> dict:
    """Compute sorted filter dropdown values from matched files."""
    res_order = {"2160p": 0, "1080p": 1, "720p": 2, "576p": 3, "480p": 4, "360p": 5, "240p": 6, "Unknown": 99}
    resolutions = sorted(
        {f.get("resolution") or "Unknown" for f in files if f.get("resolution")},
        key=lambda x: res_order.get(x, 50),
    )
    encodings = sorted({f.get("encoding") for f in files if f.get("encoding")})
    quality_types = sorted({f.get("quality_type") for f in files if f.get("quality_type")})
    encoders = sorted({f.get("encoder") for f in files if f.get("encoder")})
    languages = sorted({f.get("language") for f in files if f.get("language")})
    return {
        "resolutions": resolutions,
        "encodings": encodings,
        "qualityTypes": quality_types,
        "encoders": encoders,
        "languages": languages,
    }


async def match_files(
    db,
    title: str,
    year: str = "",
    original_title: str = "",
    alt_titles=None,
    media_type: str = "",
    tok_fn=None,
    max_results: int = 300,
    use_ai: bool = True,
):
    """Fetch ALL MongoDB files matching a TMDB title using strict year + token + optional AI."""
    variants = build_title_variants(title, original_title, alt_titles)
    if not variants:
        return [], compute_facets([])

    # Build OR query across the most distinctive (longest) tokens from each variant
    or_clauses = []
    seen_toks = set()
    for v in variants:
        toks = sorted(_significant_tokens(v), key=len, reverse=True)
        for t in toks[:2]:
            if len(t) >= 2 and t not in seen_toks:
                seen_toks.add(t)
                or_clauses.append({"title": {"$regex": re.escape(t), "$options": "i"}})
        compact = collapse_text(v)
        if len(compact) >= 5 and compact not in seen_toks:
            seen_toks.add(compact)
            fuzzy_pat = r"[._\-\s]*".join(re.escape(ch) for ch in compact[:12])
            or_clauses.append({"title": {"$regex": fuzzy_pat, "$options": "i"}})

    if not or_clauses:
        return [], compute_facets([])

    cursor = db.files.find({"$or": or_clauses}).limit(1500)
    seen_dedupe = set()
    scored = []
    ambiguous = []

    async for doc in cursor:
        meta = parse_file_meta(doc.get("name", ""))
        merged = {**meta, **doc}
        for k, v in meta.items():
            if merged.get(k) in (None, "", "Unknown") and v not in (None, "", "Unknown"):
                merged[k] = v

        sc = score_match(merged, variants, str(year or ""))
        if sc < 0.78:
            continue

        dedupe_key = (merged.get("title", ""), merged.get("size", 0))
        if dedupe_key in seen_dedupe:
            continue
        seen_dedupe.add(dedupe_key)

        tok = tok_fn(doc) if tok_fn else str(doc.get("_id", ""))
        item = {
            "id": tok,
            "name": doc.get("name", ""),
            "size": int(doc.get("size", 0) or 0),
            "downloads": int(doc.get("downloads", 0) or 0),
            "resolution": merged.get("resolution", "Unknown"),
            "encoding": merged.get("encoding", "Standard"),
            "quality_type": merged.get("quality_type", "Other"),
            "encoder": merged.get("encoder", "Other"),
            "audio": merged.get("audio", ""),
            "language": merged.get("language", ""),
            "season": merged.get("season"),
            "episode": merged.get("episode"),
            "is_series": bool(merged.get("is_series")),
            "has_sub": bool(merged.get("has_sub")),
            "year": merged.get("year", ""),
            "score": round(sc, 3),
        }
        scored.append(item)
        if 0.78 <= sc < 0.90:
            ambiguous.append(item)

    scored.sort(key=lambda x: (-x["score"], -x["downloads"], -x["size"]))

    # Optional AI pass only when ambiguous matches exist
    if use_ai and ambiguous and (GEMINI_KEY or ANTHROPIC_KEY):
        refined = await _ai_filter_candidates(title, str(year or ""), scored)
        if refined is not None:
            scored = refined

    # Final display sort: highest downloads -> resolution rank -> size desc
    res_rank = {"2160p": 4, "1080p": 3, "720p": 2, "480p": 1, "360p": 0}
    scored.sort(key=lambda x: (-round(x["score"], 1), -x["downloads"], -res_rank.get(x["resolution"], -1), -x["size"]))
    result = scored[:max_results]
    return result, compute_facets(result)
