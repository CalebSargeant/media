#!/usr/bin/env python3
"""Daily media run: delete, with their files, titles an import list added that are now on
no list, monitor and search again any title tagged auto-streaming, search a rotating slice
of the missing backlog, and post a digest of downloads, stuck items and changes to Slack.

A title counts as list-added when it carries one of LIST_TAGS (set them on the import
lists, which tag what they add). It is kept when it is on any enabled import list, tagged
keep, or (a film) part of a collection; when any list can't be read, nothing is deleted.

Run with --self-test to check the digest rendering and the search rotation offline.
"""
import datetime, json, os, sys, time, urllib.request, urllib.parse, urllib.error

RADARR_URL  = os.environ.get("RADARR_URL", "http://radarr.media.svc.cluster.local:7878").rstrip("/")
SONARR_URL  = os.environ.get("SONARR_URL", "http://sonarr.media.svc.cluster.local:8989").rstrip("/")
RADARR_KEY  = os.environ.get("RADARR_API_KEY", "")
SONARR_KEY  = os.environ.get("SONARR_API_KEY", "")
DRY_RUN     = os.environ.get("DRY_RUN", "true").lower() != "false"
AUTO_TAG    = os.environ.get("AUTO_TAG", "auto-streaming").lower()
LIST_MAX    = int(os.environ.get("LIST_MAX", "30"))  # titles per Slack list before "…and N more"
SEARCH_LIMIT = int(os.environ.get("SEARCH_LIMIT", "10"))  # missing titles searched per app per day; 0 = off
LIST_TAGS   = {t.strip().lower() for t in os.environ.get("LIST_TAGS", "").split(",") if t.strip()}  # empty = no deletes
MAX_DELETE  = int(os.environ.get("MAX_DELETE", "20"))  # more off-list titles than this in a run: delete none
KEEP_TAG    = "keep"
LIST_FIELD  = {"RadarrListImport": "url", "CustomImport": "baseUrl"}  # the URL setting of each list type
SLACK_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_CHAN  = os.environ.get("SLACK_CHANNEL", "")

class ApiError(Exception):
    pass

def http(method, url, headers=None, params=None, body=None):
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raise ApiError("HTTP %s%s" % (e.code, error_detail(e.read())))

def error_detail(raw):
    # Radarr/Sonarr answer a rejected write with a list of validation errors
    try:
        data = json.loads(raw)
    except ValueError:
        text = raw[:160].decode("utf-8", "replace").strip()
        return ": " + text if text else ""
    if isinstance(data, list):
        msgs = [d.get("errorMessage", "") for d in data if isinstance(d, dict)]
    elif isinstance(data, dict):
        msgs = [data.get("message") or data.get("error") or ""]
    else:
        msgs = []
    msg = "; ".join(m for m in msgs if m)
    return ": " + msg if msg else ""

def arr(app, method, path, params=None, body=None):
    base, key = (RADARR_URL, RADARR_KEY) if app == "radarr" else (SONARR_URL, SONARR_KEY)
    return http(method, "%s/api/v3/%s" % (base, path), {"X-Api-Key": key}, params, body)

def tag_id(app, name):
    return next((t["id"] for t in arr(app, "GET", "tag") or [] if t["label"].lower() == name), None)

def search(app, item_id):
    cmd = {"name": "MoviesSearch", "movieIds": [item_id]} if app == "radarr" \
        else {"name": "SeriesSearch", "seriesId": item_id}
    arr(app, "POST", "command", body=cmd)

def label(it):
    # Sonarr disambiguates remakes in the title itself ("One Day (2024)"); don't repeat the year.
    title, year = it.get("title", "?"), it.get("year")
    return "%s (%s)" % (title, year) if year and not title.endswith("(%s)" % year) else title

def readd(app, res, auto_id, it):
    arr(app, "PUT", "%s/%s" % (res, it["id"]),
        body={**it, "monitored": True, "tags": sorted(set(it.get("tags", [])) - {auto_id})})
    search(app, it["id"])

