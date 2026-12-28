# Changelog

All notable changes to Folder-Amazon-Sync, which backs up a folder of photos to Amazon Photos.
Every published release raises the version in `VERSION` and adds a section here; CI refuses to
publish otherwise (see "Releasing" in [docs/guide.md](docs/guide.md)). The same summary goes
into `<Changes>` in `unraid/my-Folder-Amazon-Sync.xml`, which Community Applications shows.

The oldest entries (0.1.0) describe how it started: as a folder-only spin-off of
[rcodehub/immich-amazon-sync](https://github.com/rcodehub/immich-amazon-sync), whose Amazon
Photos code goes back to [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync).

## [1.13.2] - 2026-12-28

### Added
- Settings, Integrations: "Extra names the dashboard answers to" (`DASHBOARD_ALLOWED_HOSTS`). Applies at once, no restart.

## [1.13.1] - 2026-12-28

### Fixed
- A dashboard without a password now answers to Tailscale names (`*.ts.net`), which only your own tailnet can resolve. They used to be refused with "Set a password, or add this name to DASHBOARD_ALLOWED_HOSTS".

## [1.13.0] - 2026-12-24

### Added
- Conflicts: a "Carry out saved decisions now" button (desktop) and "Carry out now" (phone). It runs only the decisions you already saved, straight away, with no sync of the library. It appears when decisions are saved and nothing is waiting to be saved, and it covers a save that had to wait because a run was busy.

## [1.12.3] - 2026-12-24

### Fixed
- A two-way sync no longer downloads photos that are in the Amazon trash. Moving a photo to the
  trash does not always show up in Amazon's "changed since" answer, so the library index kept it
  as available. The trash is now read whenever its size differs from the last run (one cheap count
  per run otherwise) and its photos are left out of the index.

## [1.12.2] - 2026-12-24

### Fixed
- A photo in the Amazon trash no longer ends the run with "sign-in expired". Amazon answers
  `403 Cannot move a node with status TRASH` when a photo is moved into its Amazon folder after it
  was trashed on Amazon; that was treated like a revoked sign-in and aborted the run. It is now a
  warning for that photo (it is left where it is and not tried again), and the run goes on.

## [1.12.1] - 2026-12-23

### Changed
- Phone view, Amazon sign-in: the steps now explain how to get the full address on a phone
  (browser menu, Share, Copy link), since phone browsers often show only the site name.

## [1.12.0] - 2026-12-23

### Added
- Phone view: sign in to Amazon (and sign out) without the full dashboard, the same steps as on
  the full dashboard.
- Phone view: "Clear list" for the errors, "Clear log" (asks first), a dry run mode switch next to
  the schedule (asks before turning it off), and What's new (the version history).
- Phone view: what the last run did, by category (uploaded, downloaded, errors, held back, …),
  each one a tap away from its file list.

## [1.11.0] - 2026-12-23

### Added
- Phone view: Conflicts. Decide about conflicts without the full dashboard: one decision for a
  whole kind of conflict or a whole folder, or photo by photo with pictures, then Save. It opens
  from the "Decide" button on the Status page or from More, and uses the same decisions as the
  Conflicts tab.

## [1.10.0] - 2026-12-23

### Added
- Phone view at `/m`: status at a glance, run actions with confirmations, progress with Pause and
  Stop, recent errors and the log, schedule and Amazon sign-in. Phones that open the dashboard are
  sent there automatically; tablets and computers keep the full dashboard. "Open the full
  dashboard" (phone) and "Phone view" (full dashboard) switch between them; the choice for the
  full dashboard is remembered in a cookie that "Phone view" clears.

## [1.9.7] - 2026-12-21

### Security
- Base image Alpine 3.25.1 (was 3.24.4), with every package upgraded at build time.
- The image no longer carries what Folder-Amazon-Sync never uses, so their vulnerabilities are
  gone too: the libraries behind Python modules the app doesn't import (SQLite, readline,
  ncurses, gdbm, bzip2, xz, libffi, mpdecimal, expat), libheif's AVIF decoder (dav1d; browsers
  show AVIF themselves, HEIC previews still work) and the package manager and build-time tools
  (apk-tools, musl-utils, scanelf, ssl_client). A test keeps that list in step with the app.

### Changed
- Dashboard components: @ui-sdk/web 0.1.0-beta.26 (was beta.23).
- Release workflows: every GitHub Action on its newest release, pinned by commit SHA. CI now
  checks the built image (dashboard health, HEIC previews) and compares a full vulnerability
  scan with the published image.

## [1.9.6] - 2026-12-21

### Added
- Every published image is scanned for known vulnerabilities (Trivy); the findings are shown
  on the release run and the repository's Security tab. Report only, nothing changes for
  installs.

## [1.9.5] - 2026-12-21

### Added
- Every release is also copied to Docker Hub (`docker.io/rcodehub/folder-amazon-sync`, the
  version and `latest`) right after it is published: the same image as on ghcr.io, not a
  rebuild. It runs separately, so a Docker Hub problem never affects a release. Nothing
  changes for installs.

## [1.9.4] - 2026-12-19

### Changed
- README rewritten around backing up folders and installing from Community Applications (the
  manual template download is gone); sign-in details and image tags moved to the guide.
- Unraid description: folders rebuilt on Amazon Drive with an album each, and the Data folder
  command right in the requirements.
