# Folder-Amazon-Sync guide

The details behind the [README](../README.md). The dashboard's API, status fields and security model are in [dashboard.md](dashboard.md).

## Amazon sign-in

Signing in on the dashboard registers Folder-Amazon-Sync once as a device on your Amazon account ("<first name>'s Audible for iPhone"); before every run it gets a fresh session from that, so nothing expires. The sign-in is kept in `/data/amazon_device.json` and gives full access to your Amazon account: keep the Data folder private, and remove the device in your Amazon account if you stop using the app. To switch to another Amazon site (.com, .de …), sign out on the dashboard, change **Amazon site**, and sign in again. Without the dashboard: `docker exec -it Folder-Amazon-Sync python3 /app/folder_sync.py amazon-login`.

## Starting with an existing Amazon library

Folder-Amazon-Sync is tested most with an **empty Amazon Photos library**, and that is the recommended start. Matching a library that already holds photos, folders and albums has had little real-world testing, so there can be surprises. Nothing in your folder is deleted without your choice and nothing on Amazon is deleted in backup mode unless you choose it, so the risk is mostly a mess to tidy up rather than lost photos. But that mess can take a long time to undo:

- Photos already on Amazon are matched by content and not uploaded again. With **Keep my folders on Amazon** on, a matched photo at the top of Amazon Drive is **moved** into the folder that matches yours. Photos in folders of your own are left where they are.
- With **Make Amazon albums from my folders** on, an album of yours with the same name as a folder is used, and photos are added to it.
- **Two-way sync** downloads every photo that is only on Amazon into your folder, sorted by album. On a large library that can be a lot of files and disk space.

To start fresh: download anything you want to keep, then use **Delete everything on Amazon** with **Then empty the Amazon trash** (Settings). If you connect an existing library anyway:

1. Back it up first, or make sure you could rebuild it.
2. Start in **backup** mode, not two-way sync.
3. Turn **Keep my folders on Amazon** and **Make Amazon albums from my folders** off if Amazon's folders and albums must stay as they are.
4. Run a **Dry run** and read the Run summary (especially **To move into their Amazon folder** and the album lines) before the first real sync.

## What a sync does

- Uploads new files and files whose content changed. Files still being copied in (changed within **Wait for new files**, `MIN_FILE_AGE_SECONDS`, default 120) wait for the next run.
- Recognises moved and renamed files by size and MD5 and keeps their Amazon copy (renamed if needed) instead of uploading twice. A file that was moved *and* edited counts as deleted plus new.
- When Amazon rejects an upload as a duplicate of a file already there (for example from the phone app), that copy is adopted and never trashed.
- Skips hidden files and folders, symlinks, and NAS system folders (`@eaDir`, `#recycle`, `#snapshot`, `$RECYCLE.BIN`, `System Volume Information`, `lost+found`).
- File types: common photo formats (`.jpg`, `.png`, `.heic`, `.webp`, `.tif`, `.avif`, `.jxl` and more) and about 30 camera RAW formats; videos (`.mp4`, `.mov`, `.mkv`, `.avi` and more) with **What to upload** set to photos and videos (`SYNC_TYPES=IMAGE,VIDEO`).
- Writes to the photos folder only for two-way sync, **Download from Amazon**, album moves (two-way) and your choices on the Conflicts tab. State is kept in `/data/state.json`, the log in `/data/folder-sync.log`.

