"""Sync Spotify data exports into Lidarr and Plex.

Each person in PEOPLE has their unzipped Spotify "Download your data" export in
EXPORTS_DIR/<name>, put there by hand or taken from Slack. With SLACK_BOT_TOKEN and
SLACK_CHANNEL set, each run first reads the channel's last 30 days for messages
this same bot posted with metadata {"event_type": "spotify_export",
"event_payload": {"person": "<name>", "file_id": "F..."}}. The newest zip per
person that was not taken before is checked (size, file count, no unsafe paths or
symlinks), only its YourLibrary.json, playlist and streaming history files are unpacked,
and it replaces EXPORTS_DIR/<name>, keeping the old export as EXPORTS_DIR/.<name>.previous.
Taken file ids are kept in EXPORTS_DIR/.slack-taken.json; a zip that fails the
checks is marked taken too, so it is reported once and not fetched again.

From each export:

- their topN most played artists (summed over the streaming history) are added
  to Lidarr with the TAG tag and fully monitored. Tagged artists that drop out
  of everyone's top lists are unmonitored;
- every album holding a liked song is monitored on its own, so the artist is
  added (if needed) without monitoring the rest of their catalogue;
- followed artists are added unmonitored;
- the albums and artists of songs in their playlists are handled like liked songs;
- with playlist on, liked songs already in Plex go into a "<Name> · Liked songs"
  playlist and each Spotify playlist into "<Name> · <playlist>", in Spotify's order.
  Songs not downloaded yet are added on a later run and moved to their place; nothing
  is removed, and only playlists with these titles are touched.

Every artist from a person's export also gets that person's name as a tag
(caleb, tracey), so Lidarr shows whose it is. Artists tagged KEEP_TAG are never
changed, and artists without TAG (added by hand, even with a person tag) are left
alone. Any artist with a person tag lives in the Lidarr root folder named after
that person (…/caleb), or in …/shared when several people have it, so each
person's Plex library holds only their music. The run is idempotent, so it can
run daily.

Nobody is unmonitored in a run where anything failed, a person's export holds no
plays, songs or followed artists, or it holds under half the artists of
their .previous export (remove EXPORTS_DIR/.<name>.previous to accept it).

When several artists share a name, the one they play is told apart by the Spotify id or the titles in
the export. ARTIST_IDS (JSON, {artist name: MusicBrainz id}) settles a name by hand.

LIDARR_SETTINGS (JSON) holds Lidarr's own settings, applied at the start of each
run: a qualityProfile {name, allowed, cutoff} made the default of every rootFolder,
a metadataProfile {name, primaryTypes} limiting which release types are listed,
the default delayProfile [{protocol, delay}] in order of preference, indexer
priorities by name, config pages to merge ({naming: {renameTracks: true}}), metadata
writers to set by name ({enable, fields}), and the download clients and connections
that must exist (they hold keys, so they are checked, not created).

With STOP_AFTER (seconds) set, lookups and artist adds stop once it has passed and
carry on in the next run, so a first run with hundreds of artists ends cleanly.

Run with --self-test to check the parsing and planning without network access.
"""

import fnmatch
import glob
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter

LIDARR_URL = os.environ.get("LIDARR_URL", "http://lidarr.media.svc.cluster.local:8686").rstrip("/")
LIDARR_KEY = os.environ.get("LIDARR_API_KEY", "")
EXPORTS_DIR = os.environ.get("EXPORTS_DIR", "/exports")
PEOPLE = json.loads(os.environ.get("PEOPLE") or "[]")
ROOT_FOLDER = os.environ.get("ROOT_FOLDER", "")
TAG = os.environ.get("TAG") or "spotify"
KEEP_TAG = os.environ.get("KEEP_TAG") or "keep"
DRY_RUN = (os.environ.get("DRY_RUN") or "true").lower() != "false"
LIDARR_SETTINGS = json.loads(os.environ.get("LIDARR_SETTINGS") or "{}")
SLACK_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL = os.environ.get("SLACK_CHANNEL", "")
PLEX_URL = os.environ.get("PLEX_URL", "http://plex.media.svc.cluster.local:32400").rstrip("/")
PLEX_SECTION = os.environ.get("PLEX_MUSIC_SECTION", "")
UA = "media-spotify-sync/1.0"
PLAY_FILES = ("StreamingHistory*.json", "Streaming_History_Audio_*.json")
PLAYLIST = re.compile(r"Playlist\d+\.json")
STOP_AT = time.time() + float(os.environ.get("STOP_AFTER") or "inf")
TAKEN_FILE = ".slack-taken.json"
ZIP_MAX = 256 << 20  # the download, and each file in it
ZIP_TOTAL = 1 << 30
ZIP_MEMBERS = 2000


ARTIST_IDS = {}  # {artist key: MusicBrainz id}, filled below norm()


def http(method, url, body=None, headers=None):
    h = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=120) as r:
        text = r.read().decode()
    return json.loads(text) if text.strip() else None


def lidarr(method, path, body=None):
    return http(method, f"{LIDARR_URL}/api/v1/{path}", body, {"X-Api-Key": LIDARR_KEY})