- If the Data folder isn't writable, the container's log now says how to fix it
  (`chown 99:100 /mnt/user/appdata/folder-amazon-sync`).

## [1.9.3] - 2026-12-19

### Fixed
- A photo moved to another folder stayed in the album of its old folder when that folder was
  deleted here (unless local deletions were applied to Amazon straight away), so it showed up in
  both albums. The old folder's album now loses photos moved elsewhere, and goes to the Amazon
  trash once it holds nothing that is kept on Amazon (for example after the Conflicts tab
  decided to delete the rest). Photos are never trashed by this.
- **Keep my folders on Amazon:** an Amazon folder whose folder is gone here now goes to the
  Amazon trash once it is empty there. A folder that still holds anything stays.

## [1.9.2] - 2026-12-15

### Changed
- Release workflow tidy-up (the image stays on ghcr.io only). Nothing changes for installs.

## [1.9.1] - 2026-12-15

### Fixed
- When Amazon answered "busy" (HTTP 503 and the like, for example while the first sync after
  1.8 moved many photos into folders), each request retried after only 1, 2 and 4 seconds and
  the run went on at full speed, so many photos failed. Now the whole run waits, longer each
  time (5 s up to 5 minutes, or what Amazon's Retry-After asks), then goes on more slowly for
  a while. Folder moves and emptying the trash are retried too.
- After 20 minutes of only busy answers the run stops cleanly (everything done so far is
  kept) instead of going through every photo with errors; the next run carries on.

### Added
- The status box says "Amazon is busy (HTTP 503) · trying again in …" while a run waits.

## [1.9.0] - 2026-12-15

### Added
- **What's new:** click the version number next to the name for the version history, newest
  first, with the installed version marked. It comes from the changelog in the image, so it
  works without internet access.

### Docs
- New note: start with an empty Amazon Photos library if you can. Matching an existing library
  has had little real-world testing; the guide says what it changes and how to try it safely.

## [1.8.2] - 2026-12-15

### Fixed
- Albums for sub-folders failed with "HTTP 400 … is an invalid node name": Amazon refuses "/" in
  names. Sub-folder albums are now named like `2016 - Hawaii › Maui` (was `2016 - Hawaii / Maui`).
- A photo with identical copies in several folders is one photo on Amazon. Each copy tried to
  move it into its own folder, so every sync logged a failed move (HTTP 404). It now stays in
  the folder of one of its copies; its albums still include it for every folder.

## [1.8.1] - 2026-12-14

### Fixed
- Albums from your folders (and **Albums from Amazon folders**) could put photos into an album
  of the same name that was in the Amazon trash, for example after **Delete everything on
  Amazon**: Amazon's search can still list a trashed album as available for a while. Every
  album is now read on its own before it is used, and only available ones are; a new album is
  made otherwise. The next sync moves photos out of such albums into new ones on its own.
- Each sync logs how many folder albums it checked.

## [1.8.0] - 2026-12-14

### Added
- **Keep my folders on Amazon** (`MIRROR_FOLDERS`, on by default): every photo goes into an Amazon
  Drive folder that matches its folder (made when needed, an existing one is used). Photos
  uploaded flat before are moved into their folders by the next sync, without uploading them
  again; a photo moved to another folder here moves on Amazon too. Identical copies found in
  folders of your own are left where they are.

### Changed
- **Make Amazon albums from my folders** now starts at **One album per folder, sub-folders
  included** for new installs (it was off). An existing setting is kept.

## [1.7.0] - 2026-12-13

### Added
- **Empty the Amazon trash** (Settings): deletes everything in the Amazon Photos trash for good,
  without the website's 5,000-at-a-time limit. Preview counts it; the real one needs `EMPTY TRASH`
  typed. Live progress, 50 items per request, and the trash is read again until it is empty.
- **Delete everything on Amazon** can empty the trash as its last step (**Then empty the Amazon
  trash**, off by default), so a fresh start doesn't trip over duplicates in the trash.

## [1.6.0] - 2026-12-13

### Added
- A livelier status box while a run works: named steps (Delete everything on Amazon and
  Albums from Amazon folders), the photo, folder or album being worked on, time running, speed
  and time left, a **Live** dot that says "Waiting for Amazon" when Amazon is slow to answer,
  and the run's latest log lines.
- Uploads, downloads and Verify show the file they are on.

### Fixed
- **Delete everything on Amazon** only ever showed "Working…": the dashboard dropped its
  progress. It now counts albums, folders and files as they go to the trash, batch by batch
  (and Pause or Stop take effect between batches).

## [1.5.4] - 2026-12-12

### Changed
- Calmer dashboard: **Run now** has two main buttons (Sync now, Dry run), and the other
  actions sit in a compact **More actions** list with one line each.
- The **Last run** counters hide once a Run summary is shown (it has the same numbers); the
  summary's scan line now also says how many photos are tracked on Amazon.
- The **Amazon storage** card hides until Amazon reports usage. **Result** no longer shows
  "Exit code 0" or an unknown "Started by".
- **Sign in again** is a quiet button once signed in; the cards keep their own height.

### Fixed
- Help texts: **Dry run** mentions the Run summary, and **Hours between runs** says that
  nothing runs at start-up (the first sync comes that many hours after the container starts).

## [1.5.3] - 2026-12-12

### Changed

- "Albums per subfolder" is now **Make Amazon albums from my folders**, with clearer choices and
  an explanation with an example for each: **No albums**, **One album per main folder**
  (`2024/Beach/a.jpg` → "2024") and **One album per folder, sub-folders included**
  (→ "2024 / Beach"). The prefix setting says what it does. The variable is still `FOLDER_ALBUMS`
  and saved settings keep working.
- Starting **Delete everything on Amazon** (or its Preview) scrolls the page to the status and
  progress area at the top, so you can follow it.

## [1.5.2] - 2026-12-12

### Fixed

- **Delete everything on Amazon** left photos behind that are in no folder (the phone app keeps
  photos outside the Amazon Drive folders), because it only trashed albums and what is at the
  top of Amazon Drive. It now also finds every file Amazon still lists as available (searched in
  date ranges, so any number) and trashes it by ID, asking again a few times because Amazon's
  search can lag behind; anything still listed at the end is reported. **Preview** shows the
  total number of photos, videos and files on the account. Run it again to clear what was left.
- Developer docs: the scheduler section said the first sync starts with the container.

## [1.5.1] - 2026-12-12

### Changed

- Nothing runs when the container starts (an update, a restart, Unraid starting up). The first
  scheduled sync now comes one interval after the start instead of right away; Sync now, the
  other Run now actions, signing in to Amazon and webhooks still start runs when asked.

## [1.5.0] - 2026-12-12

### Added

- **Delete everything on Amazon** (Settings tab): moves every photo, video, album and folder on
  the Amazon Photos account to the Amazon trash, wherever it came from. **Preview** lists it all
  in the Run summary first; the real run needs `DELETE EVERYTHING` typed (checked by the server
  too). Only ever to the trash, never deleted for good; the deletion limits don't apply. With
  **Then start fresh from my folder** (default on) the sync state, conflicts and Amazon library
  index are reset afterwards, so the next sync uploads the whole folder again. Your photos folder
  is never touched. `POST /api/wipe-amazon`, run kind `wipe`.

## [1.4.2] - 2026-12-12

### Added

- `folder_sync.py folder-info "FOLDER NAME"` (with `docker exec`): what Amazon holds directly in
  that folder (photos, videos, subfolders, trashed items), its path, how many of its photos the
  Amazon library index knows, and whether an album with that name exists and holds them. It
  suggests folders with the same words when the name doesn't match. Read-only.
- Albums from Amazon folders lists albums that already have all their folder's photos under
  "Albums already complete" in the Run summary, instead of leaving them out.

## [1.4.1] - 2026-12-12

### Fixed

- **Albums from Amazon folders** failed at once with "Amazon rejected the request (HTTP 401) …
  No Auth Method Provided": it asked Amazon before starting the Amazon session that every other
  run starts first. It signs in like the other runs now (Preview too), and the last-run counters
  are filled in when it ends. The sign-in itself was fine.

## [1.4.0] - 2026-12-12

### Added

- **Albums from Amazon folders** (Run now): makes an album for every folder on Amazon (the
  Folders tab, for example from the Amazon Photos desktop app) that holds photos, named like the
  folder, which is what "Create album" from a folder does on the Amazon website, for all folders
  at once. **Preview** lists every album in the Run summary without changing anything; **Make
  albums** does it. An existing album with that name only gets the folder's missing photos;
  folders with the same name share one album; nothing is removed from albums. Works on Amazon
  alone. `POST /api/amazon-albums`, run kind `amazon_albums`.

### Changed

- The Run summary's headline counts album changes.

## [1.3.0] - 2026-12-12

### Changed

- **Albums per subfolder** uses an Amazon album that already has exactly the folder album's name
  (for example one made by hand with "Create album" from the folder on the Amazon website)
  instead of creating a second album with the same name. Photos of the folder are added to it;
  it is never renamed, emptied or deleted (like albums two-way sync downloads from). The Run
  summary lists it as "your existing album with this name". Before, such albums were left
  alone and a duplicate was made.
- The setting's description says that it makes real Amazon Photos albums, which Amazon keeps
  apart from its Folders tab.

## [1.2.2] - 2026-12-12

### Changed

- When a run starts, the previous Run summary shrinks to one line ("Previous run summary", with
  **Show**); the new summary replaces it when the run ends (or the old one opens again if the
  run left none).
- A dry run says so everywhere while it runs: an orange **Dry run** badge in the header, "Dry run
  in progress since …: nothing is changed" in the status line and a "Dry run" progress title.
  This now also covers syncs that are dry runs because the **Dry run** setting is on (they said
  "Sync running" before). While that setting is on, the header shows **Dry run mode** and the
  status line "Next dry run in …". `/api/status` has `dry_run_setting`, and `current_run.dry_run`
  includes the setting.

## [1.2.1] - 2026-12-12

### Changed

- README condensed to an overview again (87 lines): repeated backup notes, the guide's contents
  list, image tags and the release steps for maintainers moved or merged; the release steps are
  now at the end of `docs/guide.md`. Outdated lines fixed (check the Run summary after the first
  dry run; photos already on Amazon are not uploaded again).
- The release check keeps the README an overview: at most 130 lines and 1,500 words, and no
  version-history sections (those belong in CHANGELOG.md).

## [1.2.0] - 2026-12-12

### Added

- New photos that Amazon already has byte for byte (same size and checksum, for example from the
  phone app or an earlier backup) are linked to that copy **before** uploading, from the Amazon
  library index. A dry run now lists them under "Already on Amazon" instead of "New photos to
  upload", and a real run sends nothing for them. Only new files whose size matches a photo on
  Amazon are read to compare.
- **When Amazon has a different photo with a name your folder already uses**
  (`DOWNLOAD_SAME_NAME`, two-way sync and Download from Amazon): for example `IMG_3853.JPG` in
  your folder and a different `IMG_3853.JPG` on Amazon. **Ask me** (default) lists the pair on
  the Conflicts tab with both pictures, under "Same name, different photo on Amazon": keep only
  your folder's photo, or download Amazon's as a copy. **Keep only my folder's photo** never
  downloads it; **Download it as a copy** is the old behaviour (` (amazon <id>)` added to the
  name). Your folder's file keeps syncing as usual meanwhile.

### Changed

- The conflicts banner and the Dry run tile describe the newer question kinds and the Run summary.

## [1.1.0] - 2026-12-12

### Added

- **Run summary** on the Status tab after every run: a sentence saying what the run did (or, in
  a dry run, would do), the folder scan (files, to back up, still being copied in, filtered
  out), and one expandable list per kind of change with every photo: new and changed uploads,
  moved photos, downloads, photos linked to copies already on Amazon, album moves, re-uploads,
  deletions on Amazon, album changes, new conflicts, decisions applied, skipped photos,
  held-back deletions, errors and warnings. A message pops up when a run you watched ends.
  **Download full list (CSV)** has every line. Stored in `/data/run_report.json` (each list
  keeps up to 20,000 photos; the counts are exact); `GET /api/report` and `/api/report.csv`.

### Changed

- "Skipped" uploads and "name taken" downloads are logged as information instead of warnings;
  they are listed under Skipped in the summary.

## [1.0.1] - 2026-12-12

### Fixed

- A run no longer stops with "the sign-in expired" when Amazon refuses one item with
  `APP_ID_DOES_NOT_HAVE_ACCESS`. That answer means the album, folder or file belongs to another
  Amazon app (for example Alexa, a Fire TV, Kindle or a family vault), which Amazon doesn't let
  Amazon Photos open; the sign-in is fine. Such an album is skipped (and not asked for again
  until it changes), a Drive folder of that kind ends the folder path of a downloaded photo,
  and such a photo is skipped instead of being counted as a failed download.

## [1.0.0] - 2026-12-10

First stable release, prepared for Unraid Community Applications.

### Added

- **Backup and restore** (Settings tab): **Download backup** saves one zip with the sync state,
  the Amazon library index, settings, conflicts and decisions and the look; the Amazon sign-in
  only when **Include the Amazon sign-in** is on, never the dashboard password or the log.
  **Restore from a backup** checks the file first, is refused while a run is busy, keeps the
  current files in `/data/backups/before-restore-<time>.zip` (newest 3) and applies the settings
  at once, so a new container carries on without a long first run. A new container's sign-in
  card suggests restoring before signing in.
- An open dashboard (no password) only answers to an IP address or a local name (`tower`,
  `*.local`, `*.lan`, ...), which blocks DNS-rebinding attacks from web pages.
  `DASHBOARD_ALLOWED_HOSTS` adds names such as a reverse proxy's; with a password any name works.
- The Unraid template of each release is picked up by the Community Applications repository
  (rcodehub/Unraid-CA-Apps), which pulls it from the release by itself: no tokens needed.

### Changed

- README shortened to an overview with a clear "never expose it to the internet" warning; the
  details moved to `docs/guide.md`.
- The Amazon site defaults to amazon.com everywhere (some code paths still fell back to .de).
- The Unraid template has a new description, the publish date, minimum Unraid version, license
  and search terms.

### Removed

- The settings from before 0.9.1 (`SYNC_MODE`, `TWO_WAY_CONFLICTS`, `REUPLOAD_MISSING`) are no
  longer read or converted; use `BACKUP_*`/`TWO_WAY_*_DELETE`. Saved settings were converted
  by 0.9.1 already, so nothing changes for existing installs.
- Unused code: the old settings list in `/api/status` (`settings`), and leftover helpers.

## [0.9.7] - 2026-12-10

### Added

- **Two-way sync follows album moves made on Amazon** (`TWO_WAY_FOLLOW_ALBUMS`, on). A photo
  whose albums change on Amazon so that it ends up in exactly one album moves to that album's
  folder: phone photos sorted into an album later, or a photo moved from album 2026 to 2025.
  Photos still in their folder's album, only taken out of an album, or moved or edited in the
  folder are left alone; a photo put into several albums is asked about on the Conflicts tab
  ("Put into several albums on Amazon", with a Move choice per album). Files are only moved,
  never overwritten, and many moves at once are held back like deletions.
- **Albums that never decide a folder** (`TWO_WAY_IGNORE_ALBUMS`), e.g. Favorites.
- **Wait before downloading photos in no album** (`TWO_WAY_DOWNLOAD_WAIT_DAYS`, default 0), so
  phone photos can be sorted into albums first and land in the right folder at once.

### Fixed

- A run whose deletions were held back by the safety limits could still end with exit code 0
  when albums per subfolder were on.

## [0.9.6] - 2026-12-10

### Changed

- **Easier-to-read log.** Each line shows its time, its level (warnings and errors highlighted)
  and the message in the dashboard's font; tracebacks stay in a monospace font. A divider with
  the date and what was done ("Syncing", "Downloading", dry run …) marks where each run starts.
- **More fonts.** The Appearance tab's font is now a list of about 20 common fonts (Arial,
  Helvetica, Verdana, Tahoma, Trebuchet MS, Segoe UI, Calibri, Roboto, Open Sans, Inter,
  Georgia, Times New Roman, Palatino, Garamond, Courier New and more), each shown in its own font.