**Folders:** **Keep my folders on Amazon** (`MIRROR_FOLDERS`, on by default) puts every photo into an Amazon Drive folder with the same name and place as its folder (`2024/Beach/a.jpg` → Amazon folder `2024` › `Beach`), inside **Amazon folder** if that is set. Folders are made when first needed; a folder that already exists with that name is used. A photo you move to another folder here is moved on Amazon too, and photos uploaded flat by versions before 1.8.0 are moved into their folders by the next sync (the Run summary lists them; nothing is uploaded again). A photo that Folder-Amazon-Sync found already on Amazon in a folder of yours (an identical copy, for example from the desktop app) is left where it is. Identical copies in several folders are one photo on Amazon: it sits in the folder of one of them (each folder's album still shows it). When a folder is gone here, its Amazon folder goes to the Amazon trash once it is empty there (a folder still holding photos kept on Amazon, or files added there, stays), and its album loses the photos you moved to another folder; the album itself goes once it holds nothing that is kept on Amazon (right away when local deletions are applied to Amazon). Off: every photo goes into one folder, as before.

**Albums:** **Make Amazon albums from my folders** (`FOLDER_ALBUMS`, **One album per folder, sub-folders included** by default since 1.8.0): **One album per main folder** (`top`) makes one album for each folder directly in your photos folder, its sub-folders included (`2024/Beach/a.jpg` → `2024`); **One album per folder, sub-folders included** (`full`) makes one per folder path (`2024 › Beach`; Amazon allows no "/" in names). These are real Amazon Photos albums (what "Create album" from a folder does on the Amazon website); Amazon's Folders tab is separate. An album that already exists with exactly that name, for example one you made from the folder by hand, is used instead of making a second one: photos are added to it, but it is never renamed, emptied or deleted. Otherwise only albums Folder-Amazon-Sync created are changed. When a folder is deleted or renamed and deleted photos are deleted on Amazon too, its album goes to the Amazon trash as well (a renamed folder gets a new album with the same photos); an album that also holds photos you added on Amazon is kept. **One album for everything** (`AP_ALBUM_NAME`) adds every upload to one extra album.

## Modes and deleted photos

**One-way backup** (default): your folder is the master; nothing is downloaded. **Two-way sync:** photos added on Amazon (for example by the phone app) are also downloaded into your folder. You can switch at any time: photos already synced stay synced, and each mode keeps its own deletion settings.

| | One-way backup (default) | Two-way sync (default) |
|---|---|---|
| **When you delete a photo in your folder** (still on Amazon) | **Keep it on Amazon** | **Ask me** |
| | Delete it on Amazon too · Ask me | Keep it on Amazon (not downloaded again) · Delete it on Amazon too |
| **When a photo is deleted on Amazon** (still in your folder) | **Ask me** | **Ask me** |
| | Upload it again · Leave it deleted on Amazon | Upload it again · Leave it deleted on Amazon |

- **Delete it on Amazon too** moves it to the Amazon Photos trash (or only out of its albums with **How to delete** `album_only`), within the deletion safety limits below.
- **Ask me** for a photo deleted on Amazon: one in the Amazon trash may have been deleted on purpose, so it is listed on the Conflicts tab; one deleted for good (trash emptied) is uploaded again.
- **Upload it again** uploads it whether it is in the trash or gone, and puts it back into its albums. **Leave it**: nothing happens, and runs don't check Amazon for it.
- Photos only removed from an album on Amazon are always left alone.
- **Clean up kept photos** (`PRUNE_MODE`, only with **Keep it on Amazon**) can trash photos you deleted locally after a number of days or above a number of files.

After switching modes, questions the new mode doesn't ask follow its setting; questions about photos in the Amazon trash stay listed until you decide.

## The Conflicts tab

Questions are grouped by folder (an album, with albums per subfolder), biggest first. Decide for a whole group or folder at once, or open a folder to decide per photo (100 at a time). A folder whose photos are all in conflict is marked, for example **"The whole folder was deleted here"**. **Search** filters by folder or file name; **Group by** switches between folders and top-level folders.

| Deleted in your folder, still on Amazon | Deleted on Amazon, still in your folder |
|-----------------------------------------|------------------------------------------|
| **Delete on Amazon** (to the Amazon trash) | **Upload again** |
| **Restore into the folder** (downloads it back) | **Delete from the folder** (moved to the hidden `.folder-amazon-sync-trash` folder in your photos folder; empty it yourself) |
| **Keep on Amazon only** (stop asking) | **Keep in the folder only** (never uploaded again) |

Decisions apply straight away (or with the next run if one is busy). A question clears itself if the photo comes back on the side where it was missing, or is deleted on the other side too.

**Same photo or really different?** Photos are compared by content (MD5). A new photo in your folder that Amazon already has byte for byte (for example from the phone app) is linked to that copy instead of uploaded, and a dry run already lists it as "Already on Amazon". A photo deleted on Amazon that still has an identical copy there is linked to it instead of being asked about. **Verify contents** reads every photo and compares it with its Amazon copy; differences are listed with both pictures side by side: **Keep the folder's version** (uploaded), **Keep Amazon's version** (downloaded; the folder's goes to the hidden trash folder) or **Keep both as they are**.

**Previews:** your folder's copy is shown at once; Amazon's is fetched when needed and kept in `/data/previews`. HEIC is converted with libheif (in the image) so every browser shows it, and camera RAW files show the JPEG preview stored inside them.

## Albums from Amazon folders

Amazon keeps folders (the Folders tab, for example from the Amazon Photos desktop app or an earlier backup) apart from albums. **Albums from Amazon folders** (Run now) makes an album for every folder on Amazon that holds photos, named like the folder, which is what "Create album" from a folder does on the Amazon website, for all folders at once. **Preview** lists every album in the Run summary without changing anything; **Make albums** does it. An album that already has that name only gets the folder's missing photos added, folders with the same name share one album, and nothing is ever removed from an album. Run it again later to add new photos. It works on Amazon alone (your photos folder is not read); photos in the top of Amazon Drive and Folder-Amazon-Sync's own upload folder are left out, and videos only count when **What to upload** includes them. Albums that already have all their folder's photos are listed under "Albums already complete". For albums made from *your* folders instead, use **Make Amazon albums from my folders**.

A folder without an album? `docker exec Folder-Amazon-Sync python3 /app/folder_sync.py folder-info "(BIRTHDAY) 2023 - Manny's 18th"` shows what is directly in that folder on Amazon (photos, videos, subfolders, items in the trash), where it is, how many of its photos the Amazon library index knows, and whether an album with that name exists and how many of the folder's photos it holds. Only photos directly in a folder count for its album: photos in subfolders go to albums named like the subfolders. If the index is behind (for example photos moved between folders on Amazon), click **Read everything on the next run** (Settings) and run a sync first.

## Photos moved to another album on Amazon (two-way sync)

With **Follow album moves made on Amazon** (`TWO_WAY_FOLLOW_ALBUMS`, on by default), a photo whose albums change on Amazon so that it ends up in exactly one album moves to that album's folder. Typical cases: phone photos sorted into "Hawaii 2025" later (the file moves from the phone's upload folder to `Hawaii 2025/`), or a photo moved from album 2026 to album 2025. Nothing is uploaded or downloaded for it.

- Left alone: a photo still in its folder's album (another album was only added), a photo only taken out of its album, and a photo you moved or edited in your folder (your folder wins).
- A photo now in several albums is listed on the Conflicts tab with **Move to …** per album, or **Keep it where it is**.
- **Albums that never decide a folder** (`TWO_WAY_IGNORE_ALBUMS`, e.g. `Favorites, Shared`) are ignored for this.
- Files are only moved, never overwritten (a taken name gets ` (amazon <id>)` added), and many moves at once are held back like deletions.
- Turning the option on doesn't move photos already in albums; only later album changes count.
- **Wait before downloading photos in no album** (`TWO_WAY_DOWNLOAD_WAIT_DAYS`, default 0): photos straight from the phone are downloaded only after that many days, so you can sort them into albums first.

## Downloads

- Files keep their Amazon names and go into a folder named after their album: one of Folder-Amazon-Sync's folder albums → that folder; another album → a top-level folder with the album's name; no album → their Amazon Drive folder, else the top of the photos folder. Nothing is overwritten. When the name is taken by the same file (same checksum), the two are linked and nothing is downloaded. When it is taken by a *different* photo (for example the phone's original next to your edited copy, or two cameras' photos with the same number), **When Amazon has a different photo with a name your folder already uses** (`DOWNLOAD_SAME_NAME`) decides: **Ask me** (default; the pair is listed on the Conflicts tab with both pictures, under "Same name, different photo on Amazon": keep only your folder's photo, or download Amazon's as a copy), **Keep only my folder's photo**, or **Download it as a copy** (with ` (amazon <id>)` added to its name).
- **What to upload** and the file filters apply. Each download is checked against Amazon's size and checksum, keeps the photo's date and is recorded as synced, so it is never uploaded back. Copies of photos you already have are skipped, and photos you deleted in your folder are not downloaded again.
- The photos folder must be mapped read/write; with a read-only mapping the run says so once and carries on with uploads.

## Re-upload missing and the Amazon library index

**Re-upload missing** checks every photo still in your folder against Amazon once, in either mode, and follows the mode's **When a photo is deleted on Amazon** setting (acting as **Ask me** when that is **Leave it**).

Two-way sync, downloads and the check for photos deleted on Amazon need the list of everything in your Amazon library. The first run reads all of it into `/data/amazon_index.json`; later runs ask Amazon only what changed, and albums are read again only when they changed. Every **Read the whole Amazon library every (days)** (`AMAZON_FULL_RESCAN_DAYS`, default 7) the whole library is read again, because a photo emptied from the Amazon trash doesn't show up as a change. **Read everything on the next run** (Settings tab) forces that.

## Backup and restore

**Download backup** (Settings tab) saves one zip with the sync state, the Amazon library index, settings, conflicts and decisions, and the look. The dashboard password, the log and the preview cache are never in it; the Amazon sign-in only when **Include the Amazon sign-in** is on (the file then gives access to your Amazon account).

**Restore from a backup** checks the whole file first and refuses anything that isn't a backup of this app (or is from a newer version). It is refused while a run is busy, saves the current files in `/data/backups/before-restore-<time>.zip` (the newest 3 are kept), replaces them, and applies the settings at once. Your photos and Amazon Photos are not touched. The next run only scans your folder (unchanged files are recognised by size and date) and asks Amazon what changed.

**Moving to a new container:** start it, restore the backup, then sign in to Amazon (or include the sign-in in the backup). Signing in first would start a run from scratch. A backup of the whole `/data` folder (for example with Unraid's Appdata Backup plugin) works just as well.

## Delete everything on Amazon

**Settings → Delete everything on Amazon** moves every photo, video, album and folder on the Amazon Photos account to the Amazon trash, wherever it came from (the phone app, the desktop app, Folder-Amazon-Sync), including photos that are in no folder. Your photos folder is not touched. **Preview** lists what would go (each folder at the top of Amazon Drive, the number of loose files, every album) in the Run summary. **Delete everything…** asks you to type `DELETE EVERYTHING` (the server checks it too). It only ever moves things to the trash, never deletes them for good, so they can be restored from the Amazon trash on the website for a while. The deletion limits don't apply. With **Then start fresh from my folder** (on by default) the sync forgets what it knew afterwards, so the next sync uploads every photo in your folder again; if Amazon refuses those uploads as duplicates of photos in its trash, empty the Amazon trash first. **Then empty the Amazon trash** (off by default) does that as a last step: everything is then deleted for good. Photos that exist only on Amazon go too: use **Download from Amazon** first to keep them.

## Empty the Amazon trash

**Settings → Empty the Amazon trash** deletes everything in the Amazon Photos trash for good, which is what selecting it all in the Trash on the website and choosing **Permanently delete** does, but without the 5,000-at-a-time limit. It frees up the Amazon storage those items used, and nothing outside the trash is touched. **Preview** counts the files and folders in the trash. **Empty the trash…** asks you to type `EMPTY TRASH` (the server checks it too). Files go first, then folders, 50 at a time, and the trash is read again until it is empty; Amazon's list can lag a little, so if some are left the run says so and you can run it again a few minutes later. Items deleted this way can't be restored.

## Deletion safety

Photos are only deleted on Amazon when the mode's **When you delete a photo in your folder** is **Delete it on Amazon too**, or when you choose **Delete on Amazon** on the Conflicts tab. They go to the Amazon Photos trash, and the old version of a changed file goes there too. Because an unmounted share looks like "everything was deleted", there are limits:

| You deleted | Also needed |
|-------------|-------------|
| Up to 10 photos, or the last photo of a subfolder | Nothing |
| More than 10 photos, such as a whole subfolder | **Largest share deleted per run** (`MAX_DELETE_FRACTION`, default 0.2) ≥ the share deleted, and **Most deletions per run** (`MAX_DELETE_COUNT`, default 50) ≥ the number if over 50 |
| A whole subfolder with albums per subfolder | As above; its album goes too. More than 10 albums at once also needs `MAX_DELETE_FRACTION` ≥ the share of albums |
| Everything (the folder is empty, or every synced photo is gone) | **Allow deleting everything** (`ALLOW_EMPTY_FOLDER`), and `MAX_DELETE_COUNT` ≥ the number if over 50 |

When deletions are held back, the run still uploads, ends with exit code 2, and the dashboard shows **"Deletions were held back"** with the exact setting and value to change for one run. Deletions are also skipped while the photos folder is missing or partly unreadable, and in a dry run. Filters (**What to upload**, **Skip camera RAW files**, **Largest file**, **Skip these**) only affect uploads and never delete anything.

## Dashboard

- **Schedule:** nothing runs when the container starts (an update or a restart of Unraid starts nothing); the first sync is one **Sync every (hours)** later, or when you start one.
- **Run now:** **Sync now** and **Dry run** (changes nothing) up top; under **More actions**, **Download from Amazon** (once), **Re-upload missing**, **Verify contents** and **Albums from Amazon folders**, each with one line on what it does. The **Last run** counters show only until a Run summary exists, and the **Amazon storage** card appears once Amazon reports usage. When Amazon answers "busy" (HTTP 429 or 5xx, usually because of many requests in a short time) the whole run waits, longer each time (5 s, 10 s, 20 s … up to 5 minutes, or as long as Amazon asks), then goes on more slowly for a while; the status box says "Amazon is busy". After 20 minutes without a single normal answer the run stops, keeping everything done so far, and the next run carries on. A busy answer is never a sign-in problem (that is HTTP 401 or 403).

Click the version number next to the name to see **What's new**: the version history that came with your release (newest six first, the rest one click away). While a run works, the status box shows its steps (for runs that have them), a bar, the photo, folder or album being worked on, how long it has run, its speed and the time left, a **Live** dot that turns into "Waiting for Amazon" when Amazon is slow to answer, and the run's latest log lines. **Pause** waits after the current step, **Resume** carries on, **Stop** ends the run at the next safe point and keeps everything done so far (forcibly after 5 minutes).
- **Progress:** folders and files scanned, the Amazon library read, albums, uploads and downloads.
- **Run summary:** after every run, what it did (or, in a dry run, would do): a sentence, the folder scan, and an expandable list per kind of change with every photo (uploads, moves, downloads, deletions on Amazon, album changes, new conflicts, skipped, held back, errors, warnings). **Download full list (CSV)** has them all.
- **Recent errors** (with **Clear list**) and **Log** (last 300 lines with a divider per run; **Clear log**).
- **Settings:** every setting, grouped and explained, saved as you change it after the sync has checked it; changes apply from the next run, the schedule and update check at once.
- **Appearance:** 21 colour themes in light and dark, four styles (Classic, Console, Cockpit, Editorial), corners, spacing, about 20 fonts, shadows and page width.
- **Password:** set, change or remove it on the Settings tab; stored as a salted hash in `/data/auth.json`. Forgot it? Delete `/data/auth.json` and restart the container.

## Configuration reference

Settings live in `/data/settings.json` and are changed on the Settings tab; the variable names are shown beside each setting. On the very first start the container variables you have set are copied there once; afterwards the Settings tab lists any variables that are ignored.

| Section | Settings (variable names) |
|---------|---------------------------|
| Mode | `TWO_WAY_SYNC` |
| One-way backup | `BACKUP_LOCAL_DELETE` (keep/delete/ask), `BACKUP_AMAZON_DELETE` (ask/reupload/leave) |
| Two-way sync | `TWO_WAY_LOCAL_DELETE`, `TWO_WAY_AMAZON_DELETE`, `TWO_WAY_FOLLOW_ALBUMS`, `TWO_WAY_IGNORE_ALBUMS`, `TWO_WAY_DOWNLOAD_WAIT_DAYS`, `DOWNLOAD_SAME_NAME` (ask/skip/copy) |
| What and when | `DRY_RUN`, `SYNC_INTERVAL_HOURS`, `SYNC_TYPES`, `MIRROR_FOLDERS`, `FOLDER_ALBUMS`, `FOLDER_ALBUM_PREFIX`, `AP_ALBUM_NAME`, `AP_PARENT_FOLDER` |
| Deletion safety | `MAX_DELETE_COUNT`, `MAX_DELETE_FRACTION`, `ALLOW_EMPTY_FOLDER`, `AP_DELETE_MODE`, `PRUNE_MODE`, `PRUNE_MAX_COUNT`, `PRUNE_KEEP_RECENT_DAYS` |
| Files | `SKIP_RAW`, `MAX_FILE_MB`, `EXCLUDE_PATTERNS`, `MIN_FILE_AGE_SECONDS` |
| Speed and limits | `UPLOAD_WORKERS`, `MAX_UPLOAD_KBPS`, `TRANSFER_WINDOW`, `TRANSFER_TIMEZONE`, `VIDEO_USAGE_LIMIT_GB`, `AMAZON_MAX_RETRIES` |
| Amazon | `AP_TLD`, `AMAZON_FULL_RESCAN_DAYS`, `AP_USER_AGENT` |
| Integrations | `HEALTHCHECK_URL`, `VERSION_CHECK`, `METRICS` |

**Container variables only** (rarely needed): `DASHBOARD_PASSWORD` (starting password, copied in once), `DASHBOARD_ALLOWED_HOSTS` (extra names an open dashboard answers to, e.g. a reverse proxy), `DASHBOARD=false` (no dashboard: a plain timer loop), `DASHBOARD_PORT`, `RUN_ONCE=true` (one sync, then exit), `AP_CONTENT_URL`, `SOURCE_DIR`, `STATE_DIR`, and the webhook (`WEBHOOK_SECRET` of 32+ characters, then `POST /api/trigger` with `Authorization: Bearer <secret>`; `WEBHOOK_DEBOUNCE_SECONDS`, default 90). Any variable can be read from a file with `<NAME>_FILE`.

**Exit codes:** 0 success · 1 errors (configuration, unreadable folder, failed uploads) · 2 deletions held back · 3 not signed in to Amazon · 4 stopped on the dashboard.

## Versions and image tags

Nothing updates by itself: Unraid shows an available update (apply it on the **Docker** tab) and the dashboard says **Update available**. Image tags on `ghcr.io/rcodehub/folder-amazon-sync`: `latest` (what the Unraid template uses), each version such as `1.9.3`, and `main`. The same image is also on Docker Hub as `rcodehub/folder-amazon-sync` (each version and `latest`).

## Releasing (maintainers)

Every push to `main` is a release with a higher version: raise [`VERSION`](../VERSION), add a `## [X.Y.Z] - date` section to [CHANGELOG.md](../CHANGELOG.md), and add a `### X.Y.Z` summary to `<Changes>` in `unraid/my-Folder-Amazon-Sync.xml`. CI runs `scripts/release_check.py` (which also keeps the README an overview: at most 130 lines and 1,500 words, no version history), then publishes the image and the GitHub release. The image goes to `ghcr.io/rcodehub/folder-amazon-sync`. After every successful publish, the **Copy release to Docker Hub** workflow copies that same image to `docker.io/rcodehub/folder-amazon-sync` (the version and `latest`), if the repository secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` (a Docker Hub access token with Read & Write) are set; a Docker Hub problem never affects the release. **Run workflow** on the Actions tab copies the latest release (or a version you enter) by hand. The [Community Applications repository](https://github.com/rcodehub/Unraid-CA-Apps) picks up the template of each new release by itself within about 3 hours. New features get at most a short line in the README; their details go here.

**Vulnerability scan:** after the image is pushed, the publish workflow's **scan** job checks that exact image (by digest) with [Trivy](https://github.com/aquasecurity/trivy-action): fixable findings of medium severity and up are listed as a table on the run page and in the log, and uploaded to the repository's **Security → Code scanning** tab (category `trivy-image`). It only reports and never fails a publish. `aquasecurity/trivy-action` must be pinned to a full 40-character commit SHA, never a tag (its tags were rewritten to malware in March 2026); `tests/test_release.py` fails otherwise. Dependabot (`.github/dependabot.yml`, `github-actions`) proposes the new SHA when a release comes out: check that the commit is on trivy-action's `master` branch before merging.
