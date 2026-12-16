# Lists

Hand-curated import lists, read by Radarr and Sonarr from the raw GitHub URL on `main`.

- `kids-movies.json`: Radarr "Custom List" (`RadarrListImport`), one object per film with its TMDb `id`.
- `kids-series.json`: Sonarr "Custom List" (`CustomImport`), one object per series with its `tvdbId`.

Kids lists go to the `/movies/Kids` and `/series/Kids` root folders, which Plex serves as separate
Kids Movies and Kids TV libraries (a `.plexignore` keeps them out of the main ones). Gentle,
well-made titles only: nothing designed to be compulsive viewing.