### Fixed

- The font choices no longer overflow under the Shadows setting (the last one was hidden).

## [0.9.5] - 2026-12-10

### Fixed

- **Conflicts tab:** choosing a decision for a whole folder sometimes opened the folder's photo
  list. Folders now open and close only with their title; the folder's decision sits beside it
  and leaves the folder as it was.

## [0.9.4] - 2026-12-10

### Added

- **Identical copies are recognised.** A photo deleted on Amazon that still has an identical
  copy there (same MD5 and size, for example the phone app's backup) is linked to that copy
  instead of being asked about or uploaded again; the copy is never trashed automatically. A
  photo deleted in your folder that still has an identical copy elsewhere in the folder is still
  asked about, with a note saying where the copy is.
- **Verify contents** (Run now): reads every synced photo in the folder and compares it with what
  was uploaded and with Amazon's copy. Differences (a file edited without a new size or date, an
  Amazon copy replaced or damaged) become a new kind of conflict, "Different in your folder and on
  Amazon", with **Keep the folder's version**, **Keep Amazon's version** or **Keep both as they
  are**. Nothing is uploaded or downloaded by itself. Progress shows photos and bytes read; Pause
  and Stop work.
- **Previews on the Conflicts tab**: the folder's picture next to each photo, Amazon's on a click
  (both side by side for differences). Amazon pictures are fetched once with the sync's own
  sign-in and cached in `/data/previews`.
