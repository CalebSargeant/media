#!/usr/bin/env python3
"""Rule-based Radarr and Sonarr import lists, built from TMDb and IMDb.

Each list in LISTS (JSON) is rebuilt every REFRESH_HOURS and served at /<name>:

  kind movie: [{"id", "imdb_id", "title", "release_year"}], read by a Radarr "Custom Lists"
              import list (RadarrListImport), which takes the TMDb id from "id";
  kind tv:    [{"title", "tvdbId", "tmdbId", "imdbId"}], read by a Sonarr "Custom List"
              (CustomImport), which takes "tvdbId". Found shows without a TVDB id are left out.

A list is the union of
  discover:  one TMDb /discover query, its parameters sent as TMDb names them;
  imdb:      IMDb titles of the list's kind that meet its IMDb rating, votes and year
             rules, with any of `genres` (IMDb's names) when given, found on TMDb by id;
  seedsUrl:  a list in the shape above, served as part of this one as it is, whose
             titles' TMDb recommendations are candidates too;
minus candidates that fail `filter` (seeds never do), sorted by `sort` (rating, votes,
popularity or year, highest first) and capped at `limit` titles beyond the seeds.

Filter keys: genres (any of), excludeGenres, minRating, maxRating, minVotes (TMDb
votes), minYear, maxYear, languages and excludeLanguages (original language),
spokenLanguages (any of), exclude (TMDb ids), excludeKeywords (TMDb keyword ids),
certifications ({country: [allowed]}: at least one of the countries rates the title,
and each one that does rates it as allowed), and minImdbRating, maxImdbRating,
minImdbVotes and excludeImdbGenres (from IMDb's daily datasets; minImdbVotes is
required with them or with imdb, and is at least IMDB_MIN_VOTES).

A list that fails to build keeps serving its last good copy. One not built yet answers
503, which Radarr and Sonarr count as a failed fetch, never as an empty list.

Run with --self-test to check the filters and the list building offline.
"""
import gzip
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TMDB = "https://api.themoviedb.org/3"
TMDB_KEY = os.environ.get("TMDB_API_KEY", "")
IMDB = "https://datasets.imdbws.com"
IMDB_MIN_VOTES = 1000  # titles with fewer votes aren't kept, which keeps memory small
IMDB_TYPES = {"movie": {"movie", "tvMovie", "video"}, "tv": {"tvSeries", "tvMiniSeries"}}
LISTS = json.loads(os.environ.get("LISTS") or "[]")
PORT = int(os.environ.get("PORT", "8080"))
REFRESH_HOURS = float(os.environ.get("REFRESH_HOURS", "24"))
CACHE_DAYS = 7  # details (ids, certifications, keywords) barely change
GAP = 0.05  # seconds between TMDb requests across all threads, well under its rate limit
WORKERS = 8
MAX_PAGES = 500  # discover pages per list (20 titles each), TMDb's own cap
IMDB_KEYS = {"minImdbRating", "maxImdbRating", "minImdbVotes", "excludeImdbGenres"}
FILTER_KEYS = {"genres", "excludeGenres", "minRating", "maxRating", "minVotes", "minYear", "maxYear",
               "languages", "excludeLanguages", "spokenLanguages", "exclude", "excludeKeywords",
               "certifications"} | IMDB_KEYS
SORT_KEYS = {"rating", "votes", "popularity", "year"}
APPEND = {"movie": "release_dates,keywords", "tv": "external_ids,content_ratings,keywords"}

_last = [0.0]
_lock = threading.Lock()
_pool = ThreadPoolExecutor(WORKERS)
_imdb = {}  # IMDb id -> (rating, votes, type, year, genres)
_found = {}  # IMDb id -> TMDb search result, or None
_details = {}
_tvdb = {}
_built = {}  # name -> {"at", "titles", "error"}
_ready = threading.Event()


class NotFound(Exception):
    pass


def get_json(url, timeout=30):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=timeout) as r:
        return json.load(r)


