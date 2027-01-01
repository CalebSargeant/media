# media

Helm chart for a self-hosted media stack: Plex, Overseerr, Sonarr, Radarr, Lidarr,
Bindery, Bazarr, Prowlarr, NZBHydra2, Spotweb, FlareSolverr, qBittorrent, SABnzbd, slskd,
Soularr, Recyclarr, a daily job that deletes what fell off the import lists, searches the
missing backlog and posts a digest, one that reads Spotify data exports into Lidarr and Plex,
and a service that serves Radarr and Sonarr import lists built from TMDb and IMDb rules.

## Install

The chart is published to GHCR as an OCI artifact:

```bash
helm install media oci://ghcr.io/calebsargeant/charts/media --version 1.0.0 \
  --namespace media --create-namespace -f my-values.yaml
```

Every app is off by default. Turn on what you run and supply the parts that belong
to your environment: hostnames, storage, node placement and secret names.
[values.yaml](charts/media/values.yaml) documents every key and
[ci/test-values.yaml](charts/media/ci/test-values.yaml) is a full example.

## Storage

Each app keeps its config on a PVC named by `persistence.claimName`, except Spotweb,
which keeps everything in its database. Set
`persistence.source` to a volume source (`hostPath`, `nfs`, ...) and the chart also
creates a static PV for it. The `library` block does the same for the shared
`movies`, `series`, `music` and `downloads` volumes, plus `audiobooks` and `ebooks`
for Bindery.

Every PV and PVC carries `helm.sh/resource-policy: keep`, so uninstalling the
release never deletes media or app config.

## Secrets

The chart creates no Secrets. Point it at ones you manage:

| App | Value | Keys |
|---|---|---|
| radarr, sonarr, prowlarr | `postgres.existingSecret` | `password` (or `postgres.passwordKey`) |
| bindery | `apiKeySecret.name` | `api-key` (or `apiKeySecret.key`), read on first start only |
| spotweb | `database.existingSecret` | `password` (or `database.passwordKey`) |
| spotweb bridge | `bridge.radarr.existingSecret` | `RADARR_API_KEY` (or `bridge.radarr.apiKeyKey`) |
| slskd | `existingSecret` | `SLSKD_SLSK_USERNAME`, `SLSKD_SLSK_PASSWORD`, `SLSKD_API_KEY`, optional `SLSKD_USERNAME`, `SLSKD_PASSWORD` |
| soularr | `existingSecret` | `LIDARR_API_KEY`, `SLSKD_API_KEY` |
| recyclarr | `existingSecret` | `SONARR_API_KEY`, `RADARR_API_KEY` |
| spotifySync | `existingSecret` | `LIDARR_API_KEY`, optional `SLACK_BOT_TOKEN`, `PLEX_TOKEN`, `PLEX_TOKEN_<NAME>` |
| streamingSync | `existingSecret` | `RADARR_API_KEY`, `SONARR_API_KEY`, optional `SLACK_BOT_TOKEN` |
| importLists | `existingSecret` | `TMDB_API_KEY` |

spotifySync works with free Spotify accounts. Each person requests "Download your
data" (Account data) in Spotify's privacy settings, unzips the archive into
`<exports>/<name>`, and exports again every few months. With `SLACK_BOT_TOKEN` and
`slackChannel` set, the job can also take the zip from Slack: a message the same bot
posted in that channel in the last 30 days, with metadata `{"event_type":
"spotify_export", "event_payload": {"person": "<name>", "file_id": "F..."}}` and the
zip shared in the channel. It takes the newest zip per person once, unpacks only
`YourLibrary.json`, the playlists and the streaming history files (after checking size, file count,
paths and symlinks), and keeps the export it replaces as `<exports>/.<name>.previous`.
The bot needs `files:read` and `channels:history` (or `groups:history` for a private
channel) and must be a member of the channel; the exports volume must be writable.
The job unmonitors nobody in a run where a fetch failed, a person's export is empty,
or it holds under half the artists of their `.previous` export; remove
`.<name>.previous` to accept such an export. The job runs daily and is
idempotent: it monitors each person's `topN` most played artists, the albums
holding their liked and playlist songs, adds followed artists unmonitored and, with
`playlist: true`, keeps a "<name> · Liked songs" playlist in Plex plus a
"<name> · <playlist>" one per Spotify playlist, in Spotify's order. It only changes
playlists with those titles and never deletes one; songs that reach Plex later are
added in place. A large first run (hundreds of artists) may pass
`activeDeadlineSeconds` (default 6 hours): the job stops adding at three quarters
of it, posts the summary and carries on the next day, and Lidarr finds the new
artists' albums over the following runs. When artists share
a name, the Spotify id or the titles in the export decide; `artistIds` settles one by hand. Each artist
is tagged with the lowercased name of whoever brought it in; artists the job didn't
add (no `spotify` tag) are never changed. Lidarr root folders named after each person
(`…/caleb`, `…/tracey`) plus `…/shared` keep a person-tagged artist in its owner's
folder, so a Plex music library per person (own folder + shared) holds only their
music.
`spotifySync.lidarr` keeps Lidarr's own settings in values: the quality profile
used by every root folder, the delay profile and indexer priorities. Download
clients, indexers and connections hold keys, so the job only checks they exist.

slskd and Soularr add Soulseek as a music source for Lidarr. Soularr searches slskd
for Lidarr's missing albums every `soularr.interval` seconds, preferring FLAC, and
asks Lidarr to import each finished download from `slskd.downloadsDir` on the
shared `downloads` volume. Forward `slskd.listenPort` (TCP) on the router to the
node's `slskd.service.listenNodePort`, or peers cannot connect in.

importLists serves each list in `importLists.lists` at
`http://import-lists.<namespace>:8080/<name>`: point a Radarr "Custom Lists" or Sonarr
"Custom List" import list at it. A list draws titles from a TMDb discover query, IMDb's
daily datasets and/or a seed list (served as is, plus the seeds' TMDb recommendations),
narrowed by local filters such as IMDb rating, votes and genres, spoken language,
certifications and excluded keywords. Lists are rebuilt every `refreshHours`; one that
has not been built yet answers 503, so Radarr and Sonarr never read it as empty.

`seedConfigMap` on radarr, sonarr and prowlarr names a ConfigMap holding a
`config.xml`, copied into `/config` on every start. The exportarr metrics sidecar
reads the app's API key from it.

## Releases

Conventional commits on `main` drive python-semantic-release, which tags a version
and creates a GitHub release. The release publishes the chart at that version.