- **HEIC and RAW previews in every browser.** HEIC photos are converted to a small picture by
  libheif's `heif-thumbnailer` (the image now includes it and its HEVC decoder); camera RAW files
  (CR2, NEF, ARW, DNG, RAF, ORF, RW2, CR3 and others) show the full-size JPEG preview the camera
  stored inside them. Converted once, then kept with the other previews.

## [0.9.3] - 2026-12-10

### Changed

- **Conflicts tab built for many conflicts.** Photos are grouped by folder (album), biggest
  first, with one decision per folder from its row, "Decide for all" buttons per group, and
  photo rows only drawn when you open a folder (100 at a time). A folder whose photos are all in
  conflict is marked ("The whole folder was deleted here" / "Every photo of this folder was
  deleted on Amazon"). Search by folder or file name (the bulk buttons then apply to what is
  shown), and group by folder or top-level folder. Tested with 1,200 conflicts.
- `conflicts.json` now also holds the number of tracked photos per folder (`folders`).

## [0.9.2] - 2026-12-10

### Changed

- **New look for the dashboard.** Larger text throughout, a header with a photo logo, the mode
  (One-way backup or Two-way sync) and a status light, and a **Run now** panel with a card per
  action saying what it does: Sync now, Dry run, Download from Amazon and Re-upload missing.
  Rounded corners and soft shadows are the new default look (Appearance tab still changes it;
  a look you saved before is kept).