def tmdb(path, **params):
    params = {k: str(v).lower() if isinstance(v, bool) else v for k, v in params.items()}
    url = "%s%s?%s" % (TMDB, path, urllib.parse.urlencode(dict(params, api_key=TMDB_KEY)))
    for attempt in range(4):
        with _lock:
            slot = _last[0] = max(time.monotonic(), _last[0] + GAP)
        time.sleep(max(0.0, slot - time.monotonic()))
        try:
            return get_json(url)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise NotFound(path) from None
            if (e.code != 429 and e.code < 500) or attempt == 3:
                raise RuntimeError("TMDb %s: HTTP %s" % (path, e.code)) from None
            time.sleep(int(e.headers.get("Retry-After") or 0) or 2 ** attempt)
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == 3:
                raise RuntimeError("TMDb %s: %s" % (path, getattr(e, "reason", e))) from None
            time.sleep(2 ** attempt)


def imdb_lines(name):
    with urllib.request.urlopen(f"{IMDB}/{name}.tsv.gz", timeout=600) as r, gzip.open(r, "rt", encoding="utf-8") as f:
        next(f)
        yield from f


def load_imdb():
    rated = {}
    for line in imdb_lines("title.ratings"):
        tid, rating, votes = line.rstrip("\n").split("\t")
        if int(votes) >= IMDB_MIN_VOTES:
            rated[tid] = (float(rating), int(votes))
    out, genre_sets = {}, {}
    for line in imdb_lines("title.basics"):
        tid = line[:line.find("\t")]
        if tid in rated:
            row = line.rstrip("\n").split("\t")
            genres = genre_sets.setdefault(row[8], frozenset(row[8].split(",")) - {"\\N"})
            out[tid] = rated.pop(tid) + (sys.intern(row[1]), int(row[5]) if row[5].isdigit() else 0, genres)
    return out


def imdb_titles(kind, f, genres):
    lo, hi, votes = f.get("minImdbRating", 0), f.get("maxImdbRating", 10), f.get("minImdbVotes", 0)
    first, last = f.get("minYear", 0), f.get("maxYear", 9999)
    return [tid for tid, (rating, n, typ, year, g) in _imdb.items()
            if typ in IMDB_TYPES[kind] and lo <= rating <= hi and n >= votes and first <= year <= last
            and (not genres or g & set(genres))]


def from_imdb(kind, tid):
    if tid not in _found:
        res = tmdb(f"/find/{tid}", external_source="imdb_id")
        _found[tid] = (res.get("movie_results" if kind == "movie" else "tv_results") or [None])[0]
    return _found[tid]


def card(r):
    """The fields filters and sorting read, from a search result or a details payload."""
    date = r.get("release_date") or r.get("first_air_date") or ""
    return {"id": r["id"], "title": r.get("title") or r.get("name") or "",
            "year": int(date[:4]) if date[:4].isdigit() else 0,
            "genres": set(r.get("genre_ids") or [g["id"] for g in r.get("genres") or []]),
            "rating": r.get("vote_average") or 0, "votes": r.get("vote_count") or 0,
            "popularity": r.get("popularity") or 0, "language": r.get("original_language") or "",
            "adult": bool(r.get("adult"))}


def slim(kind, d):
    """A details payload cut down to its card, ids, certifications and keyword ids."""
    out = card(d)
    if kind == "movie":
        certs = {c["iso_3166_1"]: sorted({r["certification"] for r in c.get("release_dates") or [] if r.get("certification")})
                 for c in (d.get("release_dates") or {}).get("results") or []}
        keywords = (d.get("keywords") or {}).get("keywords") or []
        out.update(imdb=d.get("imdb_id") or None, tvdb=None)
    else:
        certs = {c["iso_3166_1"]: [c["rating"]] for c in (d.get("content_ratings") or {}).get("results") or [] if c.get("rating")}
        keywords = (d.get("keywords") or {}).get("results") or []
        ext = d.get("external_ids") or {}
        out.update(imdb=ext.get("imdb_id") or None, tvdb=ext.get("tvdb_id") or None)
    out.update(certs={k: v for k, v in certs.items() if v}, keywords={k["id"] for k in keywords},
               spoken={x["iso_639_1"] for x in d.get("spoken_languages") or []})
    return out


