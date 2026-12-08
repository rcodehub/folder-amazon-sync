# Changes

folder-amazon-sync backs up a local folder to Amazon Photos. It is the folder-only edition of
[rcodehub/immich-amazon-sync](https://github.com/rcodehub/immich-amazon-sync), and its git
history goes back to the original
[vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync).

## Lineage

| Project | What it contributed |
|---------|---------------------|
| [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync) (MIT) | The Amazon Drive v1 approach, state file and Docker image |
| [airbone42/immich-amazon-sync](https://github.com/airbone42/immich-amazon-sync) | Amazon Photos albums, any marketplace (`AP_TLD`), device login, gzip reply fix, deletion brake and other safety checks, MD5 conflict adoption, hardened image |
| [alandtse/immich-amazon-sync](https://github.com/alandtse/immich-amazon-sync) | `accumulate` mode with pruning, Amazon's 25-item batch limit, gzip/deflate decoding |
| [rcodehub/immich-amazon-sync](https://github.com/rcodehub/immich-amazon-sync) | Destination folder, retries, upload window, bandwidth cap, video budget, parallel uploads, storage usage, web dashboard, webhook trigger, Unraid template, published image. Several ideas came from [thedavidweng/immich-amazon-sync](https://github.com/thedavidweng/immich-amazon-sync) (AGPL-3.0); no code was copied from it. |
| This repository | The folder edition described below |

## Changes compared to rcodehub/immich-amazon-sync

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

Amazon uploads and 409/MD5 conflict handling, combined album, destination folder, deletion brake, dry run, pruning, device login and cookies, retries, upload window, bandwidth cap, video budget, parallel uploads, storage usage, web dashboard, webhook trigger, metrics, secret redaction, non-root hardened image.

## Not verified yet

Tested with a simulated Amazon Photos and real files on disk (128 tests), and the image is
built in CI. It has not yet run against a real Amazon account. Start with `DRY_RUN=true`.
