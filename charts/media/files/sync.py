#!/usr/bin/env python3
"""Daily media run: unmonitor titles that are on the configured streaming services
(and bring back ones that left), search a rotating slice of the missing backlog, and
post a digest of downloads, stuck items and changes to Slack.

Run with --self-test to check the digest rendering and the search rotation offline.
"""
import datetime, json, os, sys, time, urllib.request, urllib.parse, urllib.error

TMDB_KEY    = os.environ.get("TMDB_API_KEY", "")
RADARR_URL  = os.environ.get("RADARR_URL", "http://radarr.media.svc.cluster.local:7878").rstrip("/")
SONARR_URL  = os.environ.get("SONARR_URL", "http://sonarr.media.svc.cluster.local:8989").rstrip("/")
RADARR_KEY  = os.environ.get("RADARR_API_KEY", "")
SONARR_KEY  = os.environ.get("SONARR_API_KEY", "")
REGION      = os.environ.get("REGION", "NL").upper()
PROVIDER_NAMES = [p.strip() for p in os.environ.get("PROVIDERS", "Netflix,Amazon Prime Video").split(",") if p.strip()]
PROVIDERS   = {p.lower() for p in PROVIDER_NAMES}
DRY_RUN     = os.environ.get("DRY_RUN", "true").lower() != "false"
KEEP_TAG    = os.environ.get("KEEP_TAG", "keep").lower()
AUTO_TAG    = os.environ.get("AUTO_TAG", "auto-streaming").lower()
MAX_REMOVE  = int(os.environ.get("MAX_REMOVE", "50"))
LIST_MAX    = int(os.environ.get("LIST_MAX", "30"))  # titles per Slack list before "…and N more"
SEARCH_LIMIT = int(os.environ.get("SEARCH_LIMIT", "10"))  # missing titles searched per app per day; 0 = off
SLACK_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_CHAN  = os.environ.get("SLACK_CHANNEL", "")
TMDB        = "https://api.themoviedb.org/3"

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

def tmdb_get(path, params=None):
    p = {"api_key": TMDB_KEY}
    p.update(params or {})
    return http("GET", "%s%s" % (TMDB, path), params=p)

def series_tmdb_id(s):
    if s.get("tmdbId"):
        return s["tmdbId"]
    for src, val in (("tvdb_id", s.get("tvdbId")), ("imdb_id", s.get("imdbId"))):
        if not val:
            continue
        try:
            res = tmdb_get("/find/%s" % val, {"external_source": src})
        except Exception:
            return None
        tv = (res or {}).get("tv_results") or []
        if tv:
            return tv[0]["id"]
    return None

def streaming_on(kind, tmdb_id):
    # Matching provider names ([] = not on any of them); None when uncertain
    # (request error / no id) -> SKIP
    if not tmdb_id:
        return None
    try:
        res = tmdb_get("/%s/%s/watch/providers" % (kind, tmdb_id))
    except Exception as e:
        print("  ? tmdb %s/%s failed: %s" % (kind, tmdb_id, e))
        return None
    region = (res or {}).get("results", {}).get(REGION) or {}
    names = {p.get("provider_name", "") for p in region.get("flatrate", [])}
    return sorted(n for n in names if n.lower() in PROVIDERS)

def ensure_tag(app, label):
    for t in (arr(app, "GET", "tag") or []):
        if t["label"].lower() == label:
            return t["id"]
    created = arr(app, "POST", "tag", body={"label": label})
    return created["id"] if created else None

def delete_files(app, it):
    ep, idk = ("moviefile", "movieId") if app == "radarr" else ("episodefile", "seriesId")
    for f in (arr(app, "GET", ep, params={idk: it["id"]}) or []):
        arr(app, "DELETE", "%s/%s" % (ep, f["id"]))

def search(app, item_id):
    cmd = {"name": "MoviesSearch", "movieIds": [item_id]} if app == "radarr" \
        else {"name": "SeriesSearch", "seriesId": item_id}
    arr(app, "POST", "command", body=cmd)

def label(it):
    # Sonarr disambiguates remakes in the title itself ("One Day (2024)"); don't repeat the year.
    title, year = it.get("title", "?"), it.get("year")
    return "%s (%s)" % (title, year) if year and not title.endswith("(%s)" % year) else title

def plan(app):
    kind = "movie" if app == "radarr" else "tv"
    res = "movie" if app == "radarr" else "series"
    items = arr(app, "GET", res) or []
    keep_id = ensure_tag(app, KEEP_TAG)
    auto_id = ensure_tag(app, AUTO_TAG)
    to_remove, to_readd, skipped = [], [], 0
    for it in items:
        tags = it.get("tags", [])
        if keep_id in tags:
            continue
        tmdb_id = it.get("tmdbId") if app == "radarr" else series_tmdb_id(it)
        providers = streaming_on(kind, tmdb_id)
        if providers is None:
            skipped += 1
            continue
        has_file = it.get("hasFile", False) or it.get("statistics", {}).get("sizeOnDisk", 0) > 0
        if providers:
            if has_file or it.get("monitored"):
                to_remove.append((it, providers))
        elif auto_id in tags:
            to_readd.append((it, []))
    return res, auto_id, to_remove, to_readd, skipped, items

