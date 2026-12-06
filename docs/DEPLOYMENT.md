# songbirdapi — deployment

Live instance: <https://songbird.kee-flix.com>

## CI/CD overview

| Event | What happens |
|---|---|
| PR → main | version check + unit + integration tests |
| Push to main | Docker image built and pushed to Docker Hub (`cboin/songbirdapi:latest` + SHA tag) |
| Tag `v*` | Docker push + GitHub Release created + keebox deploy triggered |

Deploy flow on keebox (tag-triggered):
1. `docker system prune -f` — reclaim space
2. `docker-compose pull songbirdapi` — pull new image from Hub
3. `docker-compose run --rm --entrypoint alembic songbirdapi upgrade head` — run migrations
4. `docker-compose up -d songbirdapi` — restart with new image

## Versioning

Every PR must bump both `songbirdapi/version.py` and `pyproject.toml` — the `version-check` CI job enforces this.

## CI deploy key setup (one-time)

Generate a dedicated keypair and register it:

```bash
ssh-keygen -t ed25519 -C "songbirdapi-ci" -f ~/.ssh/songbirdapi_ci_deploy -N ""
ssh-copy-id -i ~/.ssh/songbirdapi_ci_deploy.pub -p 223 <keebox-user>@<keebox-host>
```

Set GitHub secrets in both repos (do not commit key values):

```bash
gh secret set KEEBOX_SSH_KEY -R cboin1996/songbirdapi < ~/.ssh/songbirdapi_ci_deploy
gh secret set KEEBOX_SSH_KEY -R cboin1996/songbirdweb < ~/.ssh/songbirdapi_ci_deploy
gh secret set KEEBOX_HOST    -R cboin1996/songbirdapi  # value: keebox hostname
gh secret set KEEBOX_HOST    -R cboin1996/songbirdweb
gh secret set KEEBOX_USER    -R cboin1996/songbirdapi  # value: keebox ssh user
gh secret set KEEBOX_USER    -R cboin1996/songbirdweb
```

Private key lives at `~/.ssh/songbirdapi_ci_deploy` on cboin's machine.

## Host

See `KEEBOX_HOST` / `KEEBOX_USER` secrets. SSH port 223.

