"""
HTTP API + Telegram Mini App server for CineLK WebApp.

Runs inside the existing aiohttp web server in bot.py:
  GET  /app                              -> standalone Telegram Mini App HTML
  GET  /api/config                       -> public config (brand, botUsername, tmdbEnabled, delete timers)
  GET  /api/home                         -> featured + latest movies + latest series + trending
  GET  /api/search?q=...                 -> TMDB multi-search + spell chips + local library matches
  GET  /api/title/{media_type}/{tmdb_id} -> TMDB details + trailer + cast + ALL matched files via file_ai
  GET  /api/files                        -> direct file list with 4-way filtering & pagination
  POST /api/track-click/{tok}            -> increments real download click counter in MongoDB

Env vars (all optional except TMDB_API_KEY for posters/cast/trailers):
  TMDB_API_KEY     v3 API key from themoviedb.org
  TMDB_READ_TOKEN  optional v4 Bearer token (used instead of v3 key if provided)
  BOT_USERNAME     auto-detected from filesearch after app.start()
  BRAND            default CineLK
  WEBAPP_URL       https://your-app.koyeb.app/app
"""
import os
import re
import time
import math
import pathlib
import aiohttp
from aiohttp import web

import file_ai
import filelink
import filesearch

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
TMDB_READ_TOKEN = os.environ.get("TMDB_READ_TOKEN", "").strip()
TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMG = "https://image.tmdb.org/t/p"
BRAND = os.environ.get("BRAND", "CineLK")
UPDATES_URL = os.environ.get("UPDATES_URL", "")
WEB_DIR = pathlib.Path(__file__).parent / "webapp"

_CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
}

_tmdb_cache = {}
_CACHE_TTL = 300


def _tmdb_enabled() -> bool:
    return bool(TMDB_API_KEY or TMDB_READ_TOKEN)


async def _tmdb_get(path: str, params=None):
    if not _tmdb_enabled():
        return None
    params = dict(params or {})
    key = (path, tuple(sorted(params.items())))
    hit = _tmdb_cache.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]

    headers = {"Accept": "application/json"}
    if TMDB_READ_TOKEN:
        headers["Authorization"] = f"Bearer {TMDB_READ_TOKEN}"
    else:
        params["api_key"] = TMDB_API_KEY

    async with aiohttp.ClientSession() as session:
        async with session.get(
            f"{TMDB_BASE}{path}",
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=12),
        ) as r:
            if r.status != 200:
                return None
            data = await r.json()

    if len(_tmdb_cache) > 500:
        _tmdb_cache.clear()
    _tmdb_cache[key] = (time.time(), data)
    return data


def _img(path, size="w500"):
    return f"{TMDB_IMG}/{size}{path}" if path else ""


def _fmt_tmdb_card(item: dict, media_type: str = ""):
    mt = media_type or item.get("media_type") or ("tv" if item.get("first_air_date") else "movie")
    date = item.get("release_date") or item.get("first_air_date") or ""
    return {
        "id": item.get("id"),
        "mediaType": mt,
        "title": item.get("title") or item.get("name") or "",
        "originalTitle": item.get("original_title") or item.get("original_name") or "",
        "year": date[:4] if date else "",
        "poster": _img(item.get("poster_path"), "w500"),
        "backdrop": _img(item.get("backdrop_path"), "w1280"),
        "overview": item.get("overview") or "",
        "rating": round(float(item.get("vote_average") or 0), 1),
        "genreIds": item.get("genre_ids") or [],
    }


def _file_links(tok: str, name: str):
    bot = filesearch.BOT_USERNAME
    deep = f"https://t.me/{bot}?start=f_{tok}" if bot else ""
    out = {"telegramUrl": deep, "watchUrl": "", "downloadUrl": ""}
    if filelink.BASE_URL and str(tok).isdigit():
        L = filelink.links(int(tok), name)
        out["watchUrl"] = L["watch"]
        out["downloadUrl"] = L["dl"]
    return out


async def _json(data, status=200):
    return web.json_response(data, status=status, headers=_CORS)


async def handle_options(_):
    return web.Response(status=204, headers=_CORS)