def remove(app, res, auto_id, it):
    # Unmonitor before deleting: if the update is rejected nothing is deleted.
    # Deleting first left a still-monitored title with no files, which was
    # downloaded again and deleted again on every run.
    arr(app, "PUT", "%s/%s" % (res, it["id"]),
        body={**it, "monitored": False, "tags": sorted(set(it.get("tags", [])) | {auto_id})})
    delete_files(app, it)

def readd(app, res, auto_id, it):
    arr(app, "PUT", "%s/%s" % (res, it["id"]),
        body={**it, "monitored": True, "tags": sorted(set(it.get("tags", [])) - {auto_id})})
    search(app, it["id"])

def apply(app, res, auto_id, entries, action):
    done, failed = [], []
    for it, providers in entries:
        if DRY_RUN:
            done.append((it, providers))
            continue
        try:
            action(app, res, auto_id, it)
            done.append((it, providers))
        except Exception as e:
            print("  ! %s %s failed: %s" % (action.__name__, label(it), e))
            failed.append((it, str(e)))
    return done, failed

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
    stream = []
    for app in ("radarr", "sonarr"):
        st = report.get(app, {}).get("streaming")
        if not st:
            continue
        stream += title_lines("−", st["removed"], lambda providers: " · " + ", ".join(providers))
        stream += title_lines("+", st["readded"], lambda _: " · back, downloading again")
        stream += title_lines("⚠️ not removed:", st["failed"], lambda err: " · " + slack_escape(err))
        if st.get("capped"):
            stream.append("⚠️ %s: %d titles on streaming is over the cap of %d, nothing changed" % (app, st["capped"], MAX_REMOVE))
    if stream:
        verb = "would delete" if DRY_RUN else "deleted"
        blocks.append(section("Streaming · %s because on %s (%s)" % (verb, " or ".join(PROVIDER_NAMES), REGION), stream))
    skipped = sum(report.get(app, {}).get("skipped", 0) for app in ("radarr", "sonarr"))
    if skipped:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
                       "text": "%d titles skipped: TMDB has no streaming data for them" % skipped}]})
    worth = bool(down or look or stream)
    text = "%s: %d downloaded, %d need a look" % (head, len(down), len(look))
    return worth, text, blocks

def stream_changes(app):
    res, auto_id, to_remove, to_readd, skipped, items = plan(app)
    capped = len(to_remove) if len(to_remove) > MAX_REMOVE else 0
    if capped:
        # a runaway plan means the TMDB data is suspect, so change nothing at all
        removed, remove_failed, readded, readd_failed = [], [], [], []
    else:
        removed, remove_failed = apply(app, res, auto_id, to_remove, remove)
        readded, readd_failed = apply(app, res, auto_id, to_readd, readd)
    print("  %s: removed %d, re-added %d, failed %d, skipped %d%s" % (
        app, len(removed), len(readded), len(remove_failed) + len(readd_failed), skipped,
        "  [SAFETY CAP HIT, %d on streaming, nothing changed]" % capped if capped else ""))
    return items, {"removed": removed, "readded": readded, "failed": remove_failed + readd_failed,
                   "capped": capped}, skipped

def main():
    missing = [k for k, v in (("TMDB_API_KEY", TMDB_KEY), ("RADARR_API_KEY", RADARR_KEY), ("SONARR_API_KEY", SONARR_KEY)) if not v]
    if missing:
        sys.exit("missing env: " + ", ".join(missing))
    print("streaming-sync [%s] region=%s providers=%s" % ("DRY-RUN" if DRY_RUN else "LIVE", REGION, PROVIDER_NAMES))
    day = int(time.time() // 86400)
    report = {"errors": []}
    for app in ("radarr", "sonarr"):
        try:
            items, stream, skipped = stream_changes(app)
            report[app] = dict(collect(app, items, day), streaming=stream, skipped=skipped)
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
    quiet = {"radarr": {"downloaded": [], "attention": [], "missing": 3, "searched": 3, "skipped": 9,
                        "streaming": {"removed": [], "readded": [], "failed": [], "capped": 0}}, "errors": []}
    worth, _, _ = render(quiet, datetime.date(2026, 12, 16))
    assert not worth
    busy = {"radarr": {"downloaded": ["Dune (2021)"], "attention": ["Poltergeist II (1986): No files found are eligible for import"],
                       "missing": 41, "searched": 10, "skipped": 9,
                       "streaming": {"removed": [({"title": "Saltburn", "year": 2023}, ["Amazon Prime Video"])],
                                     "readded": [], "failed": [], "capped": 0}},
            "sonarr": {"downloaded": ["Puffin Rock · 78 episodes"], "attention": [], "missing": 120, "searched": 10,
                       "skipped": 1, "streaming": {"removed": [], "readded": [({"title": "Sanditon"}, [])], "failed": [], "capped": 0}},
            "errors": []}
    worth, text, blocks = render(busy, datetime.date(2026, 12, 16))
    assert worth and blocks[0]["text"]["text"] == "Media · Wed 16 Dec"
    assert [b["text"]["text"].split("\n")[0] for b in blocks[1:-1]][:3] == ["*Downloaded*", "*Needs a look*", "*Missing*"]
    assert blocks[-1]["type"] == "context" and blocks[-1]["elements"][0]["text"].startswith("10 titles skipped")
    if "-v" in sys.argv:
        print(json.dumps({"text": text, "blocks": blocks}, ensure_ascii=False, indent=1))
    print("self-test passed")

if __name__ == "__main__":
    if sys.argv[1:2] == ["--self-test"]:
        self_test()
        sys.exit(0)
    main()