Local alias (cboin's `~/.ssh/config`):
```
Host kee-flix.com
  AddressFamily inet
  Port 223
  User <KEEBOX_USER>
```

## Domain + nginx routing

SSL terminated at host nginx (Nginx Proxy Manager).

| Path | Forwarded to |
|---|---|
| `/v1/*` | `http://127.0.0.1:9669` (songbirdapi) |
| `/*` | `http://127.0.0.1:6996` (songbirdweb) |

NPM config note: **Forward Scheme must be `http`** (not `https`). Also requires `client_max_body_size 100m;` in custom nginx config so `/v1/import` uploads don't 413.

## Container ports

| Service | Host:container |
|---|---|
| songbirdapi | `9669:8000` |
| songbirdweb | `6996:3000` |
| postgres | internal only (Docker network) |

## Storage layout

```
/mnt/jellydisk3/songbird/
├── postgres/         # postgres data volume
└── data/
    ├── downloads/    # MP3 / M4A files
    ├── artwork/      # <song_uuid>/{thumb,full}.jpg
    └── staging/      # <user_id>/<id>.jpg, editor uploads awaiting a save
```

Note: API container writes files as root (UID 0). Cleaning from the host requires `sudo` or a temp container with the same volume mount.

## keebox layout

```
~/songbird/
├── docker-compose.yml   # source of truth: the songbird-keebox repo
├── .env                 # prod secrets (NOT committed)
```

## `.env` template

```bash
# Postgres
POSTGRES_DB=<name>
POSTGRES_USER=<user>
POSTGRES_PASSWORD=<password>

# API
API_KEY=<random>
JWT_SECRET=<long-random-string>
CORS_ORIGINS=https://songbird.kee-flix.com

# Seeded admin (created on first boot)
ADMIN_USERNAME=<username>
ADMIN_EMAIL=<email>
ADMIN_PASSWORD=<password>

# Optional session and cookie settings (defaults shown; docker-compose.yml passes them through)
# COOKIE_SECURE=true
# SESSION_IDLE_DAYS=30
# SESSION_ABSOLUTE_DAYS=90
# SESSION_MAX_PER_USER=10
# REFRESH_REPLAY_WINDOW_SECONDS=60
# REFRESH_REUSE_DETECTION=true

# Optional Lidarr album requests (off while LIDARR_URL is empty; defaults shown)
# LIDARR_URL=http://lidarr:8686
# LIDARR_API_KEY=<lidarr settings > general>
# LIDARR_WEBHOOK_SECRET=<long-random-string>
# LIDARR_ROOT_FOLDER=/music/
# LIDARR_QUALITY_PROFILE_ID=1
# LIDARR_METADATA_PROFILE_ID=2
# LIDARR_MUSIC_DIR=/music
# LIDARR_PATH_PREFIX=/music
# LIDARR_IMPORT_USER=<username; defaults to ADMIN_USERNAME>
# LIDARR_POLL_SECONDS=30
# LIDARR_STALL_MINUTES=30
# TRANSMISSION_URL=http://transmission:9091/transmission/rpc
```

> Any new field added to `SongbirdServerConfig` in `settings.py` must be added here before redeploying, otherwise the container will crash on boot.

## First-time keebox setup

```bash
# storage
sudo mkdir -p /mnt/jellydisk3/songbird/{postgres,data/downloads,data/artwork}
sudo chown -R <keebox-user>:<keebox-user> /mnt/jellydisk3/songbird

# app dir
mkdir -p ~/songbird && cd ~/songbird
# copy docker-compose.yml from songbird-keebox repo and create .env from template above

# run migrations and start
docker-compose run --rm --entrypoint alembic songbirdapi upgrade head
docker-compose up -d
docker-compose logs -f --tail 50
```

## Manual deploy / rollback

```bash
cd ~/songbird
docker system prune -f
docker-compose pull songbirdapi
docker-compose run --rm --entrypoint alembic songbirdapi upgrade head
docker-compose up -d songbirdapi
```

Rollback to a prior tag:
```bash
docker-compose stop songbirdapi
# set the prior image tag in the compose file or env, then:
docker-compose pull songbirdapi
docker-compose up -d songbirdapi
```
Do not roll back by re-running the old tag's deploy workflow, and do not run `alembic upgrade head` with the old image: it fails with `No such revision` because the database is already at the session migration, and `set -e` stops the deploy before the image switches. Afterwards, unpin the old tag. Run `alembic downgrade` only when a migration changes data the old code reads. The session migration is not one: the old image ignores `auth_sessions`, and startup `create_all` leaves the existing table alone. A downgrade would drop the table, and while it runs the new container, if still up, answers every authenticated request with a 500.

## Rollback with the artwork and retag migrations

The release adds `songs.artwork_updated_at` and `songs.tagged_at`. Both are additive and nullable, so an older API image keeps running on the migrated database (it ignores the columns), and rolling back needs no `alembic downgrade`. Do not run the old image's `alembic upgrade head`; the database is at a newer revision than that image knows. Deploy order across repos is `songbirdcore` → `songbirdapi` → `songbirdweb`: the web app asks for the versioned artwork route, which only the new API serves.

## Albums and collection sharing: deploy, rollback

- **Back up first** (`/songbird-backup`), then release the API (tag), then the web. The web needs the new routes.
- **Migrations** `e6dca15b60a0`, `3155a2a9473d`, `383f81162757` run in one `alembic upgrade head`: about 1 s on 2,000 songs; writes to `songs` wait for it.
- **Never boot the new image before migrating.** Startup `create_all` would create an empty `albums` table and the migration would then fail. Recovery: stop the API, `DROP TABLE albums;` (only while it is empty), run `alembic upgrade head`.
- **Rolling back the image** needs no downgrade: the old API ignores the new columns, and collection links answer 404. It writes tags without assigning albums, so after rolling forward run `docker-compose run --rm --entrypoint python songbirdapi -m songbirdapi.scripts.assign_albums`.
- **A downgrade** deletes every album and playlist link and the editor's album picks.
- **One uvicorn process is assumed**: the 3-zip cap and the iTunes cache are per process.
- **A proxy in front of `/v1`** should not buffer the zip; the API sends `X-Accel-Buffering: no`.

## Album match keys and merges (v0.2.0): deploy, rollback, merging

- **Back up first** (`/songbird-backup`), then release the API (tag), then the web (v0.7.0). The web's merge action and Create check need the new API; the new web against the old API still offers Create by exact name and its merge button answers 404.
- **Migrations** `7b1e4c2a9d10` (`albums.match_key`, filled from each album's name and artist) and `9c3d5e7f1a22` (`album_merges`) run in one `alembic upgrade head`. The key fill takes an exclusive lock on `albums` while it runs; time it on the prod copy before the release.
- **Never boot the new image before migrating.** Startup `create_all` would create an empty `album_merges` table and `9c3d5e7f1a22` would then fail. Recovery: stop the API, `DROP TABLE album_merges;` (only while it is empty), run `alembic upgrade head`.
- **After the deploy, and after any roll forward**, run `docker-compose run --rm --entrypoint python songbirdapi -m songbirdapi.scripts.rekey_albums`. The old container serves while the migration runs, and an older image writes albums with an empty key. The API mends such an album when a song names it exactly; the script mends all of them.
- **Rolling back the image** needs no downgrade: the old API ignores `match_key` and `album_merges`. Old album ids of merged albums answer 404 under it. Roll forward, then run `rekey_albums` and `assign_albums`.
- **A downgrade** drops `album_merges` (old ids stop resolving) and the keys.
- **Merges can't be undone.** Rolling a batch back means restoring the database and `/mnt/jellydisk3/songbird/data` together from the same backup.

### Merging a reviewed batch

1. `/songbird-backup`, then restore it locally and run the dry run there first.
2. Put the pairs file (`<merged id> <survivor id>` per line) in `./data` on keebox, so the container sees it under `/data`.
3. Dry run: `docker-compose run --rm --entrypoint python songbirdapi -m songbirdapi.scripts.merge_albums /data/pairs.txt --dry-run`. It counts as if the earlier pairs had run, flags same titles on both albums and names matched only as written, and lists the start of each share link that moves.
4. After approval, the same without `--dry-run`. Each pair is merged and its files retagged before the next; a failed pair is reported and the run carries on. A rerun skips pairs already merged.
5. If a run stopped (or an admin merge's background retag was lost to a restart), `--retag` on the same file rewrites the files of the pairs already merged.

## Editor artwork and properties (v0.3.0): deploy, rollback

- **Release the API first**, then the web (v0.8.0). The new web against the old API drops every artwork pick without an error.
- **Migration** `b4e2a7c9d311` adds `edit_jobs.artwork_failed`. An older image runs on the migrated database, so rolling back needs no downgrade.
- **Roll back both together:** the web (to v0.7.x) with or before the API.
- After an API rollback nothing sweeps `data/staging/`; the folder can be deleted.
- The staging folder is created on the first upload, inside the existing `data` volume.

## Lidarr album requests (v0.4.0): setup, deploy, rollback

Optional. With `LIDARR_URL` empty the routes answer 404 and nothing polls.

1. **Mount Lidarr's music folder read-only** into the API container, e.g. `/srv/music:/music:ro`. Set `LIDARR_MUSIC_DIR` to the mount and `LIDARR_PATH_PREFIX` to the path Lidarr reports for the same folder (both `/music` when the mounts match). Songbird only reads it: tracks are copied into `data/downloads`.
2. **Lidarr** (Settings): pick the quality profile (`LIDARR_QUALITY_PROFILE_ID`; MP3/AAC only, since Songbird imports `.mp3` and `.m4a`), the metadata profile (`LIDARR_METADATA_PROFILE_ID`; use the built-in "None" profile so an added artist's other albums stay out; check its id with `GET /api/v1/metadataprofile`, 2 on a stock install) and the root folder.
3. **Webhook** (Lidarr > Settings > Connect > Webhook): URL `http://<songbird>:8000/v1/lidarr/webhook`, method POST, events On Grab, On Release Import, On Download Failure, On Import Failure; under Headers add `X-Songbird-Token` = `LIDARR_WEBHOOK_SECRET`. Lidarr's Test answers 204.
4. **Optional `TRANSMISSION_URL`** for peers, seeders, speed and stall detail. Only `torrent-get` is sent.
5. Albums Lidarr imports with no Songbird request are imported too, owned by `LIDARR_IMPORT_USER` (default the admin).

- **Migration** `e7a1c3d5f902` adds two new tables. An older image runs on the migrated database, so rolling back needs no downgrade; `alembic downgrade b4e2a7c9d311` drops only those tables.
- Rolling back leaves imported songs in place; they are ordinary songs.

## Sessions: deploy, rollback, risks

- **Deploy order: either.** The new web middleware works against the old API (it forwards the rotated cookie only if the API sends one). The new API with the old middleware also works: the old middleware drops the rotated refresh cookie, so the browser keeps presenting the token it already had, which the API treats as a replay or a branch and never as reuse. It costs a few extra branches until web ships, so the release command's API-first order is fine.
- **Nothing needs to change on keebox for the release.** Every new setting has a default that matches production (`COOKIE_SECURE=true`, 30 d idle, 90 d cap, 10 sessions, 60 s window, reuse detection on). Only to change one of them, add its line to the API's `environment:` in `~/songbird/docker-compose.yml`; the `songbird-keebox` repo's `docker-compose.yml` (the source of truth for that file) already lists all six.
- **First deploy logs everyone out once.** Tokens issued before sessions existed have no `sid` and get 401. Tell users before the release; nothing in the deploy does it.
- **Rollback to the old API** turns refresh tokens back into stateless tokens that live as long as their `exp` (up to 90 days) with no revocation, so keep it brief. Sessions created by the new code survive the rollback and work again after rolling forward, but a password change made during the rollback does not revoke them. Tokens the old code issued have no `sid`, so those users sign in once more after rolling forward.
- **Watch the logs after deploy** for `refresh token reuse: revoked session`. A few are theft or a stale browser; a stream of them from users who were only using the app means false logouts. To stop revoking while you investigate (reuse is then logged and branched), set `REFRESH_REUSE_DETECTION=false` in `~/songbird/.env` and run `docker-compose up -d songbirdapi`. `restart` does not re-read `.env`, and the variable only reaches the container if `~/songbird/docker-compose.yml` lists it (add the line from the `songbird-keebox` repo's copy first). A value other than `true`/`false` stops the API from booting. At startup the API logs `sessions: idle=… reuse_detection=… cookie_secure=…`; check it to confirm the setting took.
- **Accepted risks of the design:**
  - A refresh token one generation old stays usable until the current holder refreshes again. While a user is idle (up to 30 days) a copy from a backup or proxy log could take the session over; it is noticed when the user returns.
  - With `refresh_reuse_detection=false`, any token ever issued in a session is valid until logout, idle expiry or the 90-day cap.
  - An access token is checked against the session on every request, so logout and password change take effect at once; idle expiry is only enforced at refresh.

## Quick reference

| Thing | Command |
|---|---|
| Tail API logs | `docker-compose logs -f --tail 100 songbirdapi` |
| Tail web logs | `docker-compose logs -f --tail 100 songbirdweb` |
| Restart API | `docker-compose restart songbirdapi` |
| Open psql | `docker exec -it songbird-postgres psql -U $POSTGRES_USER -d $POSTGRES_DB` |
| Apply migrations | `docker-compose run --rm --entrypoint alembic songbirdapi upgrade head` |
| Prune images | `docker system prune -f` |
| Check disk | `du -sh /mnt/jellydisk3/songbird/*` |
