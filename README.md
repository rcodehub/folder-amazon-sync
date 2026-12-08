# folder-amazon-sync

One-way backup of a local folder to [Amazon Photos](https://www.amazon.com/photos), built to run as a Docker container (for example on Unraid). Point it at a folder of photos (and optionally videos), and it uploads everything new or changed on a schedule. You choose whether files deleted locally stay on Amazon or are moved to the Amazon trash. Subfolders can become Amazon Photos albums. A small web dashboard shows what it is doing.

There is no Immich, no database and no other service involved: just a folder in, Amazon Photos out.

> [!WARNING]
> **Amazon Photos has no public API.** This tool uses the internal Amazon Drive v1 endpoints the web app uses, authenticated with your browser cookies or a device login. Amazon can change or block this at any time, and using it may conflict with Amazon's terms of use. Use at your own risk, keep another backup, and always start with a dry run.

## Where this comes from

This is the folder-only edition of [rcodehub/immich-amazon-sync](https://github.com/rcodehub/immich-amazon-sync), which combines the best features of every version of the original [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync). The whole Amazon side (uploads, conflict handling, albums, folders, device login, retries, limits, dashboard) is shared with that project; the Immich side was removed and replaced by a folder scanner. See [CHANGES.md](CHANGES.md) for the full history.

## How it works

```
SOURCE_DIR (read-only) ──scan──▶ new / changed / moved files ──▶ Amazon Drive v1 upload
                                                                   (root or AP_PARENT_FOLDER)
                                                                   ├─▶ add to AP_ALBUM_NAME
                                                                   └─▶ add to one album per subfolder
```

- Every run walks `SOURCE_DIR`. Symlinks are not followed; hidden files and folders and NAS system folders (`@eaDir`, `#recycle`, `#snapshot`, `$RECYCLE.BIN`, `System Volume Information`, `lost+found`) are ignored.
- **New files** are uploaded straight from the folder (nothing is copied first).
- **Changed files** (different size or modification time *and* different content) are uploaded again. A file that was only touched (same content) is not.
- **Moved or renamed files** are recognised by size and MD5. They keep their existing Amazon copy instead of being uploaded twice, and the Amazon copy is renamed when the file name changed.
- **Files still being copied** into the folder are left for a later run: only files unchanged for `MIN_FILE_AGE_SECONDS` (default 120) are uploaded.
- If a file with the same content already exists on Amazon (for example from the phone app), it is adopted instead of uploaded again, and it is never trashed by this tool.
- The state file (`/data/state.json`) maps each relative path to its Amazon node, with size, modification time and MD5.

## Deleted and changed files

| `SYNC_MODE` | File deleted locally | Old version of a changed file |
|-------------|----------------------|-------------------------------|
| `accumulate` (default) | Stays on Amazon | Stays on Amazon |
| `mirror` | Removed from the albums and moved to the Amazon trash (`AP_DELETE_MODE=album_only`: only removed from the albums) | Same as a deleted file |

In accumulate mode you can still clean up with `PRUNE_MODE`: `max_count` keeps at most `PRUNE_MAX_COUNT` tracked files by pruning the oldest files that are no longer in the folder; `keep_recent` prunes files gone from the folder for more than `PRUNE_KEEP_RECENT_DAYS`; `both` applies either rule. Files still in the folder are never pruned.

Nothing is ever deleted permanently; trashed files can be restored from the Amazon Photos trash.

### Deletion safety

Deletions (mirror mode and pruning) only happen when all of these hold:

- `SOURCE_DIR` exists. If the share is not mounted, the run stops before it contacts Amazon.
- Every folder could be read. A folder with a permission error, or a file with an invalid name, blocks every deletion in that run.
- The folder is not completely empty while files are tracked (protects against an empty mount point). If you really emptied it, run once with `MAX_DELETE_FRACTION=1`.
- The **deletion brake** passes: at most `MAX_DELETE_COUNT` (default 50) files and at most `MAX_DELETE_FRACTION` (default 20%) of the tracked files per run. The percentage is only checked once more than 10 files would be deleted, so deleting a few photos from a small folder always goes through, except when it would remove **every** tracked file. Otherwise nothing is deleted and the run exits with code 2.
- In accumulate mode, pruning additionally needs a run without other errors.
- `DRY_RUN=true` only logs what would happen.

Filters (types, RAW, size, patterns) only decide what is **uploaded**. A file that a filter leaves out still counts as present, so changing a filter never deletes anything from Amazon.

## Albums and folders

- `AP_ALBUM_NAME=Backup` puts every uploaded file into one album (created if missing, or an existing album with exactly that name).
- `FOLDER_ALBUMS=top` creates one album per top-level subfolder (`2024/Beach/a.jpg` → album `2024`). `FOLDER_ALBUMS=full` uses the whole folder path (`2024 / Beach`). Files directly in `SOURCE_DIR` get no folder album. `FOLDER_ALBUM_PREFIX` puts a prefix in front of the names (e.g. `NAS: `).
  - Only albums this tool created are ever changed, and only files it added are removed from them. An existing Amazon album with the same name is left alone.
  - When a file leaves a folder, it is removed from that folder's album (subject to the same completeness check and brake). When a folder is renamed, a new album is created and the old one is left as it is.
- `AP_PARENT_FOLDER=Backup` uploads into a folder under the Amazon root instead of the root itself (created if missing; refused if several folders have that name). Albums are collections, not folders, so files always live in the root or this folder.

## Speed and limits

- `UPLOAD_WORKERS` (1–8, default 1): parallel uploads.
- `MAX_UPLOAD_KBPS`: total upload speed limit.
- `TRANSFER_WINDOW=23:00-06:00`: only start uploads inside this daily window (may cross midnight), in `TRANSFER_TIMEZONE` (falls back to `TZ`, then UTC). Outside it, new files wait for a later run.
- `VIDEO_USAGE_LIMIT_GB`: hold new video uploads once Amazon reports this much video storage used (if the usage cannot be read, videos are held for that run).
- Amazon reads and album/trash updates are retried on HTTP 429/5xx with backoff (`AMAZON_MAX_RETRIES`, default 3). Uploads are never repeated automatically.
- Every run logs how much Amazon reports as used for photos and videos.

## Unraid

A template is in [`unraid/folder-amazon-sync.xml`](unraid/folder-amazon-sync.xml). It uses the image `ghcr.io/rcodehub/folder-amazon-sync:main`, built by GitHub Actions.

1. On the Unraid console, create the appdata folder with the owner the container runs as:

   ```bash
   mkdir -p /mnt/user/appdata/folder-amazon-sync
   chown 99:100 /mnt/user/appdata/folder-amazon-sync
   chmod 700 /mnt/user/appdata/folder-amazon-sync
   ```

2. Copy the XML to `/boot/config/plugins/dockerMan/templates-user/`, then **Docker → Add Container** and pick it.
3. Set **Photos folder** to the share to back up (mounted read-only at `/photos`), `AP_TLD` (`com` for amazon.com) and the Amazon cookies. Keep `DRY_RUN=true` for the first start and check the log or the dashboard.
4. The template runs the container as `99:100` (`nobody:users`), so your shares are readable without changing ownership.
5. Optional: switch to the device login (below) so cookies never need refreshing.

## Setup with Docker

### 1. Image

Use `ghcr.io/rcodehub/folder-amazon-sync:main`, or build it yourself:

```bash
git clone https://github.com/rcodehub/folder-amazon-sync
cd folder-amazon-sync
docker build --pull -t folder-amazon-sync:local .
```

### 2. Get the Amazon Photos cookies

1. Log in to Amazon Photos in your browser (e.g. <https://www.amazon.com/photos>).
2. Open DevTools (F12) → **Application** (Chrome/Edge) / **Storage** (Firefox) → **Cookies** → `https://www.amazon.<tld>`.
3. Copy these three values:

   | Cookie (amazon.com) | Cookie (amazon.de) | Variable |
   |---------------------|--------------------|----------|
   | `session-id` | `session-id` | `AP_SESSION_ID` |
   | `ubid-main` | `ubid-acbde` | `AP_UBID_VALUE` |
   | `at-main` | `at-acbde` | `AP_AT_VALUE` |

4. Optionally copy your browser's User-Agent into `AP_USER_AGENT`.

Other marketplaces use `ubid-acb<country>` / `at-acb<country>`. If the `at-` cookie is missing from the list, open **Network** → reload → any request to `www.amazon.<tld>` → **Request Headers** → `cookie`. Do not log out of Amazon in that browser afterwards. The cookies expire after days or weeks; the run then stops with exit code 3. Use the device login to avoid that.

### 2b. Device login instead of cookies (optional)

The sync can register itself once as a device of your Amazon account, the way Amazon's mobile apps sign in. It then fetches fresh cookies before every run, so nothing has to be copied again.

**From the dashboard (easiest):** set `DASHBOARD_PASSWORD`, open the dashboard and click **Sign in to Amazon** in the *Amazon sign-in* card:

1. Click **Open Amazon sign-in** and sign in with your Amazon account, including the second factor.
2. Amazon ends on a "page not found" error at `https://www.amazon.<tld>/ap/maplanding?...`. That is expected: copy the complete address from that tab's address bar.
3. Paste it into the dialog and click **Finish sign-in**. The dashboard registers the device, checks access to Amazon Photos and saves it. The next run uses it; the card then shows the device and offers **Sign in again** and **Remove device login**.

Only `AP_TLD` needs to be set for this; the cookie variables can stay empty. Without `DASHBOARD_PASSWORD` the dashboard is read-only and the button is turned off.

**From the console:** the same steps work on the command line (Unraid: Docker tab → container icon → **Console**):

```bash
docker exec -it folder-amazon-sync python3 /app/folder_sync.py amazon-login
```

1. Open the printed address in a browser and sign in, including the second factor.
2. Amazon ends on an error page at `https://www.amazon.<tld>/ap/maplanding?...`. That is expected: copy the complete address.
3. Paste it at the hidden prompt. The tool registers the device, checks access to Amazon Photos and writes `/data/amazon_device.json` (mode `0600`).

While that file exists, the cookie variables are ignored. The device appears in your account as "<first name>'s Audible for iPhone" (the registration follows the [audible](https://github.com/mkb79/Audible) library). The refresh token gives full access to the Amazon account, like the cookies: keep `/data` private. `amazon-logout` removes the device again. Available for `AP_TLD` `com`, `ca`, `de`, `co.uk`, `fr`, `it` and `es`.

### 3. Run

```bash
mkdir -p data && sudo chown 10001:10001 data && chmod 700 data
cp .env.example .env && chmod 600 .env   # then edit it

# dry run first
docker run --rm --env-file .env -e DRY_RUN=true -e RUN_ONCE=true \
  -v ./data:/data -v /path/to/photos:/photos:ro folder-amazon-sync:local

# then for real, with the dashboard on port 8080
docker run -d --name folder-amazon-sync --restart unless-stopped \
  --env-file .env -e DRY_RUN=false -p 8080:8080 \
  -v ./data:/data -v /path/to/photos:/photos:ro folder-amazon-sync:local
```

Mount the photos read-only (`:ro`); the tool never writes to the source folder. Logs go to `docker logs` and `/data/folder-sync.log` (rotated at 5 MB). Prefer the `*_FILE` variants (Docker secrets) for the cookies so they do not show up in `docker inspect`.

## Dashboard

The container serves a dashboard on port 8080 (`DASHBOARD_PORT`): status of the current and last run, live progress, Amazon storage, the schedule, recent errors, the log and the active settings (secrets are never shown). It also runs the schedule: a sync every `SYNC_INTERVAL_HOURS` and on demand.

- **Sync now** and **Dry run now** need `DASHBOARD_PASSWORD` (use a long one). Without it the dashboard is read-only.
- Keep the port on your LAN; use a reverse proxy with HTTPS for remote access.
- `/api/status` returns the same information as JSON; `METRICS=true` adds `/metrics` for Prometheus.
- `DASHBOARD=false` turns the web page off and keeps a plain scheduling loop.

### Trigger a sync from elsewhere

With `WEBHOOK_SECRET` (32+ characters) set, `POST` or `PUT /api/trigger` with `Authorization: Bearer <secret>` starts a sync after `WEBHOOK_DEBOUNCE_SECONDS` (default 90) of quiet, so a burst of calls causes one run. Use it from an Unraid User Script after an import, a camera-upload tool, or anything that can call a URL:

```bash
curl -X POST -H "Authorization: Bearer $WEBHOOK_SECRET" http://unraid:8080/api/trigger
```

Details: [docs/dashboard.md](docs/dashboard.md).

## Configuration

| Variable | Description | Default |
|----------|-------------|---------|
| `SOURCE_DIR` | Folder to back up (inside the container) | `/photos` |
| `AP_TLD` | Amazon marketplace TLD (`com`, `de`, `co.uk`, …) | `de` |
| `AP_SESSION_ID` / `AP_UBID_VALUE` / `AP_AT_VALUE` | Amazon cookies (not needed with the device login) | - |
| `AP_UBID_KEY` / `AP_AT_KEY` | Override the cookie names derived from `AP_TLD` | derived |
| `AP_CONTENT_URL` | Override the upload host | derived |
| `AP_USER_AGENT` | User-Agent sent to Amazon | recent Chrome |
| `AP_ALBUM_NAME` | One album that receives every uploaded file | - |
| `FOLDER_ALBUMS` | `off`, `top` (one album per top-level subfolder) or `full` (per folder path) | `off` |
| `FOLDER_ALBUM_PREFIX` | Prefix for folder album names | - |
| `AP_PARENT_FOLDER` | Upload into this folder under the Amazon root | root |
| `SYNC_MODE` | `accumulate` (keep deleted files on Amazon) or `mirror` (trash them) | `accumulate` |
| `AP_DELETE_MODE` | `trash` or `album_only` (only remove from albums) | `trash` |
| `PRUNE_MODE` | `none`, `max_count`, `keep_recent` or `both`; accumulate only | `none` |
| `PRUNE_MAX_COUNT` / `PRUNE_KEEP_RECENT_DAYS` | Limits for pruning | - |
| `SYNC_TYPES` | `IMAGE`, `VIDEO` or `IMAGE,VIDEO` | `IMAGE` |
| `SKIP_RAW` | Do not upload camera RAW files | `false` |
| `MAX_FILE_MB` | Larger files are skipped | `2048` |
| `EXCLUDE_PATTERNS` | Comma-separated patterns on the relative path or file name, e.g. `Screenshots/*,*_thumb.jpg` | - |
| `MIN_FILE_AGE_SECONDS` | Only upload files unchanged for this long | `120` |
| `DRY_RUN` | Log the plan only; write nothing | `false` |
| `MAX_DELETE_COUNT` / `MAX_DELETE_FRACTION` | Deletion brake per run | `50` / `0.2` |
| `UPLOAD_WORKERS` | Parallel uploads (1–8) | `1` |
| `MAX_UPLOAD_KBPS` | Upload speed limit | unlimited |
| `TRANSFER_WINDOW` / `TRANSFER_TIMEZONE` | Daily upload window, e.g. `23:00-06:00` | always |
| `VIDEO_USAGE_LIMIT_GB` | Hold new videos above this Amazon video usage | - |
| `AMAZON_MAX_RETRIES` | Retries for Amazon reads and album/trash updates (0–10) | `3` |
| `HEALTHCHECK_URL` | `GET` after every fully successful run | - |
| `SYNC_INTERVAL_HOURS` | Hours between runs | `6` |
| `RUN_ONCE` | Run a single sync and exit | `false` |
| `DASHBOARD` / `DASHBOARD_PORT` / `DASHBOARD_PASSWORD` | Web dashboard | `true` / `8080` / - |
| `WEBHOOK_SECRET` / `WEBHOOK_DEBOUNCE_SECONDS` | Trigger endpoint | - / `90` |
| `METRICS` | Prometheus `/metrics` endpoint | `false` |
| `STATE_DIR` | State, log and device login (must not be inside `SOURCE_DIR`) | `/data` |

Every variable can also be read from a file via `<NAME>_FILE`.

### Supported file types

Images: `.jpg .jpeg .jpe .png .gif .heic .heif .webp .tif .tiff .bmp .avif .jxl` and camera RAW (`.dng .cr2 .cr3 .nef .arw .raf .rw2 .orf` and more). Videos (with `SYNC_TYPES=IMAGE,VIDEO`): `.mp4 .mov .m4v .avi .mkv .mts .m2ts .3gp .3g2 .wmv .webm .mpg .mpeg .flv`. Other files are ignored.

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success (the healthcheck is pinged) |
| 1 | Errors: configuration, missing or unreadable folder, failed uploads |
| 2 | Planned deletions were **not** executed (deletion brake or incomplete scan) |
| 3 | Amazon rejected the sign-in: cookies expired or the device login was removed |

## Limitations

- **Unofficial API**, see the warning at the top. Cookies expire; the device login avoids that but relies on Amazon's undocumented app registration.
- **One folder per container.** Run a second container (with its own `/data`) for another folder or another Amazon account.
- **Albums are not folders.** Files are uploaded into the Amazon root or `AP_PARENT_FOLDER`, then added to albums.
- **Large libraries**: the first run uploads everything; use `TRANSFER_WINDOW`, `MAX_UPLOAD_KBPS` and a few `UPLOAD_WORKERS` to spread it out.
- **Moves are detected by content.** A moved file whose content also changed is treated as a deleted file plus a new one.

## License

MIT, see [LICENSE](LICENSE), as the original [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync). The bundled UI SDK web components in `src/static/` are Apache-2.0.