def apply(app, res, auto_id, entries, action):
    done, failed = [], []
    for it, extra in entries:
        if DRY_RUN:
            done.append((it, extra))
            continue
        try:
            action(app, res, auto_id, it)
            done.append((it, extra))
        except Exception as e:
            print("  ! %s %s failed: %s" % (action.__name__, label(it), e))
            failed.append((it, str(e)))
    return done, failed

def ids(it, tmdb):
    return {(k, v) for k, v in (("tmdb", tmdb), ("imdb", it.get("imdbId") or it.get("imdb_id")),
                                ("tvdb", it.get("tvdbId"))) if v}

def list_ids(app):
    """Every id on the app's enabled import lists. Raises when one can't be read."""
    out = set()
    for lst in arr(app, "GET", "importlist") or []:
        if not lst.get("enabled", lst.get("enableAutomaticAdd")):
            continue
        url = next((f.get("value") for f in lst.get("fields", []) if f["name"] == LIST_FIELD.get(lst["implementation"])), None)
        items = http("GET", url) if url else None
        if not isinstance(items, list) or not items:
            raise ApiError("list %s: not a URL list, or empty" % lst["name"])
        for it in items:
            out |= ids(it, it.get("tmdbId") or (it.get("id") if app == "radarr" else None))
    return out

def remove(app, res, _, it):
    arr(app, "DELETE", "%s/%s" % (res, it["id"]),
        params={"deleteFiles": "true", "addImportExclusion" if app == "radarr" else "addImportListExclusion": "false"})

def cleanup(app):
    if not LIST_TAGS:
        return None
    res = "movie" if app == "radarr" else "series"
    on_lists = list_ids(app)
    tags = {t["label"].lower(): t["id"] for t in arr(app, "GET", "tag") or []}
    ours, keep = {tags[t] for t in LIST_TAGS if t in tags}, tags.get(KEEP_TAG)
    gone = [(it, None) for it in arr(app, "GET", res) or []
            if ours & set(it.get("tags", [])) and keep not in it.get("tags", []) and not it.get("collection")
            and not ids(it, it.get("tmdbId")) & on_lists]
    if len(gone) > MAX_DELETE:
        print("  %s: %d titles off every list, over %d: deleting none" % (app, len(gone), MAX_DELETE))
        return {"removed": [], "failed": [], "held": len(gone)}
    removed, failed = apply(app, res, None, gone, remove)
    print("  %s: deleted %d off every list, failed %d" % (app, len(removed), len(failed)))
    return {"removed": removed, "failed": failed, "held": 0}

def slack_escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def title_lines(prefix, entries, note):
    out = ["%s %s%s" % (prefix, slack_escape(label(it)), note(extra)) for it, extra in entries[:LIST_MAX]]
    if len(entries) > LIST_MAX:
        out.append("…and %d more" % (len(entries) - LIST_MAX))
    return out

def rotate(candidates, limit, day):
    # Stateless: each day takes the next slice, so the whole backlog is swept over time.
    if limit <= 0 or not candidates:
        return []
    if limit >= len(candidates):
        return list(candidates)
    start = (day * limit) % len(candidates)
    return (candidates + candidates)[start:start + limit]

def dedupe(records):
    seen, out = set(), []
    for r in records:
        k = r.get("downloadId") or r.get("id")
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out

def needs_look(r):
    return r.get("status") in ("warning", "error") or \
        r.get("trackedDownloadState") in ("importBlocked", "failedPending")

def queue_reason(r):
    for m in r.get("statusMessages") or []:
        for msg in m.get("messages") or []:
            if msg:
                return msg
    return r.get("errorMessage") or r.get("trackedDownloadState") or r.get("status") or "?"

def queue_name(app, r):
    if app == "radarr" and r.get("movie"):
        return label(r["movie"])
    if app == "sonarr" and r.get("series"):
        ep = r.get("episode") or {}
        if ep.get("seasonNumber") is not None and ep.get("episodeNumber") is not None:
            return "%s S%02dE%02d" % (r["series"].get("title", "?"), ep["seasonNumber"], ep["episodeNumber"])
        return r["series"].get("title", "?")
    return r.get("title", "?")