async def handle_app(_):
    index = WEB_DIR / "index.html"
    if not index.exists():
        return web.Response(status=404, text="webapp/index.html missing")
    return web.Response(
        text=index.read_text(encoding="utf-8"),
        content_type="text/html",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )


async def handle_config(_):
    return await _json({
        "brand": BRAND,
        "botUsername": filesearch.BOT_USERNAME,
        "tmdbEnabled": _tmdb_enabled(),
        "aiEnabled": bool(file_ai.GEMINI_KEY or file_ai.ANTHROPIC_KEY),
        "deleteAfterMin": max(1, round(filesearch.DELETE_AFTER / 60)),
        "resultsDeleteAfterMin": max(1, round(filesearch.RESULTS_DELETE_AFTER / 60)),
        "updatesUrl": UPDATES_URL or next(iter(filesearch.JOIN_URLS.values()), ""),
    })


async def _library_groups(db, is_series=None, limit=18):
    match = {}
    if is_series is True:
        match["is_series"] = True
    elif is_series is False:
        match["$or"] = [{"is_series": False}, {"is_series": {"$exists": False}}]

    cur = db.files.find(match).sort("added", -1).limit(300)
    seen, items = set(), []
    async for d in cur:
        meta = file_ai.parse_file_meta(d.get("name", ""))
        base = d.get("base") or meta["clean_title"]
        if not base or base in seen:
            continue
        seen.add(base)
        items.append({
            "id": filesearch.tok_of_doc(d),
            "title": base.title(),
            "year": d.get("year") or meta["year"],
            "mediaType": "tv" if (d.get("is_series") or meta["is_series"]) else "movie",
            "resolution": d.get("resolution") or meta["resolution"],
            "size": int(d.get("size", 0) or 0),
        })
        if len(items) >= limit:
            break
    return items


async def handle_home(_):
    db = filesearch.DB
    latest_movies = []
    latest_series = []
    top_movies = []
    featured = None

    if _tmdb_enabled():
        tr_movie = await _tmdb_get("/trending/movie/week")
        tr_tv = await _tmdb_get("/trending/tv/week")
        now_m = await _tmdb_get("/movie/now_playing")
        movies_raw = (now_m or {}).get("results") or []
        tv_raw = (tr_tv or {}).get("results") or []
        top_raw = (tr_movie or {}).get("results") or []

        latest_movies = [_fmt_tmdb_card(x, "movie") for x in movies_raw[:16]]
        latest_series = [_fmt_tmdb_card(x, "tv") for x in tv_raw[:16]]
        top_movies = [_fmt_tmdb_card(x, "movie") for x in top_raw[:16]]
        if top_movies:
            featured = top_movies[0]

    # Always include local library snapshot so even without TMDB, browsing works
    library_movies = await _library_groups(db, is_series=False, limit=18) if db is not None else []
    library_series = await _library_groups(db, is_series=True, limit=18) if db is not None else []

    return await _json({
        "tmdbEnabled": _tmdb_enabled(),
        "featured": featured,
        "latestMovies": latest_movies or library_movies,
        "latestSeries": latest_series or library_series,
        "topMovies": top_movies or library_movies,
        "libraryCount": await db.files.count_documents({}) if db is not None else 0,
    })


def _spell_suggestions(q: str):
    out = [q.strip()]
    no_hyphen = re.sub(r"[\-_]+", "", q).strip()
    if no_hyphen.lower() != q.strip().lower():
        out.append(no_hyphen)
    # Try adding space in common compound hero names (e.g. spiderman -> spider-man)
    if re.search(r"spiderman", q, re.I):
        out.append(re.sub(r"spiderman", "Spider-Man", q, flags=re.I))
    if re.search(r"batman", q, re.I) and "bat-man" not in q.lower():
        out.append(re.sub(r"batman", "Batman", q, flags=re.I))
    if re.search(r"superman", q, re.I):
        out.append(re.sub(r"superman", "Superman", q, flags=re.I))
    if re.search(r"ironman", q, re.I):
        out.append(re.sub(r"ironman", "Iron Man", q, flags=re.I))
    seen, res = set(), []
    for x in out:
        if x.lower() not in seen and x:
            seen.add(x.lower())
            res.append(x)
    return res[:4]