def details(kind, tmdb_id):
    hit = _details.get((kind, tmdb_id))
    if hit and time.time() - hit[0] < CACHE_DAYS * 86400:
        return hit[1]
    try:
        d = slim(kind, tmdb(f"/{kind}/{tmdb_id}", append_to_response=APPEND[kind]))
    except NotFound:
        d = None
    _details[(kind, tmdb_id)] = (time.time(), d)
    return d


def passes(f, it):
    """Whether title `it` meets filter `f`. Before `it` has details (certs, keywords) only
    the card fields are checked; the final check always runs on details."""
    if f.get("genres") and not it["genres"] & set(f["genres"]):
        return False
    if it["genres"] & set(f.get("excludeGenres") or []):
        return False
    if not f.get("minRating", 0) <= it["rating"] <= f.get("maxRating", 10) or it["votes"] < f.get("minVotes", 0):
        return False
    if not f.get("minYear", 0) <= it["year"] <= f.get("maxYear", 9999):
        return False
    if f.get("languages") and it["language"] not in f["languages"]:
        return False
    if it["language"] in (f.get("excludeLanguages") or []):
        return False
    if it["id"] in (f.get("exclude") or []):
        return False
    if "certs" not in it:
        return True
    if it["keywords"] & set(f.get("excludeKeywords") or []):
        return False
    if f.get("spokenLanguages") and not it["spoken"] & set(f["spokenLanguages"]):
        return False
    if IMDB_KEYS & set(f):
        rating, votes, _, _, genres = _imdb.get(it["imdb"]) or (0, 0, "", 0, frozenset())
        if votes < f.get("minImdbVotes", 0) or not f.get("minImdbRating", 0) <= rating <= f.get("maxImdbRating", 10):
            return False
        if genres & set(f.get("excludeImdbGenres") or []):
            return False
    allowed = f.get("certifications")
    if allowed:
        rated = {c: set(it["certs"][c]) for c in allowed if it["certs"].get(c)}
        # str(): YAML reads an unquoted NL 6 or DE 0 as a number
        if not rated or any(certs - set(map(str, allowed[c])) for c, certs in rated.items()):
            return False
    return True


def entry(kind, d):
    if kind == "movie":
        return {"id": d["id"], "imdb_id": d["imdb"], "title": d["title"], "release_year": d["year"]}
    return {"title": d["title"], "tvdbId": d["tvdb"], "tmdbId": d["id"], "imdbId": d["imdb"]}


def seed_tmdb_id(kind, seed):
    if seed.get("tmdbId") or kind == "movie":
        return seed.get("tmdbId") or seed.get("id")
    if seed.get("tvdbId") and seed["tvdbId"] not in _tvdb:
        found = tmdb(f"/find/{seed['tvdbId']}", external_source="tvdb_id").get("tv_results") or []
        _tvdb[seed["tvdbId"]] = found[0]["id"] if found else None
    return _tvdb.get(seed.get("tvdbId"))


def discover(kind, params):
    def page(n):
        return tmdb(f"/discover/{kind}", **dict(params, page=n))
    first = page(1)
    total = first.get("total_pages") or 0
    if total > MAX_PAGES:
        print("  discover capped at %d of %d pages" % (MAX_PAGES, total), file=sys.stderr)
    return [r for res in [first, *_pool.map(page, range(2, min(total, MAX_PAGES) + 1))] for r in res.get("results") or []]


def build(lst):
    kind, f = lst["kind"], lst.get("filter") or {}
    if (IMDB_KEYS & set(f) or "imdb" in lst) and not _imdb:
        raise RuntimeError("no IMDb data loaded")
    seeds = get_json(lst["seedsUrl"]) if lst.get("seedsUrl") else []
    ids = []
    for s in seeds:
        sid = seed_tmdb_id(kind, s)
        if sid:
            ids.append(sid)
        else:
            print("  %s: no TMDb match for seed %s, listed without recommendations" % (lst["name"], s.get("title") or s),
                  file=sys.stderr)
    found = discover(kind, lst["discover"]) if lst.get("discover") is not None else []
    if "imdb" in lst:
        tids = imdb_titles(kind, f, (lst["imdb"] or {}).get("genres"))
        found += [r for r in _pool.map(lambda t: from_imdb(kind, t), tids) if r]
    for sid in dict.fromkeys(ids):
        try:
            found += tmdb(f"/{kind}/{sid}/recommendations").get("results") or []
        except NotFound:
            pass
    out, cands, seen = list(seeds), [], set(ids)
    for c in map(card, found):
        if c["id"] not in seen and not c["adult"] and passes(f, c):
            seen.add(c["id"])
            cands.append(c)
    if lst.get("sort"):
        cands.sort(key=lambda c: c[lst["sort"]], reverse=True)
    if not lst.get("limit"):
        list(_pool.map(lambda c: details(kind, c["id"]), cands))  # fetch in parallel; the loop reads the cache
    added = 0
    for c in cands:
        if lst.get("limit") and added >= lst["limit"]:
            break
        d = details(kind, c["id"])
        if d and not d["adult"] and passes(f, d) and (kind == "movie" or d["tvdb"]):
            out.append(entry(kind, d))
            added += 1
    return out