def imported(app, records):
    # Sonarr writes one history row per episode, so a season pack shows up many times.
    if app == "radarr":
        return [label(r["movie"]) for r in dedupe(records) if r.get("movie")]
    eps = {}
    for r in records:
        title = (r.get("series") or {}).get("title")
        if title:
            eps.setdefault(title, set()).add(r.get("episodeId"))
    return ["%s · %d episode%s" % (t, len(e), "" if len(e) == 1 else "s") for t, e in sorted(eps.items())]

def collect(app, items, day):
    inc = {"includeMovie": "true"} if app == "radarr" else {"includeSeries": "true", "includeEpisode": "true"}
    queue = dedupe((arr(app, "GET", "queue", dict(page=1, pageSize=100, **inc)) or {}).get("records") or [])
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    history = arr(app, "GET", "history/since", dict(date=since, eventType=3, **inc)) or []
    health = [h for h in (arr(app, "GET", "health") or [])
              if h.get("type") == "error" or any(s in (h.get("source") or "") for s in ("Indexer", "DownloadClient"))]
    if app == "radarr":
        queued = {r.get("movieId") for r in queue}
        missing = [it for it in items if it.get("monitored") and not it.get("hasFile") and it.get("isAvailable")]
        missing_total = len(missing)
        cands = sorted(it["id"] for it in missing if it["id"] not in queued)
    else:
        missing_total = (arr(app, "GET", "wanted/missing", {"pageSize": 1, "monitored": "true"}) or {}).get("totalRecords", 0)
        queued = {}
        for r in queue:
            queued[r.get("seriesId")] = queued.get(r.get("seriesId"), 0) + 1
        cands = []
        for it in items:
            st = it.get("statistics") or {}
            gap = st.get("episodeCount", 0) - st.get("episodeFileCount", 0)
            if it.get("monitored") and gap > queued.get(it["id"], 0):
                cands.append(it["id"])
        cands.sort()
    batch = rotate(cands, SEARCH_LIMIT, day)
    if batch and not DRY_RUN:
        if app == "radarr":
            arr(app, "POST", "command", body={"name": "MoviesSearch", "movieIds": batch})
        else:
            for sid in batch:
                arr(app, "POST", "command", body={"name": "MissingEpisodeSearch", "seriesId": sid, "monitored": True})
    return {
        "downloaded": imported(app, history),
        "attention": ["%s: %s" % (queue_name(app, r), queue_reason(r)) for r in queue if needs_look(r)]
                     + ["%s health: %s" % (app, h.get("message", "?")) for h in health],
        "missing": missing_total,
        "searched": len(batch),
    }

def section(title, lines):
    # Slack rejects section text over 3000 characters.
    shown, extra = list(lines), 0
    while shown:
        body = "*%s*\n%s" % (title, "\n".join(shown + (["…and %d more" % extra] if extra else [])))
        if len(body) <= 3000:
            break
        shown.pop()
        extra += 1
    else:
        body = "*%s*\n…and %d more" % (title, extra)
    return {"type": "section", "text": {"type": "mrkdwn", "text": body}}