async def handle_search(request):
    q = (request.query.get("q") or "").strip()
    if len(q) < 2:
        return await _json({"query": q, "suggestions": [], "results": [], "libraryFiles": []})

    db = filesearch.DB
    suggestions = _spell_suggestions(q)
    results = []

    if _tmdb_enabled():
        data = await _tmdb_get("/search/multi", {"query": q, "include_adult": "false"})
        for item in (data or {}).get("results", []):
            if item.get("media_type") not in ("movie", "tv"):
                continue
            card = _fmt_tmdb_card(item)
            results.append(card)
            if len(results) >= 15:
                break

    # Also return direct library matches
    lib_files = []
    if db is not None:
        matched, _ = await file_ai.match_files(
            db, q, tok_fn=filesearch.tok_of_doc, max_results=30, use_ai=False
        )
        for f in matched:
            lib_files.append({**f, **_file_links(f["id"], f["name"])})

    return await _json({
        "query": q,
        "suggestions": suggestions,
        "results": results,
        "libraryFiles": lib_files,
    })


async def handle_title(request):
    media_type = request.match_info["media_type"]
    tmdb_id = request.match_info["tmdb_id"]
    if media_type not in ("movie", "tv"):
        return await _json({"error": "Invalid media type"}, status=400)
    if not _tmdb_enabled():
        return await _json({"error": "TMDB_API_KEY is not configured"}, status=503)

    append = "credits,videos,alternative_titles" + (",release_dates" if media_type == "movie" else ",content_ratings")
    data = await _tmdb_get(f"/{media_type}/{tmdb_id}", {"append_to_response": append})
    if not data:
        return await _json({"error": "Title not found"}, status=404)

    title = data.get("title") or data.get("name") or ""
    orig = data.get("original_title") or data.get("original_name") or ""
    date = data.get("release_date") or data.get("first_air_date") or ""
    year = date[:4] if date else ""

    # Certification
    cert = ""
    if media_type == "movie":
        for entry in (data.get("release_dates", {}).get("results") or []):
            if entry.get("iso_3166_1") == "US":
                for rd in entry.get("release_dates") or []:
                    if rd.get("certification"):
                        cert = rd["certification"]
                        break
    else:
        for entry in (data.get("content_ratings", {}).get("results") or []):
            if entry.get("iso_3166_1") == "US":
                cert = entry.get("rating") or ""
                break

    # Runtime
    runtime = data.get("runtime")
    if not runtime and data.get("episode_run_time"):
        runtime = data["episode_run_time"][0]
    runtime_str = f"{runtime // 60}h {runtime % 60}m" if runtime else ""

    # Trailer
    trailer_key = ""
    for v in (data.get("videos", {}).get("results") or []):
        if v.get("site") == "YouTube" and v.get("type") == "Trailer":
            trailer_key = v.get("key") or ""
            if v.get("official"):
                break

    # Alternative titles (skip short abbreviations like "S-M", "SM4", or foreign noise)
    alt_raw = data.get("alternative_titles", {})
    raw_entries = alt_raw.get("titles") or alt_raw.get("results") or []
    alt_list = []
    for x in raw_entries:
        t = (x.get("title") or "").strip()
        iso = (x.get("iso_3166_1") or "").upper()
        if not t or iso not in ("US", "GB", "CA", "AU", "IN", ""):
            continue
        if file_ai._is_valid_variant(file_ai.normalize_text(t)):
            alt_list.append(t)

    # Cast
    cast = [
        {
            "id": c.get("id"),
            "name": c.get("name") or "",
            "character": c.get("character") or "",
            "profile": _img(c.get("profile_path"), "w185"),
        }
        for c in (data.get("credits", {}).get("cast") or [])[:16]
    ]

    # Fetch ALL matching Telegram library files via File AI
    db = filesearch.DB
    files, facets = [], {"resolutions": [], "encodings": [], "qualityTypes": [], "encoders": [], "languages": []}
    if db is not None:
        raw_files, facets = await file_ai.match_files(
            db,
            title=title,
            year=year,
            original_title=orig,
            alt_titles=alt_list[:12],
            media_type=media_type,
            tok_fn=filesearch.tok_of_doc,
            max_results=300,
            use_ai=True,
        )
        files = [{**f, **_file_links(f["id"], f["name"])} for f in raw_files]

    return await _json({
        "id": data.get("id"),
        "mediaType": media_type,
        "title": title,
        "originalTitle": orig,
        "year": year,
        "certification": cert,
        "genres": [g["name"] for g in (data.get("genres") or [])],
        "runtime": runtime_str,
        "language": (data.get("spoken_languages") or [{}])[0].get("english_name") or (data.get("original_language") or "").upper(),
        "rating": round(float(data.get("vote_average") or 0), 1),
        "overview": data.get("overview") or "",
        "poster": _img(data.get("poster_path"), "w500"),
        "backdrop": _img(data.get("backdrop_path"), "w1280"),
        "trailerKey": trailer_key,
        "cast": cast,
        "files": files,
        "facets": facets,
        "totalFiles": len(files),
    })