def problems(lists):
    out, names = [], set()
    for lst in lists:
        name = lst.get("name") or ""
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name) or name in names:
            out.append("list name %r: missing, duplicate or not [a-z0-9_-]" % name)
        names.add(name)
        if lst.get("kind") not in ("movie", "tv"):
            out.append("%s: kind must be movie or tv" % name)
        if lst.get("discover") is None and not lst.get("seedsUrl") and "imdb" not in lst:
            out.append("%s: needs discover, imdb or seedsUrl" % name)
        f = lst.get("filter") or {}
        unknown = set(f) - FILTER_KEYS
        if unknown:
            out.append("%s: unknown filter keys %s" % (name, sorted(unknown)))
        if (IMDB_KEYS & set(f) or "imdb" in lst) and f.get("minImdbVotes", 0) < IMDB_MIN_VOTES:
            out.append("%s: IMDb rules need minImdbVotes of at least %d" % (name, IMDB_MIN_VOTES))
        if lst.get("sort") and lst["sort"] not in SORT_KEYS:
            out.append("%s: sort must be one of %s" % (name, sorted(SORT_KEYS)))
    return out


def build_all():
    global _imdb
    if any(IMDB_KEYS & set(lst.get("filter") or {}) or "imdb" in lst for lst in LISTS):
        try:
            _imdb = load_imdb()
            print("IMDb: %d titles" % len(_imdb), file=sys.stderr)
        except Exception as e:
            print("IMDb: %s, keeping the last copy" % e, file=sys.stderr)
    for lst in LISTS:
        started = time.time()
        try:
            titles = build(lst)
            _built[lst["name"]] = {"at": time.time(), "titles": titles, "error": None}
            print("%s: %d titles in %ds" % (lst["name"], len(titles), time.time() - started), file=sys.stderr)
        except Exception as e:
            _built.setdefault(lst["name"], {"at": None, "titles": None})["error"] = str(e)
            print("%s: build failed, serving the last good copy: %s" % (lst["name"], e), file=sys.stderr)
    _ready.set()


def refresh_forever():
    while True:
        build_all()
        time.sleep(REFRESH_HOURS * 3600)


def route(path):
    path = urllib.parse.urlsplit(path).path.rstrip("/")
    if path == "/healthz":
        return (200, "ok") if _ready.is_set() else (503, "building")
    if path == "":
        index = {}
        for lst in LISTS:
            b = _built.get(lst["name"]) or {}
            built = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(b["at"])) if b.get("at") else None
            index[lst["name"]] = {"kind": lst["kind"], "titles": len(b.get("titles") or []), "built": built,
                                  "error": b.get("error")}
        return 200, index
    name = path[1:]
    if name not in {lst["name"] for lst in LISTS}:
        return 404, "no list %s" % name
    titles = (_built.get(name) or {}).get("titles")
    return (200, titles) if titles is not None else (503, "list not built yet")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        status, body = route(self.path)
        raw = (json.dumps(body, ensure_ascii=False) if not isinstance(body, str) else body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain" if isinstance(body, str) else "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, fmt, *args):
        if not self.path.startswith("/healthz"):
            sys.stderr.write("%s\n" % (fmt % args))