- **Settings save themselves.** Switches, choices and the mode are saved as soon as you change
  them, typed values after a short pause or when you leave the field. There is no Save button
  any more; a line at the top says whether everything is saved, and a value the sync rejects is
  marked and not saved.
- The webhook settings are no longer on the Settings tab. The webhook still works for anyone who
  sets `WEBHOOK_SECRET` as a container variable; a secret saved on the dashboard before is dropped.

### Added

- **Ten more colour themes** on the Appearance tab, each in light and dark: Ocean, Sunset,
  Lavender, Mocha, Retro, Slate, Sand, Aurora (glass), Cherry and Amber night (21 in all).
- **Clear list** on the Recent errors tab: hides the errors shown now; new ones appear as they
  happen, and the log itself is kept.

## [0.9.1] - 2026-12-10

### Changed

- **Two modes with their own rules for deleted photos.** The Settings tab starts with the mode,
  **One-way backup** or **Two-way sync**, each explained. Each mode has two settings: **When you
  delete a photo in your folder** (Keep it on Amazon · Delete it on Amazon too · Ask me) and **When a
  photo is deleted on Amazon but is still in your folder** (Ask me · Upload it again · Leave it). Only
  the chosen mode's settings are shown, with an explanation of the option that is picked; the other
  mode's are kept for when you switch back. Defaults: one-way backup keeps local deletions on Amazon
  and asks about photos deleted on Amazon; two-way sync asks about both.
- **Ask me** about a photo deleted on Amazon now means: in the Amazon trash, listed on the Conflicts
  tab; deleted for good, uploaded again (two-way sync used to list those too).
- Switching modes is safe: questions the new mode doesn't ask about follow its setting, questions
  about photos in the Amazon trash stay until you decide, and clean-up (`PRUNE_MODE`) is ignored
  instead of being an error when the mode doesn't keep deleted photos.