def norm(s):
    """Loose name key: no accents, brackets, "- Remastered" tails, punctuation or case."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", s)
    s = re.sub(r"\s+-\s+.*$", "", s)
    s = s.replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", "", s)


ARTIST_IDS.update({norm(k): v for k, v in json.loads(os.environ.get("ARTIST_IDS") or "{}").items()})


def read_export(folder):
    """Returns (ms played per artist, liked [(artist, album, track)], followed [artist], playlists [(name, songs)]).

    Playlist songs are (artist, album, track) in Spotify's order; episodes, audiobooks, local files and
    empty playlists are left out. Playlists are ordered by their first added song, so same-named ones
    keep their order between exports.
    """
    plays = Counter()
    for path in [p for pat in PLAY_FILES for p in glob.glob(os.path.join(folder, "**", pat), recursive=True)]:
        with open(path, encoding="utf-8") as f:
            for p in json.load(f):
                artist = p.get("artistName") or p.get("master_metadata_album_artist_name")
                if artist:
                    plays[artist] += int(p.get("msPlayed") or p.get("ms_played") or 0)
    liked, followed = [], []
    for path in glob.glob(os.path.join(folder, "**", "YourLibrary.json"), recursive=True):
        with open(path, encoding="utf-8") as f:
            lib = json.load(f)
        liked += [(t["artist"], t.get("album") or "", t.get("track") or "") for t in lib.get("tracks") or [] if t.get("artist")]
        followed += [a["name"] for a in lib.get("artists") or [] if a.get("name")]
    lists = []
    for path in sorted(glob.glob(os.path.join(folder, "**", "Playlist*.json"), recursive=True)):
        if not PLAYLIST.fullmatch(os.path.basename(path)):
            continue
        with open(path, encoding="utf-8") as f:
            for p in json.load(f).get("playlists") or []:
                items = [i for i in p.get("items") or [] if isinstance(i.get("track"), dict) and i["track"].get("artistName")]
                if items:
                    songs = [(t["artistName"], t.get("albumName") or "", t.get("trackName") or "") for t in (i["track"] for i in items)]
                    lists.append((min(i.get("addedDate") or "" for i in items), p.get("name") or "", songs))
    return plays, liked, followed, [(n, s) for _, n, s in sorted(lists, key=lambda x: x[0])]


def read_hints(folder, hints):
    """Adds what tells same-named artists apart to hints {artist key: {"spotify": id, "titles": Counter}}."""
    def titles(artist, *names):
        for t in names:
            if artist and t:
                hints.setdefault(norm(artist), {}).setdefault("titles", Counter())[t] += 1
    for path in glob.glob(os.path.join(folder, "**", "*.json"), recursive=True):
        base = os.path.basename(path)
        if base != "YourLibrary.json" and not any(fnmatch.fnmatchcase(base, p) for p in PLAY_FILES):
            continue
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if base != "YourLibrary.json":
            for p in data:
                titles(p.get("artistName") or p.get("master_metadata_album_artist_name"),
                       p.get("trackName") or p.get("master_metadata_track_name"), p.get("master_metadata_album_album_name"))
            continue
        for t in data.get("tracks") or []:
            titles(t.get("artist"), t.get("album"))
        for a in data.get("artists") or []:
            if a.get("name") and a.get("uri"):
                hints.setdefault(norm(a["name"]), {})["spotify"] = a["uri"].rsplit(":", 1)[-1]


def top_artists(plays, n):
    return [a for a, _ in sorted(plays.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]


def unmonitor_guard(name, export, previous):
    """Pure: why this person's export must block unmonitoring, or None.

    export and previous: read_export results for the export and for the one it replaced.
    """
    def keys(e):
        return {norm(a) for a in [*e[0], *(t[0] for t in e[1]), *e[2], *(t[0] for _, s in e[3] for t in s)]}
    cur, old = keys(export), keys(previous)
    if not cur:
        return f"{name}: no plays, songs or followed artists in the export; not unmonitoring anyone"
    if 2 * len(cur) < len(old):
        return (f"{name}: export has {len(cur)} artists, under half of the {len(old)} in the one before; not unmonitoring "
                f"anyone. If it is right, remove {os.path.join(EXPORTS_DIR, '.' + name + '.previous')}")
    return None


def plan(names, top, liked, mbid, artists, tag_id, keep_id):
    """Pure: decides which artists to add, tag, monitor and unmonitor in Lidarr.

    names: {key: display name}; top and liked: sets of keys; mbid: {key: MusicBrainz id}.
    Liked-only artists stay monitored (their liked albums need it) unless they still
    carry the monitor-everything setting from an earlier top spot.
    Returns (add [(mbid, name, monitor)], tag, monitor, unmonitor, unmapped [name]).
    """
    want, label, keyed = {}, {}, {}
    for k, name in names.items():
        m = mbid.get(k)
        if m:
            want[m] = want.get(m, False) or k in top
            label.setdefault(m, name)
            keyed.setdefault(m, set()).add(k)
    unmapped = sorted(name for k, name in names.items() if k not in mbid)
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
        is_liked = bool(keyed[m] & liked)
        if w and (not a["monitored"] or a.get("monitorNewItems") != "all"):
            monitor.append(a)
        elif not w and a["monitored"] and (not is_liked or a.get("monitorNewItems") == "all"):
            unmonitor.append(a)
    for a in artists:
        tags = a.get("tags", [])
        if tag_id in tags and keep_id not in tags and a["foreignArtistId"] not in want and a["monitored"]:
            unmonitor.append(a)
    return add, tag, monitor, unmonitor, unmapped


def plan_albums(liked, artists, albums_of):
    """Pure: liked (artist, album) pairs to Lidarr albums, asking albums_of once per artist.

    Returns (albums to monitor, artists to switch on [artist], unmatched [(artist, album)]).
    An artist not in Lidarr yet is unmatched until a later run finds it.
    """
    by_name = {norm(a["artistName"]): a for a in artists}
    monitor, switch_on, unmatched, seen = [], {}, [], {}
    for artist, album in sorted({(a, b) for a, b, _ in liked if norm(a) and norm(b)}):
        a = by_name.get(norm(artist))
        if a and a["id"] not in seen:
            seen[a["id"]] = albums_of(a["id"])
        hit = next((x for x in seen[a["id"]] if norm(x["title"]) == norm(album)), None) if a else None
        if hit is None:
            unmatched.append((artist, album))
            continue
        if not hit["monitored"]:
            monitor.append(hit)
        if not a["monitored"]:
            switch_on[a["id"]] = a
    return monitor, list(switch_on.values()), unmatched


def playlist_keys(songs, tracks):
    """Pure: Plex ratingKeys of songs in their order, each once, and how many songs are not in Plex yet."""
    index = {(norm(t.get("grandparentTitle")), norm(t.get("title"))): str(t["ratingKey"]) for t in tracks}
    keys, seen, missing = [], set(), 0
    for artist, _, track in songs:
        k = index.get((norm(artist), norm(track)))
        if k is None:
            missing += 1
        elif k not in seen:
            seen.add(k)
            keys.append(k)
    return keys, missing


def moves(want, order, new):
    """Pure: [(key, key to put it after, or None for the top)] that put the new keys where want has them.

    want: keys in Spotify's order; order: the playlist's keys, with the new ones appended at the end.
    """
    order, placed, out = list(order), set(order) - new, []
    for i, k in enumerate(want):
        if k not in new:
            continue
        after = next((p for p in reversed(want[:i]) if p in placed), None)
        placed.add(k)
        cur = order.index(k)
        order.pop(cur)
        pos = order.index(after) + 1 if after else 0
        order.insert(pos, k)
        if pos != cur:
            out.append((k, after))
    return out


def playlist_titles(person, names):
    """Pure: Plex titles for the liked songs playlist, then one per Spotify playlist name, all different."""
    out, seen = [], set()
    for n in ["Liked songs", *names]:
        base = f"{person} · {n.strip() or 'Playlist'}"
        title, i = base, 1
        while title.casefold() in seen:
            i += 1
            title = f"{base} ({i})"
        seen.add(title.casefold())
        out.append(title)
    return out


def person_tags(keys_by_tag, mbid):
    """Pure: {MusicBrainz id: {person tag id}} from {person tag id: {artist key}}."""
    out = {}
    for t, keys in keys_by_tag.items():
        for k in keys:
            if k in mbid:
                out.setdefault(mbid[k], set()).add(t)
    return out


def tag_people(owners, artists):
    """Pure: {person tag id: [artist id]} for Lidarr artists missing their person tag."""
    out = {}
    for a in artists:
        for t in owners.get(a["foreignArtistId"], ()):
            if t not in a.get("tags", []):
                out.setdefault(t, []).append(a["id"])
    return out


def home(folders, people):
    """Pure: the root folder path for an artist owned by these person names, or None."""
    want = people[0] if len(people) == 1 else "shared" if people else None
    return next((f["path"] for f in folders if os.path.basename(f["path"].rstrip("/")).lower() == want), None)


def placement(artists, labels, folders):
    """Pure: {root folder path: [artist id]} for person-tagged artists outside their home."""
    moves = {}
    for a in artists:
        target = home(folders, sorted(labels[t] for t in a.get("tags", []) if t in labels))
        if target and (a.get("rootFolderPath") or "").rstrip("/") != target.rstrip("/"):
            moves.setdefault(target, []).append(a["id"])
    return moves


def tag_id_of(label, create):
    for t in lidarr("GET", "tag"):
        if t["label"].lower() == label.lower():
            return t["id"]
    if create and not DRY_RUN:
        return lidarr("POST", "tag", {"label": label})["id"]
    return None


def late():
    return time.time() > STOP_AT


def pick_artist(name, same, hint, albums_named):
    """Which of Lidarr's same-named artists is the one they play: by Spotify id, else by release titles they
    know, else the first. albums_named(title) looks up releases in Lidarr."""
    if len(same) < 2:
        return same[0] if same else None
    sid = hint.get("spotify")
    for a in same:
        if sid and any(re.search(rf"/artist/{re.escape(sid)}(\W|$)", x.get("url") or "") for x in a.get("links") or []):
            return a
    ids, hits = {a["foreignArtistId"] for a in same}, Counter()
    for title, _ in (hint.get("titles") or Counter()).most_common(6):
        for x in albums_named(title):
            i = (x.get("artist") or {}).get("foreignArtistId") or x.get("foreignArtistId")
            if i in ids and norm(x.get("title")) == norm(title):
                hits[i] += 1
                break
    best = hits.most_common(1)[0][0] if hits else same[0]["foreignArtistId"]
    print(f"{name}: {len(same)} artists have this name; took {best}" + ("" if hits else ", nothing tells them apart"))
    return next(a for a in same if a["foreignArtistId"] == best)


def lookup_mbids(names, artists, hints=None):
    """Name to MusicBrainz id: an artist already in Lidarr first, else Lidarr's lookup.

    ARTIST_IDS settles a name by hand; hints (read_hints) tell same-named artists apart.
    Returns ({key: MusicBrainz id}, {MusicBrainz id: looked-up artist}). Names not looked up
    because STOP_AFTER passed wait for the next run.
    """
    have = {norm(a["artistName"]): a["foreignArtistId"] for a in artists}
    found, looked = {}, {}
    for k, name in names.items():
        if k in have:
            found[k] = have[k]
            continue
        if late():
            continue
        try:
            fixed = ARTIST_IDS.get(k)
            rs = lidarr("GET", f"artist/lookup?term={urllib.parse.quote('lidarr:' + fixed if fixed else name)}") or []
            same = [r for r in rs if r.get("foreignArtistId") == fixed or not fixed and norm(r.get("artistName")) == k]
            r = pick_artist(name, same, (hints or {}).get(k, {}),
                            lambda t, n=name: lidarr("GET", f"album/lookup?term={urllib.parse.quote(f'{n} {t}')}") or [])
            if r:
                found[k] = r["foreignArtistId"]
                looked[r["foreignArtistId"]] = r
        except (OSError, ValueError) as e:
            print(f"lookup {name}: {e}")
    return found, looked


def apply_artists(add, tag, monitor, unmonitor, tag_id, owners, labels, looked):
    failures = []
    folders = lidarr("GET", "rootfolder")
    folder = next((f for f in folders if f["path"].rstrip("/") == ROOT_FOLDER.rstrip("/")), None) if ROOT_FOLDER else None
    folder = folder or (folders[0] if folders else None)
    if add and folder is None:
        sys.exit("Lidarr has no root folder")
    for i, (m, name, w) in enumerate(add):
        if late():
            print(f"STOP_AFTER passed: {len(add) - i} artists left to add in the next run")
            break
        try:
            a = looked.get(m) or next(iter(lidarr("GET", f"artist/lookup?term={urllib.parse.quote('lidarr:' + m)}") or []), None)
            if not a:
                raise ValueError("not found in Lidarr metadata")
            path = home(folders, sorted(labels[t] for t in owners.get(m, ()) if t in labels)) or folder["path"]
            base = next(f for f in folders if f["path"] == path)
            a.update(
                qualityProfileId=base["defaultQualityProfileId"],
                metadataProfileId=base["defaultMetadataProfileId"],
                rootFolderPath=path, monitored=w,
                monitorNewItems="all" if w else "none", tags=[tag_id, *sorted(owners.get(m, ()))],
                addOptions={"monitor": "all" if w else "none", "searchForMissingAlbums": w})
            lidarr("POST", "artist", a)
        except (OSError, ValueError, KeyError) as e:
            failures.append(f"add {name}: {e}")
    if tag:
        try:
            lidarr("PUT", "artist/editor", {"artistIds": [a["id"] for a in tag], "tags": [tag_id], "applyTags": "add"})
        except (OSError, ValueError) as e:
            failures.append(f"tag {len(tag)} artists: {e}")
    for group, mode in ((monitor, "all"), (unmonitor, "none")):
        for i in range(0, len(group), 50):
            batch = group[i:i + 50]
            try:
                lidarr("POST", "albumstudio", {
                    "artist": [{"id": a["id"], "monitored": mode == "all"} for a in batch],
                    "monitoringOptions": {"monitor": mode}, "monitorNewItems": mode})
            except (OSError, ValueError) as e:
                failures.append(f"set monitor={mode} on {len(batch)} artists: {e}")
    for a in monitor:
        try:
            lidarr("POST", "command", {"name": "ArtistSearch", "artistId": a["id"]})
        except (OSError, ValueError) as e:
            failures.append(f"search {a['artistName']}: {e}")
    return failures


def apply_albums(monitor, switch_on, size=50):
    """Switches the artists on, then monitors and searches the albums, size at a time. Returns failures.

    Albums left unmonitored by a failure are planned again in the next run.
    """
    try:
        for i in range(0, len(switch_on), size):
            lidarr("PUT", "artist/editor", {"artistIds": [a["id"] for a in switch_on[i:i + size]], "monitored": True, "monitorNewItems": "none"})
    except (OSError, ValueError) as e:
        return [f"switch on {len(switch_on)} artists for their albums: {e}"]
    failures = []

    def switch(ids):
        """Monitors ids and returns the ones Lidarr still has.

        A refresh can drop an album after it was listed, and one dropped id fails the whole batch.
        """
        try:
            lidarr("PUT", "album/monitor", {"albumIds": ids, "monitored": True})
            return ids
        except urllib.error.HTTPError as e:
            if e.code != 500:
                raise
            if len(ids) == 1:
                print(f"album {ids[0]} is gone from Lidarr; the next run looks again")
                return []
            half = len(ids) // 2
            return switch(ids[:half]) + switch(ids[half:])

    for i in range(0, len(monitor), size):
        ids = [x["id"] for x in monitor[i:i + size]]
        try:
            listed, ids = ids, switch(ids)
            if not ids and len(listed) > 1:
                failures.append(f"monitor {len(listed)} albums: Lidarr refused every one")
            if ids:
                lidarr("POST", "command", {"name": "AlbumSearch", "albumIds": ids})
        except (OSError, ValueError) as e:
            failures.append(f"monitor {len(ids)} albums: {e}")
    return failures


def plex(method, path, token):
    return http(method, f"{PLEX_URL}{path}", headers={"X-Plex-Token": token}) or {}


def plex_token(name):
    return os.environ.get("PLEX_TOKEN_" + re.sub(r"[^A-Z0-9]", "_", name.upper())) or os.environ.get("PLEX_TOKEN", "")


def playlist_items(pl, token):
    """[(playlistItemID, ratingKey)] of a Plex playlist, in its order."""
    items = plex("GET", f"/playlists/{pl['ratingKey']}/items", token)["MediaContainer"].get("Metadata", [])
    return [(str(t["playlistItemID"]), str(t["ratingKey"])) for t in items]


def sync_playlists(name, lists):
    """Keeps a Plex playlist per (title, songs) in name's own Plex account, in the songs' order.

    Songs that reach Plex on a later run are added and moved to their place; nothing is removed.
    Returns ([(title, songs added, songs not in Plex yet)], failures).
    """
    token = plex_token(name)
    if not token:
        raise ValueError("no PLEX_TOKEN")
    sections = plex("GET", "/library/sections", token)["MediaContainer"].get("Directory", [])
    section = next((s["key"] for s in sections if (s["key"] == PLEX_SECTION if PLEX_SECTION else s["type"] == "artist")), None)
    if section is None:
        raise ValueError("no Plex music library")
    tracks = plex("GET", f"/library/sections/{section}/all?type=10", token)["MediaContainer"].get("Metadata", [])
    have = {p["title"]: p for p in plex("GET", "/playlists?playlistType=audio", token)["MediaContainer"].get("Metadata", [])}
    machine, done, failures = None, [], []
    for title, songs in lists:
        try:
            want, missing = playlist_keys(songs, tracks)
            pl = have.get(title)
            order = [k for _, k in playlist_items(pl, token)] if pl else []
            inside = set(order)
            add = [k for k in want if k not in inside]
            if add and not DRY_RUN:
                machine = machine or plex("GET", "/identity", token)["MediaContainer"]["machineIdentifier"]
                for i in range(0, len(add), 100):
                    uri = urllib.parse.quote(f"server://{machine}/com.plexapp.plugins.library/library/metadata/{','.join(add[i:i + 100])}", safe="")
                    if pl is None:
                        pl = plex("POST", f"/playlists?type=audio&smart=0&title={urllib.parse.quote(title)}&uri={uri}", token)["MediaContainer"]["Metadata"][0]
                    else:
                        plex("PUT", f"/playlists/{pl['ratingKey']}/items?uri={uri}", token)
                if order:
                    items, ids = playlist_items(pl, token), {}
                    for item, k in items:
                        ids.setdefault(k, item)
                    for k, after in moves(want, [k for _, k in items], set(add)):
                        plex("PUT", f"/playlists/{pl['ratingKey']}/items/{ids[k]}/move" + (f"?after={ids[after]}" if after else ""), token)
            done.append((title, len(add), missing))
        except (OSError, ValueError, KeyError) as e:
            failures.append(f"{title}: {e}")
    return done, failures


def names_line(items, limit=10):
    shown = ", ".join(items[:limit])
    return shown + (f" +{len(items) - limit} more" if len(items) > limit else "")


def message(add, monitor, unmonitor, albums, unmatched, playlists, failures, left=()):
    """playlists: [(person, title, songs added, songs not in Plex yet)]; left: names of artists still to add."""
    started = sorted([n for _, n, w in add if w] + [a["artistName"] for a in monitor])
    stopped = sorted(a["artistName"] for a in unmonitor)
    added = sorted(n for _, n, w in add if not w)
    per = {}
    for who, _, k, m in playlists:
        n, a, w = per.get(who, (0, 0, 0))
        per[who] = (n + (k > 0), a + k, w + m)
    sections = [
        ("Monitoring now", started),
        ("Stopped monitoring", stopped),
        ("Added, not monitored", added),
        ("Still to add, next run", sorted(left)),
        ("Albums now monitored", sorted(f"{x.get('artistName') or ''} - {x['title']}".lstrip(" -") for x in albums)),
        ("Albums not in Lidarr yet", [f"{a} - {b}" for a, b in unmatched]),
        ("Playlists", [f"{who}: +{a} songs in {n} playlists, {w} waiting for Plex" for who, (n, a, w) in per.items() if a]),
        ("Failed", failures),
    ]
    head = "Music · Spotify exports" + (" (dry run)" if DRY_RUN else "")
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": head}}]
    for title, items in sections:
        if items:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*{title}* ({len(items)})\n{names_line(items)}"[:3000]}})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
        f"From each person's Spotify data export. Tag an artist `{KEEP_TAG}` in Lidarr to keep it as it is."}]})
    text = f"{head}: monitoring {len(started)} more artists, stopped {len(stopped)}, {len(albums)} albums"
    changed = any(items for title, items in sections if title != "Albums not in Lidarr yet")
    return text, blocks, changed


def slack(text, blocks=None):
    if not (SLACK_TOKEN and SLACK_CHANNEL):
        return
    r = http("POST", "https://slack.com/api/chat.postMessage",
             {"channel": SLACK_CHANNEL, "text": text, **({"blocks": blocks} if blocks else {})},
             {"Authorization": f"Bearer {SLACK_TOKEN}"})
    if not r.get("ok"):
        print(f"slack: {r.get('error')}")


def slack_api(method, params):
    r = http("GET", f"https://slack.com/api/{method}?{urllib.parse.urlencode(params)}",
             headers={"Authorization": f"Bearer {SLACK_TOKEN}"}) or {}
    if not r.get("ok"):
        raise ValueError(f"Slack {method}: {r.get('error')}")
    return r


def history(call, channel, oldest):
    """Every message in channel since oldest, following the cursor."""
    msgs, cursor = [], None
    while True:
        r = call("conversations.history", {"channel": channel, "oldest": oldest, "include_all_metadata": "true",
                                           "limit": 200, **({"cursor": cursor} if cursor else {})})
        msgs += r.get("messages") or []
        cursor = (r.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return msgs


def pick_exports(msgs, me, people, taken):
    """Pure: {person name: file id} of the newest spotify_export message per person that this bot posted.

    me: auth.test's bot_id and user_id. A person whose newest file id is in taken {name: id} is left out.
    """
    names = {p["name"].lower(): p["name"] for p in people}
    newest = {}
    for m in msgs:
        meta = m.get("metadata") or {}
        mine = (me.get("bot_id") and m.get("bot_id") == me["bot_id"]) or (me.get("user_id") and m.get("user") == me["user_id"])
        if not mine or meta.get("event_type") != "spotify_export":
            continue
        payload = meta.get("event_payload") or {}
        name, fid, ts = names.get(str(payload.get("person") or "").lower()), payload.get("file_id"), float(m.get("ts") or 0)
        if name and fid and ts > newest.get(name, (0, ""))[0]:
            newest[name] = (ts, fid)
    return {n: fid for n, (_, fid) in newest.items() if taken.get(n) != fid}


class BadExport(ValueError):
    """A Slack export that will never pass, so it is marked taken and not fetched again."""


def copy_capped(src, f, limit):
    left = limit
    while chunk := src.read(1 << 20):
        left -= len(chunk)
        if left < 0:
            raise BadExport(f"over {limit} bytes")
        f.write(chunk)


def download(url, dest, limit=ZIP_MAX):
    u = urllib.parse.urlsplit(url)
    # the request carries the bot token
    if u.scheme != "https" or not (u.hostname or "").endswith(".slack.com"):
        raise ValueError(f"not a Slack file URL: {u.scheme}://{u.hostname}")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Authorization": f"Bearer {SLACK_TOKEN}"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
        copy_capped(r, f, limit)


def check_zip(path, limit=ZIP_MAX, total=ZIP_TOTAL, count=ZIP_MEMBERS):
    """The Spotify files to unpack from an export zip; raises BadExport when it looks unsafe or holds none.

    limit caps each file, total all files unpacked, count the number of entries.
    """
    if os.path.getsize(path) > ZIP_MAX or not zipfile.is_zipfile(path):
        raise BadExport(f"not a zip file of at most {ZIP_MAX >> 20} MiB")
    with zipfile.ZipFile(path) as z:
        infos = z.infolist()
    if len(infos) > count or sum(i.file_size for i in infos) > total:
        raise BadExport(f"more than {count} entries or {total} bytes unpacked")
    seen, keep = set(), []
    for i in infos:
        n = i.filename
        if n in seen or n.startswith("/") or "\\" in n or re.match(r"[A-Za-z]:", n) or ".." in n.split("/"):
            raise BadExport(f"unsafe or duplicate name {n!r}")
        if stat.S_ISLNK(i.external_attr >> 16) or i.file_size > limit:
            raise BadExport(f"{n!r} is a symlink or over {limit} bytes")
        seen.add(n)
        base = n.rsplit("/", 1)[-1]
        if base == "YourLibrary.json" or PLAYLIST.fullmatch(base) or any(fnmatch.fnmatchcase(base, p) for p in PLAY_FILES):
            keep.append(n)
    if not keep:
        raise BadExport("no YourLibrary.json, playlists or streaming history in it")
    return keep


def unpack(path, members, dest, limit=ZIP_MAX):
    """Writes only members into dest, reading at most limit bytes of each."""
    with zipfile.ZipFile(path) as z:
        for n in members:
            out = os.path.join(dest, *n.split("/"))
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with z.open(n) as src, open(out, "wb") as f:
                copy_capped(src, f, limit)


def swap(exports, name, fresh):
    """Moves fresh to exports/name, keeping the export it replaces as exports/.name.previous."""
    cur, prev = os.path.join(exports, name), os.path.join(exports, f".{name}.previous")
    if os.path.isdir(prev):
        shutil.rmtree(prev)
    moved = os.path.exists(cur)
    if moved:
        os.rename(cur, prev)
    try:
        os.rename(fresh, cur)
    except OSError:
        if moved:
            os.rename(prev, cur)
        raise


def fetch_exports(exports, people, call, fetch, now):
    """Swaps in each person's newest Spotify export zip this bot posted in SLACK_CHANNEL. Returns failures."""
    taken_path = os.path.join(exports, TAKEN_FILE)
    try:
        me = call("auth.test", {})
        msgs = history(call, SLACK_CHANNEL, f"{now - 30 * 86400:.0f}")
        taken = {}
        if os.path.exists(taken_path):
            with open(taken_path, encoding="utf-8") as f:
                taken = json.load(f)
    except Exception as e:
        return [f"Spotify exports from Slack: {e}"]
    for old in glob.glob(os.path.join(exports, ".incoming-*")):
        shutil.rmtree(old, ignore_errors=True)
    new, before, failures = pick_exports(msgs, me, people, taken), dict(taken), []
    for p in people:
        name, fid, work = p["name"], new.get(p["name"]), None
        if not fid:
            print(f"{name}: no new Spotify export in Slack")
            continue
        try:
            work = tempfile.mkdtemp(prefix=f".incoming-{name}-", dir=exports)
            zpath, fresh = os.path.join(work, "export.zip"), os.path.join(work, "export")
            fetch(call("files.info", {"file": fid})["file"]["url_private_download"], zpath)
            unpack(zpath, check_zip(zpath), fresh)
            try:
                read_export(fresh)
            except Exception as e:
                raise BadExport(f"unreadable: {e}") from e
            swap(exports, name, fresh)
            taken[name] = fid
            print(f"{name}: took Spotify export {fid} from Slack")
        except BadExport as e:
            taken[name] = fid
            failures.append(f"{name}: refused Spotify export {fid} from Slack (not retried): {e}")
        except Exception as e:
            failures.append(f"{name}: could not take Spotify export {fid} from Slack, kept the old one: {e}")
        finally:
            if work:
                shutil.rmtree(work, ignore_errors=True)
    if taken != before:
        try:
            with open(taken_path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(taken, f, indent=1, sort_keys=True)
            os.replace(taken_path + ".tmp", taken_path)
        except OSError as e:
            failures.append(f"save {taken_path}: {e}")
    return failures


def quality_items(items, allowed):
    """Pure: the profile's items with only the named groups or qualities allowed."""
    out = json.loads(json.dumps(items))
    for i in out:
        on = (i.get("name") or i["quality"]["name"]) in allowed
        i["allowed"] = on
        for j in i.get("items", []):
            j["allowed"] = on
    return out


def item_id(items, name):
    return next(i.get("id") or i["quality"]["id"] for i in items if (i.get("name") or i["quality"]["name"]) == name)


def delay_items(items, wanted):
    """Pure: delay items reordered and timed as wanted [{protocol, delay}]."""
    by = {i["name"].lower(): dict(i) for i in items}
    out = []
    for w in wanted:
        i = by.pop(w["protocol"].lower())
        i.update(delay=int(w.get("delay", 0)), allowed=True)
        out.append(i)
    return out + list(by.values())


def writer_fields(fields, want):
    """Pure: a metadata writer's fields with the values in want {name: value} set."""
    return [dict(f, value=want.get(f["name"], f.get("value"))) for f in fields]


def apply_settings(cfg):
    """Brings Lidarr in line with LIDARR_SETTINGS. Returns failures."""
    failures = []
    qp = cfg.get("qualityProfile")
    pid = None
    if qp:
        profiles = lidarr("GET", "qualityprofile")
        cur = next((x for x in profiles if x["name"] == qp["name"]), None)
        base = cur or {k: v for k, v in profiles[0].items() if k != "id"}
        items = quality_items(base["items"], set(qp["allowed"]))
        body = dict(base, name=qp["name"], items=items, upgradeAllowed=True, cutoff=item_id(items, qp["cutoff"]))
        if cur is None:
            pid = lidarr("POST", "qualityprofile", body)["id"]
        else:
            pid = cur["id"]
            if (cur["items"], cur["cutoff"], cur["upgradeAllowed"]) != (body["items"], body["cutoff"], True):
                lidarr("PUT", f"qualityprofile/{pid}", body)
    mp = cfg.get("metadataProfile")
    if mp:
        cur = next(x for x in lidarr("GET", "metadataprofile") if x["name"] == mp["name"])
        types = [dict(t, allowed=t["albumType"]["name"] in mp["primaryTypes"]) for t in cur["primaryAlbumTypes"]]
        if types != cur["primaryAlbumTypes"]:
            lidarr("PUT", f"metadataprofile/{cur['id']}", dict(cur, primaryAlbumTypes=types))
    folders = lidarr("GET", "rootfolder")
    meta = folders[0]["defaultMetadataProfileId"] if folders else 1
    for path in cfg.get("rootFolders", []):
        f = next((x for x in folders if x["path"].rstrip("/") == path.rstrip("/")), None)
        try:
            if f is None:
                lidarr("POST", "rootfolder", {"name": os.path.basename(path.rstrip("/")).title(), "path": path,
                                              "defaultQualityProfileId": pid or 1, "defaultMetadataProfileId": meta,
                                              "defaultMonitorOption": "all", "defaultNewItemMonitorOption": "all", "defaultTags": []})
            elif pid and f["defaultQualityProfileId"] != pid:
                lidarr("PUT", f"rootfolder/{f['id']}", dict(f, defaultQualityProfileId=pid))
        except (OSError, ValueError) as e:
            failures.append(f"root folder {path} (the folder must exist and be writable by Lidarr): {e}")
    if cfg.get("delayProfile"):
        d = next(x for x in lidarr("GET", "delayprofile") if not x["tags"])
        items = delay_items(d["items"], cfg["delayProfile"])
        if items != d["items"]:
            lidarr("PUT", f"delayprofile/{d['id']}", dict(d, items=items))
    want = cfg.get("indexerPriority", {})
    have = set()
    for i in lidarr("GET", "indexer"):
        have.add(i["name"])
        if i["name"] in want and i["priority"] != want[i["name"]]:
            lidarr("PUT", f"indexer/{i['id']}", dict(i, priority=want[i["name"]]))
    missing = [n for n in want if n not in have]
    for page, want in cfg.get("config", {}).items():
        cur = lidarr("GET", f"config/{page}")
        if any(cur.get(k) != v for k, v in want.items()):
            lidarr("PUT", f"config/{page}", dict(cur, **want))
    writers = cfg.get("metadata", {})
    have = set()
    for m in lidarr("GET", "metadata") if writers else []:
        have.add(m["name"])
        if m["name"] in writers:
            w = writers[m["name"]]
            fields = writer_fields(m["fields"], w.get("fields", {}))
            if (m["enable"], m["fields"]) != (w.get("enable", True), fields):
                lidarr("PUT", f"metadata/{m['id']}", dict(m, enable=w.get("enable", True), fields=fields))
    missing += [n for n in writers if n not in have]
    for path, names in (("downloadclient", cfg.get("downloadClients", [])), ("notification", cfg.get("connections", []))):
        have = {x["name"] for x in lidarr("GET", path)}
        missing += [n for n in names if n not in have]
    if missing:
        failures.append(f"missing in Lidarr: {', '.join(missing)}")
    return failures


def main():
    if not LIDARR_KEY:
        sys.exit("missing env: LIDARR_API_KEY")
    if not PEOPLE:
        sys.exit("missing env: PEOPLE")
    failures, names, top, liked_keys, people, keys_by_tag, labels, hints = [], {}, set(), set(), [], {}, {}, {}
    if SLACK_TOKEN and SLACK_CHANNEL:
        failures += fetch_exports(EXPORTS_DIR, PEOPLE, slack_api, download, time.time())
    if LIDARR_SETTINGS and not DRY_RUN:
        failures += apply_settings(LIDARR_SETTINGS)
    for p in PEOPLE:
        folder = os.path.join(EXPORTS_DIR, p["name"])
        export = read_export(folder)
        read_hints(folder, hints)
        plays, liked, followed, lists = export
        n = int(p.get("topN") or 0)
        why = unmonitor_guard(p["name"], export, read_export(os.path.join(EXPORTS_DIR, f".{p['name']}.previous")))
        if why or (n and not plays):
            failures.append(why or f"{p['name']}: no streaming history in {folder}; not unmonitoring anyone")
        best = top_artists(plays, n) if n else []
        songs = liked + [t for _, s in lists for t in s]
        print(f"{p['name']}: {len(plays)} artists played, {len(liked)} liked songs, {len(lists)} playlists, {len(followed)} followed")
        mine = best + [a for a, _, _ in songs] + followed
        for name in mine:
            names.setdefault(norm(name), name)
        top |= {norm(a) for a in best}
        pid = tag_id_of(p["name"].lower(), create=True)
        if pid is not None:
            labels[pid] = p["name"].lower()
            keys_by_tag.setdefault(pid, set()).update(norm(n) for n in mine)
        liked_keys |= {norm(a) for a, _, _ in songs}
        people.append((p, liked, lists, songs))
    names.pop("", None)  # names without a latin letter or digit would all match each other
    artists = lidarr("GET", "artist")
    mbid, looked = lookup_mbids(names, artists, hints)
    tag_id = tag_id_of(TAG, create=True)
    keep_id = tag_id_of(KEEP_TAG, create=False)
    add, tag, monitor, unmonitor, unmapped = plan(names, top, liked_keys, mbid, artists, tag_id, keep_id)
    if failures:
        unmonitor = []
    print(f"{len(names)} artists, {len(top)} top, {len(mbid)} mapped; add {len(add)}, tag {len(tag)}, "
          f"monitor {len(monitor)}, unmonitor {len(unmonitor)}, unmapped {len(unmapped)}" + (" (dry run)" if DRY_RUN else ""))
    left = []
    if not DRY_RUN:
        owners = person_tags(keys_by_tag, mbid)
        failures += apply_artists(add, tag, monitor, unmonitor, tag_id, owners, labels, looked)
        artists = lidarr("GET", "artist")
        have = {a["foreignArtistId"] for a in artists}
        left, add = [n for m, n, _ in add if m not in have], [x for x in add if x[0] in have]
        for t, ids in tag_people(owners, artists).items():
            try:
                lidarr("PUT", "artist/editor", {"artistIds": ids, "tags": [t], "applyTags": "add"})
            except (OSError, ValueError) as e:
                failures.append(f"person tag {t} on {len(ids)} artists: {e}")
        artists = lidarr("GET", "artist")
        for path, ids in placement(artists, labels, lidarr("GET", "rootfolder")).items():
            try:
                lidarr("PUT", "artist/editor", {"artistIds": ids, "rootFolderPath": path, "moveFiles": True})
            except (OSError, ValueError) as e:
                failures.append(f"move {len(ids)} artists to {path}: {e}")
    def albums_of(i):
        try:
            return lidarr("GET", f"album?artistId={i}")
        except (OSError, ValueError) as e:
            failures.append(f"albums of artist {i}: {e}")
            return []
    albums, switch_on, unmatched = plan_albums([t for *_, songs in people for t in songs], artists, albums_of)
    names_by_id = {a["id"]: a["artistName"] for a in artists}
    for x in albums:
        x.setdefault("artistName", names_by_id.get(x.get("artistId"), ""))
    print(f"albums: monitor {len(albums)}, not found {len(unmatched)}")
    if not DRY_RUN:
        failures += apply_albums(albums, switch_on)
    playlists = []
    for p, liked, lists, _ in people:
        if p.get("playlist"):
            try:
                titles = playlist_titles(p["name"], [n for n, _ in lists])
                done, errs = sync_playlists(p["name"], list(zip(titles, [liked, *(s for _, s in lists)])))
                playlists += [(p["name"], *d) for d in done]
                failures += [f"{p['name']} playlist {e}" for e in errs]
                print(f"{p['name']} playlists: {len(done)} synced, +{sum(d[1] for d in done)} songs")
            except (OSError, ValueError, KeyError) as e:
                failures.append(f"{p['name']} playlists: {e}")
    for f in failures:
        print(f"FAILED {f}")
    text, blocks, changed = message(add, monitor, unmonitor, albums, unmatched, playlists, failures, left)
    if changed:
        slack(text, blocks)
    sys.exit(1 if failures else 0)


def self_test():
    import io
    import warnings
    with tempfile.TemporaryDirectory() as d:
        with open(os.path.join(d, "StreamingHistory_music_0.json"), "w") as f:
            json.dump([{"endTime": "2026-01-01 10:00", "artistName": "Björk", "trackName": "Joga", "msPlayed": 300000},
                       {"endTime": "2026-01-01 10:05", "artistName": "Radiohead", "trackName": "Creep", "msPlayed": 100000}], f)
        os.makedirs(os.path.join(d, "Spotify Extended Streaming History"))
        with open(os.path.join(d, "Spotify Extended Streaming History", "Streaming_History_Audio_2025_0.json"), "w") as f:
            json.dump([{"ts": "2025-05-01T10:00:00Z", "ms_played": 250000, "master_metadata_track_name": "Creep",
                        "master_metadata_album_artist_name": "Radiohead"},
                       {"ts": "2025-05-01T10:05:00Z", "ms_played": 5000, "master_metadata_track_name": None,
                        "master_metadata_album_artist_name": None}], f)
        with open(os.path.join(d, "YourLibrary.json"), "w") as f:
            json.dump({"tracks": [{"artist": "Radiohead", "album": "OK Computer", "track": "Airbag", "uri": "spotify:track:1"},
                                  {"artist": "Radiohead", "album": "OK Computer", "track": "Lucky", "uri": "spotify:track:2"}],
                       "artists": [{"name": "Portishead", "uri": "spotify:artist:3"}]}, f)
        with open(os.path.join(d, "Playlist1.json"), "w") as f:
            json.dump({"playlists": [
                {"name": "Road trip", "lastModifiedDate": "2025-01-02", "collaborators": [], "description": None, "numberOfFollowers": 0,
                 "items": [{"track": {"trackName": "Teardrop", "artistName": "Massive Attack", "albumName": "Mezzanine", "trackUri": "spotify:track:4"},
                            "episode": None, "audiobook": None, "localTrack": None, "addedDate": "2024-06-01"},
                           {"track": None, "episode": {"episodeName": "Made up"}, "audiobook": None, "localTrack": None, "addedDate": "2024-06-02"},
                           {"track": None, "episode": None, "audiobook": None, "localTrack": {"uri": "spotify:local:x"}, "addedDate": "2024-06-03"}]},
                {"name": "Empty", "items": [{"track": None, "episode": {"episodeName": "Only a podcast"}, "addedDate": "2020-01-01"}]}]}, f)
        with open(os.path.join(d, "Playlist2.json"), "w") as f:
            json.dump({"playlists": [{"name": "Road trip", "items": [{"track": {"trackName": "Glory Box", "artistName": "Portishead",
                                                                                   "albumName": "Dummy"}, "addedDate": "2023-01-01"},
                                                                        {"track": {"trackName": "Roads", "artistName": "Portishead",
                                                                                   "albumName": "Dummy"}, "addedDate": "2023-02-01"}]}]}, f)
        with open(os.path.join(d, "PlaylistNotes.json"), "w") as f:
            f.write("not json, and not a playlist file")
        plays, liked, followed, lists = read_export(d)
    assert plays == Counter({"Radiohead": 350000, "Björk": 300000}), plays
    assert top_artists(plays, 1) == ["Radiohead"] and top_artists(plays, 5) == ["Radiohead", "Björk"]
    assert len(liked) == 2 and followed == ["Portishead"]
    # same-named playlists stay apart, oldest first; episodes, local files and empty playlists are left out
    assert lists == [("Road trip", [("Portishead", "Dummy", "Glory Box"), ("Portishead", "Dummy", "Roads")]),
                     ("Road trip", [("Massive Attack", "Mezzanine", "Teardrop")])], lists
    assert read_export("/nonexistent") == (Counter(), [], [], [])

    assert norm("Björk") == "bjork" and norm("Simon & Garfunkel") == norm("Simon and Garfunkel")
    assert norm("Airbag - Remastered 2017") == norm("Airbag") == norm("Airbag (Live)")

    names = {"top": "Top", "followed": "Followed", "unmapped": "Unmapped", "kept": "Kept", "dup": "Dup", "liked": "Liked", "wasTop": "Was top"}
    top = {"top", "kept", "dup"}
    liked_keys = {"liked", "wasTop"}
    mbid = {"top": "m1", "dup": "m1", "followed": "m3", "kept": "m5", "liked": "m6", "wasTop": "m7"}
    artists = [
        {"id": 3, "foreignArtistId": "m3", "artistName": "Followed", "monitored": True, "tags": []},
        {"id": 5, "foreignArtistId": "m5", "artistName": "Kept", "monitored": False, "tags": [7, 9]},
        {"id": 6, "foreignArtistId": "m6", "artistName": "Liked", "monitored": True, "monitorNewItems": "none", "tags": [7]},
        {"id": 7, "foreignArtistId": "m7", "artistName": "Was top", "monitored": True, "monitorNewItems": "all", "tags": [7]},
        {"id": 8, "foreignArtistId": "m8", "artistName": "Dropped", "monitored": True, "tags": [7]},
        {"id": 9, "foreignArtistId": "m9", "artistName": "Kept old", "monitored": True, "tags": [7, 9]},
        {"id": 10, "foreignArtistId": "m10", "artistName": "By hand", "monitored": True, "tags": []},
    ]
    add, tag, monitor, unmonitor, unmapped = plan(names, top, liked_keys, mbid, artists, 7, 9)
    assert add == [("m1", "Top", True)], add  # dup shares m1, added once
    assert [a["id"] for a in tag] == [3], tag
    assert monitor == [], monitor
    # union rule: dropped (8) and followed-only (3) stop; liked-only (6) stays; ex-top liked (7) resets; keep (5, 9) and by hand (10) untouched
    assert sorted(a["id"] for a in unmonitor) == [3, 7, 8], unmonitor
    assert unmapped == ["Unmapped"], unmapped

    owners = person_tags({20: {"top", "liked"}, 21: {"liked", "unmapped"}}, mbid)
    assert owners == {"m1": {20}, "m6": {20, 21}}, owners
    assert tag_people(owners, [{"id": 6, "foreignArtistId": "m6", "tags": [7, 20]}, {"id": 10, "foreignArtistId": "m10", "tags": []}]) == {21: [6]}

    folders = [{"path": "/music/caleb"}, {"path": "/music/tracey/"}, {"path": "/music/shared"}]
    assert home(folders, ["caleb"]) == "/music/caleb" and home(folders, ["caleb", "tracey"]) == "/music/shared"
    assert home(folders, []) is None and home(folders, ["bob"]) is None
    moved = placement([{"id": 1, "tags": [20], "rootFolderPath": "/music/caleb/"}, {"id": 2, "tags": [20, 21], "rootFolderPath": "/music/caleb"},
                       {"id": 3, "tags": [21], "rootFolderPath": "/music"}, {"id": 4, "tags": [], "rootFolderPath": "/music"}],
                      {20: "caleb", 21: "tracey"}, folders)
    assert moved == {"/music/shared": [2], "/music/tracey/": [3]}, moved

    q = [{"quality": {"id": 0, "name": "Unknown"}, "allowed": True}, {"name": "Lossless", "id": 1005, "allowed": False,
         "items": [{"quality": {"id": 6, "name": "FLAC"}, "allowed": False}]}]
    q2 = quality_items(q, {"Lossless"})
    assert [i["allowed"] for i in q2] == [False, True] and q2[1]["items"][0]["allowed"] and not q[1]["allowed"]
    assert item_id(q2, "Lossless") == 1005 and item_id(q2, "Unknown") == 0
    d = [{"name": "Torrent", "protocol": "T", "allowed": True, "delay": 0}, {"name": "Usenet", "protocol": "U", "allowed": True, "delay": 0}]
    assert [(i["name"], i["delay"]) for i in delay_items(d, [{"protocol": "usenet"}, {"protocol": "torrent", "delay": 30}])] == [("Usenet", 0), ("Torrent", 30)]

    albums = {6: [{"id": 60, "title": "OK Computer (Remastered)", "monitored": False}, {"id": 61, "title": "Kid A", "monitored": False}]}
    lib = [{"id": 6, "artistName": "Radiohead", "monitored": False}]
    asked = []
    mon, on, missing = plan_albums(liked + [("Nobody", "Nothing", "x"), ("Radiohead", "", "single"), ("Radiohead", "Kid A", "Idioteque")],
                                   [dict(lib[0])], lambda i: asked.append(i) or albums[i])
    assert [x["id"] for x in mon] == [61, 60] and asked == [6], (mon, asked)  # one album lookup per artist
    mon, on, missing = plan_albums(liked + [("Nobody", "Nothing", "x"), ("Radiohead", "", "single")], lib, lambda i: albums[i])
    assert [x["id"] for x in mon] == [60] and [a["id"] for a in on] == [6] and missing == [("Nobody", "Nothing")], (mon, on, missing)

    tracks = [{"ratingKey": 1, "title": "Airbag", "grandparentTitle": "Radiohead"},
              {"ratingKey": 2, "title": "Lucky (Remastered)", "grandparentTitle": "Radiohead"}]
    assert playlist_keys(liked + liked[:1], tracks) == (["1", "2"], 0)
    assert playlist_keys([("X", "", "Y"), liked[1]], tracks) == (["2"], 1)
    assert moves(list("abcd"), list("adbc"), {"b", "c"}) == [("b", "a"), ("c", "b")]
    assert moves(list("abc"), list("abc"), {"c"}) == [] and moves(list("xa"), list("ax"), {"x"}) == [("x", None)]
    assert playlist_titles("ann", ["Mix", "mix", "Liked Songs", "", "Mix"]) == [
        "ann · Liked songs", "ann · Mix", "ann · mix (2)", "ann · Liked Songs (2)", "ann · Playlist", "ann · Mix (3)"]

    text, blocks, changed = message([("m1", "Top", True), ("m3", "Followed", False)], [], [], [], [("A", "B")], [], [])
    assert changed and "Top" in blocks[1]["text"]["text"] and "Followed" in blocks[2]["text"]["text"]
    assert not message([], [], [], [], [("A", "B")], [("ann", "ann · Mix", 0, 3)], [])[2]  # nothing new, no post
    _, blocks, _ = message([], [], [], [], [], [("ann", "ann · Liked songs", 2, 1), ("ann", "ann · Mix", 3, 0), ("bo", "bo · X", 0, 4)], [], ["Left"])
    assert [b["text"]["text"] for b in blocks[1:3]] == ["*Still to add, next run* (1)\nLeft",
                                                        "*Playlists* (1)\nann: +5 songs in 2 playlists, 1 waiting for Plex"], blocks
    assert names_line([str(i) for i in range(45)]).endswith("+35 more")
    fields = [{"name": "albumImages", "value": False}, {"name": "albumMetadata", "value": True}]
    assert writer_fields(fields, {"albumImages": True}) == [{"name": "albumImages", "value": True}, fields[1]]

    def zipped(entries):
        b = io.BytesIO()
        with warnings.catch_warnings(), zipfile.ZipFile(b, "w") as z:
            warnings.simplefilter("ignore")  # duplicate names are one of the cases
            for name, data in entries:
                z.writestr(name, data)
        return b.getvalue()

    def raises(fn, *args, **kw):
        try:
            fn(*args, **kw)
        except ValueError:
            return True
        return False

    lib = json.dumps({"tracks": [{"artist": "Air", "album": "Moon Safari", "track": "Talisman"}], "artists": [{"name": "Moby"}]})
    good = zipped([("Spotify Account Data/", ""), ("Spotify Account Data/YourLibrary.json", lib),
                   ("Spotify Account Data/StreamingHistory_music_0.json", "[]"), ("Spotify Account Data/Playlist1.json", '{"playlists": []}'),
                   ("Spotify Account Data/Payments.json", '{"card": "made up"}'), ("Spotify Account Data/Userdata.json", '{"address": "made up"}')])
    link = zipfile.ZipInfo("YourLibrary.json")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with tempfile.TemporaryDirectory() as d:
        z = os.path.join(d, "x.zip")

        def check(data, **kw):
            with open(z, "wb") as f:
                f.write(data)
            return check_zip(z, **kw)

        out = os.path.join(d, "out")
        unpack(z, check(good), out)
        got = sorted(os.path.relpath(os.path.join(r, f), out) for r, _, fs in os.walk(out) for f in fs)
        assert got == ["Spotify Account Data/Playlist1.json", "Spotify Account Data/StreamingHistory_music_0.json",
                       "Spotify Account Data/YourLibrary.json"], got
        assert check(zipped([("Playlist12.json", "{}")])) == ["Playlist12.json"]
        assert raises(unpack, z, check(good), os.path.join(d, "out2"), limit=5)  # reads are capped whatever file_size says
        assert raises(check, good, limit=10) and raises(check, good, total=10) and raises(check, good, count=3)
        for bad in (b"not a zip", zipped([("Payments.json", "{}")]), zipped([(link, "/etc/passwd")]),
                    zipped([("../YourLibrary.json", lib)]), zipped([("/tmp/YourLibrary.json", lib)]), zipped([("C:/YourLibrary.json", lib)]),
                    zipped([("a\\YourLibrary.json", lib)]), zipped([("YourLibrary.json", lib), ("YourLibrary.json", lib)])):
            assert raises(check, bad), bad
    assert raises(download, "http://files.slack.com/x", "/nonexistent") and raises(download, "https://example.com/x", "/nonexistent")

    def ev(person, fid, **kw):
        return {"metadata": {"event_type": "spotify_export", "event_payload": {"person": person, "file_id": fid}}, **kw}
    me, people = {"bot_id": "B1", "user_id": "U1"}, [{"name": "caleb"}, {"name": "tracey"}]
    msgs = [ev("Caleb", "F1", ts="1.0", bot_id="B1"), ev("CALEB", "F2", ts="3.0", user="U1"),
            ev("Caleb", "F9", ts="9.0", bot_id="B2", user="U2"), ev("Bob", "F7", ts="7.0", bot_id="B1"),
            dict(ev("Caleb", "F8", ts="8.0", bot_id="B1"), metadata={"event_type": "other", "event_payload": {"person": "Caleb", "file_id": "F8"}}),
            ev("Tracey", "F3", ts="2.0", bot_id="B1"), ev("tracey", "F4", ts="1.5", bot_id="B1")]
    assert pick_exports(msgs, me, people, {}) == {"caleb": "F2", "tracey": "F3"}
    assert pick_exports(msgs, me, people, {"tracey": "F3", "caleb": "F1"}) == {"caleb": "F2"}  # no fallback to F4
    assert pick_exports([ev("Caleb", "F5", ts="4.0")], {"user_id": "U1"}, people, {}) == {}

    with tempfile.TemporaryDirectory() as d:
        for who in ("caleb", "tracey"):
            os.makedirs(os.path.join(d, who))
            with open(os.path.join(d, who, "YourLibrary.json"), "w") as f:
                json.dump({"artists": [{"name": f"Old {who}"}]}, f)
        zips = {"F2": good, "F3": None}

        def call(method, params):
            if method == "auth.test":
                return {"ok": True, "bot_id": "B1", "user_id": "U1"}
            if method == "files.info":
                return {"ok": True, "file": {"url_private_download": "https://files.slack.com/" + params["file"]}}
            assert params["oldest"] == "1000" and params["include_all_metadata"] == "true", params
            if params.get("cursor") == "c2":
                return {"ok": True, "messages": [ev("Tracey", "F3", ts="2.0", bot_id="B1")]}
            return {"ok": True, "messages": [ev("Caleb", "F2", ts="3.0", bot_id="B1")], "response_metadata": {"next_cursor": "c2"}}

        def fetch(url, dest):
            data = zips[url.rsplit("/", 1)[1]]
            if data is None:
                raise urllib.error.URLError("made-up outage")
            with open(dest, "wb") as f:
                f.write(data)

        def taken():
            with open(os.path.join(d, TAKEN_FILE)) as f:
                return json.load(f)
        now = 1000 + 30 * 86400
        failures = fetch_exports(d, people, call, fetch, now)
        assert len(failures) == 1 and "tracey" in failures[0] and "kept the old one" in failures[0], failures
        assert sorted(os.listdir(d)) == [".caleb.previous", TAKEN_FILE, "caleb", "tracey"], os.listdir(d)
        assert read_export(os.path.join(d, "caleb"))[2] == ["Moby"] and read_export(os.path.join(d, ".caleb.previous"))[2] == ["Old caleb"]
        assert read_export(os.path.join(d, "tracey"))[2] == ["Old tracey"] and taken() == {"caleb": "F2"}
        zips["F3"] = b"not a zip"
        failures = fetch_exports(d, people, call, fetch, now)
        assert len(failures) == 1 and "refused" in failures[0] and taken() == {"caleb": "F2", "tracey": "F3"}, failures
        assert read_export(os.path.join(d, "tracey"))[2] == ["Old tracey"] and not os.path.exists(os.path.join(d, ".tracey.previous"))
        assert fetch_exports(d, people, call, fetch, now) == [] and read_export(os.path.join(d, ".caleb.previous"))[2] == ["Old caleb"]

        def broken(method, params):
            raise ValueError("Slack auth.test: invalid_auth")
        assert fetch_exports(d, people, broken, fetch, now) == ["Spotify exports from Slack: Slack auth.test: invalid_auth"]
        assert unmonitor_guard("caleb", read_export(os.path.join(d, "caleb")), read_export(os.path.join(d, ".caleb.previous"))) is None

    empty = (Counter(), [], [], [])
    three = (Counter({"A": 1, "B": 1}), [("C", "", "")], ["a"], [])
    assert "no plays" in unmonitor_guard("x", empty, three) and "no plays" in unmonitor_guard("x", empty, empty)
    assert ".x.previous" in unmonitor_guard("x", (Counter({"A": 1}), [], [], []), three)
    assert unmonitor_guard("x", (Counter({"A": 1, "B": 1}), [], [], []), three) is None and unmonitor_guard("x", three, empty) is None
    assert unmonitor_guard("x", (Counter(), [], [], [("Mix", [("A", "", ""), ("B", "", "")])]), three) is None  # playlist artists count

    g, calls = globals(), []
    saved = {k: g[k] for k in ("lidarr", "plex", "plex_token", "DRY_RUN", "STOP_AT")}

    def fake_lidarr(method, path, body=None):
        calls.append((method, path, body))
        if path == "rootfolder":
            return [{"path": "/music", "defaultQualityProfileId": 1, "defaultMetadataProfileId": 2}]
        if path == "artist/lookup?term=lidarr%3Am2" or (path == "command" and body["albumIds"][0] == 50):
            raise TimeoutError("The read operation timed out")
        if path.startswith("artist/lookup"):
            return [{"foreignArtistId": "m3"}]
    try:
        g["lidarr"] = fake_lidarr
        failures = apply_albums([{"id": i} for i in range(120)], [{"id": 1}])
        assert failures == ["monitor 50 albums: The read operation timed out"], failures  # one batch fails, the rest go on
        assert [len(b["albumIds"]) for _, p, b in calls if p == "command"] == [50, 50, 20], calls
        calls.clear()
        gone = {3}

        def stale_lidarr(method, path, body=None):
            calls.append((method, path, body))
            if path == "album/monitor" and gone & set(body["albumIds"]):
                raise urllib.error.HTTPError(path, 500, "Internal Server Error", None, None)
        g["lidarr"] = stale_lidarr
        assert apply_albums([{"id": i} for i in range(10)], []) == []  # a dropped album doesn't stop the others
        assert [b["albumIds"] for _, p, b in calls if p == "command"] == [[0, 1, 2, 4, 5, 6, 7, 8, 9]], calls
        gone = set(range(10))
        assert apply_albums([{"id": i} for i in range(10)], []) == ["monitor 10 albums: Lidarr refused every one"]
        g["lidarr"] = fake_lidarr
        calls.clear()
        add = [("m1", "One", False), ("m2", "Two", False), ("m3", "Three", True)]
        failures = apply_artists(add, [], [], [], 7, {}, {}, {"m1": {"foreignArtistId": "m1"}})
        assert failures == ["add Two: The read operation timed out"], failures
        posted = [b for m, _, b in calls if m == "POST"]
        assert [(b["foreignArtistId"], b["monitored"], b["rootFolderPath"]) for b in posted] == [("m1", False, "/music"), ("m3", True, "/music")]
        assert not any(p == "artist/lookup?term=lidarr%3Am1" for _, p, _ in calls)  # the name lookup is reused
        calls.clear()
        g["STOP_AT"] = 0
        assert apply_artists(add, [], [], [], 7, {}, {}, {}) == [] and not any(m == "POST" for m, _, _ in calls)
        assert lookup_mbids({"new": "New"}, []) == ({}, {})  # out of time: left for the next run

        tracks = [{"ratingKey": 11, "title": "a", "grandparentTitle": "A"}, {"ratingKey": 12, "title": "b", "grandparentTitle": "A"},
                  {"ratingKey": 13, "title": "c", "grandparentTitle": "B"}, {"ratingKey": 14, "title": "d", "grandparentTitle": "C"}]
        state, ids = {"100": [("1", "11"), ("2", "13")]}, iter(range(3, 999))

        def fake_plex(method, path, token):
            u = urllib.parse.urlsplit(path)
            q = dict(urllib.parse.parse_qsl(u.query))
            keys = q["uri"].rsplit("/", 1)[1].split(",") if "uri" in q else []
            parts = u.path.split("/")
            if u.path == "/library/sections":
                return {"MediaContainer": {"Directory": [{"key": "1", "type": "artist"}]}}
            if u.path == "/library/sections/1/all":
                return {"MediaContainer": {"Metadata": tracks}}
            if u.path == "/identity":
                return {"MediaContainer": {"machineIdentifier": "m"}}
            if u.path == "/playlists" and method == "GET":
                return {"MediaContainer": {"Metadata": [{"title": "ann · Liked songs", "ratingKey": "100"}]}}
            if u.path == "/playlists" and method == "POST":
                state["200"] = [(str(next(ids)), k) for k in keys]
                return {"MediaContainer": {"Metadata": [{"ratingKey": "200", "title": q["title"]}]}}
            items = state[parts[2]]
            if parts[3:] == ["items"] and method == "GET":
                return {"MediaContainer": {"Metadata": [{"playlistItemID": int(i), "ratingKey": k} for i, k in items]}}
            if parts[3:] == ["items"] and method == "PUT":
                items += [(str(next(ids)), k) for k in keys]
                return {}
            assert parts[5:] == ["move"] and method == "PUT", path
            item = next(x for x in items if x[0] == parts[4])
            items.remove(item)
            items.insert(next(n + 1 for n, x in enumerate(items) if x[0] == q["after"]) if "after" in q else 0, item)
            return {}
        g.update(plex=fake_plex, plex_token=lambda n: "made-up", DRY_RUN=False)
        lists = [("ann · Liked songs", [("A", "", "a"), ("A", "", "b"), ("Z", "", "z"), ("B", "", "c")]), ("ann · Mix", [("C", "", "d"), ("A", "", "a")])]
        assert sync_playlists("ann", lists) == ([("ann · Liked songs", 1, 1), ("ann · Mix", 2, 0)], [])
        assert [k for _, k in state["100"]] == ["11", "12", "13"] and [k for _, k in state["200"]] == ["14", "11"], state
    finally:
        g.update(saved)

    def cand(i, *urls):
        return {"foreignArtistId": i, "artistName": "Same", "links": [{"url": u} for u in urls]}
    two = [cand("m1", "https://open.spotify.com/artist/AAA"), cand("m2", "https://open.spotify.com/artist/BBB?si=1")]
    known = {"Right Album": [{"title": "Right Album", "artist": {"foreignArtistId": "m2"}}],
             "Loose": [{"title": "Loose Ends", "artist": {"foreignArtistId": "m2"}}]}

    def named(t):
        return known.get(t, [])
    assert pick_artist("Same", [], {}, named) is None and pick_artist("Same", two[:1], {}, named) is two[0]
    assert pick_artist("Same", two, {"spotify": "BBB"}, named) is two[1] and pick_artist("Same", two, {"spotify": "BB"}, named) is two[0]
    assert pick_artist("Same", two, {"titles": Counter({"Loose": 5, "Right Album": 1})}, named) is two[1]
    assert pick_artist("Same", two, {"titles": Counter({"Loose": 5})}, named) is two[0]
    with tempfile.TemporaryDirectory() as d:
        for fn, data in (("Streaming_History_Audio_2015.json", [{"master_metadata_album_artist_name": "Same",
                         "master_metadata_track_name": "One", "master_metadata_album_album_name": "Right Album"}, {}]),
                         ("YourLibrary.json", {"tracks": [{"artist": "SAME", "album": "Right Album", "track": "One"}],
                                               "artists": [{"name": "Same", "uri": "spotify:artist:BBB"}]})):
            with open(os.path.join(d, fn), "w") as f:
                json.dump(data, f)
        hints = {}
        read_hints(d, hints)
        assert hints == {"same": {"spotify": "BBB", "titles": Counter({"Right Album": 2, "One": 1})}}, hints
    saved = {k: g[k] for k in ("lidarr", "STOP_AT")}
    try:
        g["STOP_AT"] = float("inf")
        g["lidarr"] = lambda m, path, body=None: [cand("m9")] if path.endswith("lidarr%3Am9") else two
        ARTIST_IDS["same"] = "m9"
        assert lookup_mbids({"same": "Same"}, [])[0] == {"same": "m9"}
        del ARTIST_IDS["same"]
        assert lookup_mbids({"same": "Same"}, [], hints)[0] == {"same": "m2"}
    finally:
        g.update(saved)
        ARTIST_IDS.pop("same", None)
    print("self-test passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
        sys.exit(0)
    main()
