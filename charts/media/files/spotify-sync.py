"""Sync Spotify artists into Lidarr and monitor only the most played ones.

Every artist you follow or listen to most is added to Lidarr with the TAG tag.
Only your TOP_N most played artists (Spotify's TIME_RANGE) are monitored; the
rest are added unmonitored, and tagged artists that drop out of the top are
unmonitored. Artists tagged KEEP_TAG are never changed. Artists without the
TAG tag (added by hand) are left alone.

Spotify rotates refresh tokens, so the newest one is kept in STATE_FILE.

Run with --self-test to check the planning and token logic without network access.
"""

import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

LIDARR_URL = os.environ.get("LIDARR_URL", "http://lidarr.media.svc.cluster.local:8686").rstrip("/")
LIDARR_KEY = os.environ.get("LIDARR_API_KEY", "")
CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")
ENV_REFRESH = os.environ.get("SPOTIFY_REFRESH_TOKEN", "")
TOP_N = min(int(os.environ.get("TOP_N") or 20), 50)
TIME_RANGE = os.environ.get("TIME_RANGE") or "long_term"
ROOT_FOLDER = os.environ.get("ROOT_FOLDER", "")
TAG = os.environ.get("TAG") or "spotify"
KEEP_TAG = os.environ.get("KEEP_TAG") or "keep"
DRY_RUN = (os.environ.get("DRY_RUN") or "true").lower() != "false"
SLACK_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL = os.environ.get("SLACK_CHANNEL", "")
STATE_FILE = os.environ.get("STATE_FILE", "/state/token.json")
REDIRECT_URI = os.environ.get("REDIRECT_URI", "http://127.0.0.1:8888/callback")
METADATA = "https://api.lidarr.audio/api/v0.4"
UA = "media-spotify-sync/1.0"


class ReauthNeeded(Exception):
    pass


def http(method, url, body=None, headers=None, form=None):
    h = {"User-Agent": UA, **(headers or {})}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=60) as r:
        text = r.read().decode()
    return json.loads(text) if text.strip() else None


def lidarr(method, path, body=None):
    return http(method, f"{LIDARR_URL}/api/v1/{path}", body, {"X-Api-Key": LIDARR_KEY})


def seed_of(token):
    return hashlib.sha256(token.encode()).hexdigest()


def pick_refresh_token(env_token, state):
    """The stored token wins while the secret still holds the token it came from."""
    if state and state.get("seed") == seed_of(env_token) and state.get("refresh_token"):
        return state["refresh_token"]
    return env_token


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_state(refresh_token):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"seed": seed_of(ENV_REFRESH), "refresh_token": refresh_token}, f)
    os.replace(tmp, STATE_FILE)


def access_token():
    refresh = pick_refresh_token(ENV_REFRESH, load_state())
    basic = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    try:
        r = http("POST", "https://accounts.spotify.com/api/token",
                 headers={"Authorization": f"Basic {basic}"},
                 form={"grant_type": "refresh_token", "refresh_token": refresh})
    except urllib.error.HTTPError as e:
        if e.code == 400 and b"invalid_grant" in e.read():
            raise ReauthNeeded() from None
        raise
    if r.get("refresh_token"):
        save_state(r["refresh_token"])
    return r["access_token"]


def spotify(token, path):
    return http("GET", f"https://api.spotify.com/v1/{path}", headers={"Authorization": f"Bearer {token}"})


def spotify_artists(token):
    """Returns ({spotify_id: name} with top artists first, set of top ids)."""
    top = spotify(token, f"me/top/artists?time_range={TIME_RANGE}&limit={TOP_N}")["items"]
    if not top:
        sys.exit("Spotify returned no top artists; refusing to unmonitor everything")
    names = {a["id"]: a["name"] for a in top}
    after = ""
    while True:
        page = spotify(token, "me/following?type=artist&limit=50" + (f"&after={after}" if after else ""))["artists"]
        for a in page["items"]:
            names.setdefault(a["id"], a["name"])
        after = (page.get("cursors") or {}).get("after")
        if not page.get("next") or not after:
            break
    return names, {a["id"] for a in top}


def musicbrainz_ids(spotify_ids):
    """Maps Spotify artist ids to MusicBrainz ids through Lidarr's metadata server."""
    found = {}
    ids = list(spotify_ids)
    for i in range(0, len(ids), 100):
        try:
            for m in http("POST", f"{METADATA}/spotify/lookup", ids[i:i + 100]) or []:
                if m.get("musicbrainzid"):
                    found[m["spotifyid"]] = m["musicbrainzid"]
        except urllib.error.URLError as e:
            print(f"bulk lookup failed, falling back to one by one: {e}")
            break
    for sid in ids:
        if sid in found:
            continue
        try:
            found[sid] = http("GET", f"{METADATA}/spotify/artist/{sid}")["id"]
        except urllib.error.HTTPError as e:
            if e.code != 404:
                print(f"lookup {sid}: HTTP {e.code}")
        time.sleep(0.1)
    return found