- Settings `SYNC_MODE`, `TWO_WAY_CONFLICTS` and `REUPLOAD_MISSING` are replaced by
  `BACKUP_LOCAL_DELETE`, `BACKUP_AMAZON_DELETE`, `TWO_WAY_LOCAL_DELETE` and `TWO_WAY_AMAZON_DELETE`.
  Saved settings are moved over at start-up so nothing changes for existing setups; without
  dashboard settings the old container variables still work. The section "Deleting from Amazon"
  is now "Deletion safety".
- The Settings tab opens with the settings; the dashboard password and the Amazon library panel
  follow them.

### Added

- **Clear log** button on the Log tab (asks first). It empties `folder-sync.log`, deletes its
  older copies and empties the Recent errors tab; settings, sync state and conflicts are not
  touched.

### Changed

- The Log tab follows new lines: it opens at the newest line, stays there as lines arrive and
  after the log is cleared, and leaves you alone while you scroll up to read; a **Newest ↓**
  button jumps back.

## [0.9.0] - 2026-12-10

### Added

- **Re-upload missing** (header button) and **Upload again photos deleted on Amazon**
  (`REUPLOAD_MISSING`, Settings tab, off by default), with two-way sync on or off. Photos still
  in the folder whose Amazon copy is gone for good are uploaded again and go back into their
  albums. Photos in the Amazon trash may have been deleted on purpose, so they are listed on
  the Conflicts tab instead (Upload again, Delete from the folder, Keep in the folder only).
  Photos only removed from an album are left alone. The button also reads the whole Amazon
  library, because photos emptied from the Amazon trash never show up as changes.

### Changed

- The README said that with "The folder wins" photos deleted on Amazon are uploaded again.
  That only happened when Amazon reported them missing while albums were updated; Re-upload
  missing is the way to do it now, and the README says so.

## [0.8.0] - 2026-12-10

### Added

- **Progress for every long step.** The dashboard shows the folder scan (folders and files so
  far and the folder it is in), the Amazon library read (done of total, with a bar), album
  reads, the check of photos missing on one side, and uploads and downloads as before. A big
  library no longer looks frozen.
- **Pause, Resume and Stop** for every run (sync, dry run, download, conflict decisions).
  Pause waits after the current step; Stop ends the run at the next safe point, keeps
  everything done so far (exit code 4, "Stopped on the dashboard") and the next run carries on.
  A run that has not stopped after 5 minutes is ended forcibly. Stop also cancels a queued run.
- **Amazon library index.** The Amazon library is remembered in `/data/amazon_index.json`;
  later runs ask Amazon only for what changed since the last read, and albums are read again
  only when they changed. A full read happens every `AMAZON_FULL_RESCAN_DAYS` (new setting,
  default 7, 0 = every run) or after **Read everything on the next run** on the Settings tab,
  which also shows how much is remembered. If Amazon refuses the "what changed" query, runs
  read everything as before.

## [0.7.1] - 2026-12-10

### Fixed

- **Downloads from Amazon failed with "download link answered HTTP 302".** Amazon's download
  link redirects once more, to the server that holds the file, and that second redirect was
  refused. Redirects are now followed the way a browser does, up to 5 hops: https only, and
  the Amazon session cookies go only to the Amazon site itself (amazon.<tld>), never to any
  other host. Failed photos were not marked as done, so the next run downloads them.
  Error messages now name the host that answered.

## [0.7.0] - 2026-12-09

### Added

- **Two-way sync** (`TWO_WAY_SYNC`, Settings tab): every run also downloads photos and videos
  that are on Amazon but were never in the folder, straight into the photos folder with their
  Amazon names, in a folder named after their album (else their Amazon Drive folder, else the
  top). Downloads are checked against Amazon's size and MD5, keep the photo's date, get
  share-friendly permissions (0664/0775), never overwrite (a taken name gets
  ` (amazon <id>)`), skip content the folder already has, respect What to upload and the file
  filters, the upload hours and free disk space (1 GiB kept), and are recorded as synced so they
  are never uploaded back. Files deleted locally are not downloaded again. The signed download
  link is fetched without the Amazon session cookies. Large libraries are listed in
  date windows past Amazon's 9,999-item paging limit.
- **Download from Amazon** button: a one-off download run (`FORCE_DOWNLOAD_ONLY`), whether or not
  two-way sync is on, with its own progress ("Downloading 12 of 40 from Amazon") and a
  Downloaded count in the stats row.
- **Conflicts tab.** With two-way sync, a photo deleted on only one side is not acted on: it is
  listed with the choices Delete on Amazon / Restore into the folder / Keep on Amazon only, or
  Upload again / Delete from the folder (moved to `.folder-amazon-sync-trash`) / Keep in the
  folder only, per photo or for a selection. The sync carries on meanwhile; a notice shows how
  many are open. Saved decisions are applied right away by a short run (`FORCE_RESOLVE_ONLY`) or
  by the next run. Setting **When a photo is deleted on only one side**
  (`TWO_WAY_CONFLICTS`): Ask me (default) or The folder wins (the previous rules).
- When a downloaded folder comes from one of your own Amazon albums, albums per subfolder use
  that album instead of creating a second one with the same name (it is never renamed or
  trashed by Folder-Amazon-Sync).

### Changed

- The Unraid template maps the photos folder **read/write** (needed for two-way sync and
  downloads). Existing containers keep their mapping until you change the Access Mode.

## [0.6.1] - 2026-12-09

