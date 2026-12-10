# Folder-Amazon-Sync

Folder-Amazon-Sync is a one-way backup of a local folder to [Amazon Photos](https://www.amazon.com/photos), built to run as a Docker container (for example on Unraid). Point it at a folder of photos (and optionally videos), and it uploads everything new or changed on a schedule. You choose whether files deleted locally stay on Amazon or are moved to the Amazon trash. Subfolders can become Amazon Photos albums. A web dashboard shows what it is doing, which version is running, and whether an update is available.

There is no Immich, no database and no other service involved: just a folder in, Amazon Photos out.

> [!WARNING]
> **Amazon Photos has no public API.** Folder-Amazon-Sync signs in the way Amazon's own mobile apps do (a "device login") and uses the internal Amazon Drive v1 endpoints of the Amazon Photos web app. Amazon can change or block this at any time, and using it may conflict with Amazon's terms of use. Use at your own risk, keep another backup, and always start with a dry run.

## Where this comes from

Folder-Amazon-Sync is the folder-only edition of [rcodehub/immich-amazon-sync](https://github.com/rcodehub/immich-amazon-sync), which combines the best features of every version of the original [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync). The Amazon side (uploads, conflict handling, albums, folders, device login, retries, limits, dashboard) is shared with that project; the Immich side was replaced by a folder scanner. Every change is listed in [CHANGELOG.md](CHANGELOG.md).

## Quick start on Unraid

The template is [`unraid/my-Folder-Amazon-Sync.xml`](unraid/my-Folder-Amazon-Sync.xml). It installs the container as **Folder-Amazon-Sync** from `ghcr.io/rcodehub/folder-amazon-sync:latest` and runs it as `99:100` (`nobody:users`), so your shares are readable without changing ownership.

1. On the Unraid console, create the appdata folder with the owner the container runs as:

   ```bash
   mkdir -p /mnt/user/appdata/folder-amazon-sync
   chown 99:100 /mnt/user/appdata/folder-amazon-sync
   chmod 700 /mnt/user/appdata/folder-amazon-sync
   ```

2. Download the template into Unraid's template folder, then **Docker → Add Container** and pick **Folder-Amazon-Sync**:

   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-Folder-Amazon-Sync.xml \
     https://raw.githubusercontent.com/rcodehub/folder-amazon-sync/main/unraid/my-Folder-Amazon-Sync.xml
   ```

3. Fill in the settings shown on the template page:
   - **Photos folder**: the share to back up (mounted read-only at `/photos`).
   - **Dashboard password**: needed to sign in to Amazon and to use **Sync now**.
   - **Amazon site (`AP_TLD`)**: `com` for amazon.com, or `ca`, `co.uk`, `de`, `fr`, `it`, `es`.
   - Keep **`DRY_RUN=true`** for now.
4. Start the container, open the **WebUI** and click **Sign in to Amazon** (see [Sign in to Amazon](#sign-in-to-amazon)). Until then nothing is synced.
5. Click **Dry run now** and read the log. When it looks right, set `DRY_RUN=false` in the template.

Every setting in the template has a short explanation next to it. Settings that are rarely needed are not in the template but still work: add them with **Add another Path, Port, Variable** (see [Configuration](#configuration)).

## Sign in to Amazon

Folder-Amazon-Sync registers itself once as a device of your Amazon account, the way Amazon's mobile apps sign in. Before every run it fetches a fresh Amazon session with that device login, so there is nothing to copy from the browser and nothing that expires every few weeks. (Browser cookies, the older method, are no longer supported: the `AP_SESSION_ID`, `AP_UBID_VALUE` and `AP_AT_VALUE` settings are ignored.)

**From the dashboard (easiest):** open the dashboard, log in with the dashboard password, and click **Sign in to Amazon** in the *Amazon sign-in* card.

1. Click **Open Amazon sign-in** and sign in with your Amazon account, including the second factor.
2. Amazon ends on a "page not found" error at `https://www.amazon.<site>/ap/maplanding?...`. That is expected: copy the complete address from that tab's address bar.
3. Paste it into the dialog and click **Finish sign-in**. The dashboard registers the device, checks access to Amazon Photos and saves it. The card then shows the device and offers **Sign in again** and **Sign out of Amazon**.

**From the console:** the same steps work on the command line (Unraid: Docker tab → container icon → **Console**, or from the Unraid terminal):

```bash
docker exec -it Folder-Amazon-Sync python3 /app/folder_sync.py amazon-login
```

Open the printed address, sign in, and paste the `maplanding` address at the hidden prompt. `amazon-logout` removes the device again.

Good to know:

- The device appears in your Amazon account as "<first name>'s Audible for iPhone" (the registration follows the [audible](https://github.com/mkb79/Audible) library). You can remove it there too; the next run then stops with "Not signed in" (exit code 3) until you sign in again.
- The sign-in is stored in `/data/amazon_device.json` (mode `0600`). It gives full access to your Amazon account: keep the Data folder private and out of shared backups.
- Supported sites: amazon.com, amazon.ca, amazon.co.uk, amazon.de, amazon.fr, amazon.it, amazon.es. The sign-in belongs to one site; if you change `AP_TLD`, sign in again.

## How it works

```
/photos (read-only) ──scan──▶ new / changed / moved files ──▶ Amazon Drive upload
                                                               (root or AP_PARENT_FOLDER)
                                                               ├─▶ add to AP_ALBUM_NAME
                                                               └─▶ add to one album per subfolder
```

- Every run walks the photos folder. Symlinks are not followed; hidden files and folders and NAS system folders (`@eaDir`, `#recycle`, `#snapshot`, `$RECYCLE.BIN`, `System Volume Information`, `lost+found`) are ignored.
- **New files** are uploaded straight from the folder (nothing is copied first).
- **Changed files** (different size or modification time *and* different content) are uploaded again. A file that was only touched (same content) is not.
- **Moved or renamed files** are recognised by size and MD5. They keep their existing Amazon copy instead of being uploaded twice, and the Amazon copy is renamed when the file name changed.
- **Files still being copied** into the folder are left for a later run: only files unchanged for `MIN_FILE_AGE_SECONDS` (default 120) are uploaded.
- If a file with the same content already exists on Amazon (for example from the phone app), it is adopted instead of uploaded again, and it is never trashed by Folder-Amazon-Sync.
- The state file (`/data/state.json`) maps each relative path to its Amazon file, with size, modification time and MD5.

## Deleting from Amazon

By default (`SYNC_MODE=accumulate`) **nothing is ever deleted from Amazon**: files you delete locally stay in Amazon Photos. To have local deletions follow to Amazon, set `SYNC_MODE=mirror`. Deleted files are moved to the **Amazon Photos trash**, where you can restore them for a while; nothing is deleted permanently. (`AP_DELETE_MODE=album_only` only takes them out of the albums instead.)

Because a missing or half-mounted share looks exactly like "the user deleted everything", mirror mode has three safety limits. What you need to set depends on what you deleted:

| What you deleted locally | Settings needed (in addition to `SYNC_MODE=mirror`) |
|--------------------------|------------------------------------------------------|
| A few photos (up to 10 per run) | Nothing else. The defaults allow it. |
| The last remaining photo of a subfolder | Nothing else, as long as other photos remain in the photos folder. The subfolder's album is left as it is. |
| A whole subfolder or many photos (more than 10) | `MAX_DELETE_FRACTION` must be at least the share of your library being deleted (e.g. `0.5` for half), and `MAX_DELETE_COUNT` at least the number of files, if that is more than 50. |
| **Everything**: the photos folder is now empty, or every synced photo is gone (even if that is just one photo) | `ALLOW_EMPTY_FOLDER=true` (and `MAX_DELETE_COUNT` at least the number of files, if that is more than 50). |

You do not have to work out the numbers. When deletions are held back, the run still uploads as usual, ends with exit code 2, and the dashboard shows **"Deletions were held back"** with the exact setting and value, for example:

> 30 of 40 tracked files (75%) would be deleted, but MAX_DELETE_FRACTION is 0.2. To allow it, set MAX_DELETE_FRACTION to 0.75 or more for one run.

Change that setting in the template, let **one** run go through (or click **Sync now**), then set it back. A safe routine for a big clean-up:

1. Delete the files locally.
2. Click **Dry run now** on the dashboard and check which files would go.
3. Raise the setting the dashboard names, run once, then return it to its default (`MAX_DELETE_COUNT=50`, `MAX_DELETE_FRACTION=0.2`, `ALLOW_EMPTY_FOLDER=false`).

Deletions are also never made when:

- the photos folder does not exist (the run stops before it contacts Amazon);
- some folder or file could not be read (a permission error or invalid name), because the files in it would look deleted. Fix the permission; the deletions go ahead on the next run;
- `DRY_RUN=true` (it only logs what would happen).

Filters (`SYNC_TYPES`, `SKIP_RAW`, `MAX_FILE_MB`, `EXCLUDE_PATTERNS`) only decide what is **uploaded**. A file that a filter leaves out still counts as present, so changing a filter never deletes anything from Amazon.

A changed file is uploaded as a new version; the old version is treated like a deleted file (kept with `accumulate`, trashed with `mirror`).

**Pruning in accumulate mode** (not in the Unraid template): `PRUNE_MODE=max_count` keeps at most `PRUNE_MAX_COUNT` tracked files by trashing the oldest files that are no longer in the folder; `keep_recent` trashes files gone from the folder for more than `PRUNE_KEEP_RECENT_DAYS`; `both` applies either rule. Files still in the folder are never pruned, the same limits apply, and pruning also waits for a run without errors.

## Albums and folders

- `AP_ALBUM_NAME=Backup` puts every uploaded file into one album (created if missing, or an existing album with exactly that name).
- `FOLDER_ALBUMS=top` creates one album per first-level subfolder (`2024/Beach/a.jpg` → album `2024`). `FOLDER_ALBUMS=full` uses the whole folder path (`2024 / Beach`). Files directly in the photos folder get no folder album. `FOLDER_ALBUM_PREFIX` puts a prefix in front of the names (e.g. `NAS: `).
  - Only albums Folder-Amazon-Sync created are ever changed, and only files it added are removed from them. An existing Amazon album with the same name is left alone.
  - When a file moves to another folder, it moves to that folder's album. When a folder is renamed, a new album is created and the old one is left as it is. A folder that becomes empty keeps its album on Amazon.
- `AP_PARENT_FOLDER=Backup` uploads into a folder under the Amazon root instead of the root itself (created if missing; refused if several folders have that name). Changing it later only affects new uploads. Albums are collections, not folders, so files always live in the root or this folder.

## Speed and limits

- `UPLOAD_WORKERS` (1–8, default 1): parallel uploads.
- `MAX_UPLOAD_KBPS`: total upload speed limit.
- `TRANSFER_WINDOW=23:00-06:00`: only start uploads inside this daily window (may cross midnight), in `TRANSFER_TIMEZONE` (falls back to `TZ`, which Unraid sets to the server's time zone, then UTC). Outside it, new files wait for a later run.
- `VIDEO_USAGE_LIMIT_GB`: hold new video uploads once Amazon reports this much video storage used (if the usage cannot be read, videos are held for that run).
- Amazon reads and album/trash updates are retried on HTTP 429/5xx with backoff (`AMAZON_MAX_RETRIES`, default 3). Uploads are never repeated automatically.
- Every run logs how much Amazon reports as used for photos and videos.

## Dashboard

The container serves a dashboard on port 8080 (`DASHBOARD_PORT`): the running version, status of the current and last run, live progress, held-back deletions and what to change, Amazon storage, the Amazon sign-in, the schedule, recent errors, the log and the active settings (secrets are never shown). It also runs the schedule: a sync at start-up, every `SYNC_INTERVAL_HOURS`, and on demand.

- **Sync now**, **Dry run now** and **Sign in to Amazon** need `DASHBOARD_PASSWORD` (use a long one). Without it the dashboard is read-only.
- Keep the port on your LAN; use a reverse proxy with HTTPS for remote access.
- `/api/status` returns the same information as JSON; `METRICS=true` adds `/metrics` for Prometheus.
- `DASHBOARD=false` turns the web page off and keeps a plain scheduling loop (then sign in from the console).

### Trigger a sync from elsewhere

With `WEBHOOK_SECRET` (32+ characters) set, `POST` or `PUT /api/trigger` with `Authorization: Bearer <secret>` starts a sync after `WEBHOOK_DEBOUNCE_SECONDS` (default 90) of quiet, so a burst of calls causes one run. Use it from an Unraid User Script after an import, a camera-upload tool, or anything that can call a URL:

```bash
curl -X POST -H "Authorization: Bearer $WEBHOOK_SECRET" http://unraid:8080/api/trigger
```

Details: [docs/dashboard.md](docs/dashboard.md).

## Versions and updates

- The running version is shown next to the name in the dashboard header and in the first log line of every run (`Folder-Amazon-Sync 0.3.0: syncing ...`).
- Every 12 hours the dashboard asks GitHub for the latest release. When a newer one exists it shows **"Update available: vX.Y.Z (what's new)"**, linking to the release notes. Nothing is installed automatically: on Unraid, update the container from the Docker tab ("apply update"). `VERSION_CHECK=false` turns the check off.
- Image tags: `latest` (newest release, used by the template), the exact version (e.g. `0.3.0`, to pin), and `main`.

### Releases (for maintainers)

Every change that reaches `main` is a release, and every release has a new version number:

1. Raise the version in [`VERSION`](VERSION) (`X.Y.Z`).
2. Add a `## [X.Y.Z] - YYYY-MM-DD` section at the top of [CHANGELOG.md](CHANGELOG.md).
3. Add a matching `### X.Y.Z` summary at the top of `<Changes>` in `unraid/my-Folder-Amazon-Sync.xml` (Community Applications shows it).

`python3 scripts/release_check.py check --base-version <version on main>` checks all three. CI runs it on every pull request and fails if the version was not raised, the changelog section is missing, or the template is misnamed, lacks the summary or contains the removed cookie settings. On a push to `main`, the publish workflow checks again, refuses a version that already has a `vX.Y.Z` tag, builds and pushes the image as `X.Y.Z`, `latest` and `main`, and creates the GitHub release `vX.Y.Z` with the changelog section as its notes.

## Setup with plain Docker

```bash
git clone https://github.com/rcodehub/folder-amazon-sync
cd folder-amazon-sync
mkdir -p data && sudo chown 10001:10001 data && chmod 700 data
cp .env.example .env && chmod 600 .env   # then edit it

docker run -d --name Folder-Amazon-Sync --restart unless-stopped \
  --env-file .env -p 8080:8080 \
  -v ./data:/data -v /path/to/photos:/photos:ro \
  ghcr.io/rcodehub/folder-amazon-sync:latest
```

Then open `http://<host>:8080`, sign in to Amazon, and run a dry run. Mount the photos read-only (`:ro`); Folder-Amazon-Sync never writes to the source folder. Logs go to `docker logs` and `/data/folder-sync.log` (rotated at 5 MB). To build the image yourself: `docker build --pull -t folder-amazon-sync:local .`

For a single run without the dashboard (after signing in once): add `-e RUN_ONCE=true` and use `--rm` instead of `-d`.

## Configuration

"Template" says whether the setting is on the Unraid template page. All others can be added as variables.

| Variable | Description | Default | Template |
|----------|-------------|---------|----------|
| `DASHBOARD_PASSWORD` | Password for the dashboard; needed for Sign in to Amazon and Sync now | - | yes |
| `AP_TLD` | Amazon site: `com`, `ca`, `co.uk`, `de`, `fr`, `it`, `es` | `de` (always set it) | yes |
| `DRY_RUN` | Log the plan only; change nothing on Amazon | `false` | yes (`true`) |
| `SYNC_TYPES` | `IMAGE`, `VIDEO` or `IMAGE,VIDEO` | `IMAGE` | yes |
| `FOLDER_ALBUMS` | `off`, `top` (one album per first-level subfolder) or `full` (per folder path) | `off` | yes |
| `SYNC_INTERVAL_HOURS` | Hours between runs | `6` | yes |
| `SYNC_MODE` | `accumulate` (keep deleted files on Amazon) or `mirror` (trash them) | `accumulate` | yes |
| `MAX_DELETE_COUNT` | Most files deleted in one run | `50` | yes |
| `MAX_DELETE_FRACTION` | Most share of tracked files deleted in one run, checked when more than 10 would go | `0.2` | yes |
| `ALLOW_EMPTY_FOLDER` | Allow deleting the last photos when the folder is empty or everything would go | `false` | yes |
| `AP_ALBUM_NAME` | One album that receives every uploaded file | - | advanced |
| `FOLDER_ALBUM_PREFIX` | Prefix for folder album names | - | advanced |
| `AP_PARENT_FOLDER` | Upload into this folder under the Amazon root | root | advanced |
| `AP_DELETE_MODE` | `trash` or `album_only` (only remove from albums) | `trash` | advanced |
| `SKIP_RAW` | Do not upload camera RAW files | `false` | advanced |
| `EXCLUDE_PATTERNS` | Comma-separated patterns on the relative path or file name, e.g. `Screenshots/*,*_thumb.jpg` | - | advanced |
| `MAX_FILE_MB` | Larger files are skipped | `2048` | advanced |
| `MIN_FILE_AGE_SECONDS` | Only upload files unchanged for this long | `120` | advanced |
| `UPLOAD_WORKERS` | Parallel uploads (1–8) | `1` | advanced |
| `MAX_UPLOAD_KBPS` | Upload speed limit | unlimited | advanced |
| `TRANSFER_WINDOW` | Daily upload window, e.g. `23:00-06:00` | always | advanced |
| `VIDEO_USAGE_LIMIT_GB` | Hold new videos above this Amazon video usage | - | advanced |
| `WEBHOOK_SECRET` | Enables `/api/trigger` (32+ characters) | - | advanced |
| `HEALTHCHECK_URL` | `GET` after every fully successful run | - | advanced |
| `VERSION_CHECK` | Check GitHub for a newer release every 12 h | `true` | advanced |
| `METRICS` | Prometheus `/metrics` endpoint | `false` | advanced |
| `PRUNE_MODE` | `none`, `max_count`, `keep_recent` or `both`; accumulate mode only | `none` | no |
| `PRUNE_MAX_COUNT` / `PRUNE_KEEP_RECENT_DAYS` | Limits for pruning | - | no |
| `TRANSFER_TIMEZONE` | Time zone for `TRANSFER_WINDOW` | `TZ`, then UTC | no |
| `AMAZON_MAX_RETRIES` | Retries for Amazon reads and album/trash updates (0–10) | `3` | no |
| `WEBHOOK_DEBOUNCE_SECONDS` | Quiet time before a triggered sync starts | `90` | no |
| `DASHBOARD` / `DASHBOARD_PORT` | Web dashboard on/off, port | `true` / `8080` | no (port mapping) |
| `RUN_ONCE` | Run a single sync and exit | `false` | no |
| `AP_USER_AGENT` / `AP_CONTENT_URL` | Override the User-Agent / upload host | built in | no |
| `SOURCE_DIR` / `STATE_DIR` | Photos folder and data folder inside the container (`STATE_DIR` must not be inside `SOURCE_DIR`) | `/photos` / `/data` | paths |

Every variable can also be read from a file via `<NAME>_FILE` (Docker secrets).

### Supported file types

Images: `.jpg .jpeg .jpe .png .gif .heic .heif .webp .tif .tiff .bmp .avif .jxl` and camera RAW (`.dng .cr2 .cr3 .nef .arw .raf .rw2 .orf` and more). Videos (with `SYNC_TYPES=IMAGE,VIDEO`): `.mp4 .mov .m4v .avi .mkv .mts .m2ts .3gp .3g2 .wmv .webm .mpg .mpeg .flv`. Other files are ignored.

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success (the healthcheck is pinged) |
| 1 | Errors: configuration, missing or unreadable folder, failed uploads |
| 2 | Synced, but deletions were held back; the log and dashboard say which setting to change |
| 3 | Not signed in to Amazon, or the device login was removed or expired: sign in again |

## Limitations

- **Unofficial API**, see the warning at the top. The device login relies on Amazon's undocumented app registration.
- **One folder per container.** Run a second container (with its own Data folder and name) for another folder or another Amazon account.
- **Albums are not folders.** Files are uploaded into the Amazon root or `AP_PARENT_FOLDER`, then added to albums.
- **Large libraries**: the first run uploads everything; use `TRANSFER_WINDOW`, `MAX_UPLOAD_KBPS` and a few `UPLOAD_WORKERS` to spread it out.
- **Moves are detected by content.** A moved file whose content also changed is treated as a deleted file plus a new one.

## License

MIT, see [LICENSE](LICENSE), as the original [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync). The bundled UI SDK web components in `src/static/` are Apache-2.0.