def plan(names, top, mbid, artists, tag_id, keep_id):
    """Pure: decides what to change in Lidarr.

    Returns (add [(mbid, name, monitor)], tag [artist], monitor [artist],
    unmonitor [artist], unmapped [name]).
    """
    want, label = {}, {}
    for sid, name in names.items():
        m = mbid.get(sid)
        if m:
            want[m] = want.get(m, False) or sid in top
            label.setdefault(m, name)
    unmapped = [name for sid, name in names.items() if sid not in mbid]
    by_mbid = {a["foreignArtistId"]: a for a in artists}
    add, tag, monitor, unmonitor = [], [], [], []
    for m, w in want.items():
        a = by_mbid.get(m)
        if a is None:
            add.append((m, label[m], w))
            continue
        if keep_id in a.get("tags", []):
            continue
        if tag_id not in a.get("tags", []):
            tag.append(a)
        if w and not a["monitored"]:
            monitor.append(a)
        elif not w and a["monitored"]:
            unmonitor.append(a)
    for a in artists:
        tags = a.get("tags", [])
        if tag_id in tags and keep_id not in tags and a["foreignArtistId"] not in want and a["monitored"]:
            unmonitor.append(a)
    return add, tag, monitor, unmonitor, unmapped


def tag_id_of(label, create):
    for t in lidarr("GET", "tag"):
        if t["label"].lower() == label.lower():
            return t["id"]
    if create and not DRY_RUN:
        return lidarr("POST", "tag", {"label": label})["id"]
    return None


def apply(add, tag, monitor, unmonitor, tag_id):
    failures = []
    folders = lidarr("GET", "rootfolder")
    folder = next((f for f in folders if f["path"].rstrip("/") == ROOT_FOLDER.rstrip("/")), None) if ROOT_FOLDER else None
    folder = folder or (folders[0] if folders else None)
    if add and folder is None:
        sys.exit("Lidarr has no root folder")
    for m, name, w in add:
        try:
            found = lidarr("GET", f"artist/lookup?term={urllib.parse.quote('lidarr:' + m)}")
            if not found:
                raise ValueError("not found in Lidarr metadata")
            a = found[0]
            a.update(
                qualityProfileId=folder["defaultQualityProfileId"],
                metadataProfileId=folder["defaultMetadataProfileId"],
                rootFolderPath=folder["path"], monitored=w,
                monitorNewItems="all" if w else "none", tags=[tag_id],
                addOptions={"monitor": "all" if w else "none", "searchForMissingAlbums": w})
            lidarr("POST", "artist", a)
        except (urllib.error.URLError, ValueError, KeyError) as e:
            failures.append(f"add {name}: {e}")
    if tag:
        try:
            lidarr("PUT", "artist/editor", {"artistIds": [a["id"] for a in tag], "tags": [tag_id], "applyTags": "add"})
        except urllib.error.URLError as e:
            failures.append(f"tag {len(tag)} artists: {e}")
    for group, mode in ((monitor, "all"), (unmonitor, "none")):
        for i in range(0, len(group), 50):
            batch = group[i:i + 50]
            try:
                lidarr("POST", "albumstudio", {
                    "artist": [{"id": a["id"], "monitored": mode == "all"} for a in batch],
                    "monitoringOptions": {"monitor": mode}, "monitorNewItems": mode})
            except urllib.error.URLError as e:
                failures.append(f"set monitor={mode} on {len(batch)} artists: {e}")
    for a in monitor:
        try:
            lidarr("POST", "command", {"name": "ArtistSearch", "artistId": a["id"]})
        except urllib.error.URLError as e:
            failures.append(f"search {a['artistName']}: {e}")
    return failures


def names_line(items, limit=40):
    shown = ", ".join(items[:limit])
    return shown + (f" +{len(items) - limit} more" if len(items) > limit else "")


def message(add, monitor, unmonitor, unmapped, failures):
    started = sorted([n for _, n, w in add if w] + [a["artistName"] for a in monitor])
    stopped = sorted(a["artistName"] for a in unmonitor)
    followed = sorted(n for _, n, w in add if not w)
    sections = [
        ("Monitoring now", started),
        ("Stopped monitoring", stopped),
        (f"Added {len(followed)} artists you follow, not monitored", followed),
        ("Not found in MusicBrainz", sorted(unmapped)),
        ("Failed", failures),
    ]
    head = f"Music · Spotify top {TOP_N}" + (" (dry run)" if DRY_RUN else "")
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": head}}]
    for title, items in sections:
        if items:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*{title}*\n{names_line(items)}"[:3000]}})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
        f"Top artists by Spotify's {TIME_RANGE.replace('_', ' ')} plays. Tag an artist `{KEEP_TAG}` in Lidarr to keep it as it is."}]})
    text = f"{head}: monitoring {len(started)} more, stopped {len(stopped)}, added {len(followed)} unmonitored"
    return text, blocks, any(items for _, items in sections)


