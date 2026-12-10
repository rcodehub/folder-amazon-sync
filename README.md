# Folder-Amazon-Sync

Folder-Amazon-Sync backs up a local folder to [Amazon Photos](https://www.amazon.com/photos). It runs as a Docker container (made for Unraid), uploads new and changed photos (and optionally videos) on a schedule, can turn subfolders into albums, and has a web dashboard with progress, log, **Sync now** and **Sign in to Amazon**. Deleting from Amazon is off unless you turn it on.

> [!WARNING]
> **Amazon Photos has no public API.** Folder-Amazon-Sync signs in the way Amazon's mobile apps do and uses the endpoints of Amazon's own web app. Amazon can change or block this at any time, and it may conflict with Amazon's terms of use. Keep another backup and start with a dry run.

It is the folder-only edition of [rcodehub/immich-amazon-sync](https://github.com/rcodehub/immich-amazon-sync), itself built from the original [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync) and its forks. History and credits: [CHANGELOG.md](CHANGELOG.md).

## Quick start on Unraid

1. Create the data folder (the container runs as `99:100`):

   ```bash
   mkdir -p /mnt/user/appdata/folder-amazon-sync
   chown 99:100 /mnt/user/appdata/folder-amazon-sync && chmod 700 /mnt/user/appdata/folder-amazon-sync
   ```

2. Add the template, then **Docker → Add Container → Folder-Amazon-Sync**:

   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-Folder-Amazon-Sync.xml \
     https://raw.githubusercontent.com/rcodehub/folder-amazon-sync/main/unraid/my-Folder-Amazon-Sync.xml
   ```

3. Set the **Photos folder** (mounted read-only), a **Dashboard password**, and the **Amazon site** (`com`, `ca`, `co.uk`, `de`, `fr`, `it` or `es`). Leave `DRY_RUN=true`. Every setting is explained on the template page.
4. Start it, open the **WebUI**, and click **Sign in to Amazon** (below). Nothing is synced until you do.
5. Click **Dry run now**, check the log, then set `DRY_RUN=false`.

## Sign in to Amazon

Folder-Amazon-Sync registers once as a device on your Amazon account and gets a fresh session before every run, so nothing expires or needs copying. (Browser cookies are no longer supported; `AP_SESSION_ID`, `AP_UBID_VALUE` and `AP_AT_VALUE` are ignored.)

1. On the dashboard, click **Sign in to Amazon**, then **Open Amazon sign-in**, and sign in (including the second factor).
2. Amazon ends on a "page not found" page at `https://www.amazon.<site>/ap/maplanding?...`. That is expected: copy the full address.
3. Paste it and click **Finish sign-in**.

Without the dashboard: `docker exec -it Folder-Amazon-Sync python3 /app/folder_sync.py amazon-login` (and `amazon-logout` to remove it).

The device shows up in your Amazon account as "<first name>'s Audible for iPhone". The sign-in is stored in `/data/amazon_device.json` and gives full access to your Amazon account, so keep the data folder private. It belongs to one Amazon site: if you change `AP_TLD`, sign in again. If the device is removed, runs stop with exit code 3 until you sign in again.

## What it does

- Uploads new files and files whose content changed. Files still being copied in (changed within `MIN_FILE_AGE_SECONDS`, default 120) wait for the next run.
- Recognises moved and renamed files by size and MD5 and keeps their existing Amazon copy (renamed if needed) instead of uploading twice.
- When Amazon rejects an upload as a duplicate of a file already there (for example from the phone app), that copy is adopted and never trashed.
- Skips hidden files and folders, symlinks, and NAS system folders (`@eaDir`, `#recycle`, `#snapshot`, `$RECYCLE.BIN`, `System Volume Information`, `lost+found`).
- File types: common photo formats (`.jpg`, `.png`, `.heic`, `.webp`, `.tif`, `.avif`, `.jxl` and more) plus about 30 camera RAW formats; videos (`.mp4`, `.mov`, `.mkv`, `.avi` and more) with `SYNC_TYPES=IMAGE,VIDEO`.
- Never writes to the photos folder. State is kept in `/data/state.json`, the log in `/data/folder-sync.log`.

**Albums:** `FOLDER_ALBUMS=top` makes one album per first-level subfolder (`2024/Beach/a.jpg` → `2024`), `full` one per folder path (`2024 / Beach`). Only albums Folder-Amazon-Sync created are changed. A renamed folder gets a new album; an emptied folder keeps its album. `AP_ALBUM_NAME` adds every upload to one extra album. Files are stored in the Amazon root, or in `AP_PARENT_FOLDER`.

## Deleting from Amazon

With the default `SYNC_MODE=accumulate`, **nothing is deleted from Amazon**. With `SYNC_MODE=mirror`, files you delete locally go to the **Amazon Photos trash** (restorable for a while), and the old version of a changed file goes there too. Because an unmounted share looks like "everything was deleted", mirror mode has safety limits:

| You deleted | Also needed besides `SYNC_MODE=mirror` |
|-------------|----------------------------------------|
| Up to 10 photos, or the last photo of a subfolder (others remain elsewhere) | Nothing |
| More than 10 photos, such as a whole subfolder | `MAX_DELETE_FRACTION` ≥ the share being deleted (default `0.2` = 20%), and `MAX_DELETE_COUNT` ≥ the number if over 50 |
| Everything (the folder is empty, or every synced photo is gone) | `ALLOW_EMPTY_FOLDER=true`, and `MAX_DELETE_COUNT` ≥ the number if over 50 |

You don't need to calculate this. When deletions are held back, the run still uploads, ends with exit code 2, and the dashboard shows **"Deletions were held back"** with the exact setting and value, for example *"set MAX_DELETE_FRACTION to 0.75 or more for one run"*. Change it, run once (**Sync now**), then set it back. A **Dry run now** first shows what would go.

Deletions are also skipped while the photos folder is missing or any part of it can't be read, and with `DRY_RUN=true`. Filters (`SYNC_TYPES`, `SKIP_RAW`, `MAX_FILE_MB`, `EXCLUDE_PATTERNS`) only affect uploads and never delete anything.

## Dashboard

On port 8080: running version, current and last run, held-back deletions, Amazon storage and sign-in, schedule, errors, log and settings (secrets are never shown). It also runs the schedule: at start-up, every `SYNC_INTERVAL_HOURS`, and on demand. **Sync now**, **Dry run now** and **Sign in to Amazon** need `DASHBOARD_PASSWORD`; without it the page is read-only. Keep it on your LAN.

Other tools can start a sync: set `WEBHOOK_SECRET` (32+ characters) and call

```bash
curl -X POST -H "Authorization: Bearer $WEBHOOK_SECRET" http://unraid:8080/api/trigger
```

Calls within 90 seconds of each other start one run. API, status fields and security details: [docs/dashboard.md](docs/dashboard.md).

## Versions and updates

The version shows in the dashboard header and the log. The dashboard checks GitHub every 12 hours and shows **"Update available"** when there is a newer release (`VERSION_CHECK=false` turns this off). Nothing updates automatically: use **apply update** on Unraid's Docker tab. Image tags: `latest` (used by the template), the exact version such as `0.3.0`, and `main`.

**Releasing (maintainers):** every change to `main` is a release with a higher version. Raise [`VERSION`](VERSION), add a `## [X.Y.Z] - date` section to [CHANGELOG.md](CHANGELOG.md), and add a `### X.Y.Z` summary to `<Changes>` in `unraid/my-Folder-Amazon-Sync.xml`. CI runs `scripts/release_check.py` and fails if any of that is missing. Merging publishes the image and the GitHub release `vX.Y.Z` with the changelog notes.

## Plain Docker

```bash
mkdir -p data && sudo chown 10001:10001 data && chmod 700 data
cp .env.example .env && chmod 600 .env   # edit it
docker run -d --name Folder-Amazon-Sync --restart unless-stopped --env-file .env \
  -p 8080:8080 -v ./data:/data -v /path/to/photos:/photos:ro \
  ghcr.io/rcodehub/folder-amazon-sync:latest
```

Then open `http://<host>:8080` and sign in to Amazon. `RUN_ONCE=true` runs a single sync and exits.

## Configuration

Settings marked *extra* are not in the Unraid template; add them as variables if needed. Any variable can also be read from a file with `<NAME>_FILE`.

| Variable | What it does | Default |
|----------|--------------|---------|
| `DASHBOARD_PASSWORD` | Dashboard password; needed for sign-in and Sync now | - |
| `AP_TLD` | Amazon site: `com`, `ca`, `co.uk`, `de`, `fr`, `it`, `es` | `de` (always set it) |
| `DRY_RUN` | Only log what would happen | `false` (template: `true`) |
| `SYNC_TYPES` | `IMAGE` or `IMAGE,VIDEO` | `IMAGE` |
| `FOLDER_ALBUMS` / `FOLDER_ALBUM_PREFIX` | Albums per subfolder: `off`, `top`, `full`; optional name prefix | `off` / - |
| `AP_ALBUM_NAME` | One album that gets every upload | - |
| `AP_PARENT_FOLDER` | Upload into this Amazon folder instead of the root (affects new uploads only) | root |
| `SYNC_INTERVAL_HOURS` | Hours between runs | `6` |
| `SYNC_MODE` | `accumulate` (never delete) or `mirror` (trash local deletions) | `accumulate` |
| `MAX_DELETE_COUNT` | Most deletions per run | `50` |
| `MAX_DELETE_FRACTION` | Largest share of synced files deleted per run (checked above 10 deletions) | `0.2` |
| `ALLOW_EMPTY_FOLDER` | Allow deleting everything when the folder is empty | `false` |
| `AP_DELETE_MODE` | `trash`, or `album_only` (only remove from albums) | `trash` |
| `SKIP_RAW` / `MAX_FILE_MB` / `EXCLUDE_PATTERNS` | Skip RAW files / larger files / patterns like `Screenshots/*,*_thumb.jpg` | `false` / `2048` / - |
| `MIN_FILE_AGE_SECONDS` | Wait until a file is unchanged this long | `120` |
| `UPLOAD_WORKERS` / `MAX_UPLOAD_KBPS` | Parallel uploads (1–8) / speed limit | `1` / none |
| `TRANSFER_WINDOW` | Only upload during these hours, e.g. `23:00-06:00` (`TZ` time; *extra* `TRANSFER_TIMEZONE` overrides) | always |
| `VIDEO_USAGE_LIMIT_GB` | Hold new videos once Amazon reports this much video storage | - |
| `WEBHOOK_SECRET` | Enables `/api/trigger` | - |
| `HEALTHCHECK_URL` | Called after every successful run (not dry runs) | - |
| `VERSION_CHECK` / `METRICS` | Update notice / Prometheus `/metrics` | `true` / `false` |
| *extra* `PRUNE_MODE`, `PRUNE_MAX_COUNT`, `PRUNE_KEEP_RECENT_DAYS` | Accumulate mode: trash files gone from the folder, oldest first, above a count (`max_count`) or after N days (`keep_recent`), or `both` | `none` |
| *extra* `AMAZON_MAX_RETRIES` | Retries on Amazon busy/server errors (0–10); uploads are never retried | `3` |
| *extra* `WEBHOOK_DEBOUNCE_SECONDS` | Quiet time before a triggered sync | `90` |
| *extra* `DASHBOARD`, `DASHBOARD_PORT`, `RUN_ONCE` | Dashboard on/off, port, single run | `true`, `8080`, `false` |
| *extra* `AP_USER_AGENT`, `AP_CONTENT_URL`, `SOURCE_DIR`, `STATE_DIR` | Advanced overrides and container paths | built in, `/photos`, `/data` |

**Exit codes:** 0 success · 1 errors (configuration, unreadable folder, failed uploads) · 2 deletions held back · 3 not signed in to Amazon.

## Limitations

- Unofficial API (see the warning above); not yet tested against a real Amazon account by the maintainers. Start with a dry run.
- One folder and one Amazon account per container; run a second container for more.
- A file that was moved *and* edited counts as deleted plus new.
- The first run uploads everything; `TRANSFER_WINDOW`, `MAX_UPLOAD_KBPS` and `UPLOAD_WORKERS` help spread it out.

## License

MIT ([LICENSE](LICENSE)), as the original project. The bundled UI SDK web components in `src/static/` are Apache-2.0.