### Fixed

- **"Dry run now" ran a real sync when the Dry run setting was off.** Since 0.4.0 the saved
  settings override container variables, including the `DRY_RUN=true` the button passed to
  the run. The button now also sets `FORCE_DRY_RUN`, which no setting overrides, so it is
  always a dry run. An end-to-end test runs the real sync with Dry run saved as off.

## [0.6.0] - 2026-12-09

### Added

- **Albums of deleted folders are removed in mirror mode.** With albums per subfolder on, when
  a folder is gone its album is moved to the Amazon Photos trash too (a renamed folder: the
  photos move to the new album and the old album goes). Only albums Folder-Amazon-Sync
  created; an album that also holds photos added in Amazon Photos by hand is kept. The
  album's remaining photos are taken out first and the album is trashed without recursion,
  so this step never trashes a photo. Nothing happens in keep mode, in a dry run (it logs
  what it would do), or while deletions are held back. More than 10 albums at once count
  against `MAX_DELETE_COUNT` / `MAX_DELETE_FRACTION` like files.

## [0.5.0] - 2026-12-09

### Added

- **Dashboard password on the dashboard.** A panel at the top of the Settings tab sets,
  changes or removes it. It is stored only as a salted PBKDF2-SHA256 hash in
  `/data/auth.json` (mode 0600). Changing or removing it asks for the current password
  (wrong attempts count toward the login lockout) and ends every session; the browser that
  made the change stays signed in. Forgot it: delete `/data/auth.json` and restart.

### Changed

- **No password = open dashboard** (like AutoExtract), instead of read-only: anyone who can
  reach the port can change settings, sync and sign in to Amazon. A warning banner with a
  "Set a password" button shows while no password is set. Actions still need the page's CSRF
  token and a same-site request.
- `DASHBOARD_PASSWORD` is an optional starting password: copied (hashed) into `auth.json`
  while that file does not exist, then ignored. The template no longer requires it.

## [0.4.0] - 2026-12-09

### Added

- **Settings tab.** Every setting is on the dashboard, grouped (What and when, Deleting from
  Amazon, Files, Speed and limits, Amazon, Integrations), explained, and shown with its
  variable name. Saved in `/data/settings.json` (mode 0600), which every run reads again, so
  changes apply from the next run without restarting the container; the schedule, webhook
  secret and delay, health check URL, metrics and update check change at once. Before saving,
  the values go through the sync's own configuration check (`folder_sync.py check-config`),
  so a value that would break a run is refused with the reason next to the field. Secrets
  are never sent to the browser (only "set" / "not set"); the webhook secret can be generated.
- **Appearance tab** with the same options as AutoExtract, AutoCompress and AutoDate: 11 colour
  themes in light and dark, the Classic, Console, Cockpit and Editorial styles, corners,
  spacing, font, shadows and page width. Saved for every browser (`/data/ui.json`, also used by
  the login page); light/dark is per browser, also from a ☾/☀ button in the header.
- Link to the devices signed in to your Amazon account, in the sign-in card.

### Changed

- **The Unraid template only has the photos folder, data folder, port and dashboard password.**
  On the first start, the container variables are copied into the settings file once; after
  that they are ignored and the Settings tab lists any that differ, so they can be removed.
  New installs start with a dry run; the Amazon site comes from an existing sign-in, else `com`.
- The console sign-in (`amazon-login`) uses the Amazon site saved on the dashboard.
- Exit code 3 on the dashboard now reads "Amazon sign-in missing or no longer accepted".

### Fixed

- After signing in to Amazon, the Result card kept showing the "not signed in" failure of the
  run at container start until the next scheduled run (6 hours later). Signing in now starts a
  sync right away, and until it ends the card says that the failed run was before the sign-in.

## [0.3.1] - 2026-12-09

### Changed

- README checked against the code and shortened by about half. Corrections: an existing
  Amazon copy is adopted when Amazon reports the upload as a duplicate (it is not searched
  for beforehand); the health check is never called for dry runs; about 30 camera RAW
  formats are recognised, not just the ones that were listed.

## [0.3.0] - 2026-12-09

### Changed

- **Official name: Folder-Amazon-Sync**, used in the dashboard, log, docs and Unraid template.
  The Unraid template is now `unraid/my-Folder-Amazon-Sync.xml` (container name
  `Folder-Amazon-Sync`). The image path stays lowercase (`ghcr.io/rcodehub/folder-amazon-sync`),
  because image names must be lowercase.
- **Amazon sign-in is device login only.** The cookie method is removed: `AP_SESSION_ID`,
  `AP_UBID_VALUE`, `AP_AT_VALUE` (and their `_FILE` and `_KEY` variants) are ignored. Without a
  device login a run stops with exit code 3 and the message "Not signed in to Amazon yet".
  Supported sites: amazon.com, .ca, .co.uk, .de, .fr, .it, .es.
- The Unraid template now uses the `:latest` tag, explains every setting, shows the deletion
  settings next to `SYNC_MODE`, offers `AP_TLD` as a list of the supported sites, and requires
  a dashboard password (needed for "Sign in to Amazon"). Rarely used settings left the
  template but still work as extra variables: `PRUNE_MODE`, `PRUNE_MAX_COUNT`,
  `PRUNE_KEEP_RECENT_DAYS`, `AMAZON_MAX_RETRIES`, `WEBHOOK_DEBOUNCE_SECONDS`, `DASHBOARD`.
