# songbirdapi — API reference

All endpoints are mounted under the global `/v1` prefix declared in `songbirdapi/server.py`. The interactive Swagger UI at <http://localhost:8000/docs> is the **source of truth for request/response schemas** — this doc lists routes and intent only.

Auth column legend:
- `cookie` — requires a valid `access_token` cookie (`Depends(get_current_user)`)
- `admin` — requires `role=admin` (`Depends(require_admin)`)
- `public` — no auth required (login, share-link visitors, etc.)

Sources: each section maps 1:1 to a file in `songbirdapi/routers/`.

## auth — `/v1/auth` (`routers/auth.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/login` | public | Verify credentials, start a session, set `access_token` + `refresh_token` httpOnly cookies, return user. Prunes this user's long-dead sessions and signs out the least recently used one beyond 10 live sessions. Cookies carry `Secure` unless `cookie_secure=false` |
| `POST` | `/logout` | public | Revoke the session named by the refresh cookie (the access cookie only when there is no refresh cookie, and only if it expired under 24 h ago) and clear both auth cookies. Always 200, even if the database is down |
| `POST` | `/refresh` | refresh cookie | Issue a new `access_token`; sets **both** cookies. The refresh token rotates when it is older than 60 s, otherwise the same one comes back (see the refresh rules in ARCHITECTURE.md). 401 if the token is invalid, revoked, idle over 30 days, past the 90-day cap, or reused. 5xx on a server or DB error, never 401 |
| `POST` | `/register` | admin | Create a new user (admin-only — there is no public sign-up) |
| `GET` | `/me` | cookie | Return the authenticated user |
| `PATCH` | `/password` | cookie | Change the caller's password (verifies current password). Signs out every session, the caller's included, and starts a new one: the 204 carries fresh `access_token` + `refresh_token` cookies |

## admin — `/v1/admin` (`routers/admin.py`)

All endpoints require `admin` (the router has `dependencies=[Depends(require_admin)]`).

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/users` | List all users |
| `PATCH` | `/users/{user_id}` | Update role / `is_active` |
| `DELETE` | `/users/{user_id}` | Delete a user (cascades) |
| `GET` | `/stats` | System-level metrics for the admin dashboard |
| `GET` | `/edit-jobs` | Paginated edit-job inspector |
| `GET` | `/errors` | Paginated `error_logs` viewer |
| `POST` | `/albums/{album_id}/merge` | Body `{into}`: move the album's songs and share links onto `into` and delete it. `{survivor_id, songs_moved, share_links_moved}`; 400 into itself, 404 either gone. Files are retagged in the background |

## library — `/v1/library` (`routers/library.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `` | cookie | Return the caller's saved songs (`UserSong`) |
| `GET` | `/eligible` | cookie | Per-song eligibility flags + missing fields (UI subset of the publish bar) |
| `POST` | `/publish` | cookie | Strip ownership and mark `source=community` for caller-owned eligible songs |
| `POST` | `/{song_id}` | cookie | Add a song to the caller's library |
| `DELETE` | `/bulk` | cookie | Remove many at once (`song_ids: list[str]`) |
| `DELETE` | `/{song_id}` | cookie | Remove one |
| `PATCH` | `/{song_id}/position` | cookie | Update `last_position` (player progress checkpoint) |

## offline — `/v1/library/offline` (`routers/offline.py`)

Cross-device hint of which songs the user wants kept offline. Storage of the actual audio bytes lives in the browser (OPFS) — the API only stores IDs.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `` | cookie | List offline song IDs |
| `POST` | `/sync` | cookie | Reconcile a client's set with the server |
| `POST` | `/{song_id}` | cookie | Mark a song as offline-wanted |
| `DELETE` | `/{song_id}` | cookie | Remove |
| `DELETE` | `` | cookie | Clear all |

