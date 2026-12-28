# Folder-Amazon-Sync dashboard: process model, API and status file

## Process model

```
entrypoint.sh
 ├─ RUN_ONCE=true    → exec python3 /app/folder_sync.py           (one run, no dashboard)
 ├─ DASHBOARD=false  → shell loop: run, sleep SYNC_INTERVAL_HOURS (unchanged behaviour)
 └─ default          → exec python3 /app/dashboard.py             (PID 1)
                         ├─ HTTP thread pool (ThreadingHTTPServer) on DASHBOARD_PORT
                         └─ scheduler thread → subprocess: python3 /app/folder_sync.py
```

- Nothing runs when the container starts: the first scheduled sync is `SYNC_INTERVAL_HOURS`
  after the start (since 1.5.1), then every `SYNC_INTERVAL_HOURS` after the end of the last
  real (non-dry) run. A dry run does not move the schedule.
- Only one sync runs at a time. **Sync now** / **Dry run now** are refused (409) while a
  sync is running or queued.
- Webhook calls are coalesced: the sync starts `WEBHOOK_DEBOUNCE_SECONDS` (default 90)
  after the last call of a burst, but no later than 10 minutes after its first call.
  Calls that arrive during a sync queue exactly one more run after it.
- The sync's output is passed through to the container log (`docker logs`).
- `SIGTERM`/`SIGINT` (e.g. `docker stop`): no new runs start, a running sync gets
  `SIGTERM` and 8 seconds to exit (then `SIGKILL`), and the server shuts down. State
  writes in the sync are atomic, so stopping mid-run is safe.
- `DASHBOARD_PASSWORD` and `WEBHOOK_SECRET` are removed from the sync's environment.