async def handle_files(request):
    db = filesearch.DB
    if db is None:
        return await _json({"files": [], "total": 0, "facets": {}})

    q = (request.query.get("q") or "").strip()
    year = (request.query.get("year") or "").strip()
    res = (request.query.get("resolution") or "").strip()
    enc = (request.query.get("encoding") or "").strip()
    qual = (request.query.get("quality") or "").strip()
    grp = (request.query.get("encoder") or "").strip()
    lang = (request.query.get("language") or "").strip()
    page = max(1, int(request.query.get("page") or "1"))
    limit = min(50, max(1, int(request.query.get("limit") or "10")))

    if q:
        all_files, facets = await file_ai.match_files(
            db, q, year=year, tok_fn=filesearch.tok_of_doc, max_results=300, use_ai=False
        )
    else:
        cur = db.files.find({}).sort("added", -1).limit(300)
        all_files = []
        async for d in cur:
            meta = file_ai.parse_file_meta(d.get("name", ""))
            all_files.append({
                "id": filesearch.tok_of_doc(d),
                "name": d.get("name", ""),
                "size": int(d.get("size", 0) or 0),
                "downloads": int(d.get("downloads", 0) or 0),
                "resolution": d.get("resolution") or meta["resolution"],
                "encoding": d.get("encoding") or meta["encoding"],
                "quality_type": d.get("quality_type") or meta["quality_type"],
                "encoder": d.get("encoder") or meta["encoder"],
                "audio": d.get("audio") or meta["audio"],
                "language": d.get("language") or meta["language"],
                "season": d.get("season") or meta["season"],
                "episode": d.get("episode") or meta["episode"],
                "is_series": bool(d.get("is_series") or meta["is_series"]),
                "year": d.get("year") or meta["year"],
            })
        facets = file_ai.compute_facets(all_files)

    filtered = [
        f for f in all_files
        if (not res or f.get("resolution") == res)
        and (not enc or f.get("encoding") == enc)
        and (not qual or f.get("quality_type") == qual)
        and (not grp or f.get("encoder") == grp)
        and (not lang or f.get("language") == lang)
    ]
    total = len(filtered)
    pages = max(1, math.ceil(total / limit))
    start = (page - 1) * limit
    chunk = [{**f, **_file_links(f["id"], f["name"])} for f in filtered[start:start + limit]]

    return await _json({
        "files": chunk,
        "total": total,
        "page": page,
        "pages": pages,
        "facets": facets,
    })


async def handle_track_click(request):
    db = filesearch.DB
    tok = request.match_info["tok"]
    ref = filesearch.parse_tok(tok)
    if db is not None and ref:
        await db.files.update_one({"_id": filesearch.key_of(*ref)}, {"$inc": {"downloads": 1}})
    return await _json({"ok": True})


def register(web_app):
    web_app.router.add_get("/app", handle_app)
    web_app.router.add_get("/app/", handle_app)
    web_app.router.add_get("/api/config", handle_config)
    web_app.router.add_get("/api/home", handle_home)
    web_app.router.add_get("/api/search", handle_search)
    web_app.router.add_get("/api/title/{media_type}/{tmdb_id}", handle_title)
    web_app.router.add_get("/api/files", handle_files)
    web_app.router.add_post("/api/track-click/{tok}", handle_track_click)
    web_app.router.add_route("OPTIONS", "/api/{tail:.*}", handle_options)