def slack(text, blocks=None):
    if not (SLACK_TOKEN and SLACK_CHANNEL):
        return
    r = http("POST", "https://slack.com/api/chat.postMessage",
             {"channel": SLACK_CHANNEL, "text": text, **({"blocks": blocks} if blocks else {})},
             {"Authorization": f"Bearer {SLACK_TOKEN}"})
    if not r.get("ok"):
        print(f"slack: {r.get('error')}")


def main():
    missing = [k for k, v in (("LIDARR_API_KEY", LIDARR_KEY), ("SPOTIFY_CLIENT_ID", CLIENT_ID),
                              ("SPOTIFY_CLIENT_SECRET", CLIENT_SECRET), ("SPOTIFY_REFRESH_TOKEN", ENV_REFRESH)) if not v]
    if missing:
        sys.exit(f"missing env: {', '.join(missing)}")
    try:
        token = access_token()
    except ReauthNeeded:
        url = "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": CLIENT_ID,
            "scope": "user-follow-read user-top-read", "redirect_uri": REDIRECT_URI})
        slack(f"spotify-sync: Spotify refused the refresh token. Authorize again at {url} "
              "and put the new refresh token in the secret.")
        sys.exit("Spotify refresh token rejected (invalid_grant); re-authorize")
    names, top = spotify_artists(token)
    mbid = musicbrainz_ids(names)
    tag_id = tag_id_of(TAG, create=True)
    keep_id = tag_id_of(KEEP_TAG, create=False)
    add, tag, monitor, unmonitor, unmapped = plan(names, top, mbid, lidarr("GET", "artist"), tag_id, keep_id)
    print(f"{len(names)} Spotify artists, {len(top)} top, {len(mbid)} mapped; "
          f"add {len(add)}, tag {len(tag)}, monitor {len(monitor)}, unmonitor {len(unmonitor)}, unmapped {len(unmapped)}"
          + (" (dry run)" if DRY_RUN else ""))
    failures = [] if DRY_RUN else apply(add, tag, monitor, unmonitor, tag_id)
    for f in failures:
        print(f"FAILED {f}")
    text, blocks, changed = message(add, monitor, unmonitor, unmapped, failures)
    if changed:
        slack(text, blocks)
    sys.exit(1 if failures else 0)


def self_test():
    names = {"s1": "Top One", "s2": "Top Two", "s3": "Followed", "s4": "Unmapped", "s5": "Kept", "s6": "Dup"}
    top = {"s1", "s2", "s5"}
    mbid = {"s1": "m1", "s2": "m2", "s3": "m3", "s5": "m5", "s6": "m1"}
    artists = [
        {"id": 2, "foreignArtistId": "m2", "artistName": "Top Two", "monitored": False, "tags": [7]},
        {"id": 3, "foreignArtistId": "m3", "artistName": "Followed", "monitored": True, "tags": []},
        {"id": 5, "foreignArtistId": "m5", "artistName": "Kept", "monitored": False, "tags": [7, 9]},
        {"id": 8, "foreignArtistId": "m8", "artistName": "Dropped", "monitored": True, "tags": [7]},
        {"id": 9, "foreignArtistId": "m9", "artistName": "Kept old", "monitored": True, "tags": [7, 9]},
        {"id": 10, "foreignArtistId": "m10", "artistName": "By hand", "monitored": True, "tags": []},
    ]
    add, tag, monitor, unmonitor, unmapped = plan(names, top, mbid, artists, 7, 9)
    assert add == [("m1", "Top One", True)], add  # s6 shares m1, deduped, still wanted
    assert [a["id"] for a in tag] == [3], tag
    assert [a["id"] for a in monitor] == [2], monitor
    assert sorted(a["id"] for a in unmonitor) == [3, 8], unmonitor  # keep (5, 9) and by hand (10) untouched
    assert unmapped == ["Unmapped"], unmapped
    _, _, monitor, unmonitor, _ = plan(names, top, mbid, artists, 7, None)
    assert [a["id"] for a in monitor] == [2, 5] and sorted(a["id"] for a in unmonitor) == [3, 8, 9]

    assert pick_refresh_token("env", None) == "env"
    assert pick_refresh_token("env", {"seed": seed_of("env"), "refresh_token": "new"}) == "new"
    assert pick_refresh_token("rotated-by-hand", {"seed": seed_of("env"), "refresh_token": "new"}) == "rotated-by-hand"

    text, blocks, changed = message([("m1", "Top One", True), ("m3", "Followed", False)], [], [], [], [])
    assert changed and "Top One" in blocks[1]["text"]["text"] and "Followed" in blocks[2]["text"]["text"]
    assert not message([], [], [], [], [])[2]
    assert names_line([str(i) for i in range(45)]).endswith("+5 more")
    print("self-test passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
        sys.exit(0)
    main()