## songs — `/v1/songs` (`routers/songs.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/` | cookie | List visible songs (community + caller-owned) |
| `GET` | `/library` | cookie | Library-shaped projection used by the web UI |
| `GET` | `/explore` | cookie | Aggregated play/download/library counts; `window=day|week|all` |
| `GET` | `/{id}` | cookie | Single song with properties + artwork flag |
| `POST` | `/{id}/play` | cookie | Record a play event (`song_plays`); UI fires after 30 s of continuous play |
| `GET` | `/{id}/artwork/{size}` | cookie | Stream cached `thumb.jpg` or `full.jpg`; with none cached, redirect to the song's iTunes art, only when `artworkUrl100` is https on `*.mzstatic.com` (else 404) |
| `GET` | `/{id}/artwork/{size}/{version}` | none | Same art at a versioned URL. `version` is the song's `artwork_updated_at` (0 for the original). The current art is served whatever the version, so a stale URL still shows a picture. Cached art answers `Cache-Control: private, max-age=31536000, immutable`; a redirect to the iTunes art is not immutable. Web clients build this URL from `artwork_updated_at` (`/library`, `/explore`, playlists, drafts, `/download`, share). |
| `POST` | `/{id}/artwork` | cookie | Upload artwork bytes (10 MB; an unknown image type is 400; an image over 40 megapixels or that won't decode is 422). The editor no longer calls it. |

## properties — `/v1/properties` (`routers/properties.py`)

All endpoints require `cookie` (declared on the router).

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/itunes` | Proxy iTunes search via `songbirdcore.itunes`; 504 after 10 s |
| `GET` | `` | Search songs the caller can see (public originals and their own) by track, artist or album; `query`, `limit` (1–200, default 50), `offset`; stable order. Every word of `query` must appear, in any order, punctuation ignored ("a lots gonna change" finds "A Lot's Gonna Change"); a query of punctuation only matches as written, `%` and `_` literal. Each hit has `album_id` and `artwork_cached` |
| `GET` | `/suggestions` | Values of `field` (`artistName` or `primaryGenreName`) containing `query`, over songs the caller can see; `[{"value", "count"}]`, most songs first, at most 8 |
| `GET` | `/{song_id}/eligible` | The editor's badge: what the song would still lack for the community publish bar once the caller's draft of it is saved (draft fields, album pick and artwork count). 404 for a song the caller can't edit. Publishing itself goes by the saved song |
| `GET` | `/{id}` | Get one song's properties |
| `PUT` | `` | Update a song's `properties`; triggers background artwork fetch (a song that has art keeps its old `artworkUrl100` until the new art is stored). A changed `artworkUrl100` must be https and not a private address (else 422); the API's own art URL counts as unchanged. The art is fetched safely (see edit), stored, and embedded in the file; the taggers never fetch. **Retag rule:** the first tag sets `tagged_at`; after that, only the owner or an admin may retag. A non-admin may first-tag an owner-less song (the claim is atomic: of two racing first tags, one gets 200 and the other 403 "Only an admin can retag a shared song"). Publishing a song counts as a tag. |

## download — `/v1/download` (`routers/downloads.py`)

All endpoints require `cookie`.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `` | yt-dlp download by URL; returns existing UUID(s) if URL already in DB unless `ignore_cache` |
| `GET` | `/{id}` | Stream a song file with `Range` support (HTTP 206) |
| `DELETE` | `/{id}` | Delete a song (admin-only inside the handler; cascades remove file + rows) |

## edit — `/v1/edit` (`routers/edit.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/songs/{id}` | cookie | Submit an edit job (`202 Accepted`); ffmpeg runs via `BackgroundTasks` |
| `GET` | `/drafts` | cookie | List the caller's saved drafts |
| `GET` | `/songs/{id}/draft` | cookie | Fetch one draft |
| `PUT` | `/songs/{id}/draft` | cookie | Upsert a draft |
| `DELETE` | `/songs/{id}/draft` | cookie | Delete a draft |
| `POST` | `/staged-artwork` | cookie | Stage an image for a later save (multipart `file`, 10 MB → 413; unknown type 400; over 40 megapixels or undecodable 422; every staged file of the caller in a draft 409). Stored re-encoded as JPEG; returns `{"id"}` |
| `GET` | `/staged-artwork/{id}` | cookie | The staged image, to its owner only (`image/jpeg`, `nosniff`, `Cache-Control: private, no-store`); else 404 |
| `GET` | `/jobs/{job_id}` | cookie | Poll job status (`pending → processing → done | failed | duplicate`) |

Edit params: `trim_start`, `trim_end`, `volume`, `fades[]`, `cuts[]` (with optional per-cut `fade_in`/`fade_out`), `speed` (atempo-chained for values outside `[0.5, 2.0]`), `normalize` (`dynaudnorm`), `properties_overrides`, `album` (`id`, or `name` + `artist` + optional iTunes `provider_id`), `artwork`. Non-overwrite edits create a new song with `parent_song_id` pointing back. Admin-only `overwrite=True` swaps the source file atomically via a `.tmp` rename.

The edit and draft routes answer 404 for a song the caller can't see (public, or the caller's own; no admin bypass).

**Artwork.** `artwork` is `{"source": "url", "value": <https image URL>}`, `{"source": "song", "value": <song id>}` (a song the caller can see: public originals and the caller's own; its cached art is copied) or `{"source": "staged", "value": <staged id>}` (a canonical UUID the caller staged; another user's is 404, and the caller's own that has since gone is accepted, the job reporting `artwork_failed`). Without it, a changed `artworkUrl100` in `properties_overrides` is the URL choice; the API's own art URL (relative, or one of its art routes under `/v1/songs/<id>/artwork`, `/v1/share/` or `/v1/edit/staged-artwork`) counts as unchanged. A URL that isn't https, or names localhost or a private address, is 422 at request time. The fetch resolves DNS and refuses loopback, private, link-local, ULA and CGNAT addresses, connects to a checked address, follows at most 3 redirects (each checked), with 3 s connect / 10 s read timeouts and a 10 MB cap; images over 40 megapixels are refused. The result song's art gets a new `artwork_updated_at` and `artworkUrl100` becomes the URL, at its `100x100bb` size (URL choice), or the chosen song's value (song choice). Every save writes the tags and the stored art into the file. If the art step fails the save still completes with the previous art, and the job reports `artwork_failed: true`. A staged choice sets `artworkUrl100` to `""`.

**Staged artwork lifecycle.** Files live under `data/staging/<user id>/`, outside the artwork folder. A file one of the owner's drafts names is kept as long as that draft. Otherwise: a user keeps at most 5 (staging a sixth evicts the oldest no draft names), and a user's files older than 7 days are swept when they stage, and everyone's at startup and by a stage at most once an hour. After a save uses one, the source song's draft drops its `artwork` and the file is deleted unless another draft names it. `GET /songs/{id}/draft` drops an `artwork` that doesn't parse or names a staged file that is gone.

## import — `/v1/import` (`routers/imports.py`)

Upload pre-existing audio files into the library. Throttled by `asyncio.Semaphore(5)`.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `` | cookie | Paginated list of import jobs (pagination + status counts) |
| `POST` | `` | cookie | Multipart upload one or more files; `202 Accepted`; processing happens async |
| `GET` | `/{job_id}` | cookie | Poll a single job |

The web client uploads up to 100 MB per file (configured via `next.config.ts` → `middlewareClientMaxBodySize: '100mb'`). Duplicates are detected and the job lands in `status=duplicate` with `duplicate_of` pointing at the existing UUID.

## playlists — `/v1/playlists` (`routers/playlists.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `` | cookie | List the caller's playlists |
| `POST` | `` | cookie | Create a playlist |
| `PATCH` | `/{playlist_id}` | cookie | Rename / change icon |
| `DELETE` | `/{playlist_id}` | cookie | Delete |
| `GET` | `/{playlist_id}/songs` | cookie | Ordered song list |
| `POST` | `/{playlist_id}/songs` | cookie | Add one |
| `POST` | `/{playlist_id}/songs/bulk` | cookie | Add many |
| `DELETE` | `/{playlist_id}/songs/bulk` | cookie | Remove many |
| `DELETE` | `/{playlist_id}/songs/{song_uuid}` | cookie | Remove one |
| `PATCH` | `/{playlist_id}/songs` | cookie | Reorder |

## player — `/v1/player` (`routers/player.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/state` | cookie | Restore queue, queue index, shuffle/repeat, current uuid, manual-next, queue_sources |
| `PUT` | `/state` | cookie | Persist the same (includes queue_sources array with label, href, id) |
| `POST` | `/queue/bulk` | cookie | Queue many songs at once, `position` `next` or `last`, in one locked write; a song already queued moves |

Web client persists every queue mutation including queue sources (context of where the queue originated); on page load `PlayerProvider` restores from this endpoint. `queue_sources` is now server-of-truth (replaced localStorage-only pattern).

## share — `/v1/share` (`routers/share.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/songs/{song_id}` | cookie | Issue a 7-day share token for the caller |
| `GET` | `/{token}/info` | public | Show track metadata (no audio) |
| `GET` | `/{token}/download` | public | Stream audio with `Range` support, no login |
| `POST` | `/albums/{album_id}` | cookie | Anyone who can see the album: a 1-day link to its public songs |
| `POST` | `/playlists/{playlist_id}` | cookie | Owner only: a 1-day link to the playlist's public songs |
| `GET` | `/{token}/songs/{song_id}/download` | public | One song of a collection link |
| `GET` | `/{token}/songs/{song_id}/artwork/{size}[/{version}]` | public | Its artwork |
| `GET` | `/{token}/zip/check` | public | 204 if a zip would start now; 413 over 2 GB; 429 busy |
| `GET` | `/{token}/zip` | public | The whole collection as a stored zip, streamed. At most 3 at once per process; a reader that takes no chunk for 60 s is cut off. A browser refused with 413/429 gets a page that returns to `/share/{token}?zip=…` |
| `POST` | `/{token}/library` | cookie | Add the collection's songs to your library; `{added}` |
| `POST` | `/{token}/playlist` | cookie | Playlist links only: save a copy as your own playlist; `{id, name}` |

Song links last 7 days; links that expired over a day ago are deleted when the next link is made (410 before that, 404 after).

## albums — `/v1/albums` (`routers/albums.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `?q=&limit=&offset=&album_artist=&track_artist=` | cookie | Albums you can see (a public song, or one in your library), by name. Given the artists, `key_match` is the album a song tagged `q` would land on, however spelled |
| `GET` | `/{album_id}` | cookie | The catalog list: your songs on it, then public ones you don't have. An id merged away answers with the album it went into |
| `GET` | `/{album_id}/missing` | cookie | iTunes tracks no song stands for. Lookups: 5 s limit, cached 1 h (a failure 60 s), 4 at once |
| `POST` | `/{album_id}/library` | cookie | Add the catalog songs you don't have; `{added}` |

`track_count`: the iTunes album's. An album with no provider stores none; these routes report one from its listed songs' `trackCount` tags when they agree (per disc: counts are added up, every disc needs a song, no disc holds more songs than its count or one twice), else null. An iTunes album first seen through a multi-disc song stores none until the missing-tracks check.

## lidarr — `/v1/lidarr` (`routers/lidarr.py`)

Album requests through a Lidarr server. Every route but `/enabled` answers `404` unless `LIDARR_URL` is set. Any signed-in user can search and request; imported albums are shared originals, like any import that passes the publish bar. Lidarr being slow, down or rate limited answers `503 "music search is busy, try again in a minute"`; Lidarr refusing a call answers `502`.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/enabled` | cookie | `{enabled}`: whether album requests are on. Always `200`, so a client can ask without a 404 |
| `GET` | `/search?q=` | cookie | Albums from Lidarr's metadata (2–200 chars, 25 max). A MusicBrainz release-group id or link (`musicbrainz.org/release-group/<id>`) looks up that one album, for when Lidarr's text search fails on some words: title, artist, year, track count, cover, `album_type`, `request` (id + status if already requested) and `in_songbird` (album id + songs the caller can see). `429` past 30 searches a minute per user |
| `POST` | `/requests` | cookie | `{foreign_album_id}` (MusicBrainz release group). New to Lidarr: added monitored (an artist new to Lidarr is monitored with nothing else, and re-monitored by the poller while the request is open, since Lidarr's refresh of a new artist can unmonitor it; an artist already in Lidarr is left as it is) and searched; `201` `searching`. Already in Lidarr with every track on disk: those files are imported, nothing is searched; `201` `importing`. With only some tracks: those are imported now and the rest is searched; `201` `searching`. Only if a search can't replace the tracks Lidarr has (its quality profile has upgrades off and Propers and Repacks is not set to upgrade); otherwise only those tracks are imported, `detail.search_blocked` says why, and retry answers `409`. Already requested: `200` with that request, nothing sent to Lidarr. `404` unknown album |
| `GET` | `/requests?scope=mine\|all` | cookie | Newest first, `limit`/`offset`; `all` is admin only (`403`) |
| `GET` | `/requests/{id}` | cookie | One request with its `events` timeline. Who asked (`requested_by`, events' `data.by`) is shown only to the requester and admins |
| `POST` | `/requests/{id}/retry` | requester or admin | If Lidarr has the album's files and the import failed or was interrupted, imports them again. Also allowed on an imported album that is still incomplete (`detail.partial`), to search for the rest. Otherwise drops the request's own stuck download from Lidarr's queue (blocklisting that release; the download client keeps its data, and with `TRANSMISSION_URL` set a dropped torrent that never downloaded a byte is taken out of Transmission, its files never touched) and, in the background, grabs the best other usable release from a live search (the first in Lidarr's order with 5+ seeders, else its first): Lidarr's blocklist can miss a torrent (some indexers re-date it on every search) and would grab the same dead one again. Lidarr's `DownloadFailure` and any re-grab for a dropped download are ignored. With nothing to drop, asks Lidarr to search. `429` within 30 min of the last search; `409` once fully imported, while an import is running, or when the download finished but Lidarr can't import it / it also carries other albums (an admin's call) |
| `POST` | `/requests/{id}/check` | requester or admin | Live search of every indexer to say why nothing was grabbed. Only `searching` or `failed` requests (`409` otherwise); `429` within 30 min |
| `POST` | `/webhook` | `X-Songbird-Token` | Lidarr's webhook connection. `202` for Grab, Download, DownloadFailure, ImportFailure; `204` for Test and other events; `401` bad or unset secret; `400` invalid JSON; `413` over 1 MB |

A request's `status` is `searching`, `downloading`, `importing`, `imported` or `failed`. A failed one has a `reason`:

| reason | when |
|---|---|
| `no_releases` | the search found nothing on any indexer |
| `all_rejected` | releases were found but none was usable (`detail.rejections` says why: too few seeders, wrong album, quality...) |
| `download_failed` | the torrent client failed it, or it left Lidarr's queue without being imported |
| `import_failed` | Lidarr or Songbird couldn't import the files |
| `lidarr_error` | Lidarr's search command failed, or usable releases were found but nothing was grabbed within 6 hours |

`detail` carries what the user needs to see without access to the server: `release` (title, indexer, size), `progress`, `eta_s`, `speed_bps`, `peers`, `seeders`, `stalled`/`stalled_since`, `problem` (plain text such as "no peers to download from"), and `releases_found`/`rejections` after a check, and `partial` (`{have, of}`) when Lidarr had only part of the album. Peers, seeders, speed and torrent errors need `TRANSMISSION_URL`. `tracks_imported`, `tracks_existing` (already in Songbird as a shared song or the importer's own, left untouched) and `tracks_private` (imported but missing tags, so only the importer sees them) count the whole album across imports. Nothing searches again on its own: a failed request waits for a retry. Stalled downloads are reported, not failed.

## version (`routers/version.py`)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/v1/version` | public | Build version string from `songbirdapi/version.py` |

## Schemas

For request bodies, response models, status codes, validation rules, and field types, **always check `/docs`**. Pydantic models in each router (`LoginBody`, `DownloadBody`, `EditJobResponse`, etc.) are exported into the OpenAPI document at runtime.

## Migrations in this release

One Alembic revision: `e7a1c3d5f902` adds `lidarr_requests` and `lidarr_request_events`. New tables only.

### Editor artwork

One Alembic revision: `b4e2a7c9d311` adds `edit_jobs.artwork_failed` (false by default).

### Album merges

Two Alembic revisions for album merges: `7b1e4c2a9d10` (`albums.match_key`, what spellings of one album share) and `9c3d5e7f1a22` (`album_merges`, so old ids resolve and old spellings follow). See `DEPLOYMENT.md`.

### Albums and collection sharing

Three Alembic revisions for albums and collection sharing, in order: `e6dca15b60a0` (albums, and `songs.album_id` filled from the tags), `3155a2a9473d` (album search index), `383f81162757` (share links to albums and playlists). See `DEPLOYMENT.md`.

### Earlier

Two Alembic revisions, applied by `alembic upgrade head` before the API starts: `c4e5f6a7b8c9` adds `songs.artwork_updated_at` (epoch ms of the last art write; null means the original art, served as version 0) and `d5f6a7b8c9d0` adds `songs.tagged_at` (songs that already carry properties are set to their `created_at`, so they count as tagged). `artwork_updated_at` is also returned on drafts (`DraftSummaryResponse`) and downloads (`DownloadResponse`).