def self_test():
    movie = {"id": 1, "title": "Paddington", "release_date": "2014-11-24", "genre_ids": [10751, 35],
             "vote_average": 7.2, "vote_count": 4000, "original_language": "en"}
    it = card(movie)
    assert it["year"] == 2014 and it["genres"] == {10751, 35} and it["title"] == "Paddington"
    assert passes({}, it)
    assert passes({"genres": [16, 10751]}, it) and not passes({"genres": [16]}, it)
    assert not passes({"excludeGenres": [35]}, it)
    assert passes({"minRating": 7.2, "maxRating": 7.2}, it) and not passes({"minRating": 7.3}, it)
    assert not passes({"maxRating": 7.1}, it) and not passes({"minVotes": 4001}, it)
    assert passes({"minYear": 2014, "maxYear": 2014}, it) and not passes({"minYear": 2015}, it)
    assert not passes({"maxYear": 2013}, it)
    assert passes({"languages": ["en", "nl"]}, it) and not passes({"languages": ["nl"]}, it)
    assert passes({"excludeLanguages": ["ko"]}, it) and not passes({"excludeLanguages": ["ko", "en"]}, it)
    assert not passes({"exclude": [1]}, it)
    kids = {"certifications": {"US": ["G", "PG"], "NL": ["AL", "6"]}, "excludeKeywords": [99]}
    assert passes(kids, it)  # no details yet: certifications wait for them
    assert passes(kids, dict(it, certs={"US": ["PG"], "NL": ["6"]}, keywords=set()))
    assert passes(kids, dict(it, certs={"US": ["G"], "GB": ["15"]}, keywords=set()))  # GB is not asked about
    assert not passes(kids, dict(it, certs={"US": ["PG"], "NL": ["12"]}, keywords=set()))
    assert not passes(kids, dict(it, certs={"US": ["PG", "PG-13"]}, keywords=set()))
    assert not passes(kids, dict(it, certs={"GB": ["U"]}, keywords=set()))  # rated by neither
    assert not passes(kids, dict(it, certs={"US": ["G"]}, keywords={99}))
    assert passes({"certifications": {"NL": ["AL", 6]}}, dict(it, certs={"NL": ["6"]}, keywords=set()))
    global _imdb
    _imdb = {"tt1": (7.0, 12000, "movie", 2014, frozenset({"Comedy", "Family"}))}
    good = {"minImdbRating": 7.0, "minImdbVotes": 10000}
    rated = dict(it, certs={}, keywords=set(), imdb="tt1", spoken={"en", "es"})
    assert passes(good, it) and passes(good, rated)  # no details yet: IMDb waits for them
    assert not passes(dict(good, minImdbRating=7.1), rated) and not passes(dict(good, minImdbVotes=12001), rated)
    assert not passes({"maxImdbRating": 6.9, "minImdbVotes": 1000}, rated)
    assert not passes(good, dict(rated, imdb=None)) and not passes(good, dict(rated, imdb="tt2"))
    assert passes(dict(good, excludeImdbGenres=["Romance"]), rated)
    assert not passes(dict(good, excludeImdbGenres=["Romance", "Family"]), rated)
    assert passes({"spokenLanguages": ["en"]}, rated) and not passes({"spokenLanguages": ["fr"]}, rated)

    m = slim("movie", dict(movie, genre_ids=None, genres=[{"id": 10751}], imdb_id="tt1109624",
                           release_dates={"results": [{"iso_3166_1": "US", "release_dates": [
                               {"certification": "PG"}, {"certification": ""}]},
                               {"iso_3166_1": "FR", "release_dates": [{"certification": ""}]}]},
                           keywords={"keywords": [{"id": 5}]}))
    assert m["certs"] == {"US": ["PG"]} and m["keywords"] == {5} and m["imdb"] == "tt1109624" and m["genres"] == {10751}
    t = slim("tv", {"id": 2, "name": "Bluey", "first_air_date": "2018-10-01", "genres": [{"id": 16}],
                    "external_ids": {"tvdb_id": 353546, "imdb_id": "tt7678620"},
                    "content_ratings": {"results": [{"iso_3166_1": "US", "rating": "TV-Y"}, {"iso_3166_1": "NL", "rating": ""}]},
                    "keywords": {"results": [{"id": 7}]}})
    assert t["certs"] == {"US": ["TV-Y"]} and t["tvdb"] == 353546 and t["keywords"] == {7} and t["year"] == 2018
    assert entry("movie", m) == {"id": 1, "imdb_id": "tt1109624", "title": "Paddington", "release_year": 2014}
    assert entry("tv", t) == {"title": "Bluey", "tvdbId": 353546, "tmdbId": 2, "imdbId": "tt7678620"}

    # A seed list with a recommendation that passes, one too old, one adult, a duplicate and a
    # discover page; then the same rules as a TV list, where a show without a TVDB id drops out.
    def rec(i, year, **kw):
        return dict({"id": i, "title": "t%d" % i, "release_date": "%d-01-01" % year, "genre_ids": [16],
                     "vote_average": 7.5, "vote_count": 500 + i, "original_language": "en"}, **kw)

    def show(i):
        return {"id": i, "name": "s%d" % i, "first_air_date": "2019-01-01", "genre_ids": [16],
                "vote_average": 7.5, "vote_count": 500 + i, "original_language": "en"}
    pages = {
        "/movie/10/recommendations": {"results": [rec(11, 2010), rec(12, 1950), rec(13, 2012, adult=True), rec(10, 2000)]},
        "/movie/20/recommendations": {"results": [rec(11, 2010), rec(14, 2015)]},
        "/discover/movie": {"results": [rec(15, 2020), rec(16, 2021)], "total_pages": 1},
    }
    seen_params = []

    def fake_tmdb(path, **params):
        seen_params.append((path, params))
        if path.startswith("/movie/") and path.count("/") == 2:
            i = int(path.split("/")[2])
            return dict(rec(i, 2010 + i % 10), imdb_id="tt%d" % i,
                        release_dates={"results": [{"iso_3166_1": "US", "release_dates": [{"certification": "G"}]}]})
        if path.startswith("/tv/") and path.count("/") == 2:
            i = int(path.split("/")[2])
            return dict(show(i), external_ids={"tvdb_id": None if i == 31 else 900 + i},
                        content_ratings={"results": [{"iso_3166_1": "US", "rating": "TV-Y"}]})
        if path.startswith("/find/"):
            return {"tv_results": [{"id": 30}] if path == "/find/123" else []}
        if path == "/tv/30/recommendations":
            return {"results": [show(31), show(32)]}
        return pages[path]
    real_tmdb, real_get = globals()["tmdb"], globals()["get_json"]
    seeds = {"m": [{"id": 10, "title": "Seed one"}, {"id": 20}],
             "t": [{"tvdbId": 123, "title": "Seed show"}, {"tvdbId": 456, "title": "Not on TMDb"}]}
    globals().update(tmdb=fake_tmdb, get_json=lambda url: seeds[url])
    try:
        lst = {"name": "kids", "kind": "movie", "seedsUrl": "m", "discover": {"with_genres": "16", "include_adult": False},
               "filter": {"minYear": 2000, "certifications": {"US": ["G"]}}, "sort": "votes"}
        got = build(lst)
        assert [g["id"] for g in got] == [10, 20, 16, 15, 14, 11], got  # seeds as given, then most votes
        assert got[:3] == seeds["m"] + [{"id": 16, "imdb_id": "tt16", "title": "t16", "release_year": 2016}], got
        assert build(dict(lst, limit=2)) == got[:4]
        assert ("/discover/movie", {"with_genres": "16", "include_adult": False, "page": 1}) in seen_params
        tv = build({"name": "kids-tv", "kind": "tv", "seedsUrl": "t", "filter": {"certifications": {"US": ["TV-Y"]}}})
        assert tv == seeds["t"] + [{"title": "s32", "tvdbId": 932, "tmdbId": 32, "imdbId": None}], tv
    finally:
        globals().update(tmdb=real_tmdb, get_json=real_get)

    assert problems([{"name": "good-movies", "kind": "movie", "discover": {}}]) == []
    imdb_list = {"name": "good-movies", "kind": "movie", "discover": {}, "filter": {"minImdbRating": 7}}
    assert len(problems([imdb_list])) == 1
    assert len(problems([{"name": "good-movies", "kind": "movie", "imdb": {}}])) == 1
    assert problems([dict(imdb_list, filter={"minImdbRating": 7, "minImdbVotes": 1000})]) == []
    _imdb = {}
    try:
        build(imdb_list)
        raise AssertionError("built without IMDb data")
    except RuntimeError:
        pass
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        with gzip.open(os.path.join(tmp, "title.ratings.tsv.gz"), "wt") as g:
            g.write("tconst\taverageRating\tnumVotes\ntt1\t7.0\t12000\ntt2\t9.9\t999\ntt3\t6.1\t5000\n")
        with gzip.open(os.path.join(tmp, "title.basics.tsv.gz"), "wt") as g:
            g.write("tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres\n"
                    "tt1\tmovie\tA\tA\t0\t2014\t\\N\t95\tComedy,Family\ntt2\tmovie\tB\tB\t0\t2001\t\\N\t90\tDrama\n"
                    "tt3\ttvSeries\tC\tC\t0\t\\N\t\\N\t\\N\t\\N\n")
        real_imdb = IMDB
        globals()["IMDB"] = "file://" + tmp
        try:
            _imdb = load_imdb()
        finally:
            globals()["IMDB"] = real_imdb
    assert _imdb == {"tt1": (7.0, 12000, "movie", 2014, frozenset({"Comedy", "Family"})), "tt3": (6.1, 5000, "tvSeries", 0, frozenset())}
    assert imdb_titles("movie", {"minImdbVotes": 1000}, None) == ["tt1"] and imdb_titles("tv", {}, None) == ["tt3"]
    assert imdb_titles("movie", {"minImdbRating": 7.1}, None) == [] and imdb_titles("movie", {"maxYear": 2013}, None) == []
    assert imdb_titles("movie", {}, ["Family", "Horror"]) == ["tt1"] and imdb_titles("movie", {}, ["Horror"]) == []

    def find_tmdb(path, **params):
        if path == "/find/tt1":
            return {"movie_results": [dict(movie, id=7)], "tv_results": []}
        if path == "/movie/7":
            return dict(movie, id=7, imdb_id="tt1", spoken_languages=[{"iso_639_1": "en"}])
        raise AssertionError(path)
    globals()["tmdb"] = find_tmdb
    try:
        from_imdb_list = {"name": "good", "kind": "movie", "imdb": {"genres": ["Comedy"]},
                          "filter": {"minImdbVotes": 10000, "spokenLanguages": ["en"]}}
        assert build(from_imdb_list) == [{"id": 7, "imdb_id": "tt1", "title": "Paddington", "release_year": 2014}]
        assert build(dict(from_imdb_list, filter={"minImdbVotes": 10000, "excludeImdbGenres": ["Family"]})) == []
    finally:
        globals()["tmdb"] = real_tmdb
    pages = {n: {"results": [{"id": n}], "total_pages": 3} for n in (1, 2, 3)}
    globals()["tmdb"] = lambda path, **params: pages[params["page"]]
    try:
        assert [r["id"] for r in discover("movie", {})] == [1, 2, 3]
    finally:
        globals()["tmdb"] = real_tmdb
    assert len(problems([{"name": "Bad Name", "kind": "film", "filter": {"minVote": 1}, "sort": "title"}])) == 5
    LISTS[:] = [{"name": "good-movies", "kind": "movie", "discover": {}}]
    _built.clear()
    _ready.clear()
    assert route("/healthz")[0] == 503 and route("/good-movies")[0] == 503 and route("/nope")[0] == 404
    _built["good-movies"] = {"at": time.time(), "titles": [{"id": 1}], "error": None}
    _ready.set()
    assert route("/healthz")[0] == 200 and route("/good-movies/") == (200, [{"id": 1}])
    assert route("/")[1]["good-movies"]["titles"] == 1
    print("self-test passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
        sys.exit(0)
    if not TMDB_KEY:
        sys.exit("missing env: TMDB_API_KEY")
    bad = problems(LISTS)
    if bad or not LISTS:
        sys.exit("LISTS: " + ("; ".join(bad) or "no lists"))
    threading.Thread(target=refresh_forever, daemon=True).start()
    print("import-lists on :%d, %d lists, rebuilt every %gh" % (PORT, len(LISTS), REFRESH_HOURS), file=sys.stderr)
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