- Folder albums: when photos have already been deleted from Amazon, taking them out of their
  album no longer counts against the deletion limits a second time.

### Added

- **Version number and update check.** The dashboard header shows the running version and,
  when a newer GitHub release exists, an "Update available" link. The check runs every 12 hours
  and only reads the latest release; `VERSION_CHECK=false` turns it off.
- **`ALLOW_EMPTY_FOLDER=true`** lets a run delete the last photos when the folder (or
  everything synced) is now empty. `MAX_DELETE_FRACTION=1` still works for this too.
- **Plain hints when deletions are held back.** The log and the dashboard ("Deletions were
  held back") name the setting to change and the value needed, for example
  "set MAX_DELETE_COUNT to 60 or more for one run".
- **"Sign in to Amazon" on the dashboard** (device login, then a fresh Amazon session before
  every run), with "Sign out of Amazon" to remove it.
- Releases: `VERSION` file, `scripts/release_check.py`, and a publish workflow that tags the
  image with the version, `latest` and `main`, and creates a GitHub release `vX.Y.Z` with the
  notes from this file. CI fails when a pull request does not raise the version, lacks a
  changelog section, or the Unraid template is misnamed or lacks the release summary.
- App icon for Unraid (`unraid/icon.png`).

### Fixed

- Deleting one photo from a small library (10 files or fewer) no longer trips
  `MAX_DELETE_FRACTION`; that limit only applies to more than 10 deletions, or when everything
  would go.

## [0.1.0] - 2026-12-07

First release, as the folder-only edition of rcodehub/immich-amazon-sync. Compared to that project:

### Removed (everything Immich)

- The Immich connection: URL, API key, album and library listing, tags, archive filter, Immich version check.
- Immich-only features: whole-library mode, album mirroring of Immich albums, favorites, Apple Live Photo pairs (`livePhotoVideoId`), reading originals through `DIRECT_ROOTS` (the source is local now anyway).
- The German Immich + Echo Show guide.

### New

- **Folder source** (`SOURCE_DIR`, default `/photos`), scanned on every run. Symlinks are not followed; hidden files and NAS system folders are ignored. Files are uploaded straight from the folder without a temporary copy.
- **Change detection**: a file whose size or modification time changed is hashed; only different content is uploaded again. The previous Amazon copy is kept under a `#replaced-…` key, so `accumulate` keeps it and `mirror` trashes it.
- **Move and rename detection**: a new path whose size and MD5 match a tracked file that disappeared takes over its Amazon copy (renamed on Amazon if the file name changed), so reorganising folders does not re-upload or delete anything.
- **Files still being written** are left for a later run (`MIN_FILE_AGE_SECONDS`, default 120).
- **Filters** by file extension (images by default, videos with `SYNC_TYPES`), `SKIP_RAW`, `MAX_FILE_MB` (default 2048) and `EXCLUDE_PATTERNS`. As before, filters never delete.
- **Folder albums** (`FOLDER_ALBUMS=top|full`, `FOLDER_ALBUM_PREFIX`): one Amazon album per subfolder, using the same ownership rules as the old album mirroring.
- **`AP_ALBUM_NAME` is optional.**
- **Default `SYNC_MODE=accumulate`**: files deleted locally stay on Amazon unless you choose `mirror`.
- **Safety for a folder source**: a missing `SOURCE_DIR` stops the run before Amazon is contacted; an unreadable folder, a file with an invalid name or an empty folder while files are tracked blocks every deletion; `STATE_DIR` may not be inside `SOURCE_DIR`.
- **New state format** (`state.json` version 1) keyed by relative path, with size, modification time and MD5 per file. State files from immich-amazon-sync are not compatible.
- Dashboard, Unraid template, image name (`ghcr.io/rcodehub/folder-amazon-sync`), log file (`folder-sync.log`) and metric names (`folder_sync_*`) renamed.

### Unchanged (shared with immich-amazon-sync)

Amazon uploads and 409/MD5 conflict handling, combined album, destination folder, deletion brake, dry run, pruning, device login, retries, upload window, bandwidth cap, video budget, parallel uploads, storage usage, web dashboard, webhook trigger, metrics, secret redaction, non-root hardened image.

## Lineage

| Project | What it contributed |
|---------|---------------------|
| [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync) (MIT) | The Amazon Drive v1 approach, state file and Docker image |
| [airbone42/immich-amazon-sync](https://github.com/airbone42/immich-amazon-sync) | Amazon Photos albums, any marketplace (`AP_TLD`), device login, gzip reply fix, deletion brake and other safety checks, MD5 conflict adoption, hardened image |
| [alandtse/immich-amazon-sync](https://github.com/alandtse/immich-amazon-sync) | `accumulate` mode with pruning, Amazon's 25-item batch limit, gzip/deflate decoding |
| [rcodehub/immich-amazon-sync](https://github.com/rcodehub/immich-amazon-sync) | Destination folder, retries, upload window, bandwidth cap, video budget, parallel uploads, storage usage, web dashboard, webhook trigger, Unraid template, published image. Several ideas came from [thedavidweng/immich-amazon-sync](https://github.com/thedavidweng/immich-amazon-sync) (AGPL-3.0); no code was copied from it. |
| This repository | The folder edition described below |