def render(report, today):
    head = "Media · %s %d %s" % (today.strftime("%a"), today.day, today.strftime("%b"))
    if DRY_RUN:
        head += " (dry run)"
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": head}}]
    r, s = report.get("radarr", {}), report.get("sonarr", {})
    down = ["🎬 " + slack_escape(t) for t in r.get("downloaded", [])[:LIST_MAX]] + \
           ["📺 " + slack_escape(t) for t in s.get("downloaded", [])[:LIST_MAX]]
    if down:
        blocks.append(section("Downloaded", down))
    look = [slack_escape(a) for app in ("radarr", "sonarr") for a in report.get(app, {}).get("attention", [])]
    look += ["%s: ERROR %s" % (app, slack_escape(e)) for app, e in report.get("errors", [])]
    gone = []
    for app in ("radarr", "sonarr"):
        c = report.get(app, {}).get("cleaned")
        if not c:
            continue
        if c["held"]:
            look.append("%s: %d list titles are off every list, more than %d: deleted none" % (app, c["held"], MAX_DELETE))
        gone += title_lines("-", c["removed"], lambda _: "")
        gone += title_lines("⚠️ not deleted:", c["failed"], lambda err: " · " + slack_escape(err))
    if look:
        blocks.append(section("Needs a look", look[:LIST_MAX] + (["…and %d more" % (len(look) - LIST_MAX)] if len(look) > LIST_MAX else [])))
    miss = []
    for app, noun in (("radarr", "films"), ("sonarr", "episodes")):
        a = report.get(app)
        if a and "missing" in a:
            verb = "would search" if DRY_RUN else "searched"
            miss.append("%s %s missing · %s %d %s today" % (a["missing"], noun, verb, a["searched"], "series" if app == "sonarr" else "films"))
    if miss:
        blocks.append(section("Missing", miss))
    back = []
    for app in ("radarr", "sonarr"):
        st = report.get(app, {}).get("restored")
        if not st:
            continue
        back += title_lines("+", st["readded"], lambda _: "")
        back += title_lines("⚠️ not re-added:", st["failed"], lambda err: " · " + slack_escape(err))
    if back:
        verb = "would monitor" if DRY_RUN else "monitored"
        blocks.append(section("Back from streaming · %s and searched again" % verb, back))
    if gone:
        verb = "would delete" if DRY_RUN else "deleted"
        blocks.append(section("Off every list · %s with files" % verb, gone))
    worth = bool(down or look or back or gone)
    text = "%s: %d downloaded, %d need a look" % (head, len(down), len(look))
    return worth, text, blocks

def restore(app):
    res = "movie" if app == "radarr" else "series"
    items = arr(app, "GET", res) or []
    auto_id = tag_id(app, AUTO_TAG)
    tagged = [(it, None) for it in items if auto_id is not None and auto_id in it.get("tags", [])]
    readded, failed = apply(app, res, auto_id, tagged, readd)
    print("  %s: monitored again %d, failed %d" % (app, len(readded), len(failed)))
    return items, {"readded": readded, "failed": failed}