## Endpoints

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| GET | `/healthz` | none | `200 ok` while the server is alive (Docker `HEALTHCHECK`) |
| GET | `/` | login | Dashboard page |
| GET/POST | `/login` | none | Login form (only when a password is set) |
| POST | `/logout` | login + CSRF | End the session |
| GET | `/api/status` | login | JSON status (below). `?log=1&lines=N` adds the last N (≤1000) log lines |
| POST | `/api/amazon-login/start` | login + CSRF | Starts an Amazon device login: returns `{"url", "marketplace", "expires_in"}`. The PKCE verifier and device serial stay in the server's memory (15 minutes) and never reach the browser |
| POST | `/api/amazon-login/finish` | login + CSRF | `{"address": "<maplanding URL>"}`: registers the device, checks Amazon Photos, saves `amazon_device.json`. `200 {"device_name", "notes"}`, `400` bad address / not started / expired, `502` Amazon refused (a new start is needed) |
| POST | `/api/amazon-login/remove` | login + CSRF | Removes the device from the Amazon account and deletes `amazon_device.json` |
| POST | `/api/sync` | login + CSRF | Start a sync now; JSON or form body `{"dry_run": true}` for a dry run. `202` queued, `409` busy, `403` bad CSRF |
| POST | `/api/download` | login + CSRF | Start a one-off download from Amazon now (the "Download from Amazon" button; trigger `download button`). No body needed. `202 {"status":"queued"}`, `409` busy, `403` bad CSRF |
| POST | `/api/verify` | login + CSRF | Start a sync now that also verifies contents (`FORCE_VERIFY=true`, trigger `verify button`, a full Amazon read; hashes every synced photo still in the folder; progress kind `verify` with `done`/`total`/`bytes`/`total_bytes`). Mismatches become `different` conflicts. `202`, `409` busy |
| GET | `/api/preview?id=<conflict id>&side=local\|amazon` | login | A picture for the Conflicts tab. `local`: the file named by that conflict, only inside `SOURCE_DIR` (real path checked, symlinks out refused), up to 40 MB, only when its first bytes are JPEG/PNG/GIF/WebP/AVIF/HEIC. `amazon`: fetched once by `folder_sync.py preview DIR NODE` (Amazon's scaled-down `viewBox=800` version, else the file up to 30 MB) into `STATE_DIR/previews` (≤ 600 files; "no preview" answers are retried after 6 h). HEIC (local or from Amazon) is converted with `heif-thumbnailer -s 800` (PNG); anything else that is not a browser picture (camera RAW) shows the largest baseline/progressive JPEG found inside it (up to 150 MB read). Conversions are cached as `previews/local-<hash>.img` / `<node>.img`. `404` when there is none |
| POST | `/api/errors/clear` | login + CSRF | Clear list on Recent errors: saves the time of the newest error line in `STATE_DIR/errors_cleared.json` (lines up to it are no longer listed; the log is kept) and forgets the last run's output lines. Clear log removes the file. `200 {"status":"cleared"}` |
| POST | `/api/log/clear` | login + CSRF | Clear log button: empties `STATE_DIR/folder-sync.log` (a running sync keeps appending to it), deletes its rotated copies (`.1`…) and forgets the last run's output lines, so Recent errors is empty too. `200 {"status":"cleared"}` |
| POST | `/api/repair` | login + CSRF | Start a sync now that also checks for photos missing on Amazon (the "Re-upload missing" button; `FORCE_REPAIR=true`, trigger `re-upload missing button`, a full Amazon read; moves the schedule like any sync). `202 {"status":"queued"}`, `409` busy, `403` bad CSRF |
| GET | `/api/conflicts` | login | Photos deleted on only one side (whenever the active mode's rule is "Ask me"): kinds `deleted_locally`, `deleted_on_amazon`, `different`, `album_choice` (decisions `keep_here` or `move:<album id>` from the conflict's `options` `[[album id, name, folder]]`), `same_name` (downloads: Amazon has a different photo under a name the folder uses; `node` is that Amazon photo, not the one tracked for `rel`; decisions `keep_folder`, `download_copy`); `{"conflicts":[…, "decision"], "updated_at", "folders", "folder_albums", "two_way", "local_rule", "amazon_rule"}`; `folders` is `{folder: tracked photos}` for every folder under a top-level folder with a conflict (`""` = the top), written by the sync, so the tab can mark whole folders, read from `STATE_DIR/conflicts.json` |
| POST | `/api/conflicts` | login + CSRF | `{"decisions": {id: action \| null}}`: validated against `conflicts.json`, merged into `STATE_DIR/conflict_decisions.json` (0600), then a resolve-only run is queued (`FORCE_RESOLVE_ONLY=true`, trigger `conflict decisions`, does not move the schedule). `200 {"status":"saved","applied":"now"\|"next run"}`, `400` with per-id `errors` |
| POST | `/api/run/pause` | login + CSRF | Pause the running sync (`SIGUSR1`; it waits at its next safe point). `200 {"status":"paused"}`, `409` nothing running |
| POST | `/api/run/resume` | login + CSRF | Carry on (`SIGUSR2`). `200 {"status":"resumed"}`, `409` nothing running |
| POST | `/api/run/stop` | login + CSRF | Stop the running sync (`SIGTERM`; it saves its state and exits with code 4 at the next safe point; killed after 5 minutes if it hasn't). With only a queued run it cancels that: `200 {"status":"cancelled"}`. `200 {"status":"stopping"}`, `409` idle |
| POST | `/api/amazon-rescan` | login + CSRF | Creates `STATE_DIR/amazon_rescan`, so the next run reads the whole Amazon library again. `200 {"status":"requested"}` |
| POST | `/api/password` | login + CSRF | Set, change or remove the dashboard password (see below) |
| POST | `/api/wipe-amazon` | login + CSRF | Delete everything on Amazon: queues a run with `FORCE_WIPE_AMAZON` (and `FORCE_WIPE_FRESH` with `{"fresh": "true"}`). A real run needs `{"confirm": "DELETE EVERYTHING"}` (else `400`); `{"dry_run": "true"}` previews without it (never fresh). Albums are trashed one by one (not recursive), then the top of Amazon Drive in batches (recursive: a folder takes its contents), re-read until nothing is left; trash only, never purge. Fresh: empty state.json, conflicts and decisions, and the Amazon library index deleted. Report kind `wipe`, category `wiped`. `{"purge": "true"}` (not in a preview) adds `FORCE_WIPE_PURGE`: the trash is emptied afterwards |
| GET | `/api/changelog` | login | `{"current", "versions": [{"version", "date", "groups": [{"title", "items": [markdown text]}]}]}`, newest first, from the CHANGELOG.md in the image (the "What's new" window) |
| POST | `/api/empty-trash` | login + CSRF | Empty the Amazon trash for good: queues a run with `FORCE_EMPTY_TRASH`. A real run needs `{"confirm": "EMPTY TRASH"}` (else `400`); `{"dry_run": "true"}` only counts. Lists `GET trash` (files, then folders) and deletes with `POST bulk/nodes/purge` (≤ 50 IDs, `recurse: false`), re-reading until empty. Progress kind `trash` (`reading`, `purge`). Report kind `empty_trash`, category `purged`. `202`, `400`, `409` busy |
| POST | `/api/amazon-albums` | login + CSRF | Albums from Amazon folders: queues a run with `FORCE_AMAZON_ALBUMS` (body `{"dry_run": "true"}` for Preview). `202 {"status": "queued", "dry_run"}`, `409` while a run is busy. The run's report has `kind` `amazon_albums` and lists each album under `albums` |
| GET | `/api/report` | login | Run summary of the last run (`run_report.json`, written by folder_sync.py at the end of every run): `kind` (sync, download, resolve, repair, verify), `dry_run`, `two_way`, `started_at`, `finished_at`, `exit_code`, `scan` (`files`, `eligible`, `settling`, `excluded`) and `categories` [{`key`, `label` (worded for a run or a dry run), `count`, `items` (first 200: `[path or message, detail?]`), `more`}]. Keys: upload, update, adopted, moved, download, linked, album_move, reupload, delete_amazon, albums, albums_ok, conflicts, decisions, skipped, held_back, errors, warnings (errors and warnings are the run's log lines of that level). `{"none": true}` before the first run |
| GET | `/api/report.csv` | login | The same with every item (each list keeps up to 20,000 in the file; counts are exact) as CSV (UTF-8 with BOM; cells starting with `= + - @` get a leading `'`) |
| GET | `/api/backup?signin=0\|1` | login | Backup and restore: a zip (`folder-amazon-sync-backup-<date>.zip`, `Cache-Control: no-store`) with `manifest.json` (`app`, `format` 1, `version`, `created`, `files`, `signin`, `photos`) and whichever of `settings.json`, `state.json`, `amazon_index.json`, `amazon_index_info.json`, `conflicts.json`, `conflict_decisions.json`, `ui.json`, `errors_cleared.json` exist; `amazon_device.json` only with `signin=1`. Never `auth.json`, the log or `previews/` |
| POST | `/api/restore?signin=0\|1` | login + CSRF (header) | Body: the zip itself (`Content-Length` required, ≤ 1 GiB, streamed to a temp file in `STATE_DIR`). Checked before anything changes: a zip with a Folder-Amazon-Sync manifest of format 1, only the names above, each a JSON object ≤ 512 MiB, a `state.json` of the current state version and usable settings. Then runs are held (`Scheduler.hold`; refused with `400` while one is busy), the current files are saved to `STATE_DIR/backups/before-restore-<time>.zip` (newest 3 kept), the files are replaced (0600; listed ones missing from the backup are deleted), the sign-in only with `signin=1` and when the backup has it, `previews/` is emptied and the settings apply at once. `200 {"status":"restored", "created", "version", "photos", "signin", "signin_in_backup", "kept"}`, `400 {"error"}` |
| POST, PUT | `/api/trigger` | `Authorization: Bearer <WEBHOOK_SECRET>` | Webhook. Any body up to 256 KiB, ignored except for logging a `trigger` name and asset ID when the sender includes them. `202 {"status":"accepted","run_at":…}`, `401` bad token, `503` when `WEBHOOK_SECRET` is unset or shorter than 32 characters. Since 0.9.2 the secret is a container variable only (not on the Settings tab) |
| GET | `/api/settings` | login | The Settings tab: `sections` (fields with label, help, type, limits), `values` (secrets only as `{"set": bool}`), `saved`, `ignored_variables`, `editable`, `running` |
| POST | `/api/settings` | login + CSRF | `{"values": {"KEY": "value"}}` (only changed keys; a secret as `null` keeps it, `""` removes it). Field checks, then the dashboard's own config, then `folder_sync.py check-config`; `200 {"status", "changed", "now", "next_run"}` or `400 {"error", "errors": {"KEY": "reason"}}`. Writes `settings.json` atomically (0600) and applies it in place |
| GET | `/api/ui/look` | none | The saved look (`theme`, `style`, `radius`, `density`, `font`, `shadow`, `width`, `mode`); no secrets, read by the login page too |
| POST | `/api/ui/look` | login + CSRF | Saves the look to `ui.json`; unknown fields and values are dropped |
| GET | `/metrics` | login | Prometheus text format, only with `METRICS=true` (else 404) |
| GET | `/static/…` | none | Page assets and the vendored UI SDK. Served from a fixed list built at startup; nothing else on disk is reachable |

"Login" means: with a dashboard password set, a session cookie from `/login`
(`HttpOnly`, `SameSite=Strict`, 12 h, ends on restart or when the password changes) or HTTP
Basic auth with any user name and the password. Without a password the dashboard is open:
no login, and every action works with the page's CSRF token (identity `open`).

The password is kept as `pbkdf2_sha256$<iterations>$<salt>$<hash>` in `STATE_DIR/auth.json`
(0600). `DASHBOARD_PASSWORD` is copied in only while no `auth.json` exists; `{"hash": null}`
records that it was removed on the dashboard (the variable is then ignored too). Deleting
`auth.json` resets it. `POST /api/password` `{"current", "new"}` (login + CSRF): sets
(`new`), changes, or removes it (`new: ""`); with a password set, `current` must be right
(failures count toward the login lockout). Every session ends; the caller gets a new one.

State-changing requests (`/api/sync`, `/api/download`, `/api/repair`, `/api/verify`, `/api/restore`, `/api/log/clear`, `/api/errors/clear`, `/api/run/*`, `/api/amazon-rescan`, `/logout`) need the CSRF token from the page
(`X-CSRF-Token` header or `csrf` form field, an HMAC of the session) and are refused when
`Origin` or `Sec-Fetch-Site` says the request came from another site. Five failed
logins or webhook tokens from one address within 5 minutes block that address for the
rest of the 5 minutes. Request bodies are capped (64 KiB, 256 KiB for the webhook, 1 GiB for a restore).

Without a password, the dashboard only answers to names a LAN uses, against DNS rebinding (a web
page on the internet pointing its own name at this server): an IP address, a one-word name
(`tower`), names ending in `.local`, `.lan`, `.home`, `.internal`, `.home.arpa`, `.localdomain`,
`.localhost`, `.ts.net` (Tailscale), and the names in `DASHBOARD_ALLOWED_HOSTS` (comma separated, `*.example.com`
allowed). Other names get `403`. `/healthz` and the webhook are exempt; with a password any name works.
Responses carry a strict Content-Security-Policy (`script-src 'self'`, no inline
script), `X-Frame-Options: DENY`, `nosniff` and `Cache-Control: no-store`.

Secrets are never shown: the Settings tab lists only non-secret variables, the log tail is masked again with every configured
secret value and common token patterns, and every HTML/JSON response is scrubbed of those
values before it is sent.

## Settings

Mode and deletion rules (0.9.1): `TWO_WAY_SYNC` picks the mode; each mode has its own pair of rules,
`BACKUP_LOCAL_DELETE` / `TWO_WAY_LOCAL_DELETE` (`keep` | `delete` | `ask`) and `BACKUP_AMAZON_DELETE` /
`TWO_WAY_AMAZON_DELETE` (`ask` | `reupload` | `leave`); only the active mode's pair is used. In the schema
the mode field has `"display": "cards"` and, like the rules, an `option_help` list (one explanation per
option). Sections `backup` and `two_way` are shown only for their mode. The variables before 0.9.1
(`SYNC_MODE`, `TWO_WAY_CONFLICTS`, `REUPLOAD_MISSING`) are no longer read (since 1.0.0). `PRUNE_*` only applies under `keep` and is ignored (not an error)
otherwise, so switching modes never makes the saved settings invalid.

`STATE_DIR/settings.json` = `{"version": 1, "values": {"KEY": "value", ...}}`. The dashboard
creates it on its first start from the container variables (`ensure_settings`), and from then
on it is the only source for the keys in `folder_sync.SETTING_KEYS` (the same set as
`SETTINGS_SCHEMA` in `dashboard.py`; a test keeps them equal): the sync reads it at the start
of every run and the dashboard re-applies it after every save (`Config.reload`), so no restart
is needed. `SYNC_INTERVAL_HOURS` moves the next run at once (counted from the end of the last
real run). Container-only variables: `DASHBOARD_PASSWORD` (starting value only), `DASHBOARD_ALLOWED_HOSTS`, `DASHBOARD`, `DASHBOARD_PORT`,
`DASHBOARD_BIND`, `RUN_ONCE`, `SOURCE_DIR`, `STATE_DIR`, `AP_CONTENT_URL`, `TZ`.

"Dry run now" starts the sync with `FORCE_DRY_RUN=true` in its environment; the sync treats
that as a dry run whatever the saved `DRY_RUN` is (the settings file overrides `DRY_RUN` itself).

"Download from Amazon" starts the sync with `FORCE_DOWNLOAD_ONLY=true`: the sync only downloads
(photos on Amazon that are not in the folder) and uploads and deletes nothing. It is not a setting
name, so the saved settings file cannot override it; the saved `DRY_RUN` still applies inside the
sync. Like a dry run, a download-only run does not move the schedule. With `TWO_WAY_SYNC` on,
normal runs download as well.

Status also carries `conflicts_open` (read from `conflicts.json`), `resolve_only` next to `download_only`,
and the summary keys `conflicts` and `conflicts_resolved`; metrics add `folder_sync_conflicts_open`.

Nothing runs when the container starts: the first scheduled sync is one interval (`SYNC_INTERVAL_HOURS`) after the start, then one interval after each real run. After "Sign in to Amazon" succeeds, a sync is queued right away (trigger `sign-in`).

## `status.json`

Written by `folder_sync.py` to `STATE_DIR/status.json` (atomic replace, mode 0600), also
in dry-run mode. Progress updates are throttled to one write every 2 seconds.

```jsonc
{
  "version": 1,
  "updated_at": "2026-12-07T20:15:02.123456+00:00",
  "state": "running",            // "running" | "finished"
  "phase": "uploading",          // "starting" | "uploading" | "finishing" | "done"
  "pid": 42,
  "started_at": "2026-12-07T20:14:30.000000+00:00",
  "finished_at": null,           // set when state is "finished"
  "exit_code": null,             // 0 ok, 1 errors, 2 deletions held back, 3 not signed in / sign-in removed, 4 stopped
  "paused": false,               // true while paused from the dashboard
  "app_version": "0.3.0",
  "dry_run": false,
  "sync_mode": "accumulate",     // "mirror" when the active mode deletes local deletions on Amazon
  "progress": {"done": 12, "total": 340, "uploaded": 11, "skipped": 0, "errors": 1},
  // while downloading: "phase": "downloading" and
  // "progress": {"kind": "download", "done": 5, "total": 40, "downloaded": 4, "skipped": 1, "errors": 0}
  // other kinds, by phase:
  //   "scanning": {"kind": "scan", "folders": 120, "files": 9400, "current": "2024/Trip", "finished": false}
  //   "listing":  {"kind": "listing", "what": "Amazon Photos library" | "changes on Amazon Photos", "done": 4200, "total": 18750}
  //               {"kind": "albums", "what": "albums", "done": 3, "total": 42}
  //   "checking": {"kind": "checking", "what": "photos missing on one side", "done": 17}
  "summary": {                   // present once the run reached its end
    "uploaded": 39, "deleted": 2, "skipped": 1, "deferred": 3, "errors": 1,
    "downloaded": 0, "download_bytes": 0, "download_skipped": 0, "download_errors": 0,  // two-way sync
    "reuploaded_missing": 0,     // deleted on Amazon, uploaded again (*_AMAZON_DELETE, Re-upload missing)
    "trashed_on_amazon": 0,      // ... newly found in the Amazon trash (deleted_on_amazon conflicts)
    "relinked": 0,               // deleted on Amazon, but an identical copy there is used instead
    "verify": {"checked": 0, "same": 0, "different": 0, "updated": 0, "unreadable": 0, "skipped": 0},  // Verify runs only
    "tracked": 18342, "delete_blocked": false, "source_complete": true,
    "kept_on_amazon": 0,         // "Keep it on Amazon": files deleted locally but kept on Amazon
    "delete_hints": []           // when deletions were held back: what to change, in plain words
  },
  "storage": {                   // as reported by Amazon (account/usage)
    "photo": {"count": 18342, "bytes": 61234567890},
    "video": {"count": 120, "bytes": 3456789012}
  }
}
```

The sync reacts to signals from the dashboard: `SIGUSR1` pauses and `SIGUSR2` resumes at the
next safe point (between pages of a listing, folders of the scan, uploads, downloads and
decisions; a transfer in flight finishes first), and `SIGTERM` stops there, saving
`state.json` and exiting with code 4.

`STATE_DIR/amazon_index.json` (0600) is the sync's copy of the Amazon library: the nodes it
needs, album members with each album's `modifiedDate`, when it was last read in full and
last updated. Runs read only nodes whose `modifiedDate` is newer than the last update (minus
10 minutes); a full read happens on the first run, after `AMAZON_FULL_RESCAN_DAYS`, when
**What to upload** changes, when `STATE_DIR/amazon_rescan` exists, and every run once Amazon
answered such a query with HTTP 400. `amazon_index_info.json` is the small summary the
dashboard shows (`items`, `albums`, `full_at`, `updated_at`, `last_mode`, `incremental`); in
`/api/status` it is `amazon_index`, plus `rescan_requested`.

Fields can be missing: a run that stops early (album not found, Amazon sign-in expired)
has no `summary`, and a run killed by `SIGKILL` stays `"running"`; the dashboard then
shows it as interrupted. A configuration error ends the sync before it writes the file;
the dashboard shows the `Error:` line from the sync's output instead.

## `/api/status`

```jsonc
{
  "server_time": "…", "running": false, "stopping": false,
  "current_run": null,       // {"started_at", "trigger", "dry_run", "download_only", "phase", "progress",
                             //  "progress_at" (when the sync last wrote its status),
                             //  "activity" ([{"time", "level", "text"}]: this run's newest 5 log lines),
                             //  "amazon_busy" (null, or {"code", "wait" (s), "since"} while Amazon answers busy)}
                             // progress may carry "current" (item being worked on) and, for runs with
                             // stages (Delete everything, Albums from Amazon folders), "steps" + "step" (1-based)
  "last_run": {"started_at", "finished_at", "duration_seconds", "exit_code", "result",
               "result_text", "trigger", "dry_run", "download_only", "summary"},
  "next_run_at": "…", "interval_hours": 6,
  "pending": null,           // {"trigger", "dry_run", "download_only", "run_at"}
  "upload_window": {"configured": true, "open": false, "window": "23:00-06:00", "timezone": "America/New_York"},
  "storage": {"photo": {"count": 18342, "bytes": 61234567890, "size": "57.0 GB"}},
  "auth": "password",        // or "none"
  "actions_enabled": true,
  "webhook": {"enabled": true, "problem": null, "debounce_seconds": 90},
  "mode": "backup",              // or "two_way" (TWO_WAY_SYNC)
  "dry_run_setting": false,      // the Dry run setting is on (every sync is a dry run); current_run.dry_run includes it
  "first_run": false,            // true while STATE_DIR has no state.json (the sign-in card suggests a restore)
  "metrics_enabled": false,
  "recent_errors": [{"time": "2026-12-07 20:14:55", "level": "error", "message": "…"}],
  "amazon_login": {"active": true, "valid": true, "device_name": "…", "registered_at": "…", "marketplace": "amazon.com", "pending": false},
  "version": {"current": "0.3.0", "latest": "0.3.0", "update_available": false,
              "url": "https://github.com/rcodehub/folder-amazon-sync/releases/tag/v0.3.0",
              "checked_at": "…", "check_enabled": true, "check_failed": false}
}
```

`last_run.summary.delete_hints` (at most 5) is shown on the page under "Deletions were held
back".

`version.current` is read from the `VERSION` file in the image. With `VERSION_CHECK=true`
(the default) a background thread asks the GitHub API for the latest release of
`rcodehub/folder-amazon-sync` once at start-up and then every 12 hours (anonymous request,
nothing is sent besides a `User-Agent`); failures are retried at the next check. The link
only ever points to `https://github.com/`. Nothing is installed automatically: update the
container (Unraid: Docker tab, "apply update").

`result` is one of `ok`, `error`, `blocked`, `auth`, `stopped`, `interrupted`, `unknown`.
`trigger` is `schedule`, `webhook`, `sync button`, `dry run button`, `download button`, `sign-in` or `earlier` (a run
from before the container started).

## UI components

The page uses [@ui-sdk/web](https://www.npmjs.com/package/@ui-sdk/web) web components,
version `0.1.0-beta.26`, vendored unmodified in `src/static/ui-sdk-web-0.1.0-beta.26/`
(the package's `browser/` folder plus its Apache-2.0 `LICENSE`), so the dashboard works
without internet access. To update: `npm pack @ui-sdk/web@<version>`, copy `browser/`
and `LICENSE` into a new folder, and change `UI_SDK_VERSION` in `src/dashboard.py`.
