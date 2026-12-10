# Folder-Amazon-Sync

Folder-Amazon-Sync backs up a local folder to [Amazon Photos](https://www.amazon.com/photos). It runs as a Docker container (made for Unraid), uploads new and changed photos (and optionally videos) on a schedule, can turn subfolders into albums, and has a web dashboard where everything is set up: Amazon sign-in, all settings (no container restart needed), themes, progress, log and **Sync now**. Deleting from Amazon is off unless you turn it on.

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

3. Set the **Photos folder** (mounted read/write, so two-way sync can save photos from Amazon into it). The **Dashboard password** is optional here: you can also set it on the dashboard later.
4. Start it and open the **WebUI**. On the **Settings** tab, check the **Amazon site** (`amazon.com` unless your account is on .ca, .co.uk, .de, .fr, .it or .es) and anything else you want, then click **Sign in to Amazon** (below). Nothing is synced until you do; signing in starts the first sync.
5. New installs start with **Dry run** on: check the log, then turn it off on the Settings tab.

## Sign in to Amazon

Folder-Amazon-Sync registers once as a device on your Amazon account and gets a fresh session before every run, so nothing expires or needs copying. (Browser cookies are no longer supported; `AP_SESSION_ID`, `AP_UBID_VALUE` and `AP_AT_VALUE` are ignored.)

1. On the dashboard, click **Sign in to Amazon**, then **Open Amazon sign-in**, and sign in (including the second factor).
2. Amazon ends on a "page not found" page at `https://www.amazon.<site>/ap/maplanding?...`. That is expected: copy the full address.
3. Paste it and click **Finish sign-in**.

Without the dashboard: `docker exec -it Folder-Amazon-Sync python3 /app/folder_sync.py amazon-login` (and `amazon-logout` to remove it).

The device shows up in your Amazon account as "<first name>'s Audible for iPhone". The sign-in is stored in `/data/amazon_device.json` and gives full access to your Amazon account, so keep the data folder private. It belongs to one Amazon site: to switch sites, click **Sign out of Amazon**, change **Amazon site** on the Settings tab, then sign in again. If the device is removed, runs stop with exit code 3 until you sign in again.

## What it does

- Uploads new files and files whose content changed. Files still being copied in (changed within `MIN_FILE_AGE_SECONDS`, default 120) wait for the next run.
- Recognises moved and renamed files by size and MD5 and keeps their existing Amazon copy (renamed if needed) instead of uploading twice.
- When Amazon rejects an upload as a duplicate of a file already there (for example from the phone app), that copy is adopted and never trashed.
- Skips hidden files and folders, symlinks, and NAS system folders (`@eaDir`, `#recycle`, `#snapshot`, `$RECYCLE.BIN`, `System Volume Information`, `lost+found`).
- File types: common photo formats (`.jpg`, `.png`, `.heic`, `.webp`, `.tif`, `.avif`, `.jxl` and more) plus about 30 camera RAW formats; videos (`.mp4`, `.mov`, `.mkv`, `.avi` and more) with `SYNC_TYPES=IMAGE,VIDEO`.
- Only writes to the photos folder for two-way sync, **Download from Amazon** and your choices on the Conflicts tab (below); otherwise nothing in it is changed. State is kept in `/data/state.json`, the log in `/data/folder-sync.log`.

**Albums:** `FOLDER_ALBUMS=top` makes one album per first-level subfolder (`2024/Beach/a.jpg` → `2024`), `full` one per folder path (`2024 / Beach`). Only albums Folder-Amazon-Sync created are changed. When a folder is deleted or renamed and deleted photos are deleted on Amazon too, its album is removed from Amazon Photos as well (it goes to the trash; a renamed folder gets a new album with the same photos). An album that also holds photos you added in Amazon Photos yourself is kept. Otherwise albums are never removed. `AP_ALBUM_NAME` adds every upload to one extra album. Files are stored in the Amazon root, or in `AP_PARENT_FOLDER`.

## Modes: one-way backup or two-way sync

Pick the mode at the top of the Settings tab. You can switch at any time: photos already synced stay synced, and each mode keeps its own settings for deleted photos, so switching back brings them back unchanged.

- **One-way backup** (default): your folder is the master. New and changed photos are uploaded to Amazon Photos; nothing is downloaded.
- **Two-way sync:** uploads work the same, and photos added on Amazon (for example by the Amazon Photos phone app) are also downloaded into your folder. **Download from Amazon** in the header does that once, in either mode.

In both modes, nothing in your folder is ever deleted or changed unless you choose that on the Conflicts tab.

### When a photo is deleted on one side only

Each mode has two settings for this, with these choices:

| | One-way backup (default) | Two-way sync (default) |
|---|---|---|
| **When you delete a photo in your folder** (still on Amazon) | **Keep it on Amazon**: a backup keeps everything you ever had | **Ask me** |
| | Delete it on Amazon too · Ask me | Keep it on Amazon (not downloaded again) · Delete it on Amazon too |
| **When a photo is deleted on Amazon** (still in your folder) | **Ask me** | **Ask me** |
| | Upload it again · Leave it deleted on Amazon | Upload it again · Leave it deleted on Amazon |

- **Delete it on Amazon too** moves it to the Amazon Photos trash (or only out of its albums, see **How to delete**), within the deletion safety limits below, and the album of a deleted folder goes too.
- **Ask me** for a photo deleted on Amazon: a photo in the Amazon trash may have been deleted on purpose, so it is listed on the Conflicts tab. A photo deleted for good (emptied from the trash) is uploaded again.
- **Upload it again** uploads it again whether it is in the Amazon trash or deleted for good, and puts it back into its albums.
- **Leave it**: nothing happens; the photo stays only in your folder, and runs don't check Amazon for it.
- Photos only removed from an album on Amazon are always left alone.

Checking for photos deleted on Amazon uses the saved Amazon library (below), so each run asks Amazon only what changed.

**Switching modes:** questions on the Conflicts tab that the new mode doesn't ask about follow its setting from then on. For example, photos deleted in your folder that two-way sync asked about are kept on Amazon in one-way backup, and are asked about again if you switch back. Questions about photos in the Amazon trash stay listed until you decide.

**Upgrading from 0.9.0 or earlier:** your settings are moved over so nothing changes. **When you delete files locally** becomes the folder rule of both modes (two-way sync keeps **Ask me** if it asked before). One-way backup gets **Leave it** for photos deleted on Amazon, or **Ask me** if **Upload again photos deleted on Amazon** was on. The old container variables `SYNC_MODE`, `TWO_WAY_CONFLICTS` and `REUPLOAD_MISSING` are still read when there are no dashboard settings (`DASHBOARD=false`).

### The Conflicts tab

The photos you're asked about are left as they are, and everything else keeps syncing. They are grouped by folder (with albums per subfolder, a folder is an album), biggest first, so even thousands of conflicts stay manageable:

- **Decide for all** photos of a group (for example everything deleted on Amazon) with one click, or pick one decision for a **whole folder** from its row. Open a folder to decide per photo (shown 100 at a time).
- A folder whose photos are all in conflict is marked, for example **"The whole folder was deleted here"**.
- **Search** by folder or file name; the "Decide for" buttons then apply to the photos shown. **Group by** switches between folders and top-level folders (the default follows albums per subfolder).

The choices are:

| Deleted in your folder, still on Amazon | Deleted on Amazon, still in your folder |
|-----------------------------------------|------------------------------------------|
| **Delete on Amazon** (moves it to the Amazon trash) | **Upload again** |
| **Restore into the folder** (downloads it back) | **Delete from the folder** (moved to the hidden `.folder-amazon-sync-trash` folder inside your photos folder; empty it yourself when sure) |
| **Keep on Amazon only** (and stop asking) | **Keep in the folder only** (never uploaded again, stop asking) |

Saving applies the decisions straight away (or with the next run if one is busy). A question also clears itself if the photo comes back on the side where it was missing, or is deleted on the other side too.

### Same photo, or really different?

Photos are compared by content (MD5 checksum), not by name or date:

- **Identical copies:** a photo deleted on Amazon that still has an identical copy there (for example the phone app's backup of it) is simply linked to that copy: nothing is asked or uploaded again. A photo deleted in your folder that still has an identical copy elsewhere in the folder is still asked about, with a note saying where the copy is.
- **Verify contents** (Run now) reads every photo in your folder and compares it with its Amazon copy, which catches what a normal run can't see: a file edited by a tool that kept its size and date, or an Amazon copy that was replaced or damaged. Nothing is changed by itself: differences are listed on the Conflicts tab with both pictures side by side, and you choose **Keep the folder's version** (uploaded; Amazon's becomes the previous version), **Keep Amazon's version** (downloaded; the folder's goes to the hidden `.folder-amazon-sync-trash` folder) or **Keep both as they are** (not asked again unless one changes). Verify reads the whole folder, so it takes a while for a big library; Pause and Stop work as usual.
- **Previews:** the Conflicts tab shows the pictures. Your folder's copy is shown straight away; Amazon's copy is fetched when it is needed (always for differences, on a click otherwise) and kept in `/data/previews`. HEIC photos are turned into a small picture by libheif (included in the image) so every browser shows them, and camera RAW files show the full-size JPEG preview the camera stored inside them; both are made once and kept in `/data/previews`. Files without any picture show "No preview".

### Photos moved to another album on Amazon (two-way sync)

With **Follow album moves made on Amazon** (`TWO_WAY_FOLLOW_ALBUMS`, on by default), a photo whose albums change on Amazon so that it ends up in exactly one album moves to that album's folder, the same folder a download into that album would use. Typical cases: phone photos that land on Amazon in no album and are sorted into "Hawaii 2025" later (the file moves from the phone's upload folder to `Hawaii 2025/`), or a photo moved from album 2026 to album 2025 (from `2026/` to `2025/`). Nothing is uploaded or downloaded for it.

- Left alone: a photo still in the album of its folder (another album was only added), a photo only taken out of its album, and a photo you moved or edited in your folder (your folder wins).
- A photo now in several albums is listed on the Conflicts tab with a **Move to …** choice per album, or **Keep it where it is**.
- **Albums that never decide a folder** (`TWO_WAY_IGNORE_ALBUMS`, e.g. `Favorites, Shared`) are ignored for this.
- Files are only moved, never overwritten (a taken name gets ` (amazon <id>)` added), and many moves at once are held back like deletions (`MAX_DELETE_COUNT`, `MAX_DELETE_FRACTION`).
- Changes are compared with what the album memberships were when the photo was last seen; turning the option on doesn't move photos that were already in albums.
- **Wait before downloading photos in no album** (`TWO_WAY_DOWNLOAD_WAIT_DAYS`, default 0): photos straight from the phone are downloaded only after that many days, so you can sort them into albums first and they land in the right folder at once.

### Downloads (two-way sync and Download from Amazon)

- Files keep their Amazon names and go into a folder named after their album: one of Folder-Amazon-Sync's folder albums → that folder; another album → a top-level folder with the album's name; no album → their Amazon Drive folder, else the top of the photos folder. A name that's taken gets ` (amazon <id>)` added; nothing is ever overwritten.
- Photos and videos follow **What to upload**, and the file filters apply. Each download is checked against Amazon's size and checksum, keeps the photo's date, and is recorded as synced, so it's never uploaded back. Copies of photos you already have (same content) are skipped.
- Photos you deleted in your folder are not downloaded again. The photos folder must be mapped read/write; with a read-only mapping the run says so once and carries on with the uploads.

### Re-upload missing

**Re-upload missing** in the header checks every photo still in your folder against Amazon once, in either mode, and reads your whole Amazon library to do it (photos emptied from the Amazon trash never show up as changes). It follows the mode's **When a photo is deleted on Amazon** setting, and acts as **Ask me** when that is **Leave it**.

### The Amazon library index

Two-way sync, Download from Amazon and the check for photos deleted on Amazon need the list of everything in your Amazon Photos library. The first run reads all of it and remembers it in `/data/amazon_index.json`; later runs ask Amazon only for what changed since the last read, and album contents are read again only when the album changed. Once every **Read the whole Amazon library every (days)** (`AMAZON_FULL_RESCAN_DAYS`, default 7; 0 reads everything every run) the whole library is read again, because a photo deleted from the Amazon trash for good does not show up as a change. **Read everything on the next run** on the Settings tab forces that, and the same place shows how much is remembered and when it was last read. If Amazon refuses the "what changed" question, the run reads everything instead and keeps doing so.

## Deletion safety

Photos are only deleted on Amazon when the active mode's **When you delete a photo in your folder** is **Delete it on Amazon too**, or when you choose **Delete on Amazon** on the Conflicts tab. They go to the **Amazon Photos trash** (restorable for a while), and the old version of a changed file goes there too. Because an unmounted share looks like "everything was deleted", there are safety limits:

| You deleted | Also needed |
|-------------|-------------|
| Up to 10 photos, or the last photo of a subfolder (others remain elsewhere) | Nothing |
| More than 10 photos, such as a whole subfolder | `MAX_DELETE_FRACTION` ≥ the share being deleted (default `0.2` = 20%), and `MAX_DELETE_COUNT` ≥ the number if over 50 |
| A whole subfolder, with albums per subfolder on | As above for the photos; its **album** is removed as well. Removing more than 10 albums at once (for example after switching between top-level and full-path albums) also needs `MAX_DELETE_FRACTION` ≥ the share of albums |
| Everything (the folder is empty, or every synced photo is gone) | `ALLOW_EMPTY_FOLDER=true`, and `MAX_DELETE_COUNT` ≥ the number if over 50 |

You don't need to calculate this. When deletions are held back, the run still uploads, ends with exit code 2, and the dashboard shows **"Deletions were held back"** with the exact setting and value, for example *"set MAX_DELETE_FRACTION to 0.75 or more for one run"*. Change it on the Settings tab, run once (**Sync now**), then set it back. No restart is needed. A **Dry run now** first shows what would go.

Deletions are also skipped while the photos folder is missing or any part of it can't be read, and with `DRY_RUN=true`. Filters (`SYNC_TYPES`, `SKIP_RAW`, `MAX_FILE_MB`, `EXCLUDE_PATTERNS`) only affect uploads and never delete anything.

## Dashboard

On port 8080: running version, current and last run, held-back deletions, Amazon storage, the Amazon sign-in (with a link to the devices signed in to your Amazon account), schedule, errors and log. It also runs the schedule: at start-up, every `SYNC_INTERVAL_HOURS`, and on demand. Keep it on your LAN.

- **Dashboard password:** set, change or remove it at the top of the Settings tab. Without a password the dashboard is **open**: anyone who can reach the port can change settings, start syncs and sign in to Amazon, and a warning banner says so. Changing or removing it asks for the current password and signs out every other browser. It is stored only as a salted hash in `/data/auth.json`. Forgot it? Delete `/data/auth.json` and restart the container: the dashboard is then open (or uses `DASHBOARD_PASSWORD`, if that is still set in the template).

- **Run now:** five buttons, each with a line saying what it does: **Sync now**, **Dry run** (shows what a sync would do, changes nothing), **Download from Amazon** (once), **Re-upload missing** and **Verify contents**. The header shows the mode (one-way backup or two-way sync) and whether a run is busy or queued.
- **Recent errors tab:** errors and warnings from the log, newest first. **Clear list** hides the ones shown; new ones appear as they happen, and the log is kept.
- **Log tab:** the last 300 lines as time, level and message (warnings and errors highlighted), with a divider where each run starts, following new lines as they come unless you scroll up to read (**Newest ↓** jumps back). **Clear log** empties the log and the Recent errors tab; nothing else is touched.
- **Progress, Pause and Stop:** while a run is busy the dashboard shows what it is doing: folders and files scanned so far and the folder it is in, the Amazon library read (done of total, with a bar), albums, uploads and downloads. **Pause** waits after the current step (an upload or download in flight finishes first) and **Resume** carries on. **Stop** ends the run at the next safe point; everything done so far is kept and the next run carries on from there. A run that does not stop within 5 minutes is ended forcibly. Stop also cancels a run that is only queued.
- **Settings tab:** every setting, grouped and explained, with the setting's variable name beside it. Changes are **saved as you make them** (switches and choices at once, typed values after a short pause or when you leave the field), after the sync itself has checked them; a value it rejects is marked and not saved. Changes apply from the next run; the schedule, health check and update check change at once.
- **Appearance tab:** 21 colour themes (each in light and dark), the Classic, Console, Cockpit and Editorial styles, corners, spacing, font (about 20 common fonts such as Arial, Verdana, Segoe UI, Georgia or Courier New, each shown in its own font; one that isn't installed on your device falls back to a similar one), shadows and page width. The look is saved for every browser; light or dark is per browser (also the ☾/☀ button in the header).

API, status fields and security details: [docs/dashboard.md](docs/dashboard.md).

## Versions and updates

The version shows in the dashboard header and the log. The dashboard checks GitHub every 12 hours and shows **"Update available"** when there is a newer release (turn off **Check for updates** on the Settings tab to stop this). Nothing updates automatically: use **apply update** on Unraid's Docker tab. Image tags: `latest` (used by the template), the exact version such as `0.3.0`, and `main`.

**Releasing (maintainers):** every change to `main` is a release with a higher version. Raise [`VERSION`](VERSION), add a `## [X.Y.Z] - date` section to [CHANGELOG.md](CHANGELOG.md), and add a `### X.Y.Z` summary to `<Changes>` in `unraid/my-Folder-Amazon-Sync.xml`. CI runs `scripts/release_check.py` and fails if any of that is missing. Merging publishes the image and the GitHub release `vX.Y.Z` with the changelog notes.

## Plain Docker

```bash
mkdir -p data && sudo chown 10001:10001 data && chmod 700 data
cp .env.example .env && chmod 600 .env   # edit it
docker run -d --name Folder-Amazon-Sync --restart unless-stopped --env-file .env \
  -p 8080:8080 -v ./data:/data -v /path/to/photos:/photos:ro \
  ghcr.io/rcodehub/folder-amazon-sync:latest
```

Then open `http://<host>:8080`, check the settings and sign in to Amazon. The variables in `.env` only fill the Settings tab on the first start. `RUN_ONCE=true` runs a single sync and exits (using the saved settings).

## Configuration

**Container (template):** Photos folder → `/photos`, Data folder → `/data`, Dashboard port `8080`, and an optional starting `DASHBOARD_PASSWORD` (copied in once; afterwards the password is managed on the dashboard). Everything else is on the dashboard's Settings tab.

**Settings tab:** saved in `/data/settings.json` and read again by every run. On the first start of 0.4.0 or later, the container variables you had are copied there once (new installs: dry run on, Amazon site from an existing sign-in or `com`); from then on the saved values count and the Settings tab lists any old variables that are now ignored, so you can delete them from the template.

| Section | Settings (variable names) |
|---------|---------------------------|
| Mode | One-way backup or two-way sync (`TWO_WAY_SYNC`) |
| One-way backup: deleted photos | Deleted in your folder; deleted on Amazon (`BACKUP_LOCAL_DELETE` keep/delete/ask, `BACKUP_AMAZON_DELETE` ask/reupload/leave) |
| Two-way sync: deleted and moved photos | The same for two-way sync, plus following album moves (`TWO_WAY_LOCAL_DELETE`, `TWO_WAY_AMAZON_DELETE`, `TWO_WAY_FOLLOW_ALBUMS`, `TWO_WAY_IGNORE_ALBUMS`, `TWO_WAY_DOWNLOAD_WAIT_DAYS`) |
| What and when | Dry run, hours between runs, what to upload (photos / videos), albums per subfolder and prefix, one album for everything, Amazon folder (`DRY_RUN`, `SYNC_INTERVAL_HOURS`, `SYNC_TYPES`, `FOLDER_ALBUMS`, `FOLDER_ALBUM_PREFIX`, `AP_ALBUM_NAME`, `AP_PARENT_FOLDER`) |
| Deletion safety | The three safety limits, trash or albums only, clean-up of photos kept on Amazon (`MAX_DELETE_COUNT`, `MAX_DELETE_FRACTION`, `ALLOW_EMPTY_FOLDER`, `AP_DELETE_MODE`, `PRUNE_MODE`, `PRUNE_MAX_COUNT`, `PRUNE_KEEP_RECENT_DAYS`; clean-up only applies when the mode keeps deleted photos on Amazon) |
| Files | Skip RAW, largest file, patterns to skip, wait for new files (`SKIP_RAW`, `MAX_FILE_MB`, `EXCLUDE_PATTERNS`, `MIN_FILE_AGE_SECONDS`) |
| Speed and limits | Parallel uploads, speed limit, upload hours and time zone, video storage limit, retries (`UPLOAD_WORKERS`, `MAX_UPLOAD_KBPS`, `TRANSFER_WINDOW`, `TRANSFER_TIMEZONE`, `VIDEO_USAGE_LIMIT_GB`, `AMAZON_MAX_RETRIES`) |
| Amazon | Amazon site, full Amazon read interval, browser identification (`AP_TLD`, `AMAZON_FULL_RESCAN_DAYS`, `AP_USER_AGENT`) |
| Integrations | Health check URL, update check, Prometheus metrics (`HEALTHCHECK_URL`, `VERSION_CHECK`, `METRICS`) |

**Only as container variables** (rarely needed): `DASHBOARD=false` (no dashboard: plain timer loop, which uses `/data/settings.json` if it exists and the container variables otherwise), `DASHBOARD_PORT`, `RUN_ONCE`, `AP_CONTENT_URL`, `SOURCE_DIR`, `STATE_DIR`, and the webhook trigger (`WEBHOOK_SECRET` of 32+ characters, then `POST /api/trigger` with `Authorization: Bearer <secret>`; `WEBHOOK_DEBOUNCE_SECONDS`, default 90). Any variable can also be read from a file with `<NAME>_FILE`.

**Exit codes:** 0 success · 1 errors (configuration, unreadable folder, failed uploads) · 2 deletions held back · 3 not signed in to Amazon · 4 stopped on the dashboard.

## Limitations

- Unofficial API (see the warning above); not yet tested against a real Amazon account by the maintainers. Start with a dry run.
- One folder and one Amazon account per container; run a second container for more.
- A file that was moved *and* edited counts as deleted plus new.
- The first run uploads everything; `TRANSFER_WINDOW`, `MAX_UPLOAD_KBPS` and `UPLOAD_WORKERS` help spread it out.

## License

MIT ([LICENSE](LICENSE)), as the original project. The bundled UI SDK web components in `src/static/` are Apache-2.0.