def main():
    missing = [k for k, v in (("RADARR_API_KEY", RADARR_KEY), ("SONARR_API_KEY", SONARR_KEY)) if not v]
    if missing:
        sys.exit("missing env: " + ", ".join(missing))
    print("media run [%s]" % ("DRY-RUN" if DRY_RUN else "LIVE"))
    day = int(time.time() // 86400)
    report = {"errors": []}
    for app in ("radarr", "sonarr"):
        cleaned = None
        try:
            cleaned = cleanup(app)
        except Exception as e:
            print("  !! %s list cleanup skipped: %s" % (app, e))
            report["errors"].append((app, "list cleanup skipped: %s" % e))
        try:
            items, restored = restore(app)
            report[app] = dict(collect(app, items, day), restored=restored, cleaned=cleaned)
        except Exception as e:
            print("  !! %s failed: %s" % (app, e))
            report["errors"].append((app, str(e)))
    worth, text, blocks = render(report, datetime.date.today())
    print("  " + text)
    if not (worth and SLACK_TOKEN and SLACK_CHAN):
        return
    try:
        resp = http("POST", "https://slack.com/api/chat.postMessage",
                    {"Authorization": "Bearer %s" % SLACK_TOKEN},
                    body={"channel": SLACK_CHAN, "text": text, "blocks": blocks})
        if not (resp or {}).get("ok"):
            print("  ! slack post failed: %s" % (resp or {}).get("error"))
    except Exception as e:
        print("  ! slack post failed: %s" % e)

def self_test():
    global DRY_RUN
    DRY_RUN = False
    assert rotate([1, 2, 3, 4, 5], 2, 0) == [1, 2]
    assert rotate([1, 2, 3, 4, 5], 2, 2) == [5, 1]
    assert rotate([1, 2], 5, 7) == [1, 2] and rotate([1, 2], 0, 1) == [] and rotate([], 3, 1) == []
    swept = set()
    for d in range(3):
        swept |= set(rotate(list(range(7)), 3, d))
    assert swept == set(range(7))
    rows = [{"series": {"title": "Puffin Rock"}, "episodeId": i, "downloadId": "X"} for i in range(78)]
    rows.append({"series": {"title": "Bad Monkey"}, "episodeId": 900, "downloadId": "Y"})
    assert imported("sonarr", rows) == ["Bad Monkey · 1 episode", "Puffin Rock · 78 episodes"]
    films = [{"movie": {"title": "Dune", "year": 2021}, "downloadId": "A"}] * 2
    assert imported("radarr", films) == ["Dune (2021)"]
    q = [{"status": "completed", "trackedDownloadState": "importBlocked", "movie": {"title": "Poltergeist II", "year": 1986},
          "statusMessages": [{"title": "x", "messages": ["No files found are eligible for import"]}]},
         {"status": "downloading", "trackedDownloadState": "downloading", "title": "fine"},
         {"status": "warning", "trackedDownloadState": "downloading", "series": {"title": "Californication"},
          "episode": {"seasonNumber": 5, "episodeNumber": 6}, "errorMessage": "stalled"}]
    look = [r for r in q if needs_look(r)]
    assert [queue_name("radarr" if "movie" in r else "sonarr", r) for r in look] == ["Poltergeist II (1986)", "Californication S05E06"]
    assert queue_reason(look[0]) == "No files found are eligible for import" and queue_reason(look[1]) == "stalled"
    big = section("Downloaded", ["🎬 %s" % ("x" * 100) for _ in range(60)])
    assert len(big["text"]["text"]) <= 3000 and big["text"]["text"].endswith("more")
    quiet = {"radarr": {"downloaded": [], "attention": [], "missing": 3, "searched": 3,
                        "restored": {"readded": [], "failed": []}}, "errors": []}
    worth, _, _ = render(quiet, datetime.date(2026, 12, 16))
    assert not worth
    busy = {"radarr": {"downloaded": ["Dune (2021)"], "attention": ["Poltergeist II (1986): No files found are eligible for import"],
                       "missing": 41, "searched": 10,
                       "restored": {"readded": [({"title": "Saltburn", "year": 2023}, None)], "failed": []}},
            "sonarr": {"downloaded": ["Puffin Rock · 78 episodes"], "attention": [], "missing": 120, "searched": 10,
                       "restored": {"readded": [], "failed": [({"title": "Sanditon"}, "HTTP 500")]}},
            "errors": []}
    worth, text, blocks = render(busy, datetime.date(2026, 12, 16))
    assert worth and blocks[0]["text"]["text"] == "Media · Wed 16 Dec"
    assert [b["text"]["text"].split("\n")[0] for b in blocks[1:]] == [
        "*Downloaded*", "*Needs a look*", "*Missing*", "*Back from streaming · monitored and searched again*"]
    assert blocks[-1]["text"]["text"].split("\n")[1:] == ["+ Saltburn (2023)", "⚠️ not re-added: Sanditon · HTTP 500"]
    calls = []
    def fake(app, method, path, params=None, body=None):
        calls.append((method, path, body))
        return {"tag": [{"id": 3, "label": "auto-streaming"}, {"id": 4, "label": "kids"}],
                "movie": [{"id": 1, "title": "Saltburn", "tags": [3, 4]}, {"id": 2, "title": "Dune", "tags": [4]}]}.get(path)
    global arr
    real, arr = arr, fake
    try:
        _, st = restore("radarr")
    finally:
        arr = real
    assert [label(it) for it, _ in st["readded"]] == ["Saltburn"] and not st["failed"]
    put, cmd = calls[2:]
    assert put[:2] == ("PUT", "movie/1") and put[2]["monitored"] is True and put[2]["tags"] == [4]
    assert cmd == ("POST", "command", {"name": "MoviesSearch", "movieIds": [1]})

    # List cleanup: only list-tagged titles on no enabled list go, never keep-tagged or collection films.
    lists = {"radarr": [{"name": "good", "implementation": "RadarrListImport", "enabled": True, "fields": [{"name": "url", "value": "u1"}]},
                        {"name": "off", "implementation": "RadarrListImport", "enabled": False, "fields": [{"name": "url", "value": "u2"}]}],
             "sonarr": [{"name": "series", "implementation": "CustomImport", "enableAutomaticAdd": True, "fields": [{"name": "baseUrl", "value": "u3"}]}]}
    served = {"u1": [{"id": 10, "imdb_id": "tt10"}, {"id": 11}], "u2": [{"id": 99}], "u3": [{"title": "Bluey", "tvdbId": 5}]}
    library = {"movie": [{"id": 1, "title": "Gone", "tmdbId": 99, "imdbId": "tt99", "tags": [1]},
                         {"id": 2, "title": "On by TMDb id", "tmdbId": 10, "tags": [1]},
                         {"id": 3, "title": "On by IMDb id", "tmdbId": 55, "imdbId": "tt10", "tags": [1]},
                         {"id": 4, "title": "Kept", "tmdbId": 98, "tags": [1, 2]},
                         {"id": 5, "title": "In a collection", "tmdbId": 97, "tags": [1], "collection": {"tmdbId": 8}},
                         {"id": 6, "title": "Added by hand", "tmdbId": 96, "tags": [3]}],
               "series": [{"id": 8, "title": "Bluey", "tvdbId": 5, "tags": [1]}, {"id": 9, "title": "Gone", "tvdbId": 6, "imdbId": "", "tags": [1]}]}
    deletes = []
    def fake_arr(app, method, path, params=None, body=None):
        if method == "DELETE":
            deletes.append((app, path, params))
            return None
        return {"tag": [{"id": 1, "label": "List"}, {"id": 2, "label": "keep"}, {"id": 3, "label": "kids"}],
                "importlist": lists[app]}.get(path, library.get(path))
    global http, LIST_TAGS, MAX_DELETE
    real_http, real_tags, real_max = http, LIST_TAGS, MAX_DELETE
    arr, http, LIST_TAGS, MAX_DELETE = fake_arr, lambda method, url, *a, **k: served[url], {"list"}, 5
    try:
        r = cleanup("radarr")
        assert [label(it) for it, _ in r["removed"]] == ["Gone"] and not r["failed"] and not r["held"]
        assert deletes == [("radarr", "movie/1", {"deleteFiles": "true", "addImportExclusion": "false"})]
        r = cleanup("sonarr")
        assert [it["id"] for it, _ in r["removed"]] == [9]
        assert deletes[-1] == ("sonarr", "series/9", {"deleteFiles": "true", "addImportListExclusion": "false"})
        MAX_DELETE = 0
        assert cleanup("radarr") == {"removed": [], "failed": [], "held": 1} and len(deletes) == 2
        served["u1"] = []
        try:
            cleanup("radarr")
            raise AssertionError("cleaned up with an empty list")
        except ApiError:
            pass
        LIST_TAGS = set()
        assert cleanup("radarr") is None
    finally:
        arr, http, LIST_TAGS, MAX_DELETE = real, real_http, real_tags, real_max
    tidy = {"sonarr": {"downloaded": [], "attention": [], "cleaned": {"removed": [({"title": "Trying"}, None)], "failed": [], "held": 0}},
            "radarr": {"downloaded": [], "attention": [], "cleaned": {"removed": [], "failed": [], "held": 30}}, "errors": []}
    worth, _, blocks = render(tidy, datetime.date(2026, 12, 16))
    assert worth and [b["text"]["text"] for b in blocks[1:]] == [
        "*Needs a look*\nradarr: 30 list titles are off every list, more than %d: deleted none" % MAX_DELETE,
        "*Off every list · deleted with files*\n- Trying"]
    if "-v" in sys.argv:
        print(json.dumps({"text": text, "blocks": blocks}, ensure_ascii=False, indent=1))
    print("self-test passed")

if __name__ == "__main__":
    if sys.argv[1:2] == ["--self-test"]:
        self_test()
        sys.exit(0)
    main()
