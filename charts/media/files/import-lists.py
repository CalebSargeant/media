#!/usr/bin/env python3
"""Rule-based Radarr and Sonarr import lists, built from TMDb.

Each list in LISTS (JSON) is rebuilt every REFRESH_HOURS and served at /<name>:

  kind movie: [{"id", "imdb_id", "title", "release_year"}], read by a Radarr "Custom Lists"
              import list (RadarrListImport), which takes the TMDb id from "id";
  kind tv:    [{"title", "tvdbId", "tmdbId", "imdbId"}], read by a Sonarr "Custom List"
              (CustomImport), which takes "tvdbId". Found shows without a TVDB id are left out.

A list is the union of
  discover:  one TMDb /discover query, its parameters sent as TMDb names them;
  seedsUrl:  a list in the shape above, served as part of this one as it is, whose
             titles' TMDb recommendations are candidates too;
minus candidates that fail `filter` (seeds never do), sorted by `sort` (rating, votes,
popularity or year, highest first) and capped at `limit` titles beyond the seeds.

Filter keys: genres (any of), excludeGenres, minRating, maxRating, minVotes (TMDb
votes), minYear, maxYear, languages (original language), exclude (TMDb ids),
excludeKeywords (TMDb keyword ids) and certifications ({country: [allowed]}: at least
one of the countries rates the title, and each one that does rates it as allowed).

A list that fails to build keeps serving its last good copy. One not built yet answers
503, which Radarr and Sonarr count as a failed fetch, never as an empty list.

Run with --self-test to check the filters and the list building offline.
"""
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TMDB = "https://api.themoviedb.org/3"
TMDB_KEY = os.environ.get("TMDB_API_KEY", "")
LISTS = json.loads(os.environ.get("LISTS") or "[]")
PORT = int(os.environ.get("PORT", "8080"))
REFRESH_HOURS = float(os.environ.get("REFRESH_HOURS", "24"))
CACHE_DAYS = 7  # details (ids, certifications, keywords) barely change
GAP = 0.05  # seconds between TMDb requests, well under its rate limit
MAX_PAGES = 100  # discover pages per list (20 titles each)
FILTER_KEYS = {"genres", "excludeGenres", "minRating", "maxRating", "minVotes", "minYear", "maxYear",
               "languages", "exclude", "excludeKeywords", "certifications"}
SORT_KEYS = {"rating", "votes", "popularity", "year"}
APPEND = {"movie": "release_dates,keywords", "tv": "external_ids,content_ratings,keywords"}

_last = [0.0]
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
        time.sleep(max(0.0, _last[0] + GAP - time.monotonic()))
        _last[0] = time.monotonic()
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
    out.update(certs={k: v for k, v in certs.items() if v}, keywords={k["id"] for k in keywords})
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
    if it["id"] in (f.get("exclude") or []):
        return False
    if "certs" not in it:
        return True
    if it["keywords"] & set(f.get("excludeKeywords") or []):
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
    out, page = [], 1
    while True:
        res = tmdb(f"/discover/{kind}", **dict(params, page=page))
        out += res.get("results") or []
        if page >= min(res.get("total_pages") or 0, MAX_PAGES):
            if (res.get("total_pages") or 0) > MAX_PAGES:
                print("  discover capped at %d of %d pages" % (MAX_PAGES, res["total_pages"]), file=sys.stderr)
            return out
        page += 1


def build(lst):
    kind, f = lst["kind"], lst.get("filter") or {}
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
        if lst.get("discover") is None and not lst.get("seedsUrl"):
            out.append("%s: needs discover or seedsUrl" % name)
        unknown = set(lst.get("filter") or {}) - FILTER_KEYS
        if unknown:
            out.append("%s: unknown filter keys %s" % (name, sorted(unknown)))
        if lst.get("sort") and lst["sort"] not in SORT_KEYS:
            out.append("%s: sort must be one of %s" % (name, sorted(SORT_KEYS)))
    return out


def build_all():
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
