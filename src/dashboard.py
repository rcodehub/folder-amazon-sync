#!/usr/bin/env python3
"""
Local web dashboard and scheduler for Folder-Amazon-Sync.

Runs `folder_sync.py` as a subprocess every SYNC_INTERVAL_HOURS (and on demand),
never two at once, and serves a small dashboard plus a JSON API from the same
process. Stdlib only. See docs/dashboard.md.
"""

import base64
import binascii
import contextlib
import csv
import io
import hashlib
import hmac
import ipaddress
import importlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import sys
import threading
import time
import zipfile
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
UI_SDK_VERSION = "0.1.0-beta.26"
UI_SDK_PATH = f"/static/ui-sdk-web-{UI_SDK_VERSION}"

MAX_BODY = 64 * 1024  # bytes accepted in a request body
MAX_TRIGGER_BODY = 256 * 1024  # webhook senders may send large bodies
WEBHOOK_MAX_DELAY = 600  # a burst of triggers starts a sync at most this long after its first call
MIN_WEBHOOK_SECRET = 32
SESSION_TTL = 12 * 3600
MAX_SESSIONS = 50
LOGIN_MAX_FAILURES = 5  # per client address ...
LOGIN_WINDOW = 300  # ... within this many seconds
STOP_GRACE = 8  # seconds a sync gets to exit after SIGTERM (docker stop waits 10 s)
LOG_FILE_NAME = "folder-sync.log"
STATUS_FILE_NAME = "status.json"
APP_NAME = "Folder-Amazon-Sync"
# Newest published release, checked every 12 h (VERSION_CHECK=false turns it off)
LATEST_RELEASE_URL = "https://api.github.com/repos/rcodehub/folder-amazon-sync/releases/latest"
RELEASES_PAGE = "https://github.com/rcodehub/folder-amazon-sync/releases"
VERSION_CHECK_INTERVAL = 12 * 3600
SYNC_MODULE = "folder_sync"  # its device-login steps power the "Sign in to Amazon" dialog
LOGIN_TTL = 15 * 60  # a started Amazon sign-in can be finished for this long
MAX_LOGIN_ADDRESS = 8192  # the pasted maplanding address
COOKIE_NAME = "fas_session"
VIEW_COOKIE = "fas_view"  # "desktop" = stay on the full dashboard (set by /?view=desktop, cleared by /m)
# Phones get the phone view at "/". Tablets (iPad, Android without "Mobile") and computers keep the full dashboard.
PHONE_AGENT = re.compile(r"Mobi|iPhone|iPod|Windows Phone", re.I)
TABLET_AGENT = re.compile(r"iPad|Tablet|Kindle|Silk", re.I)

EXIT_MEANINGS = {
    0: ("ok", "Success"),
    1: ("error", "Finished with errors (config, unreadable folder, or failed uploads). See the log."),
    2: ("blocked", "Synced, but some deletions were held back (see below)."),
    3: ("auth", 'Amazon sign-in missing or no longer accepted. Use "Sign in to Amazon".'),
    4: ("stopped", "Stopped on the dashboard. Everything done so far is kept; the next run carries on."),
}
# a stopped sync finishes at its next safe point; after this long it is ended forcibly
STOP_RUN_GRACE = 300

# Variables whose values must never leave this process (checked in every response).
SECRET_VARS = ("HEALTHCHECK_URL", "DASHBOARD_PASSWORD", "WEBHOOK_SECRET")
DEVICE_FILE_NAME = "amazon_device.json"  # the Amazon sign-in; its token and cookies are masked too
# Removed from the environment of the sync subprocess (it does not need them).
DASHBOARD_ONLY_VARS = ("DASHBOARD_PASSWORD", "DASHBOARD_PASSWORD_FILE", "WEBHOOK_SECRET", "WEBHOOK_SECRET_FILE")

_REDACT_PATTERNS = (
    re.compile(r"(?i)(x-api-key\s*[:=]\s*)\S+"),
    re.compile(r"(?i)(authorization\s*[:=]\s*)\S+(\s+\S+)?"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)\b((?:session-id|ubid-[a-z]+|at-[a-z]+|sess-at-[a-z]+)=)[^;\s]+"),
    re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@"),
)


class ConfigError(Exception):
    pass


def _env(name, default=None, environ=None):
    """NAME, or the contents of the file named by NAME_FILE (Docker secrets)."""
    environ = os.environ if environ is None else environ
    file_path = environ.get(f"{name}_FILE")
    if file_path:
        try:
            return Path(file_path).read_text(encoding="utf-8").strip() or default
        except OSError:
            return default
    value = environ.get(name)
    return value if value else default


def _env_bool(name, default=False, environ=None):
    value = (_env(name, environ=environ) or "").strip().lower()
    if not value:
        return default
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false")


def _now():
    return datetime.now(timezone.utc)


def _iso(ts):
    """Epoch seconds -> ISO 8601 UTC, or None."""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value):
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _digest(value):
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


def _same_secret(given, expected):
    """Constant-time comparison that does not leak the length of the secret."""
    return hmac.compare_digest(_digest(given or ""), _digest(expected))


# Settings made on the dashboard ------------------------------------------------------
#
# Saved in STATE_DIR/settings.json. Once that file exists it is the only source for these
# settings (the sync reads it too); container variables with the same names are ignored.
# Each run reads it again, so a change applies from the next run without a restart; the
# schedule, webhook, metrics and update check change at once.

SETTINGS_FILE = "settings.json"
LOOK_FILE = "ui.json"
TLD_CHOICES = (("com", "amazon.com (US)"), ("ca", "amazon.ca (Canada)"), ("co.uk", "amazon.co.uk (UK)"),
               ("de", "amazon.de (Germany)"), ("fr", "amazon.fr (France)"), ("it", "amazon.it (Italy)"),
               ("es", "amazon.es (Spain)"))


def _s(key, section, label, kind, default="", help="", **extra):
    return {"key": key, "section": section, "label": label, "type": kind, "default": default, "help": help, **extra}


LOCAL_DELETE_OPTIONS = [["keep", "Keep it on Amazon"], ["delete", "Delete it on Amazon too"],
                        ["ask", "Ask me (Conflicts tab)"]]
AMAZON_DELETE_OPTIONS = [["ask", "Ask me (Conflicts tab)"], ["reupload", "Upload it again"],
                         ["leave", "Leave it deleted on Amazon"]]

SETTINGS_SCHEMA = (
    # Mode: one-way backup or two-way sync (each mode keeps its own deletion rules below)
    _s("TWO_WAY_SYNC", "mode", "Which way photos go", "choice", "false",
       "Switch at any time: photos already synced stay synced, and each mode keeps its own settings "
       "for deleted photos, so switching back brings them back unchanged.",
       display="cards",
       options=[["false", "One-way backup"], ["true", "Two-way sync"]],
       option_help=[
           "Your folder is the master. New and changed photos are uploaded to Amazon Photos. Nothing is "
           "downloaded, and nothing in your folder is changed or deleted unless you choose that on the "
           "Conflicts tab.",
           "Your folder and Amazon Photos are kept in step. Uploads work as in backup, and photos added on "
           "Amazon (for example by the phone app) are downloaded into your folder, in a folder named after "
           "their album. Needs the photos folder mapped read/write. Nothing in your folder is deleted "
           "unless you choose that on the Conflicts tab."]),
    # One-way backup
    _s("BACKUP_LOCAL_DELETE", "backup", "When you delete a photo in your folder", "choice", "keep",
       "The photo is still on Amazon Photos. What should happen to it there?",
       options=LOCAL_DELETE_OPTIONS,
       option_help=[
           "It stays on Amazon. The backup keeps everything you ever had, which is what a backup is for. "
           "(Optionally clean up old ones under Deletion safety.)",
           "It goes to the Amazon Photos trash too (or only out of its albums, see How to delete), within the "
           "deletion safety limits. The album of a deleted folder goes as well.",
           "It is listed on the Conflicts tab and nothing happens until you decide: delete it on Amazon, put "
           "it back in the folder, or keep it only on Amazon. Syncing carries on meanwhile."]),
    _s("BACKUP_AMAZON_DELETE", "backup", "When a photo is deleted on Amazon but is still in your folder",
       "choice", "ask",
       "For example deleted in the Amazon Photos app. Photos only removed from an album are always left alone.",
       options=AMAZON_DELETE_OPTIONS,
       option_help=[
           "A photo in the Amazon trash may have been deleted on purpose, so it is listed on the Conflicts tab: "
           "upload it again, delete it from the folder, or keep it only in the folder. A photo deleted for good "
           "(emptied from the trash) is uploaded again. Each run asks Amazon only what changed.",
           "It is uploaded again and goes back into its albums, whether it is in the Amazon trash or deleted "
           "for good. Each run asks Amazon only what changed.",
           "Nothing happens: the photo stays only in your folder and Amazon is not checked. The Re-upload "
           "missing button still checks once when you press it."]),
    # Two-way sync
    _s("TWO_WAY_LOCAL_DELETE", "two_way", "When you delete a photo in your folder", "choice", "ask",
       "The photo is still on Amazon Photos. With two-way sync neither side is the master, so the default "
       "is to ask.",
       options=LOCAL_DELETE_OPTIONS,
       option_help=[
           "It stays on Amazon and is not downloaded again. (Optionally clean up old ones under Deletion "
           "safety.)",
           "It goes to the Amazon Photos trash too (or only out of its albums, see How to delete), within the "
           "deletion safety limits. The album of a deleted folder goes as well.",
           "It is listed on the Conflicts tab and nothing happens until you decide: delete it on Amazon, put "
           "it back in the folder, or keep it only on Amazon. Syncing carries on meanwhile."]),
    _s("TWO_WAY_AMAZON_DELETE", "two_way", "When a photo is deleted on Amazon but is still in your folder",
       "choice", "ask",
       "For example deleted in the Amazon Photos app. Your folder is never changed without your choice, and "
       "photos only removed from an album are always left alone.",
       options=AMAZON_DELETE_OPTIONS,
       option_help=[
           "A photo in the Amazon trash is listed on the Conflicts tab: upload it again, delete it from the "
           "folder, or keep it only in the folder. A photo deleted for good (emptied from the trash) is "
           "uploaded again.",
           "It is uploaded again and goes back into its albums, whether it is in the Amazon trash or deleted "
           "for good.",
           "Nothing happens: the photo stays only in your folder. The Re-upload missing button still checks "
           "once when you press it."]),
    _s("TWO_WAY_FOLLOW_ALBUMS", "two_way", "Follow album moves made on Amazon", "bool", "true",
       "On: when a photo's albums change on Amazon and it ends up in exactly one album, its file moves "
       "to that album's folder (for example photos from the phone, sorted into albums later, or a photo "
       "moved from album 2026 to 2025). A photo now in several albums is asked about on the Conflicts tab. "
       "Left alone: photos still in the album of their folder, photos only taken out of an album, and "
       "photos you moved or edited in the folder. Files are only moved, never overwritten, within the "
       "deletion safety limits."),
    _s("TWO_WAY_IGNORE_ALBUMS", "two_way", "Albums that never decide a folder", "text", "",
       "Comma-separated album names, e.g. Favorites, Shared, Wallpapers. Being in one of these neither "
       "moves a photo nor makes it a question.", max=1000),
    _s("TWO_WAY_DOWNLOAD_WAIT_DAYS", "two_way", "Wait before downloading photos in no album (days)", "int", "0",
       "Photos that are in no album on Amazon yet (e.g. straight from the phone) are downloaded only after "
       "this many days, so you can sort them into albums first and they land in the right folder at once. "
       "0 = download right away.", min=0, max=365),
    _s("DOWNLOAD_SAME_NAME", "two_way", "When Amazon has a different photo with a name your folder already uses",
       "choice", "ask",
       "For example IMG_3853.JPG on Amazon and IMG_3853.JPG in your folder, but not the same file (the "
       "phone's original next to an edited copy, or two cameras' photos with the same number). Photos "
       "that are the same file are always recognised and never downloaded twice. Also used by Download "
       "from Amazon.",
       options=[["ask", "Ask me"], ["skip", "Keep only my folder's photo"], ["copy", "Download it as a copy"]],
       option_help=[
           "Listed on the Conflicts tab with both pictures side by side: keep only your folder's photo, or "
           "download Amazon's next to it. Nothing is downloaded until you decide.",
           "Amazon's photo is not downloaded (it stays on Amazon) and not asked about again.",
           "Downloaded next to yours with \" (amazon <id>)\" added to its name."]),
    _s("DRY_RUN", "sync", "Dry run", "bool", "false",
       "Every sync only lists what it would upload, download or delete (see the Run summary); nothing "
       "changes on Amazon or in your folder."),
    _s("SYNC_INTERVAL_HOURS", "sync", "Hours between runs", "int", "6",
       "The first sync runs this many hours after the container starts, then this many hours after the "
       "last one ended. Nothing runs at start-up.", min=1, max=168),
    _s("SYNC_TYPES", "sync", "What to upload", "choice", "IMAGE",
       "Videos count against your Amazon storage unless your plan includes video.",
       options=[["IMAGE", "Photos"], ["IMAGE,VIDEO", "Photos and videos"], ["VIDEO", "Videos only"]]),
    _s("MIRROR_FOLDERS", "sync", "Keep my folders on Amazon", "bool", "true",
       "Puts every photo into an Amazon Drive folder with the same name and place as its folder here, "
       "making the folders as needed (in the Amazon folder below, if set). Photos moved to another folder "
       "here are moved on Amazon too, and photos uploaded before this was on are moved into their folders "
       "by the next sync. Off: every photo goes into one folder."),
    _s("FOLDER_ALBUMS", "sync", "Make Amazon albums from my folders", "choice", "full",
       "Real Amazon Photos albums (as \"Create album\" does on the Amazon website), made from the folders "
       "in your photos folder and kept up to date by every sync: new photos are added, moved photos follow. "
       "Photos lying directly in the photos folder get no album. An album you already have with the same "
       "name is used, not duplicated.",
       options=[["off", "No albums"], ["top", "One album per main folder"],
                ["full", "One album per folder, sub-folders included"]],
       option_help=[
           "No albums are made from your folders.",
           "One album for each folder directly inside your photos folder, named like it. Photos in its "
           "sub-folders go into the same album. Example: 2024/Beach/a.jpg and 2024/Ski/b.jpg both go into "
           "album \"2024\".",
           "One album for every folder that holds photos, named after its whole path. Example: "
           "2024/Beach/a.jpg goes into album \"2024 › Beach\", 2024/Ski/b.jpg into \"2024 › Ski\", "
           "Family/c.jpg into \"Family\"."]),
    _s("FOLDER_ALBUM_PREFIX", "sync", "Album name prefix", "text", "",
       "Optional text in front of the name of every album made from your folders, e.g. \"NAS: \" makes "
       "\"NAS: 2024\". Leave empty for the plain folder names.", max=100),
    _s("AP_ALBUM_NAME", "sync", "One album for everything", "text", "",
       "Optional. Every upload is also added to this album (created if missing).", max=200),
    _s("AP_PARENT_FOLDER", "sync", "Amazon folder", "text", "",
       "Optional. Upload into this folder (with your folders inside it) instead of the top level. "
       "Changing it only affects new uploads.",
       max=200),
    # Deletion safety (applies to every deletion on Amazon, in both modes)
    _s("MAX_DELETE_COUNT", "delete", "Most deletions per run", "int", "50",
       "More than this in one run and nothing is deleted. Raise it for one run to delete a big folder.",
       min=0, max=1000000),
    _s("MAX_DELETE_FRACTION", "delete", "Largest share deleted per run", "number", "0.2",
       "0.2 = 20%. Checked when more than 10 files would go. Raise it for one run to delete a large part.",
       min=0, max=1, step=0.05),
    _s("ALLOW_EMPTY_FOLDER", "delete", "Allow deleting everything", "bool", "false",
       "On: when the folder is empty (or every synced photo is gone), delete them on Amazon too. "
       "Off protects you when a share is not mounted. Turn it off again afterwards."),
    _s("AP_DELETE_MODE", "delete", "How to delete", "choice", "trash",
       "When photos deleted in your folder are deleted on Amazon too.",
       options=[["trash", "Move to the Amazon trash"], ["album_only", "Only remove from albums"]]),
    _s("PRUNE_MODE", "delete", "Clean up kept photos", "choice", "none",
       "Only when photos deleted in your folder are kept on Amazon: trash them on Amazon after a while, "
       "oldest first. Ignored (not an error) in a mode that deletes or asks.",
       options=[["none", "Off"], ["max_count", "Above a number of files"], ["keep_recent", "After some days"],
                ["both", "Both"]]),
    _s("PRUNE_MAX_COUNT", "delete", "Keep at most this many files", "int", "",
       "For clean-up above a number of files.", min=1, max=100000000, optional=True),
    _s("PRUNE_KEEP_RECENT_DAYS", "delete", "Keep files gone for up to (days)", "number", "",
       "For clean-up after some days.", min=0.1, max=36500, step=1, optional=True),
    # Files
    _s("SKIP_RAW", "files", "Skip camera RAW files", "bool", "false", ".cr2, .nef, .arw, .dng and others."),
    _s("MAX_FILE_MB", "files", "Largest file (MB)", "number", "2048", "Larger files are skipped and logged.",
       min=1, max=1000000, step=1),
    _s("EXCLUDE_PATTERNS", "files", "Skip these", "text", "",
       "Comma-separated, relative to the photos folder, e.g. Screenshots/*,*_thumb.jpg", max=2000),
    _s("MIN_FILE_AGE_SECONDS", "files", "Wait for new files (seconds)", "number", "120",
       "A file is uploaded once it has not changed for this long, so copies in progress are left alone.",
       min=0, max=86400, step=1),
    # Speed
    _s("UPLOAD_WORKERS", "speed", "Parallel uploads", "int", "1", "1 to 8.", min=1, max=8),
    _s("MAX_UPLOAD_KBPS", "speed", "Upload speed limit (KB/s)", "number", "", "Empty = no limit.",
       min=1, max=10000000, step=1, optional=True),
    _s("TRANSFER_WINDOW", "speed", "Upload hours", "text", "",
       "Optional, e.g. 23:00-06:00. Outside these hours a run only checks and uploads later.", max=20,
       placeholder="23:00-06:00"),
    _s("TRANSFER_TIMEZONE", "speed", "Time zone for upload hours", "text", "",
       "Empty = the server's time zone (TZ), e.g. America/New_York.", max=60),
    _s("VIDEO_USAGE_LIMIT_GB", "speed", "Video storage limit (GB)", "number", "",
       "Optional. New videos wait once Amazon reports this much video storage in use.",
       min=0.1, max=1000000, step=1, optional=True),
    _s("AMAZON_MAX_RETRIES", "speed", "Retries when Amazon is busy", "int", "3",
       "0 to 10, per request. When Amazon answers \"busy\" (HTTP 429 or 5xx) the whole run waits, longer "
       "each time (up to 5 minutes), and stops after 20 minutes of only busy answers; the next run carries on. "
       "Uploads themselves are never repeated.", min=0, max=10),
    # Amazon
    _s("AP_TLD", "amazon", "Amazon site", "choice", "com",
       "The Amazon site your account belongs to. To change it, sign out of Amazon first, then sign in again.",
       options=[list(c) for c in TLD_CHOICES]),
    _s("AMAZON_FULL_RESCAN_DAYS", "amazon", "Read the whole Amazon library every (days)", "int", "7",
       "What is on Amazon is remembered, so two-way sync and the check for photos deleted on Amazon ask only "
       "for what changed since the last run. Every this many days everything is read again, which also "
       "catches photos deleted for good on Amazon. 0 = read everything on every run.", min=0, max=365),
    _s("AP_USER_AGENT", "amazon", "Browser identification (User-Agent)", "text", "",
       "Leave empty unless asked to change it.", max=400),
    # Integrations
    _s("HEALTHCHECK_URL", "integrations", "Health check URL", "secret", "",
       "Optional, e.g. a healthchecks.io ping URL. Called after every successful run (not dry runs)."),
    _s("VERSION_CHECK", "integrations", "Check for updates", "bool", "true",
       "Ask GitHub every 12 hours whether a newer release exists. Nothing is installed automatically."),
    _s("METRICS", "integrations", "Prometheus metrics", "bool", "false", "Serve /metrics on the dashboard port."),
    _s("DASHBOARD_ALLOWED_HOSTS", "integrations", "Extra names the dashboard answers to", "text", "",
       "Only matters while the dashboard has no password. Without one it answers to IP addresses, one-word "
       "names such as tower, and local names (.local, .lan, .home, .ts.net for Tailscale). Add other names "
       "here, comma-separated, e.g. photos.example.com, *.home.example.com. With a password every name works.",
       max=500),
)
SETTINGS_BY_KEY = {f["key"]: f for f in SETTINGS_SCHEMA}
SETTINGS_SECTIONS = (
    ("mode", "Mode"), ("backup", "One-way backup: deleted photos"), ("two_way", "Two-way sync: deleted and moved photos"),
    ("sync", "What and when"), ("delete", "Deletion safety"), ("files", "Files"),
    ("speed", "Speed and limits"), ("amazon", "Amazon"), ("integrations", "Integrations"),
)
# applied by the dashboard itself as soon as they are saved; everything else from the next run
LIVE_SETTINGS = frozenset({"SYNC_INTERVAL_HOURS", "METRICS",
                           "VERSION_CHECK", "AP_TLD", "AP_USER_AGENT", "TRANSFER_WINDOW", "TRANSFER_TIMEZONE",
                           "HEALTHCHECK_URL", "DASHBOARD_ALLOWED_HOSTS"})


def _bool_text(value):
    v = str(value).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return "true"
    if v in ("0", "false", "no", "off", ""):
        return "false"
    return None


def validate_setting(field, value):
    """(normalized string, None) or (None, problem) for one value from the form."""
    kind = field["type"]
    if value is None:
        value = ""
    if isinstance(value, bool):
        value = "true" if value else "false"
    if not isinstance(value, (str, int, float)):
        return None, "Not a valid value."
    text = str(value).strip()
    if kind == "bool":
        b = _bool_text(text)
        return (b, None) if b else (None, "Must be on or off.")
    if kind == "choice":
        allowed = [o[0] for o in field["options"]]
        return (text, None) if text in allowed else (None, "Pick one of the options.")
    if kind in ("int", "number"):
        if text == "" and field.get("optional"):
            return "", None
        try:
            number = float(text)
        except ValueError:
            return None, "Must be a number."
        if number != number or number in (float("inf"), float("-inf")):
            return None, "Must be a number."
        if kind == "int" and number != int(number):
            return None, "Must be a whole number."
        if number < field.get("min", float("-inf")) or number > field.get("max", float("inf")):
            return None, f"Must be between {field['min']:g} and {field['max']:g}."
        return (str(int(number)) if kind == "int" or number == int(number) else repr(number)), None
    if kind in ("text", "secret"):
        if not text.isprintable():
            return None, "Contains characters that are not allowed."
        if len(text) > field.get("max", 2000):
            return None, f"At most {field.get('max', 2000)} characters."
        if kind == "secret" and text and len(text) < field.get("min_length", 0):
            return None, f"At least {field['min_length']} characters."
        return text, None
    return None, "Unknown setting."


class SettingsStore:
    """STATE_DIR/settings.json: {"version": 1, "values": {"KEY": "value"}} (mode 0600)."""

    def __init__(self, state_dir):
        self.path = Path(state_dir) / SETTINGS_FILE
        self.lock = threading.Lock()

    def exists(self):
        return self.path.exists()

    def load(self):
        """Saved values, or None when nothing was saved yet. Unknown keys are dropped."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            raise ConfigError(f"{self.path} is unreadable ({e}); fix or delete it") from None
        values = data.get("values") if isinstance(data, dict) else None
        if not isinstance(values, dict):
            raise ConfigError(f"{self.path} is not a settings file; fix or delete it")
        return {k: str(v) for k, v in values.items() if k in SETTINGS_BY_KEY}

    def save(self, values):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"version": 1, "values": {k: values.get(k, SETTINGS_BY_KEY[k]["default"]) for k in SETTINGS_BY_KEY}}
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".settings-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


# Dashboard password -----------------------------------------------------------------
#
# Kept only as a salted PBKDF2 hash in STATE_DIR/auth.json (0600). DASHBOARD_PASSWORD is a
# starting value: it is copied in while no auth.json exists. {"hash": null} means the
# password was removed on the dashboard: the page is then open to anyone who can reach it.
# Forgot it? Delete auth.json and restart (DASHBOARD_PASSWORD, if set, applies again).

AUTH_FILE = "auth.json"
PASSWORD_ITERATIONS = 310_000
MIN_PASSWORD = 8
MAX_PASSWORD = 200


def hash_password(password, iterations=PASSWORD_ITERATIONS):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8", "surrogatepass"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password, stored):
    try:
        algo, iterations, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        given = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8", "surrogatepass"),
                                    bytes.fromhex(salt), int(iterations))
    except (AttributeError, ValueError):
        return False
    return hmac.compare_digest(given.hex(), digest)


def password_problem(password):
    if not isinstance(password, str):
        return "Enter a password."
    if len(password) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters."
    if len(password) > MAX_PASSWORD:
        return f"Use at most {MAX_PASSWORD} characters."
    if not password.isprintable():
        return "The password contains characters that are not allowed."
    return None


class PasswordStore:
    def __init__(self, state_dir):
        self.path = Path(state_dir) / AUTH_FILE

    def load(self):
        """(exists, hash or None). Raises ConfigError for a damaged file."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False, None
        except (OSError, ValueError) as e:
            raise ConfigError(f"{self.path} is unreadable ({e}); delete it to reset the dashboard password") from None
        stored = data.get("hash") if isinstance(data, dict) else None
        if stored is not None and not (isinstance(stored, str) and stored.startswith("pbkdf2_sha256$")):
            raise ConfigError(f"{self.path} is damaged; delete it to reset the dashboard password")
        return True, stored

    def save(self, stored):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".auth-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "hash": stored,
                           "changed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


def initial_settings(environ, state_dir):
    """What the first settings file holds: the container variables, else the defaults.

    A new install (no state.json yet) starts with a dry run; the Amazon site comes from
    AP_TLD, else from an existing sign-in, else amazon.com.
    """
    state_dir = Path(state_dir)
    values = {}
    for key, field in SETTINGS_BY_KEY.items():
        raw = _env(key, None, environ)
        if raw is not None:
            value, problem = validate_setting(field, raw)
            if problem is None:
                values[key] = value
                continue
            print(f"dashboard: ignoring container variable {key} ({problem})", file=sys.stderr, flush=True)
        values[key] = field["default"]
    if _env("DRY_RUN", None, environ) is None and not (state_dir / "state.json").exists():
        values["DRY_RUN"] = "true"
    if _env("AP_TLD", None, environ) is None:
        try:
            tld = json.loads((state_dir / DEVICE_FILE_NAME).read_text(encoding="utf-8")).get("tld")
        except (OSError, ValueError, AttributeError):
            tld = None
        if tld in dict(TLD_CHOICES):
            values["AP_TLD"] = tld
    return values


def ignored_variables(environ, saved):
    """Container variables that a saved setting overrides (shown so nobody wonders)."""
    out = []
    for key, field in SETTINGS_BY_KEY.items():
        raw = _env(key, None, environ)
        if raw is None:
            continue
        value, _ = validate_setting(field, raw)
        if value != saved.get(key, field["default"]):
            out.append(key)
    return out


# Without a password the dashboard is open to the LAN. A web page on the internet could still
# reach it through DNS rebinding (its own name pointed at this server's address), so an open
# dashboard only answers to names a LAN uses: an IP address, a one-word name such as "tower",
# a local suffix (including Tailscale's .ts.net, which only your tailnet can resolve), or a name listed in DASHBOARD_ALLOWED_HOSTS (e.g. a reverse proxy's name).
LOCAL_SUFFIXES = (".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain", ".localhost", ".ts.net")


def parse_allowed_hosts(text):
    """'photos.example.com, *.home.example.com' -> lower-case names (no ports)."""
    return tuple(h.strip().lower().rstrip(".") for h in re.split(r"[,\s]+", text) if h.strip())


def local_host(host_header, allowed=()):
    """True when the Host header names this server the way a LAN does (see above)."""
    host = (host_header or "").strip().lower()
    if not host:
        return True  # not a browser (browsers always send Host)
    if host.startswith("["):
        host = host[1:host.find("]")] if "]" in host else host[1:]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    host = host.rstrip(".")
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if "." not in host or host.endswith(LOCAL_SUFFIXES):
        return True
    for name in allowed:
        if host == name or (name.startswith("*.") and host.endswith(name[1:])):
            return True
    return False


class Config:
    """Dashboard settings: the settings file (when saved) over the environment."""

    def __init__(self, environ=None, saved=None):
        self.environ = dict(os.environ if environ is None else environ)
        if saved is None:
            saved = SettingsStore(Path(_env("STATE_DIR", "/data", self.environ))).load()
        self.saved = saved  # None: nothing saved on the dashboard yet, container variables apply
        self._load()

    def _get(self, name, default=None):
        if self.saved is not None and name in SETTINGS_BY_KEY:
            value = self.saved.get(name)
            return value if value else default
        return _env(name, default, self.environ)

    def _bool(self, name, default):
        value = (self._get(name) or "").strip().lower()
        if not value:
            return default
        if value in ("1", "true", "yes", "on"):
            return True
        if value in ("0", "false", "no", "off"):
            return False
        raise ConfigError(f"{name} must be true or false")

    def values(self):
        """Every dashboard setting (secrets included: never send these out). Before anything was
        saved: what the first save starts from (the container variables, see initial_settings)."""
        if self.saved is None:
            return initial_settings(self.environ, self.state_dir)
        return {k: (self._get(k, f["default"]) or "") for k, f in SETTINGS_BY_KEY.items()}

    def reload(self, saved):
        """Apply newly saved settings to this object in place (raises ConfigError, changes nothing)."""
        fresh = Config(self.environ, saved)
        self.__dict__.update(fresh.__dict__)

    def _load(self):
        interval = (self._get("SYNC_INTERVAL_HOURS", "6") or "6").strip()
        if not interval.isdigit() or int(interval) < 1:
            raise ConfigError("SYNC_INTERVAL_HOURS must be a whole number of hours, at least 1")
        self.interval_hours = int(interval)
        port = (self._get("DASHBOARD_PORT", "8080") or "8080").strip()
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ConfigError("DASHBOARD_PORT must be a port number")
        self.port = int(port)
        self.bind = self._get("DASHBOARD_BIND", "0.0.0.0")
        self.password = self._get("DASHBOARD_PASSWORD") or ""
        self.allowed_hosts = parse_allowed_hosts(self._get("DASHBOARD_ALLOWED_HOSTS") or "")
        self.webhook_secret = self._get("WEBHOOK_SECRET") or ""
        self.webhook_problem = None
        if self.webhook_secret and len(self.webhook_secret) < MIN_WEBHOOK_SECRET:
            self.webhook_problem = f"WEBHOOK_SECRET is shorter than {MIN_WEBHOOK_SECRET} characters; trigger endpoint disabled"
            self.webhook_secret = ""
        debounce = (self._get("WEBHOOK_DEBOUNCE_SECONDS", "90") or "90").strip()
        if not debounce.isdigit() or int(debounce) > WEBHOOK_MAX_DELAY:
            raise ConfigError(f"WEBHOOK_DEBOUNCE_SECONDS must be a whole number from 0 to {WEBHOOK_MAX_DELAY}")
        self.debounce = int(debounce)
        self.metrics = self._bool("METRICS", False)
        self.version_check = self._bool("VERSION_CHECK", True)
        self.state_dir = Path(self._get("STATE_DIR", "/data"))
        self.tld = (self._get("AP_TLD", "com") or "com").strip()
        self.user_agent = self._get("AP_USER_AGENT") or None
        self.secrets = {v for v in (self._get(n) for n in SECRET_VARS) if v and len(v) >= 4}
        self.window_spec = self._get("TRANSFER_WINDOW") or ""
        self.window_tz = self._get("TRANSFER_TIMEZONE") or self._get("TZ") or "UTC"


def upload_window_state(spec, tz_name, now=None):
    """{'configured', 'open', 'window', 'timezone'} for a TRANSFER_WINDOW like 23:00-06:00."""
    if not spec:
        return {"configured": False, "open": True, "window": None, "timezone": None}
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", spec)
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = None
    if not m or tz is None:
        return {"configured": True, "open": None, "window": spec[:40], "timezone": tz_name[:60], "invalid": True}
    h1, m1, h2, m2 = (int(g) for g in m.groups())
    start, end = h1 * 60 + m1, h2 * 60 + m2
    local = (now or _now()).astimezone(tz)
    minute = local.hour * 60 + local.minute
    is_open = start <= minute < end if start < end else (minute >= start or minute < end)
    return {"configured": True, "open": is_open,
            "window": f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}", "timezone": tz.key}


class _DeviceSecrets:
    """The device login's refresh token and saved cookies, re-read when the file changes."""

    def __init__(self, state_dir):
        self.path = Path(state_dir) / DEVICE_FILE_NAME
        self.stamp = None
        self.values = []

    def __call__(self):
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            self.stamp, self.values = None, []
            return self.values
        if stamp != self.stamp:
            self.stamp = stamp
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                found = [data.get("refresh_token")] + list((data.get("base_cookies") or {}).values())
                self.values = [v for v in found if isinstance(v, str) and len(v) >= 6]
            except (OSError, ValueError, AttributeError):
                self.values = []
        return self.values


class Redactor:
    def __init__(self, values, extra=None):
        # values: secrets, or a callable returning them (settings saved on the dashboard change)
        self.base = values if callable(values) else (lambda v=tuple(values): v)
        self.extra = extra  # callable returning secrets that can change (the device login)

    @property
    def values(self):
        return sorted(self.base(), key=len, reverse=True)

    def __call__(self, text):
        values = set(self.base())
        if self.extra is not None:
            values |= set(self.extra())
        # longest first so a secret that contains another is masked whole
        values = sorted(values, key=len, reverse=True)
        for value in values:
            if value in text:
                text = text.replace(value, "***")
        for pattern in _REDACT_PATTERNS:
            text = pattern.sub(lambda m: m.group(1) + "***", text)
        return text


# Scheduler


class Scheduler:
    """Runs the sync subprocess on a timer and on request, one run at a time."""

    def __init__(self, command, config, env=None, clock=time.time):
        self.command = list(command)
        self.config = config
        self.clock = clock
        # when the current interval started: the container's start, then the end of the last real run.
        # Nothing runs when the container starts; the first scheduled sync is one interval later.
        self.scheduled_from = clock()
        self.env = dict(os.environ if env is None else env)
        for name in DASHBOARD_ONLY_VARS:
            self.env.pop(name, None)
        self.redact = Redactor(lambda: config.secrets, _DeviceSecrets(config.state_dir))
        self.cond = threading.Condition()
        self.proc = None
        self.current = None  # dict for the running sync
        self.last = None  # dict for the last finished sync (this process)
        self.pending = None  # requested run: {"dry_run", "reason", "not_before", "first"}
        self.next_run = self.scheduled_from + self.interval
        self.stopping = False
        self.output = deque(maxlen=200)  # last lines printed by the current/last run
        self.runs_started = 0
        self.held = False  # a restore is replacing the sync's files: no run may start

    def hold(self):
        """Keep runs from starting (restore). False when a run is busy or stopping."""
        with self.cond:
            if self.current is not None or self.stopping or self.held:
                return False
            self.held = True
            return True

    def release(self):
        with self.cond:
            self.held = False
            self.cond.notify_all()

    # requests (called from HTTP threads)

    def request_now(self, dry_run, reason, download_only=False, resolve_only=False, repair=False, verify=False,
                    amazon_albums=False, wipe=False, wipe_fresh=False, wipe_purge=False, empty_trash=False):
        """Start a run as soon as possible. Returns 'queued' or 'busy'."""
        with self.cond:
            if self.stopping:
                return "stopping"
            if self.current is not None or (self.pending and self.pending["reason"] != "webhook"):
                return "busy"
            now = self.clock()
            self.pending = {"dry_run": dry_run, "reason": reason, "not_before": now, "first": now,
                            "download_only": download_only, "resolve_only": resolve_only, "repair": repair,
                            "verify": verify, "amazon_albums": amazon_albums, "wipe": wipe,
                            "wipe_fresh": wipe_fresh, "wipe_purge": wipe_purge, "empty_trash": empty_trash}
            self.cond.notify_all()
            return "queued"

    def clear_output(self):
        """Forget the output lines of the last run (Clear log; they feed Recent errors)."""
        with self.cond:
            self.output.clear()

    def request_debounced(self, reason="webhook"):
        """Coalesce a burst of requests into one run.

        The run starts after `debounce` seconds without a new request, but no later
        than WEBHOOK_MAX_DELAY after the first request of the burst. Requests that
        arrive while a sync is running queue exactly one more run after it.
        """
        with self.cond:
            if self.stopping:
                return "stopping", None
            now = self.clock()
            debounce = self.config.debounce
            if self.pending is not None:
                first = self.pending["first"]
                self.pending["not_before"] = max(self.pending["not_before"],
                                                 min(now + debounce, first + WEBHOOK_MAX_DELAY))
                if self.pending["dry_run"] or self.pending.get("download_only") or self.pending.get("resolve_only"):
                    self.pending["dry_run"] = False
                    self.pending["download_only"] = False
                    self.pending["resolve_only"] = False
                result = "coalesced"
            else:
                self.pending = {"dry_run": False, "reason": reason, "not_before": now + debounce, "first": now,
                                "download_only": False, "resolve_only": False}
                result = "queued"
            self.cond.notify_all()
            return result, self.pending["not_before"]

    # main loop (own thread)

    def loop(self):
        while True:
            with self.cond:
                while True:
                    if self.stopping:
                        return
                    if self.held:
                        self.cond.wait(timeout=1)
                        continue
                    now = self.clock()
                    if self.pending is not None and now >= self.pending["not_before"]:
                        job, self.pending = self.pending, None
                        break
                    if now >= self.next_run:
                        job = {"dry_run": False, "reason": "schedule", "download_only": False, "resolve_only": False}
                        break
                    due = self.next_run
                    if self.pending is not None:
                        due = min(due, self.pending["not_before"])
                    self.cond.wait(timeout=min(max(due - now, 0.05), 60))
            self._run(job)

    def _run(self, job):
        env = dict(self.env)
        if job["dry_run"]:
            env["DRY_RUN"] = "true"
            # the saved settings file overrides DRY_RUN; this one cannot be overridden
            env["FORCE_DRY_RUN"] = "true"
        if job.get("download_only"):
            # not a setting name, so the saved settings file cannot override it
            env["FORCE_DOWNLOAD_ONLY"] = "true"
        if job.get("resolve_only"):
            env["FORCE_RESOLVE_ONLY"] = "true"
        if job.get("repair"):
            env["FORCE_REPAIR"] = "true"
        if job.get("verify"):
            env["FORCE_VERIFY"] = "true"
        if job.get("amazon_albums"):
            env["FORCE_AMAZON_ALBUMS"] = "true"
        if job.get("wipe"):
            env["FORCE_WIPE_AMAZON"] = "true"
            if job.get("wipe_fresh"):
                env["FORCE_WIPE_FRESH"] = "true"
            if job.get("wipe_purge"):
                env["FORCE_WIPE_PURGE"] = "true"
        if job.get("empty_trash"):
            env["FORCE_EMPTY_TRASH"] = "true"
        started = self.clock()
        with self.cond:
            if self.stopping:
                return
            if self.held:  # a restore began after this job was picked: run it afterwards
                if job["reason"] != "schedule" and self.pending is None:
                    self.pending = job
                return
            self.output.clear()
            try:
                proc = subprocess.Popen(
                    self.command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1,
                )
            except OSError as e:
                self.last = {"started": started, "finished": self.clock(), "exit_code": 127,
                             "reason": job["reason"], "dry_run": job["dry_run"],
                             "download_only": bool(job.get("download_only")),
                             "resolve_only": bool(job.get("resolve_only")), "pid": None}
                self.output.append(f"Error: cannot start sync: {e.strerror}")
                self._schedule_after(job)
                return
            self.proc = proc
            self.runs_started += 1
            self.current = {"started": started, "reason": job["reason"], "dry_run": job["dry_run"],
                            "download_only": bool(job.get("download_only")),
                            "resolve_only": bool(job.get("resolve_only")), "repair": bool(job.get("repair")),
                            "verify": bool(job.get("verify")),
                            "amazon_albums": bool(job.get("amazon_albums")),
                            "wipe": bool(job.get("wipe")),
                            "empty_trash": bool(job.get("empty_trash")),
                            "pid": proc.pid}
        print(f"=== Sync run ({job['reason']}{', dry run' if job['dry_run'] else ''}{', download only' if job.get('download_only') else ''}{', resolve only' if job.get('resolve_only') else ''}{', re-upload missing' if job.get('repair') else ''}): "
              f"{_iso(started)} ===", flush=True)
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            self.output.append(self.redact(line.rstrip("\n"))[:2000])
        proc.stdout.close()
        code = proc.wait()
        with self.cond:
            self.proc = None
            self.last = {**self.current, "finished": self.clock(), "exit_code": code}
            self.current = None
            self._schedule_after(job)
            self.cond.notify_all()
        if code != 0:
            print(f"Sync finished with exit code {code}", flush=True)
        print(f"=== Next scheduled run: {_iso(self.next_run)} ===", flush=True)

    @property
    def interval(self):
        return self.config.interval_hours * 3600

    def _schedule_after(self, job):
        # a dry run or a download-only run does not move the schedule; any real run restarts the interval
        if not job["dry_run"] and not job.get("download_only") and not job.get("resolve_only"):
            self.scheduled_from = self.clock()
            self.next_run = self.scheduled_from + self.interval

    def interval_changed(self):
        """SYNC_INTERVAL_HOURS was changed on the dashboard: move the next run to match."""
        with self.cond:
            if self.scheduled_from is not None:
                self.next_run = max(self.clock(), self.scheduled_from + self.interval)
                self.cond.notify_all()

    def control(self, action, grace=STOP_RUN_GRACE):
        """Pause, resume or stop the running sync. Returns "ok", "cancelled" (a queued run was
        dropped) or "idle". The sync acts on it at its next safe point (see folder_sync.checkpoint)."""
        with self.cond:
            proc, current = self.proc, self.current
            if current is None or proc is None or proc.poll() is not None:
                if action == "stop" and self.pending is not None:
                    self.pending = None
                    self.cond.notify_all()
                    return "cancelled"
                return "idle"
            if current.get("stopping"):
                return "ok"
            if action == "pause":
                proc.send_signal(signal.SIGUSR1)
                current["paused"] = True
            elif action == "resume":
                proc.send_signal(signal.SIGUSR2)
                current["paused"] = False
            elif action == "stop":
                proc.terminate()
                current["stopping"], current["paused"] = True, False
                threading.Thread(target=self._kill_later, args=(proc, grace), daemon=True).start()
            else:
                raise ValueError(action)
        print(f"dashboard: {action} requested for the running sync", flush=True)
        return "ok"

    @staticmethod
    def _kill_later(proc, grace):
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            print("dashboard: the sync did not stop in time; ending it", flush=True)
            proc.kill()

    def stop(self, grace=STOP_GRACE):
        """Stop scheduling and terminate a running sync (SIGTERM, then SIGKILL)."""
        with self.cond:
            self.stopping = True
            proc = self.proc
            self.cond.notify_all()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def snapshot(self):
        with self.cond:
            return {
                "current": dict(self.current) if self.current else None,
                "last": dict(self.last) if self.last else None,
                "pending": dict(self.pending) if self.pending else None,
                "next_run": self.next_run,
                "stopping": self.stopping,
                "output": list(self.output),
            }


# Reading the sync's files


INDEX_INFO_FILE = "amazon_index_info.json"
RESCAN_FLAG = "amazon_rescan"


def read_index_info(state_dir):
    """The sync's summary of its Amazon library index (small file), or None."""
    try:
        data = json.loads((Path(state_dir) / INDEX_INFO_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    info = None
    if isinstance(data, dict):
        info = {k: data.get(k) for k in ("items", "albums", "full_at", "updated_at", "last_mode", "incremental")
                if isinstance(data.get(k), (int, str, bool)) and not (k in ("items", "albums")
                                                                      and isinstance(data.get(k), bool))}
    rescan = (Path(state_dir) / RESCAN_FLAG).exists()
    if info is None and not rescan:
        return None
    return {**(info or {}), "rescan_requested": rescan}


# Backup and restore -------------------------------------------------------------------
#
# One zip file with everything the sync has learned (which photo is which Amazon file, the
# Amazon library index, settings, conflict decisions, the look), so a new container or lost
# appdata carries on where the old one stopped instead of reading and matching everything
# again. The Amazon sign-in is only included when asked for (it opens the Amazon account);
# the dashboard password, the log and the preview cache never are.

BACKUP_FORMAT = 1
PREVIEW_DIR = "previews"  # preview cache in STATE_DIR (never backed up)
BACKUP_FILES = ("settings.json", "state.json", "amazon_index.json", "amazon_index_info.json",
                "conflicts.json", "conflict_decisions.json", "ui.json", "errors_cleared.json")
BACKUP_DIR = "backups"  # in STATE_DIR: the copy of the current files saved before each restore
BACKUP_KEEP = 3  # copies kept there
MAX_BACKUP_UPLOAD = 1024 * 1024 * 1024  # bytes accepted for a restore
MAX_BACKUP_MEMBER = 512 * 1024 * 1024  # one file inside the zip, unpacked


class BackupError(Exception):
    """A backup that can't be restored (the message is shown on the dashboard)."""


def backup_name(now=None):
    stamp = (now or datetime.now()).strftime("%Y-%m-%d-%H%M")
    return f"folder-amazon-sync-backup-{stamp}.zip"


def write_backup(state_dir, out, include_signin, version):
    """Write a backup zip of STATE_DIR to the path `out`. Returns its manifest."""
    state_dir = Path(state_dir)
    names = [n for n in BACKUP_FILES if (state_dir / n).is_file()]
    if include_signin and (state_dir / DEVICE_FILE_NAME).is_file():
        names.append(DEVICE_FILE_NAME)
    try:
        synced = json.loads((state_dir / "state.json").read_text(encoding="utf-8")).get("synced")
        photos = len(synced) if isinstance(synced, dict) else 0
    except (OSError, ValueError, AttributeError):
        photos = 0
    manifest = {"app": APP_NAME, "format": BACKUP_FORMAT, "version": version,
                "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "files": names, "signin": DEVICE_FILE_NAME in names, "photos": photos}
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=2))
        for name in names:
            z.write(state_dir / name, name)
    return manifest


def _member_json(z, info):
    if info.file_size > MAX_BACKUP_MEMBER:
        raise BackupError(f"{info.filename} in the backup is too large.")
    with z.open(info) as f:
        data = f.read(MAX_BACKUP_MEMBER + 1)
    if len(data) > MAX_BACKUP_MEMBER:
        raise BackupError(f"{info.filename} in the backup is too large.")
    try:
        parsed = json.loads(data)
    except ValueError:
        raise BackupError(f"{info.filename} in the backup is damaged.") from None
    if not isinstance(parsed, dict):
        raise BackupError(f"{info.filename} in the backup is damaged.")
    return data, parsed


def read_backup(path, state_version):
    """Check a backup zip. Returns (manifest, {file name: bytes}); raises BackupError."""
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        raise BackupError("This is not a Folder-Amazon-Sync backup (not a zip file).") from None
    allowed = set(BACKUP_FILES) | {DEVICE_FILE_NAME}
    files, parsed = {}, {}
    with z:
        infos = {i.filename: i for i in z.infolist() if not i.is_dir()}
        if "manifest.json" not in infos:
            raise BackupError("This is not a Folder-Amazon-Sync backup (no manifest.json).")
        try:
            _, manifest = _member_json(z, infos.pop("manifest.json"))
        except BackupError:
            raise BackupError("This is not a Folder-Amazon-Sync backup (damaged manifest.json).") from None
        if manifest.get("app") != APP_NAME:
            raise BackupError("This is not a Folder-Amazon-Sync backup.")
        if manifest.get("format") != BACKUP_FORMAT:
            raise BackupError("This backup was made by a newer version of Folder-Amazon-Sync; update first.")
        for name, info in infos.items():
            if name not in allowed:
                raise BackupError(f"The backup holds a file it shouldn't: {name[:80]}")
            try:
                files[name], parsed[name] = _member_json(z, info)
            except zipfile.BadZipFile:
                raise BackupError(f"{name} in the backup is damaged.") from None
    if "state.json" not in files:
        raise BackupError("The backup has no sync state (state.json).")
    if parsed["state.json"].get("version") != state_version:
        raise BackupError("The sync state in this backup is from a different version of Folder-Amazon-Sync.")
    if "settings.json" in parsed and not isinstance(parsed["settings.json"].get("values"), dict):
        raise BackupError("settings.json in the backup is damaged.")
    return manifest, files


def _write_private(path, data):
    """Write bytes atomically with mode 0600."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# Run summary: STATE_DIR/run_report.json, written by folder_sync.py at the end of every run.
# Labels for its categories: (after a run, after a dry run).
REPORT_FILE_NAME = "run_report.json"
WIPE_PHRASE = "DELETE EVERYTHING"  # typed to confirm Delete everything on Amazon
TRASH_PHRASE = "EMPTY TRASH"  # typed to confirm Empty the Amazon trash (deletes for good)
REPORT_LABELS = {
    "upload": ("New photos uploaded", "New photos to upload"),
    "update": ("Changed photos uploaded again", "Changed photos to upload again"),
    "adopted": ("Already on Amazon (linked, not uploaded)", "Already on Amazon (to link)"),
    "moved": ("Moved or renamed in your folder (Amazon copy kept)", "Moved or renamed in your folder (Amazon copy kept)"),
    "download": ("Downloaded from Amazon", "To download from Amazon"),
    "linked": ("Linked to identical copies", "To link to identical copies"),
    "album_move": ("Moved in your folder to follow albums", "To move in your folder to follow albums"),
    "folders": ("Amazon folders made", "Amazon folders to make"),
    "folders_removed": ("Empty Amazon folders moved to the trash", "Empty Amazon folders to move to the trash"),
    "placed": ("Moved into their Amazon folder", "To move into their Amazon folder"),
    "reupload": ("Uploaded again (gone from Amazon)", "To upload again (gone from Amazon)"),
    "delete_amazon": ("Deleted on Amazon", "To delete on Amazon"),
    "albums": ("Album changes", "Album changes"),
    "albums_ok": ("Albums already complete", "Albums already complete"),
    "wiped": ("Moved to the Amazon trash", "To move to the Amazon trash"),
    "purged": ("Deleted for good from the Amazon trash", "In the Amazon trash (would be deleted for good)"),
    "conflicts": ("New questions on the Conflicts tab", "New questions for the Conflicts tab"),
    "decisions": ("Conflict decisions applied", "Conflict decisions to apply"),
    "skipped": ("Skipped", "Skipped"),
    "held_back": ("Held back (deletion safety)", "Held back (deletion safety)"),
    "errors": ("Errors", "Errors"),
    "warnings": ("Warnings", "Warnings"),
}
REPORT_PAGE_ITEMS = 200  # items per category sent to the page; the CSV has them all


def read_report(state_dir, limit=REPORT_PAGE_ITEMS):
    """The last run's report with labels, at most `limit` items per category (None: all)."""
    try:
        report = json.loads((Path(state_dir) / REPORT_FILE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict) or not isinstance(report.get("categories"), list):
        return None
    dry = bool(report.get("dry_run"))
    categories = []
    for cat in report["categories"]:
        if not isinstance(cat, dict) or cat.get("key") not in REPORT_LABELS:
            continue
        items = [i for i in cat.get("items") or [] if isinstance(i, list) and i]
        shown = items if limit is None else items[:limit]
        categories.append({"key": cat["key"], "label": REPORT_LABELS[cat["key"]][1 if dry else 0],
                           "count": int(cat.get("count") or len(items)), "items": shown,
                           "more": int(cat.get("count") or len(items)) - len(shown)})
    return {**{k: report.get(k) for k in ("app_version", "kind", "dry_run", "two_way", "started_at",
                                          "finished_at", "exit_code", "scan")},
            "categories": categories}


def report_csv(report):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["What", "Photo, album or message", "Detail"])
    for cat in report["categories"]:
        for item in cat["items"]:
            # a leading =, +, - or @ would be a formula in a spreadsheet
            cells = [str(c) for c in item] + [""] * (2 - len(item))
            writer.writerow([cat["label"], *("'" + c if c[:1] in "=+-@" else c for c in cells[:2])])
    return out.getvalue()


def read_status_file(state_dir):
    try:
        with open(state_dir / STATUS_FILE_NAME, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


CONFLICTS_FILE_NAME = "conflicts.json"
DECISIONS_FILE_NAME = "conflict_decisions.json"
CONFLICT_ACTIONS = {
    "deleted_locally": ("delete_on_amazon", "restore_locally", "keep_on_amazon_only"),
    "deleted_on_amazon": ("upload_again", "delete_locally", "keep_locally_only"),
    "different": ("use_local", "use_amazon", "accept"),
    "album_choice": ("keep_here",),  # and "move:<album id>" for each of the conflict's options
    "same_name": ("keep_folder", "download_copy"),
}


def action_fits(conflict, action):
    """Whether a decision is one of the choices for this conflict."""
    if not isinstance(action, str):
        return False
    if action in CONFLICT_ACTIONS.get(conflict.get("kind"), ()):
        return True
    return (conflict.get("kind") == "album_choice" and action.startswith("move:")
            and any(isinstance(o, list) and o and action == f"move:{o[0]}" for o in conflict.get("options") or []))


def read_conflicts(state_dir):
    """(conflicts, updated_at) from the sync's conflicts.json; empty when missing or invalid."""
    try:
        with open(state_dir / CONFLICTS_FILE_NAME, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return [], None
    items = data.get("conflicts") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return [], None
    good = [c for c in items if isinstance(c, dict) and isinstance(c.get("id"), str)
            and c.get("kind") in CONFLICT_ACTIONS]
    return good, data.get("updated_at")


def read_conflict_folders(state_dir):
    """{folder: tracked photos} from conflicts.json (see folder_sync._conflict_folder_counts)."""
    try:
        with open(state_dir / CONFLICTS_FILE_NAME, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    folders = data.get("folders") if isinstance(data, dict) else None
    if not isinstance(folders, dict):
        return {}
    return {k: v for k, v in folders.items() if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)}


def read_decisions(state_dir):
    try:
        with open(state_dir / DECISIONS_FILE_NAME, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    decisions = data.get("decisions") if isinstance(data, dict) else None
    if not isinstance(decisions, dict):
        return {}
    return {k: v for k, v in decisions.items() if isinstance(k, str) and isinstance(v, str)}


def clear_log(state_dir):
    """Empty folder-sync.log (a running sync keeps appending to it) and delete its rotated copies."""
    path = Path(state_dir) / LOG_FILE_NAME
    if path.exists():
        with open(path, "r+b") as f:
            f.truncate(0)
    for n in range(1, 10):
        Path(f"{path}.{n}").unlink(missing_ok=True)
    (Path(state_dir) / ERRORS_CLEARED_FILE).unlink(missing_ok=True)


def read_log_tail(state_dir, lines=200, max_bytes=256 * 1024):
    path = state_dir / LOG_FILE_NAME
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    text = data.decode("utf-8", "replace").splitlines()
    if size > max_bytes and text:
        text = text[1:]  # first line is probably cut
    return text[-lines:]


_ANY_LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:,\d+)? \[([A-Z]+)\] (.*)$")
_RUN_START = re.compile(r"^Folder-Amazon-Sync [\w.+-]+: ")


def run_activity(log_lines, limit=5):
    """The newest log lines of the run in progress (after its start line), newest last:
    [{time, level, text}], for the live status box."""
    out = []
    for line in reversed(log_lines):
        m = _ANY_LOG_LINE.match(line)
        if not m:
            continue
        if _RUN_START.match(m.group(3)):
            break
        if len(out) < limit:
            out.append({"time": m.group(1)[11:], "level": m.group(2).lower(), "text": m.group(3).strip()[:300]})
    return out[::-1]


_LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:,\d+)? \[(ERROR|WARNING)\] (.*)$")


ERRORS_CLEARED_FILE = "errors_cleared.json"


def read_errors_cleared(state_dir):
    """Log time (as written in the log) up to which Recent errors was cleared, or None."""
    try:
        value = json.loads((Path(state_dir) / ERRORS_CLEARED_FILE).read_text(encoding="utf-8")).get("through")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", value) else None


def recent_errors(log_lines, output_lines, limit=30, cleared_through=None):
    """ERROR/WARNING lines from the log (newest first), plus startup errors from the last run.
    Lines up to `cleared_through` (the Clear button on Recent errors) are left out."""
    found = []
    for line in log_lines:
        m = _LOG_LINE.match(line)
        if m and not (cleared_through and m.group(1) <= cleared_through):
            found.append({"time": m.group(1), "level": m.group(2).lower(), "message": m.group(3)[:1000]})
    for line in output_lines:
        if line.startswith("Error:"):  # config errors happen before the log file exists
            found.append({"time": None, "level": "error", "message": line[:1000]})
    return list(reversed(found))[:limit]


def _fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


# The app (state shared by all request handlers)


def read_version():
    """The running release (VERSION file next to the code in the image, repo root otherwise)."""
    for candidate in (APP_DIR / "VERSION", APP_DIR.parent / "VERSION"):
        try:
            return candidate.read_text(encoding="utf-8").strip() or "unknown"
        except OSError:
            continue
    return "unknown"


_CHANGELOG_CACHE: dict = {}
_CHANGELOG_HEAD = re.compile(r"^## \[(\d+\.\d+\.\d+)\](?: - (\d{4}-\d\d-\d\d))?\s*$")


def parse_changelog(text):
    """CHANGELOG.md -> [{"version", "date", "groups": [{"title", "items": [text]}]}], newest
    first. Bullets that continue over several lines are joined; markdown stays (the page
    renders bold, code and links itself)."""
    versions, group, item, para = [], None, None, False
    for line in text.splitlines():
        head = _CHANGELOG_HEAD.match(line)
        if head:
            versions.append({"version": head.group(1), "date": head.group(2) or "", "groups": []})
            group = item = None
            continue
        if not versions:
            continue
        if line.startswith("## "):  # anything else at that level ends the versions
            break
        if line.startswith("### "):
            group = {"title": line[4:].strip()[:60], "items": []}
            versions[-1]["groups"].append(group)
            item = None
            continue
        bullet = re.match(r"^[-*] (.*)$", line)
        if bullet:
            if group is None:
                group = {"title": "", "items": []}
                versions[-1]["groups"].append(group)
            group["items"].append(bullet.group(1).strip())
            item = len(group["items"]) - 1
        elif line.strip() and item is not None and (line.startswith((" ", "\t")) or para):
            group["items"][item] = f"{group['items'][item]} {line.strip()}"
        elif not line.strip():
            para = False  # a blank line ends a paragraph
            continue
        elif group is not None and not line.startswith(("|", "#")):  # a paragraph counts as one item
            group["items"].append(line.strip())
            item, para = len(group["items"]) - 1, True
            continue
        else:
            item = None
        para = False
    return versions


def read_changelog():
    """The changelog shipped next to the code (image) or at the repo root, parsed; cached."""
    for candidate in (APP_DIR / "CHANGELOG.md", APP_DIR.parent / "CHANGELOG.md"):
        try:
            mtime = candidate.stat().st_mtime
        except OSError:
            continue
        if _CHANGELOG_CACHE.get("key") != (str(candidate), mtime):
            text = candidate.read_text(encoding="utf-8", errors="replace")
            _CHANGELOG_CACHE.update(key=(str(candidate), mtime), versions=parse_changelog(text))
        return _CHANGELOG_CACHE["versions"]
    return []


def _version_tuple(text):
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(text or "").strip())
    return tuple(int(g) for g in m.groups()) if m else None


class VersionCheck:
    """Looks up the newest GitHub release in the background; never blocks a request."""

    def __init__(self, current, enabled=True, fetch=None, clock=time.time):
        self.current = current
        self.enabled = enabled
        self.fetch = fetch or self._fetch
        self.clock = clock
        self.latest = None
        self.url = RELEASES_PAGE
        self.checked_at = None
        self.failed = False
        self.stop = threading.Event()

    @staticmethod
    def _fetch():
        req = Request(LATEST_RELEASE_URL, headers={
            "Accept": "application/vnd.github+json", "User-Agent": f"{APP_NAME}-dashboard"})
        with urlopen(req, timeout=10) as resp:
            return json.loads(resp.read(256 * 1024))

    def check(self):
        try:
            data = self.fetch()
            tag = str(data.get("tag_name") or "")
            if _version_tuple(tag) is None:
                raise ValueError("no version tag")
            self.latest = tag.lstrip("v")
            url = str(data.get("html_url") or "")
            self.url = url if url.startswith("https://github.com/") else RELEASES_PAGE
            self.failed = False
        except Exception:  # noqa: BLE001 - offline or rate-limited: try again later
            self.failed = True
        self.checked_at = self.clock()

    def loop(self):
        while not self.stop.is_set():
            if self.enabled:
                self.check()
            self.stop.wait(VERSION_CHECK_INTERVAL)

    def start(self):
        self.started = True
        threading.Thread(target=self.loop, name="version-check", daemon=True).start()

    def set_enabled(self, enabled):
        """VERSION_CHECK changed on the dashboard: check right away when turned on."""
        self.enabled = enabled
        if enabled and getattr(self, "started", False):
            threading.Thread(target=self.check, name="version-check-now", daemon=True).start()

    def status(self):
        now, new = _version_tuple(self.current), _version_tuple(self.latest)
        return {
            "current": self.current,
            "latest": self.latest,
            "update_available": bool(now and new and new > now),
            "url": self.url,
            "checked_at": _ts_epoch(self.checked_at),
            "check_enabled": self.enabled,
            "check_failed": self.failed,
        }


def _ts_epoch(value):
    if value is None:
        return None
    return datetime.fromtimestamp(value, timezone.utc).replace(microsecond=0).isoformat()


LOOK_CHOICES = {
    "theme": ("default", "unraid", "midnight", "nord", "dracula", "solarized", "forest", "rose", "glass",
              "contrast", "terminal", "ocean", "sunset", "lavender", "mocha", "retro", "slate", "sand", "aurora",
              "cherry", "amber"),
    "style": ("classic", "console", "cockpit", "editorial"),
    "density": ("compact", "comfortable", "spacious"),
    "font": ("", "system", "rounded", "serif", "mono", "arial", "helvetica", "verdana", "tahoma", "trebuchet", "segoe", "calibri", "roboto", "opensans", "inter", "ubuntu", "gillsans", "georgia", "times", "palatino", "garamond", "bookman", "courier", "comic"),
    "shadow": ("none", "soft", "strong"),
    "width": ("standard", "wide", "full"),
    "mode": ("auto", "light", "dark"),
}


def clean_look(data):
    """Only known look fields with allowed values (the browser applies them)."""
    look = {}
    for key, allowed in LOOK_CHOICES.items():
        value = data.get(key)
        if isinstance(value, str) and value in allowed:
            look[key] = value
    radius = data.get("radius")
    if isinstance(radius, (int, float)) and not isinstance(radius, bool) and 0 <= radius <= 24:
        look["radius"] = int(radius)
    return look


class AmazonLogin:
    """Device login from the browser: start → (user signs in at Amazon) → finish, or remove.

    Uses the sync module's own steps, so the console command and this dialog behave the
    same. The pending sign-in (PKCE verifier and device serial) stays in this process'
    memory and is never sent to the browser; tokens and codes never leave the server.
    """

    def __init__(self, config):
        self.config = config
        self.pending = None
        self.busy = threading.Lock()  # one start/finish/remove at a time
        self._module = None

    def module(self):
        if self._module is None:
            if str(APP_DIR) not in sys.path:
                sys.path.insert(0, str(APP_DIR))
            self._module = importlib.import_module(SYNC_MODULE)
        return self._module

    def device_file(self):
        return self.config.state_dir / self.module().DEVICE_FILE_NAME

    def status(self):
        try:
            info = dict(self.module().device_login_status(self.device_file()))
        except Exception:  # noqa: BLE001 - status must never break the dashboard
            info = {"active": False, "error": "unavailable"}
        pending = self.pending
        info["pending"] = bool(pending and pending["expires"] > time.time())
        info["marketplace"] = info.get("tld") or self.config.tld
        return {k: v for k, v in info.items() if k in (
            "active", "valid", "device_name", "registered_at", "marketplace", "pending", "error")}

    @contextlib.contextmanager
    def _locked(self):
        """Run one step at a time; a second concurrent request gets LoginBusy (409)."""
        if not self.busy.acquire(blocking=False):
            raise LoginBusy()
        try:
            yield
        finally:
            self.busy.release()

    def start(self):
        with self._locked():
            pending = self.module().start_device_login(self.config.tld)
            pending["expires"] = time.time() + LOGIN_TTL
            self.pending = pending
            return {"url": pending["url"], "marketplace": pending["tld"], "expires_in": LOGIN_TTL}

    def finish(self, address):
        mod = self.module()
        with self._locked():
            pending = self.pending
            if not pending or pending["expires"] < time.time():
                self.pending = None
                raise mod.DeviceLoginError("This sign-in expired or was not started. Start it again.")
            user_agent = self.config.user_agent or mod.DEFAULT_USER_AGENT
            try:
                result = mod.finish_device_login(pending, address, self.device_file(), user_agent)
            except mod.DeviceLoginError as e:
                if e.amazon:  # the code is used up: a new sign-in is needed
                    self.pending = None
                raise
            self.pending = None
            return result

    def remove(self):
        with self._locked():
            self.pending = None
            return self.module().remove_device_login(self.device_file())


PREVIEW_LOCAL_MAX = 40 * 1024 * 1024
PREVIEW_RAW_MAX = 150 * 1024 * 1024  # camera RAW files are read whole to find the picture inside
PREVIEW_SIZE = 800  # pixels, for HEIC thumbnails
BROWSER_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp", "image/avif")
RAW_SUFFIXES = (".3fr", ".ari", ".arw", ".bay", ".cr2", ".cr3", ".crw", ".dcr", ".dng", ".erf", ".fff",
                ".iiq", ".k25", ".kdc", ".mef", ".mos", ".mrw", ".nef", ".nrw", ".orf", ".pef", ".raf",
                ".raw", ".rw2", ".rwl", ".sr2", ".srf", ".srw", ".x3f")


def _jpeg_at(data, start):
    """(start, end) of a JPEG a browser can show (baseline or progressive) beginning at `start`."""
    if data[start:start + 3] != b"\xff\xd8\xff":
        return None
    p, n, sof = start + 2, len(data), False
    while p + 4 <= n:
        if data[p] != 0xFF:
            return None
        marker = data[p + 1]
        if marker == 0xFF:
            p += 1
            continue
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            p += 2
            continue
        length = int.from_bytes(data[p + 2:p + 4], "big")
        if length < 2:
            return None
        if marker in (0xC0, 0xC1, 0xC2):
            sof = True
        elif marker in (0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            return None  # lossless or arithmetic coding (e.g. DNG raw data): browsers can't
        if marker == 0xDA:
            end = data.find(b"\xff\xd9", p + 2 + length)
            return (start, end + 2) if sof and end > 0 else None
        p += 2 + length
    return None


def embedded_jpeg(data, max_candidates=200):
    """The largest browser-viewable JPEG inside a file, e.g. the preview a camera stores in
    every RAW file (CR2, NEF, ARW, DNG, RAF, ORF, RW2, CR3 ...). None when there is none."""
    best, pos, tried = None, 0, 0
    while tried < max_candidates:
        i = data.find(b"\xff\xd8\xff", pos)
        if i < 0:
            break
        tried += 1
        found = _jpeg_at(data, i)
        if found:
            if best is None or found[1] - found[0] > best[1] - best[0]:
                best = found
            pos = found[1]  # thumbnails inside this picture are smaller anyway
        else:
            pos = i + 3
    return data[best[0]:best[1]] if best else None


def heic_thumbnail(path, work_dir):
    """PNG of a HEIC/HEIF picture made by libheif's heif-thumbnailer (in the image), or None."""
    tool = shutil.which("heif-thumbnailer")
    if not tool:
        return None
    out = Path(work_dir) / f".thumb-{secrets.token_hex(8)}.png"
    try:
        subprocess.run([tool, "-s", str(PREVIEW_SIZE), str(path), str(out)], stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=60, check=False)
        data = out.read_bytes()
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        with contextlib.suppress(OSError):
            out.unlink()
    return data if image_type(data[:16]) == "image/png" else None
PREVIEW_CACHE_FILES = 600  # Amazon previews kept in STATE_DIR/previews
PREVIEW_NONE_TTL = 6 * 3600  # "no preview" answers are asked again after this long


def image_type(head):
    """Content type of a picture a browser shows, from its first bytes (as folder_sync.image_type)."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis"):
        return "image/avif"
    if head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"mif1", b"msf1"):
        return "image/heic"
    return None


class Previews:
    """Pictures for the Conflicts tab: the folder's copy (read from the photos folder, only for
    a path named in conflicts.json and inside it) and Amazon's copy (fetched by
    `folder_sync.py preview` with the sync's own sign-in, cached in STATE_DIR/previews)."""

    def __init__(self, config, scheduler):
        self.config = config
        self.scheduler = scheduler
        self.lock = threading.Lock()  # one Amazon fetch at a time

    def _conflict(self, cid):
        if not isinstance(cid, str) or not re.fullmatch(r"[0-9a-f]{6,40}", cid):
            return None
        return next((c for c in read_conflicts(self.config.state_dir)[0] if c.get("id") == cid), None)

    def get(self, cid, side):
        c = self._conflict(cid)
        if c is None or side not in ("local", "amazon"):
            return None
        return self._local(c) if side == "local" else self._amazon(c)

    def _local(self, c):
        rel = c.get("rel")
        if not isinstance(rel, str) or not rel or rel.startswith("/") or "\x00" in rel:
            return None
        root = os.path.realpath(_env("SOURCE_DIR", "/photos", self.config.environ))
        path = os.path.realpath(os.path.join(root, rel))
        if os.path.commonpath([root, path]) != root:
            return None
        try:
            st = os.lstat(path)
            raw = os.path.splitext(path)[1].lower() in RAW_SUFFIXES
            if not stat.S_ISREG(st.st_mode) or st.st_size > (PREVIEW_RAW_MAX if raw else PREVIEW_LOCAL_MAX):
                return None
            with open(path, "rb") as f:
                head = f.read(16)
            kind = image_type(head)
            if kind in BROWSER_TYPES:
                with open(path, "rb") as f:
                    return kind, f.read(PREVIEW_LOCAL_MAX + 1)
            # HEIC or a RAW file: converted once, kept in the cache
            key = hashlib.sha1(f"{path}|{st.st_size}|{st.st_mtime_ns}".encode(), usedforsecurity=False).hexdigest()[:24]
            name = f"local-{key}"
            cached = self._read_cached(name)
            if cached:
                return cached
            self._cache().mkdir(parents=True, exist_ok=True)
            if kind == "image/heic":
                found = ("image/png", heic_thumbnail(path, self._cache()))
            else:
                with open(path, "rb") as f:
                    found = ("image/jpeg", embedded_jpeg(f.read(PREVIEW_RAW_MAX + 1)))
        except OSError:
            return None
        if not found[1]:
            return None
        self._write_cached(name, *found)
        self._prune()
        return found

    def _cache(self):
        return Path(self.config.state_dir) / PREVIEW_DIR

    def _write_cached(self, name, kind, data):
        tmp = self._cache() / f".{name}.tmp"
        tmp.write_bytes(kind.encode() + b"\n" + data)
        os.replace(tmp, self._cache() / f"{name}.img")

    def _read_cached(self, name):
        """A cached picture a browser shows. Amazon files that aren't one yet (HEIC, RAW) are
        converted here once and the cache entry replaced."""
        path = self._cache() / f"{name}.img"
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        kind, _, data = raw.partition(b"\n")
        kind = kind.decode("ascii", "replace")
        if kind in BROWSER_TYPES and image_type(data[:16]) == kind:
            return kind, data
        converted = None
        try:
            if image_type(data[:16]) == "image/heic":
                src = self._cache() / f".{name}.heic"
                src.write_bytes(data)
                try:
                    converted = ("image/png", heic_thumbnail(src, self._cache()))
                finally:
                    src.unlink(missing_ok=True)
            else:
                converted = ("image/jpeg", embedded_jpeg(data))
            if converted[1]:
                self._write_cached(name, *converted)
                return converted
            path.unlink(missing_ok=True)
            (self._cache() / f"{name}.none").write_text("", encoding="utf-8")
        except OSError:
            pass
        return None

    def _amazon(self, c):
        node = c.get("node")
        if not isinstance(node, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", node):
            return None
        cached = self._read_cached(node)
        if cached:
            return cached
        none = self._cache() / f"{node}.none"
        with self.lock:
            cached = self._read_cached(node)
            if cached:
                return cached
            try:
                if time.time() - none.stat().st_mtime < PREVIEW_NONE_TTL:
                    return None
            except OSError:
                pass
            env = dict(self.scheduler.env)
            env["STATE_DIR"] = str(self.config.state_dir)
            try:
                subprocess.run([*self.scheduler.command, "preview", str(self._cache()), node],
                               env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
            except (OSError, subprocess.TimeoutExpired):
                return None
            self._prune()
            return self._read_cached(node)

    def _prune(self):
        try:
            files = sorted(self._cache().iterdir(), key=lambda p: p.stat().st_mtime)
        except OSError:
            return
        for p in files[:max(0, len(files) - PREVIEW_CACHE_FILES)]:
            with contextlib.suppress(OSError):
                p.unlink()


class LoginBusy(Exception):
    pass


class Dashboard:
    def __init__(self, config, scheduler):
        self.config = config
        self.scheduler = scheduler
        self.redact = Redactor(lambda: config.secrets, _DeviceSecrets(config.state_dir))
        self.key = secrets.token_bytes(32)  # per process: sessions end on restart
        self.sessions = {}  # sid -> expiry
        self.failures = {}  # client address -> deque of failure times
        self.last_storage = {}
        self.lock = threading.Lock()
        self.static = self._index_static()
        self.amazon_login = AmazonLogin(config)
        self.previews = Previews(config, scheduler)
        self.version = VersionCheck(read_version(), config.version_check)
        self.store = SettingsStore(config.state_dir)
        self.conflict_lock = threading.Lock()
        self.passwords = PasswordStore(config.state_dir)
        self.verified = set()
        self.password_hash = self._load_password()
        self.look_path = config.state_dir / LOOK_FILE
        self.check_command = [sys.executable, str(APP_DIR / "folder_sync.py"), "check-config"]

    @property
    def auth_enabled(self):
        return bool(self.password_hash)

    def _load_password(self):
        """The saved hash; without auth.json the DASHBOARD_PASSWORD variable (hashed in memory)."""
        exists, stored = self.passwords.load()
        self.password_from_file = exists
        if exists:
            return stored
        return hash_password(self.config.password, 1000) if self.config.password else None

    def check_password(self, given):
        if not self.password_hash or not isinstance(given, str) or not given:
            return False
        key = _digest(given)
        with self.lock:
            if key in self.verified:
                return True
        ok = verify_password(given, self.password_hash)
        if ok:
            with self.lock:
                self.verified.add(key)  # Basic auth on every poll stays fast
        return ok

    def set_password(self, new):
        """Set (str) or remove (None) the password. Every session ends."""
        stored = hash_password(new) if new else None
        self.passwords.save(stored)
        with self.lock:
            self.password_hash = stored
            self.password_from_file = True
            self.verified = set()
            self.sessions.clear()

    # conflicts (photos deleted on only one side, two-way sync)

    def conflicts_view(self):
        items, updated = read_conflicts(self.config.state_dir)
        decisions = read_decisions(self.config.state_dir)
        values = self.config.values()
        out = [{**c, "decision": decisions.get(c["id"]) if action_fits(c, decisions.get(c["id"])) else None}
               for c in items]
        return {"conflicts": out, "updated_at": updated, "folders": read_conflict_folders(self.config.state_dir),
                "folder_albums": values.get("FOLDER_ALBUMS") or "off",
                "two_way": str(values.get("TWO_WAY_SYNC", "")).lower() in ("1", "true", "yes", "on"),
                "local_rule": values.get("TWO_WAY_LOCAL_DELETE" if str(values.get("TWO_WAY_SYNC")) == "true"
                                         else "BACKUP_LOCAL_DELETE"),
                "amazon_rule": values.get("TWO_WAY_AMAZON_DELETE" if str(values.get("TWO_WAY_SYNC")) == "true"
                                          else "BACKUP_AMAZON_DELETE")}

    def save_conflict_decisions(self, sent):
        """Validate and merge decisions. Returns (status, body). Does not start a run."""
        if not isinstance(sent, dict) or not sent:
            return HTTPStatus.BAD_REQUEST, {"error": "No decisions were sent."}
        with self.conflict_lock:
            items, _ = read_conflicts(self.config.state_dir)
            kinds = {c["id"]: c["kind"] for c in items}
            by_id = {c["id"]: c for c in items}
            errors = {}
            for cid, action in sent.items():
                if cid not in kinds:
                    errors[str(cid)] = "This conflict no longer exists."
                elif action is not None and not action_fits(by_id[cid], action):
                    errors[str(cid)] = "This action does not fit this photo."
            if errors:
                return HTTPStatus.BAD_REQUEST, {"error": "Some decisions were not accepted.", "errors": errors}
            merged = {k: v for k, v in read_decisions(self.config.state_dir).items() if k in kinds}
            for cid, action in sent.items():
                if action is None:
                    merged.pop(cid, None)
                else:
                    merged[cid] = action
            path = self.config.state_dir / DECISIONS_FILE_NAME
            tmp = path.with_name("." + DECISIONS_FILE_NAME + ".tmp")
            try:
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"version": 1, "decisions": merged}, f)
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except OSError as e:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"could not save ({e.strerror})"}
        return HTTPStatus.OK, {"status": "saved", "pending": len(merged)}

    # settings

    def settings_view(self):
        """The Settings tab: schema, current values (secrets only as set / not set)."""
        values = self.config.values()
        saved = self.config.saved
        shown = {}
        for key, field in SETTINGS_BY_KEY.items():
            shown[key] = {"set": bool(values[key])} if field["type"] == "secret" else values[key]
        return {
            "sections": [{"id": sid, "title": title,
                          "fields": [{k: v for k, v in f.items() if k != "section"}
                                     for f in SETTINGS_SCHEMA if f["section"] == sid]}
                         for sid, title in SETTINGS_SECTIONS],
            "values": shown,
            "saved": saved is not None,
            "ignored_variables": ignored_variables(self.config.environ, saved) if saved is not None else [],
            "editable": True,
            "password": {"set": self.auth_enabled,
                         "variable_ignored": bool(self.password_from_file and self.config.password
                                                  and not self.check_password(self.config.password))},
            "live": sorted(LIVE_SETTINGS),
            "running": self.scheduler.snapshot()["current"] is not None,
        }

    def check_with_sync(self, values):
        """Run the sync's own configuration check on these values. None, or the problem."""
        env = dict(self.scheduler.env)
        env["STATE_DIR"] = str(self.config.state_dir)
        try:
            proc = subprocess.run(self.check_command, input=json.dumps(values), capture_output=True,
                                  text=True, env=env, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"the settings could not be checked ({type(e).__name__})"
        if proc.returncode == 0:
            return None
        text = (proc.stdout or proc.stderr or "").strip().splitlines()
        message = text[-1] if text else f"check failed (exit code {proc.returncode})"
        return message[7:] if message.startswith("Error: ") else message

    def save_settings(self, changes):
        """Validate and save. Returns (status, body) for the response."""
        if not isinstance(changes, dict) or not changes:
            return HTTPStatus.BAD_REQUEST, {"error": "No settings were sent."}
        with self.store.lock:
            current = self.config.values()
            new = dict(current)
            errors = {}
            for key, raw in changes.items():
                field = SETTINGS_BY_KEY.get(key)
                if field is None:
                    errors[str(key)[:60]] = "Unknown setting."
                    continue
                if field["type"] == "secret" and raw is None:
                    continue  # secrets are never sent back; None keeps the saved one
                value, problem = validate_setting(field, raw)
                if problem:
                    errors[key] = problem
                else:
                    new[key] = value
            if errors:
                return HTTPStatus.BAD_REQUEST, {"error": "Some settings need fixing.", "errors": errors}
            changed = sorted(k for k in SETTINGS_BY_KEY if new[k] != current[k])
            if not changed and self.config.saved is not None:
                return HTTPStatus.OK, {"status": "unchanged", "changed": []}
            try:
                Config(self.config.environ, new)
            except ConfigError as e:
                return HTTPStatus.BAD_REQUEST, self._problem(str(e))
            problem = self.check_with_sync(new)
            if problem:
                return HTTPStatus.BAD_REQUEST, self._problem(problem)
            try:
                self.store.save(new)
            except OSError as e:
                return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Could not save the settings ({e.strerror})."}
            old_interval, old_check = self.config.interval_hours, self.config.version_check
            self.config.reload(new)
            if self.config.interval_hours != old_interval:
                self.scheduler.interval_changed()
            if self.config.version_check != old_check:
                self.version.set_enabled(self.config.version_check)
        print(f"dashboard: settings saved ({', '.join(changed) or 'first save'})", flush=True)
        return HTTPStatus.OK, {
            "status": "saved", "changed": changed,
            "now": [k for k in changed if k in LIVE_SETTINGS],
            "next_run": [k for k in changed if k not in LIVE_SETTINGS or k in ("AP_TLD", "AP_USER_AGENT",
                                                                               "HEALTHCHECK_URL")],
        }

    @staticmethod
    def _problem(message):
        """A problem from the checks, attached to the setting it names when it names one."""
        key = next((k for k in sorted(SETTINGS_BY_KEY, key=len, reverse=True) if k in message), None)
        body = {"error": message}
        if key:
            body["errors"] = {key: message}
        return body

    # appearance (saved on the server so every browser and the login page share it)

    def load_look(self):
        try:
            data = json.loads(self.look_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return clean_look(data) if isinstance(data, dict) else {}

    def save_look(self, data):
        look = clean_look(data)
        tmp = self.look_path.with_name(".ui.json.tmp")
        tmp.write_text(json.dumps(look), encoding="utf-8")
        os.replace(tmp, self.look_path)
        return look

    # backup and restore

    def make_backup(self, include_signin, out=None):
        """Write a backup zip (a temp file in STATE_DIR unless `out` is given). Returns (path, manifest)."""
        if out is None:
            fd, name = tempfile.mkstemp(dir=self.config.state_dir, prefix=".backup-", suffix=".zip")
            os.close(fd)
            out = Path(name)
        try:
            manifest = write_backup(self.config.state_dir, out, include_signin, read_version())
        except BaseException:
            Path(out).unlink(missing_ok=True)
            raise
        return Path(out), manifest

    def _keep_current_files(self):
        """Save the current files to STATE_DIR/backups before a restore; keeps the newest few."""
        folder = self.config.state_dir / BACKUP_DIR
        folder.mkdir(mode=0o700, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
        path, _ = self.make_backup(True, folder / f"before-restore-{stamp}.zip")
        os.chmod(path, 0o600)
        for old in sorted(folder.glob("before-restore-*.zip"))[:-BACKUP_KEEP]:
            old.unlink(missing_ok=True)
        return path

    def restore_backup(self, path, include_signin):
        """Replace the sync's files with a checked backup. Returns a summary; raises BackupError."""
        manifest, files = read_backup(path, self.amazon_login.module().STATE_VERSION)
        settings = None
        if "settings.json" in files:
            values = json.loads(files["settings.json"])["values"]
            settings = {k: str(v) for k, v in values.items() if k in SETTINGS_BY_KEY}
            try:
                Config(self.config.environ, settings)
            except ConfigError as e:
                raise BackupError(f"The settings in the backup can't be used: {e}") from None
        if not self.scheduler.hold():
            raise BackupError("A run is busy. Stop it or wait until it ends, then restore.")
        try:
            state_dir = self.config.state_dir
            kept = self._keep_current_files()
            signin = include_signin and DEVICE_FILE_NAME in files
            with self.store.lock, self.conflict_lock:
                for name in BACKUP_FILES:
                    if name in files:
                        _write_private(state_dir / name, files[name])
                    else:
                        (state_dir / name).unlink(missing_ok=True)
                if signin:
                    _write_private(state_dir / DEVICE_FILE_NAME, files[DEVICE_FILE_NAME])
                shutil.rmtree(state_dir / PREVIEW_DIR, ignore_errors=True)  # its ids may mean other photos now
                old_interval, old_check = self.config.interval_hours, self.config.version_check
                self.config.reload(self.store.load())
            if self.config.interval_hours != old_interval:
                self.scheduler.interval_changed()
            if self.config.version_check != old_check:
                self.version.set_enabled(self.config.version_check)
        finally:
            self.scheduler.release()
        print(f"dashboard: restored a backup from {manifest.get('created', '?')} ({len(files)} file(s)"
              f"{', with the Amazon sign-in' if signin else ''}); the files before it are in {kept}", flush=True)
        photos = manifest.get("photos")
        return {"status": "restored", "created": manifest.get("created"),
                "version": manifest.get("version"),
                "photos": photos if isinstance(photos, int) and not isinstance(photos, bool) else None,
                "signin": signin, "signin_in_backup": DEVICE_FILE_NAME in files,
                "kept": f"{BACKUP_DIR}/{kept.name}"}

    @staticmethod
    def _index_static():
        """Exact map of URL path -> file. Requests are looked up here, never joined to a path."""
        files = {}
        if STATIC_DIR.is_dir():
            for path in STATIC_DIR.rglob("*"):
                if path.is_file() and not path.is_symlink():
                    files["/static/" + path.relative_to(STATIC_DIR).as_posix()] = path
        return files

    # sessions and CSRF

    def new_session(self):
        sid = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            for old in [s for s, exp in self.sessions.items() if exp < now]:
                del self.sessions[old]
            while len(self.sessions) >= MAX_SESSIONS:
                del self.sessions[min(self.sessions, key=self.sessions.get)]
            self.sessions[sid] = now + SESSION_TTL
        return sid

    def valid_session(self, sid):
        if not sid:
            return False
        with self.lock:
            exp = self.sessions.get(sid)
            if exp is None:
                return False
            if exp < time.time():
                del self.sessions[sid]
                return False
            return True

    def end_session(self, sid):
        with self.lock:
            self.sessions.pop(sid, None)

    def csrf_token(self, identity):
        return hmac.new(self.key, b"csrf:" + identity.encode(), hashlib.sha256).hexdigest()

    # login throttling

    def too_many_failures(self, client):
        now = time.time()
        with self.lock:
            q = self.failures.get(client)
            while q and q[0] < now - LOGIN_WINDOW:
                q.popleft()
            return bool(q) and len(q) >= LOGIN_MAX_FAILURES

    def note_failure(self, client):
        with self.lock:
            if len(self.failures) > 1000:
                self.failures.clear()
            self.failures.setdefault(client, deque(maxlen=LOGIN_MAX_FAILURES * 2)).append(time.time())

    # status

    def status(self, include_log=False, log_lines=200):
        snap = self.scheduler.snapshot()
        file_status = read_status_file(self.config.state_dir)
        current, last, pending = snap["current"], snap["last"], snap["pending"]
        running = current is not None
        file_pid = file_status.get("pid")

        progress = None
        phase = None
        dry_setting = str(self.config.values().get("DRY_RUN", "")).lower() in ("1", "true", "yes", "on")
        current_dry = None
        if running:
            # forced by the Dry run button, or the Dry run setting: the sync says which once started
            reported = file_status.get("dry_run") if file_pid == current["pid"] else None
            current_dry = bool(current["dry_run"]) or (bool(reported) if reported is not None else dry_setting)
        progress_at = amazon_busy = None
        if running and file_pid == current["pid"] and file_status.get("state") == "running":
            progress = file_status.get("progress")
            phase = file_status.get("phase")
            progress_at = file_status.get("updated_at") if isinstance(file_status.get("updated_at"), str) else None
            busy = file_status.get("amazon_busy")
            if isinstance(busy, dict) and all(isinstance(busy.get(k), int) for k in ("code", "wait")) \
                    and isinstance(busy.get("since"), str):
                amazon_busy = {"code": busy["code"], "wait": busy["wait"], "since": busy["since"][:40]}

        last_run = None
        if last is not None:
            matches = file_pid is not None and file_pid == last.get("pid")
            last_run = self._run_info(last, file_status if matches else {})
        elif file_status.get("started_at") and not (running and file_pid == current["pid"]):
            # from before this container start
            code = file_status.get("exit_code")
            info = {"started": _ts(file_status.get("started_at")), "finished": _ts(file_status.get("finished_at")),
                    "exit_code": code, "reason": "earlier", "dry_run": bool(file_status.get("dry_run"))}
            last_run = self._run_info(info, file_status)
            if file_status.get("state") == "running" and not running:
                last_run["result"] = "interrupted"
                last_run["result_text"] = "Interrupted (the container stopped during the run)."

        log_tail = read_log_tail(self.config.state_dir, lines=1000)
        errors = recent_errors(log_tail, snap["output"], cleared_through=read_errors_cleared(self.config.state_dir))
        storage = _clean_storage(file_status.get("storage") if isinstance(file_status.get("storage"), dict) else {})
        with self.lock:  # a running sync has not reported usage yet: keep the last known numbers
            if storage:
                self.last_storage = storage
            storage = self.last_storage
        data = {
            "server_time": _now().isoformat(timespec="seconds"),
            "running": running,
            "dry_run_setting": dry_setting,  # the Dry run setting is on: every sync is a dry run
            "stopping": snap["stopping"],
            "current_run": None if not running else {
                "started_at": _iso(current["started"]), "trigger": current["reason"],
                "dry_run": current_dry, "download_only": bool(current.get("download_only")),
                "resolve_only": bool(current.get("resolve_only")), "repair": bool(current.get("repair")),
                "verify": bool(current.get("verify")),
                "amazon_albums": bool(current.get("amazon_albums")),
                "wipe": bool(current.get("wipe")),
                "empty_trash": bool(current.get("empty_trash")),
                "phase": phase, "progress": _clean_progress(progress),
                "progress_at": progress_at,  # when the sync last reported (it does so at least every few s)
                "activity": run_activity(log_tail),
                "amazon_busy": amazon_busy,  # Amazon answered "busy": the run waits {code, wait (s), since}
                # asked for on the dashboard / reached by the sync at a safe point
                "pause_requested": bool(current.get("paused")),
                "paused": bool(current.get("paused")) and bool(file_status.get("paused")),
                "stopping": bool(current.get("stopping")),
            },
            "last_run": last_run,
            "conflicts_open": len(read_conflicts(self.config.state_dir)[0]),
            "amazon_index": read_index_info(self.config.state_dir),
            "next_run_at": _iso(snap["next_run"]),
            "pending": None if not pending else {
                "trigger": pending["reason"], "dry_run": pending["dry_run"],
                "download_only": bool(pending.get("download_only")),
                "resolve_only": bool(pending.get("resolve_only")), "repair": bool(pending.get("repair")),
                "verify": bool(pending.get("verify")), "run_at": _iso(pending["not_before"]),
            },
            "interval_hours": self.config.interval_hours,
            "upload_window": upload_window_state(self.config.window_spec, self.config.window_tz),
            "storage": storage,
            "auth": "password" if self.auth_enabled else "none",
            "actions_enabled": True,
            "webhook": {"enabled": bool(self.config.webhook_secret), "problem": self.config.webhook_problem,
                        "debounce_seconds": self.config.debounce},
            "metrics_enabled": self.config.metrics,
            "mode": "two_way" if self.config._bool("TWO_WAY_SYNC", False) else "backup",
            "first_run": not (self.config.state_dir / "state.json").exists(),  # nothing synced here yet
            "amazon_login": self.amazon_login.status(),
            "version": self.version.status(),
            "recent_errors": errors,
        }
        if include_log:
            data["log"] = log_tail[-log_lines:]
        return data

    @staticmethod
    def _run_info(run, file_status):
        code = run.get("exit_code")
        if code is None:
            result, text = "unknown", "Unknown"
        elif code < 0 or code in (143, 137):
            result, text = "stopped", "Stopped before it finished."
        elif code == 127:
            result, text = "error", "The sync could not be started."
        else:
            result, text = EXIT_MEANINGS.get(code, ("error", f"Exit code {code}"))
        summary = file_status.get("summary") if isinstance(file_status.get("summary"), dict) else None
        if summary is not None:
            summary = {k: summary.get(k) for k in ("uploaded", "deleted", "skipped", "deferred", "errors",
                                                    "tracked", "delete_blocked", "downloaded", "download_bytes",
                                                    "download_skipped", "download_errors", "conflicts", "conflicts_resolved",
                                                    "reuploaded_missing", "trashed_on_amazon", "relinked") if k in summary}
            verify = file_status["summary"].get("verify")
            if isinstance(verify, dict):
                summary["verify"] = {k: v for k, v in verify.items() if isinstance(k, str) and isinstance(v, int)}
            hints = file_status["summary"].get("delete_hints")
            if isinstance(hints, list):
                summary["delete_hints"] = [str(h)[:500] for h in hints[:5]]
        started, finished = run.get("started"), run.get("finished")
        return {
            "started_at": _iso(started), "finished_at": _iso(finished),
            "duration_seconds": round(finished - started, 1) if started and finished else None,
            "exit_code": code, "result": result, "result_text": text,
            "trigger": run.get("reason"), "dry_run": bool(run.get("dry_run")),
            "download_only": bool(run.get("download_only")),
            "resolve_only": bool(run.get("resolve_only")), "repair": bool(run.get("repair")),
            "verify": bool(run.get("verify")), "summary": summary,
        }

    def metrics(self):
        s = self.status()
        out = []

        def metric(name, value, help_text, labels=""):
            if value is None:
                return
            if isinstance(value, bool):
                value = int(value)
            if not any(line.startswith(f"# HELP {name} ") for line in out):
                out.append(f"# HELP {name} {help_text}")
                out.append(f"# TYPE {name} gauge")
            out.append(f"{name}{labels} {value}")

        metric("folder_sync_up", 1, "Dashboard process is running.")
        metric("folder_sync_running", s["running"], "A sync is running.")
        metric("folder_sync_conflicts_open", s["conflicts_open"], "Photos deleted on only one side, waiting for a decision.")
        metric("folder_sync_next_run_timestamp_seconds", _ts(s["next_run_at"]), "Next scheduled run.")
        window = s["upload_window"]
        if window["open"] is not None:
            metric("folder_sync_upload_window_open", window["open"], "Uploads may start now.")
        last = s["last_run"]
        if last:
            metric("folder_sync_last_run_timestamp_seconds", _ts(last["finished_at"]), "End of the last run.")
            metric("folder_sync_last_run_duration_seconds", last["duration_seconds"], "Duration of the last run.")
            if last["exit_code"] is not None:
                metric("folder_sync_last_exit_code", last["exit_code"], "Exit code of the last run.")
            metric("folder_sync_last_run_success", last["result"] == "ok", "Last run succeeded.")
            for key, value in (last["summary"] or {}).items():
                if isinstance(value, int) and not isinstance(value, bool):
                    name = "folder_sync_tracked_assets" if key == "tracked" else f"folder_sync_last_run_{key}"
                    metric(name, value, f"Last run: {key}.")
        for category, values in s["storage"].items():
            if category in ("photo", "video", "other"):
                metric("folder_sync_amazon_storage_bytes", values.get("bytes"), "Amazon storage used.",
                       f'{{category="{category}"}}')
                metric("folder_sync_amazon_storage_files", values.get("count"), "Amazon file count.",
                       f'{{category="{category}"}}')
        return "\n".join(out) + "\n"


def _ts(iso_value):
    parsed = _parse_iso(iso_value) if iso_value else None
    return parsed.timestamp() if parsed else None


def _clean_progress(progress):
    if not isinstance(progress, dict):
        return None
    clean = {k: progress[k] for k in ("done", "total", "uploaded", "downloaded", "skipped", "errors",
                                      "folders", "files", "bytes", "total_bytes", "photos", "step", "round")
             if isinstance(progress.get(k), int) and not isinstance(progress.get(k), bool)}
    if progress.get("kind") in ("upload", "download", "scan", "listing", "albums", "checking", "verify", "wipe",
                                "step", "trash", "placing"):
        clean["kind"] = progress["kind"]
    steps = progress.get("steps")
    if isinstance(steps, list) and 0 < len(steps) <= 12 and all(isinstance(x, str) for x in steps):
        clean["steps"] = [x[:80] for x in steps]
    for key in ("what", "current"):
        if isinstance(progress.get(key), str):
            clean[key] = progress[key][:300]
    if progress.get("finished") is True:
        clean["finished"] = True
    return clean


def _clean_storage(storage):
    clean = {}
    for category in ("photo", "video", "other"):
        values = storage.get(category)
        if isinstance(values, dict) and isinstance(values.get("bytes"), (int, float)):
            clean[category] = {"count": values.get("count"), "bytes": values["bytes"],
                               "size": _fmt_bytes(values["bytes"])}
    return clean


# HTTP


SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self'; font-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",  # no-referrer would make browsers send "Origin: null" on form posts
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

CONTENT_TYPES = {
    ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".txt": "text/plain; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
    ".ico": "image/x-icon", ".json": "application/json", "": "text/plain; charset=utf-8",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "Folder-Amazon-Sync"
    protocol_version = "HTTP/1.1"
    timeout = 20  # seconds per socket operation: slow clients cannot hold a thread forever

    @property
    def app(self) -> Dashboard:
        return self.server.app

    # plumbing

    def version_string(self):
        return self.server_version

    def log_message(self, fmt, *args):  # quiet: only errors are logged, without query strings
        pass

    def log_error(self, fmt, *args):
        pass

    def _log(self, status):
        path = urlsplit(self.path).path[:200]
        print(f"dashboard: {self.command} {path} -> {int(status)} ({self.client_address[0]})", flush=True)

    def _send(self, status, body=b"", content_type="text/plain; charset=utf-8", headers=None, cache=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        if self.command == "HEAD":
            payload = b""
        else:
            payload = body
        if int(status) >= 400 and int(status) not in (401, 404):
            self._log(status)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400" if cache else "no-store")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _json(self, status, data, headers=None):
        self._send(status, json.dumps(data), "application/json; charset=utf-8", headers)

    def _error(self, status, message, headers=None):
        self._json(status, {"error": message}, headers)

    def _redirect(self, location, headers=None):
        h = {"Location": location}
        h.update(headers or {})
        self._send(HTTPStatus.SEE_OTHER, b"", headers=h)

    def _read_body(self, limit=MAX_BODY):
        """Body bytes, or None after an error response (too large, bad length)."""
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            self._error(HTTPStatus.LENGTH_REQUIRED, "Content-Length required")
            return None
        raw = self.headers.get("Content-Length", "0") or "0"
        if not raw.isdigit():
            self._error(HTTPStatus.BAD_REQUEST, "bad Content-Length")
            return None
        length = int(raw)
        if length > limit:
            self.close_connection = True
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body too large")
            return None
        return self.rfile.read(length) if length else b""

    def _cookie(self, name):
        try:
            jar = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        morsel = jar.get(name)
        return morsel.value if morsel else None

    def _client(self):
        return self.client_address[0]

    # auth

    def _identity(self):
        """'session:<sid>' or 'basic' when authenticated, None otherwise ('open' without a password)."""
        if not self.app.auth_enabled:
            return "open"
        sid = self._cookie(COOKIE_NAME)
        if sid and self.app.valid_session(sid):
            return "session:" + sid
        header = self.headers.get("Authorization", "")
        if header[:6].lower() == "basic ":
            try:
                decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                return None
            _, _, password = decoded.partition(":")
            if self.app.too_many_failures(self._client()):
                return None
            if self.app.check_password(password):
                return "basic"
            self.app.note_failure(self._client())
        return None

    def _require_auth(self, html=False):
        identity = self._identity()
        if identity is not None:
            return identity
        if html:
            self._redirect("/login")
        else:
            self._error(HTTPStatus.UNAUTHORIZED, "authentication required",
                        {"WWW-Authenticate": 'Basic realm="Folder-Amazon-Sync", charset="UTF-8"'})
        return None

    def _same_origin(self):
        """Reject cross-site browser requests (defence in depth on top of the CSRF token)."""
        if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        if origin and origin != "null":
            host = self.headers.get("Host", "")
            if urlsplit(origin).netloc != host:
                return False
        elif origin == "null":
            return False
        return True

    def _check_csrf(self, identity, token):
        if identity is None or (identity == "open" and self.app.auth_enabled):
            return False
        expected = self.app.csrf_token(identity)
        return bool(token) and hmac.compare_digest(str(token), expected) and self._same_origin()

    def _authorized(self, form=None):
        """Identity for a request that changes something: signed in, with the CSRF token, from this
        page. None after an error response."""
        identity = self._require_auth()
        if identity is None:
            return None
        token = self.headers.get("X-CSRF-Token") or (form or {}).get("csrf")
        if not self._check_csrf(identity, token):
            self._log(HTTPStatus.FORBIDDEN)
            self._error(HTTPStatus.FORBIDDEN, "invalid CSRF token")
            return None
        return identity

    # backup and restore

    def _backup(self):
        if self._require_auth() is None:
            return
        query = parse_qs(urlsplit(self.path).query)
        signin = query.get("signin", ["0"])[0] == "1"
        try:
            path, _ = self.app.make_backup(signin)
        except OSError as e:
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"could not make the backup ({e.strerror})")
        try:
            size = path.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{backup_name()}"')
            self.send_header("Cache-Control", "no-store")
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                with open(path, "rb") as f:
                    shutil.copyfileobj(f, self.wfile, 1024 * 1024)
        finally:
            path.unlink(missing_ok=True)
        print(f"dashboard: backup downloaded{' (with the Amazon sign-in)' if signin else ''}", flush=True)

    def _restore(self):
        if self._authorized() is None:
            self.close_connection = True
            return
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            self.close_connection = True
            return self._error(HTTPStatus.LENGTH_REQUIRED, "Content-Length required")
        raw = self.headers.get("Content-Length", "") or ""
        if not raw.isdigit() or int(raw) == 0:
            self.close_connection = True
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "No backup file was sent."})
        length = int(raw)
        if length > MAX_BACKUP_UPLOAD:
            self.close_connection = True
            return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "The file is too large for a backup."})
        signin = parse_qs(urlsplit(self.path).query).get("signin", ["0"])[0] == "1"
        fd, name = tempfile.mkstemp(dir=self.app.config.state_dir, prefix=".restore-", suffix=".zip")
        upload = Path(name)
        try:
            with os.fdopen(fd, "wb") as f:
                left = length
                while left:
                    chunk = self.rfile.read(min(left, 1024 * 1024))
                    if not chunk:
                        self.close_connection = True
                        return self._json(HTTPStatus.BAD_REQUEST, {"error": "The upload was cut off."})
                    f.write(chunk)
                    left -= len(chunk)
            try:
                result = self.app.restore_backup(upload, signin)
            except BackupError as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except (OSError, ConfigError) as e:
                return self._json(HTTPStatus.INTERNAL_SERVER_ERROR,
                                  {"error": f"The backup could not be restored ({getattr(e, 'strerror', None) or e})."})
            return self._json(HTTPStatus.OK, result)
        finally:
            upload.unlink(missing_ok=True)

    # routing

    def do_HEAD(self):
        self.do_GET()

    def _host_refused(self):
        """An open dashboard (no password) refuses names a LAN doesn't use (DNS rebinding)."""
        if self.app.auth_enabled or local_host(self.headers.get("Host"), self.app.config.allowed_hosts):
            return False
        self.close_connection = True
        self._error(HTTPStatus.FORBIDDEN, "This dashboard has no password, so it only answers to its IP address "
                    "or a local name. Set a password, or add this name to DASHBOARD_ALLOWED_HOSTS.")
        return True

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/healthz":
            return self._send(HTTPStatus.OK, "ok\n")
        if self._host_refused():
            return
        if path.startswith("/static/"):
            return self._static(path)
        if path == "/favicon.ico":
            return self._send(HTTPStatus.NO_CONTENT)
        if path == "/login":
            if not self.app.auth_enabled:
                return self._redirect("/")
            return self._page("login.html", {"error": ""})
        if path == "/":
            if parse_qs(urlsplit(self.path).query).get("view", [""])[0] == "desktop":
                # the phone view's "Open the full dashboard": remember it for this browser
                return self._redirect("/", {"Set-Cookie": f"{VIEW_COOKIE}=desktop; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax"})
            identity = self._require_auth(html=True)
            if identity is None:
                return
            if self._wants_phone_view():
                return self._redirect("/m")
            return self._page("index.html", {
                "csrf": self.app.csrf_token(identity),
            })
        if path == "/m":
            identity = self._require_auth(html=True)
            if identity is None:
                return
            # opening the phone view on purpose also ends an earlier "full dashboard" choice
            return self._page("m.html", {"csrf": self.app.csrf_token(identity)}, headers={
                "Set-Cookie": f"{VIEW_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"})
        if path == "/api/preview":
            if self._require_auth() is None:
                return
            query = parse_qs(urlsplit(self.path).query)
            cid, side = query.get("id", [""])[0], query.get("side", [""])[0]
            found = self.app.previews.get(cid, side)
            if found is None:
                return self._error(HTTPStatus.NOT_FOUND, "no preview")
            kind, data = found
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=600")
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            return
        if path == "/api/backup":
            return self._backup()
        if path == "/api/changelog":
            if self._require_auth() is None:
                return
            return self._json(HTTPStatus.OK, {"current": self.app.version.current, "versions": read_changelog()})
        if path in ("/api/report", "/api/report.csv"):
            if self._require_auth() is None:
                return
            full = path.endswith(".csv")
            report = read_report(self.app.config.state_dir, None if full else REPORT_PAGE_ITEMS)
            if report is None:
                return self._json(HTTPStatus.OK, {"none": True}) if not full else self._error(
                    HTTPStatus.NOT_FOUND, "no run summary yet")
            if not full:
                return self._json(HTTPStatus.OK, report)
            body = report_csv(report).encode("utf-8-sig")
            stamp = re.sub(r"[^0-9-]", "", str(report.get("finished_at") or ""))[:10] or "last"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition",
                             f'attachment; filename="folder-amazon-sync-run-{stamp}.csv"')
            self.send_header("Cache-Control", "no-store")
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return
        if path == "/api/status":
            if self._require_auth() is None:
                return
            query = parse_qs(urlsplit(self.path).query)
            include_log = query.get("log", ["0"])[0] == "1"
            try:
                lines = max(1, min(int(query.get("lines", ["200"])[0]), 1000))
            except ValueError:
                lines = 200
            return self._json(HTTPStatus.OK, self._scrub(self.app.status(include_log, lines)))
        if path == "/api/settings":
            if self._require_auth() is None:
                return
            return self._json(HTTPStatus.OK, self.app.settings_view())
        if path == "/api/conflicts":
            if self._require_auth() is None:
                return
            return self._json(HTTPStatus.OK, self._scrub(self.app.conflicts_view()))
        if path == "/api/ui/look":
            # public: the login page uses the saved look too (no secrets in it)
            return self._json(HTTPStatus.OK, self.app.load_look())
        if path == "/metrics":
            if not self.app.config.metrics:
                return self._error(HTTPStatus.NOT_FOUND, "not found")
            if self._require_auth() is None:
                return
            body = self.app.redact(self.app.metrics())
            return self._send(HTTPStatus.OK, body, "text/plain; version=0.0.4; charset=utf-8")
        if path in ("/api/trigger", "/api/sync", "/api/download", "/api/repair", "/api/verify", "/api/amazon-albums", "/api/wipe-amazon", "/api/empty-trash", "/api/amazon-rescan", "/api/log/clear", "/api/errors/clear", "/api/restore", "/logout") or path.startswith(("/api/amazon-login/", "/api/run/")):
            return self._error(HTTPStatus.METHOD_NOT_ALLOWED, "use POST", {"Allow": "POST, PUT" if path == "/api/trigger" else "POST"})
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/api/trigger":
            return self._trigger()  # needs the webhook secret, whatever the name
        if self._host_refused():
            return
        return self._post(path)

    def do_PUT(self):
        # some webhook senders can only use PUT
        if urlsplit(self.path).path == "/api/trigger":
            return self._trigger()
        self._error(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")

    def do_DELETE(self):
        self._error(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")

    do_PATCH = do_DELETE

    def _post(self, path):
        if path.startswith("/api/amazon-login/"):
            return self._amazon_login(path.rsplit("/", 1)[1])
        if path == "/api/restore":
            return self._restore()
        body = self._read_body()
        if body is None:
            return
        form = self._form(body)
        if path == "/login":
            return self._login(form)
        if path == "/logout":
            identity = self._identity()
            if not self._check_csrf(identity, form.get("csrf")):
                return self._error(HTTPStatus.FORBIDDEN, "invalid CSRF token")
            if identity and identity.startswith("session:"):
                self.app.end_session(identity[8:])
            return self._redirect("/login", {"Set-Cookie": f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})
        if path == "/api/password":
            return self._password(form)
        if path in ("/api/settings", "/api/ui/look"):
            identity = self._authorized(form)
            if identity is None:
                return
            if path == "/api/ui/look":
                try:
                    return self._json(HTTPStatus.OK, {"status": "saved", "look": self.app.save_look(form)})
                except OSError as e:
                    return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"could not save ({e.strerror})")
            status, result = self.app.save_settings(form.get("values"))
            self._log(status)
            return self._json(status, self._scrub(result))
        if path == "/api/sync":
            identity = self._authorized(form)
            if identity is None:
                return
            dry_run = str(form.get("dry_run", "")).lower() in ("1", "true", "yes", "on")
            result = self.app.scheduler.request_now(dry_run, "dry run button" if dry_run else "sync button")
            self._log(HTTPStatus.ACCEPTED if result == "queued" else HTTPStatus.CONFLICT)
            if result == "queued":
                return self._json(HTTPStatus.ACCEPTED, {"status": "queued", "dry_run": dry_run})
            return self._json(HTTPStatus.CONFLICT, {"status": result, "error": "a sync is already running or queued"})
        if path == "/api/conflicts":
            identity = self._authorized(form)
            if identity is None:
                return
            status, body = self.app.save_conflict_decisions(form.get("decisions"))
            if status != HTTPStatus.OK:
                self._log(status)
                return self._json(status, self._scrub(body))
            result = self.app.scheduler.request_now(False, "conflict decisions", resolve_only=True)
            body["applied"] = "now" if result == "queued" else "next run"
            self._log(HTTPStatus.OK)
            return self._json(HTTPStatus.OK, body)
        if path == "/api/conflicts/apply":
            identity = self._authorized(form)
            if identity is None:
                return
            # carry out the decisions that are already saved, now, without a sync of everything
            with self.app.conflict_lock:
                items, _ = read_conflicts(self.app.config.state_dir)
                saved = read_decisions(self.app.config.state_dir)
            decided = sum(1 for c in items if action_fits(c, saved.get(c["id"])))
            if not decided:
                self._log(HTTPStatus.BAD_REQUEST)
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "There are no saved decisions to carry out."})
            result = self.app.scheduler.request_now(False, "conflict decisions", resolve_only=True)
            self._log(HTTPStatus.ACCEPTED if result == "queued" else HTTPStatus.CONFLICT)
            if result == "queued":
                return self._json(HTTPStatus.ACCEPTED, {"status": "queued", "decisions": decided})
            return self._json(HTTPStatus.CONFLICT, {"status": result, "decisions": decided,
                                                    "error": "a run is already in progress or queued"})
        if path == "/api/amazon-rescan":
            identity = self._authorized(form)
            if identity is None:
                return
            flag = self.app.config.state_dir / RESCAN_FLAG
            try:
                flag.write_text("asked for on the dashboard\n", encoding="utf-8")
            except OSError as e:
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"could not save ({e.strerror})")
            self._log(HTTPStatus.OK)
            return self._json(HTTPStatus.OK, {"status": "requested"})
        if path in ("/api/run/pause", "/api/run/resume", "/api/run/stop"):
            identity = self._authorized(form)
            if identity is None:
                return
            result = self.app.scheduler.control(path.rsplit("/", 1)[1])
            self._log(HTTPStatus.OK if result != "idle" else HTTPStatus.CONFLICT)
            if result == "idle":
                return self._json(HTTPStatus.CONFLICT, {"status": "idle", "error": "nothing is running"})
            return self._json(HTTPStatus.OK, {"status": result})
        if path == "/api/errors/clear":
            identity = self._authorized(form)
            if identity is None:
                return
            times = [m.group(1) for m in map(_LOG_LINE.match, read_log_tail(self.app.config.state_dir, lines=1000)) if m]
            if times:
                path_ = self.app.config.state_dir / ERRORS_CLEARED_FILE
                path_.write_text(json.dumps({"through": max(times)}), encoding="utf-8")
            self.app.scheduler.clear_output()
            self._log(HTTPStatus.OK)
            return self._json(HTTPStatus.OK, {"status": "cleared"})
        if path == "/api/log/clear":
            identity = self._authorized(form)
            if identity is None:
                return
            try:
                clear_log(self.app.config.state_dir)
            except OSError as e:
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"could not clear the log ({e.strerror})")
            self.app.scheduler.clear_output()
            self._log(HTTPStatus.OK)
            return self._json(HTTPStatus.OK, {"status": "cleared"})
        if path == "/api/wipe-amazon":
            identity = self._authorized(form)
            if identity is None:
                return
            dry = str(form.get("dry_run", "")).lower() in ("1", "true", "yes", "on")
            if not dry and form.get("confirm") != WIPE_PHRASE:
                self._log(HTTPStatus.BAD_REQUEST)
                return self._json(HTTPStatus.BAD_REQUEST, {"error": f"Type {WIPE_PHRASE} to confirm."})
            fresh = str(form.get("fresh", "")).lower() in ("1", "true", "yes", "on")
            purge = str(form.get("purge", "")).lower() in ("1", "true", "yes", "on") and not dry
            result = self.app.scheduler.request_now(dry, "delete everything on Amazon" + (" (preview)" if dry else ""),
                                                    wipe=True, wipe_fresh=fresh and not dry, wipe_purge=purge)
            self._log(HTTPStatus.ACCEPTED if result == "queued" else HTTPStatus.CONFLICT)
            if result == "queued":
                if not dry:
                    print(f"dashboard: DELETE EVERYTHING ON AMAZON confirmed{' (then start fresh)' if fresh else ''}"
                          f"{' (then empty the trash)' if purge else ''}", flush=True)
                return self._json(HTTPStatus.ACCEPTED, {"status": "queued", "dry_run": dry, "fresh": fresh and not dry,
                                                        "purge": purge})
            return self._json(HTTPStatus.CONFLICT, {"status": result, "error": "a sync is already running or queued"})
        if path == "/api/empty-trash":
            identity = self._authorized(form)
            if identity is None:
                return
            dry = str(form.get("dry_run", "")).lower() in ("1", "true", "yes", "on")
            if not dry and form.get("confirm") != TRASH_PHRASE:
                self._log(HTTPStatus.BAD_REQUEST)
                return self._json(HTTPStatus.BAD_REQUEST, {"error": f"Type {TRASH_PHRASE} to confirm."})
            result = self.app.scheduler.request_now(dry, "empty the Amazon trash" + (" (preview)" if dry else ""),
                                                    empty_trash=True)
            self._log(HTTPStatus.ACCEPTED if result == "queued" else HTTPStatus.CONFLICT)
            if result == "queued":
                if not dry:
                    print("dashboard: EMPTY THE AMAZON TRASH confirmed", flush=True)
                return self._json(HTTPStatus.ACCEPTED, {"status": "queued", "dry_run": dry})
            return self._json(HTTPStatus.CONFLICT, {"status": result, "error": "a sync is already running or queued"})
        if path == "/api/amazon-albums":
            identity = self._authorized(form)
            if identity is None:
                return
            dry = str(form.get("dry_run", "")).lower() in ("1", "true", "yes", "on")
            result = self.app.scheduler.request_now(dry, "albums from Amazon folders button", amazon_albums=True)
            self._log(HTTPStatus.ACCEPTED if result == "queued" else HTTPStatus.CONFLICT)
            if result == "queued":
                return self._json(HTTPStatus.ACCEPTED, {"status": "queued", "dry_run": dry})
            return self._json(HTTPStatus.CONFLICT, {"status": result, "error": "a sync is already running or queued"})
        if path == "/api/verify":
            identity = self._authorized(form)
            if identity is None:
                return
            result = self.app.scheduler.request_now(False, "verify button", verify=True)
            self._log(HTTPStatus.ACCEPTED if result == "queued" else HTTPStatus.CONFLICT)
            if result == "queued":
                return self._json(HTTPStatus.ACCEPTED, {"status": "queued"})
            return self._json(HTTPStatus.CONFLICT, {"status": result, "error": "a sync is already running or queued"})
        if path == "/api/repair":
            identity = self._authorized(form)
            if identity is None:
                return
            result = self.app.scheduler.request_now(False, "re-upload missing button", repair=True)
            self._log(HTTPStatus.ACCEPTED if result == "queued" else HTTPStatus.CONFLICT)
            if result == "queued":
                return self._json(HTTPStatus.ACCEPTED, {"status": "queued"})
            return self._json(HTTPStatus.CONFLICT, {"status": result, "error": "a sync is already running or queued"})
        if path == "/api/download":
            identity = self._authorized(form)
            if identity is None:
                return
            result = self.app.scheduler.request_now(False, "download button", download_only=True)
            self._log(HTTPStatus.ACCEPTED if result == "queued" else HTTPStatus.CONFLICT)
            if result == "queued":
                return self._json(HTTPStatus.ACCEPTED, {"status": "queued"})
            return self._json(HTTPStatus.CONFLICT, {"status": result, "error": "a sync is already running or queued"})
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def _form(self, body):
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        try:
            if ctype == "application/json":
                data = json.loads(body.decode("utf-8") or "{}")
                return {str(k): v for k, v in data.items()} if isinstance(data, dict) else {}
            if ctype == "application/x-www-form-urlencoded":
                return {k: v[0] for k, v in parse_qs(body.decode("utf-8"), max_num_fields=20).items()}
        except (ValueError, UnicodeDecodeError):
            pass
        return {}

    # handlers

    def _login(self, form):
        if not self.app.auth_enabled:
            return self._redirect("/")
        if not self._same_origin():
            return self._error(HTTPStatus.FORBIDDEN, "cross-site login refused")
        client = self._client()
        if self.app.too_many_failures(client):
            self._log(HTTPStatus.TOO_MANY_REQUESTS)
            return self._page("login.html", {"error": "Too many failed attempts. Wait a few minutes."},
                              status=HTTPStatus.TOO_MANY_REQUESTS)
        if not self.app.check_password(str(form.get("password", ""))):
            self.app.note_failure(client)
            self._log(HTTPStatus.UNAUTHORIZED)
            time.sleep(0.5)
            return self._page("login.html", {"error": "Wrong password."}, status=HTTPStatus.UNAUTHORIZED)
        sid = self.app.new_session()
        cookie = f"{COOKIE_NAME}={sid}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Strict"
        return self._redirect("/", {"Set-Cookie": cookie})

    def _password(self, form):
        """POST /api/password {"current", "new"}: set, change ("new") or remove ("new": "")."""
        identity = self._require_auth()
        if identity is None:
            return
        if not self._check_csrf(identity, self.headers.get("X-CSRF-Token") or form.get("csrf")):
            self._log(HTTPStatus.FORBIDDEN)
            return self._error(HTTPStatus.FORBIDDEN, "invalid CSRF token")
        client = self._client()
        if self.app.auth_enabled:
            # changing or removing it needs the current password again (an open session is not enough)
            if self.app.too_many_failures(client):
                self._log(HTTPStatus.TOO_MANY_REQUESTS)
                return self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Too many failed attempts. Wait a few minutes.",
                                                                 "errors": {"current": "Too many failed attempts."}})
            if not self.app.check_password(form.get("current")):
                self.app.note_failure(client)
                self._log(HTTPStatus.FORBIDDEN)
                return self._json(HTTPStatus.FORBIDDEN, {"error": "The current password is wrong.",
                                                         "errors": {"current": "Wrong password."}})
        new = form.get("new")
        if new in ("", None):
            if not self.app.auth_enabled:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "There is no password to remove.",
                                                           "errors": {"new": "Enter a password."}})
            new = None
        else:
            problem = password_problem(new)
            if problem:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": problem, "errors": {"new": problem}})
        try:
            self.app.set_password(new)
        except OSError as e:
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"could not save the password ({e.strerror})")
        self._log(HTTPStatus.OK)
        if new is None:
            print("dashboard: password removed; the dashboard is open to anyone who can reach it", flush=True)
            return self._json(HTTPStatus.OK, {"status": "removed"},
                              {"Set-Cookie": f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})
        print("dashboard: password changed; other browsers are signed out", flush=True)
        sid = self.app.new_session()
        cookie = f"{COOKIE_NAME}={sid}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Strict"
        return self._json(HTTPStatus.OK, {"status": "set", "csrf": self.app.csrf_token("session:" + sid)},
                          {"Set-Cookie": cookie})

    def _amazon_login(self, action):
        """POST /api/amazon-login/{start,finish,remove}: needs the password and a CSRF token."""
        body = self._read_body(MAX_LOGIN_ADDRESS + 1024)
        if body is None:
            return
        if action not in ("start", "finish", "remove"):
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        identity = self._require_auth()
        if identity is None:
            return
        form = self._form(body)
        if not self._check_csrf(identity, self.headers.get("X-CSRF-Token") or form.get("csrf")):
            self._log(HTTPStatus.FORBIDDEN)
            return self._error(HTTPStatus.FORBIDDEN, "invalid CSRF token")
        login = self.app.amazon_login
        try:
            mod = login.module()
        except Exception:  # noqa: BLE001
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "the sync module could not be loaded")
        try:
            if action == "start":
                return self._json(HTTPStatus.OK, login.start())
            if action == "finish":
                address = form.get("address")
                if not isinstance(address, str) or not address.strip() or len(address) > MAX_LOGIN_ADDRESS:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": "Paste the complete address from the Amazon page."})
                result = login.finish(address.strip())
                print(f"dashboard: Amazon device login saved (device \"{result['device_name']}\")", flush=True)
                # the run at container start failed without a sign-in: sync now instead of
                # waiting for the next scheduled run (DRY_RUN still applies)
                sync = self.app.scheduler.request_now(False, "sign-in")
                return self._json(HTTPStatus.OK, self._scrub({"status": "ok", "sync": sync, **result}))
            ok, message = login.remove()
            print("dashboard: Amazon device login removed", flush=True)
            return self._json(HTTPStatus.OK, self._scrub({"status": "ok" if ok else "partial", "message": message}))
        except LoginBusy:
            return self._json(HTTPStatus.CONFLICT, {"error": "Another Amazon sign-in step is running. Try again in a moment."})
        except mod.DeviceLoginError as e:
            status = HTTPStatus.BAD_GATEWAY if e.amazon else HTTPStatus.BAD_REQUEST
            return self._json(status, self._scrub({"error": str(e)}))
        except Exception as e:  # noqa: BLE001 - never leak details or tracebacks
            print(f"dashboard: Amazon sign-in failed ({type(e).__name__})", flush=True)
            return self._json(HTTPStatus.BAD_GATEWAY, {"error": f"Amazon sign-in failed ({type(e).__name__}). See the container log."})

    def _trigger(self):
        secret = self.app.config.webhook_secret
        if not secret:
            self.close_connection = True
            return self._error(HTTPStatus.SERVICE_UNAVAILABLE, "trigger endpoint disabled (set WEBHOOK_SECRET)")
        client = self._client()
        if self.app.too_many_failures(client):
            self._log(HTTPStatus.TOO_MANY_REQUESTS)
            self.close_connection = True
            return self._error(HTTPStatus.TOO_MANY_REQUESTS, "too many failed attempts")
        header = self.headers.get("Authorization", "")
        token = header[7:].strip() if header[:7].lower() == "bearer " else ""
        if not _same_secret(token, secret):
            self.app.note_failure(client)
            self._log(HTTPStatus.UNAUTHORIZED)
            self.close_connection = True
            return self._error(HTTPStatus.UNAUTHORIZED, "invalid token", {"WWW-Authenticate": "Bearer"})
        body = self._read_body(MAX_TRIGGER_BODY)
        if body is None:
            return
        result, run_at = self.app.scheduler.request_debounced("webhook")
        if result == "stopping":
            return self._error(HTTPStatus.SERVICE_UNAVAILABLE, "shutting down")
        print(f"dashboard: webhook trigger{_describe_trigger(body)} from {client}: sync {result}, "
              f"starts at {_iso(run_at)} at the earliest", flush=True)
        return self._json(HTTPStatus.ACCEPTED, {"status": "accepted", "run_at": _iso(run_at)})

    def _static(self, path):
        file = self.app.static.get(unquote(path))
        if file is None:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        try:
            body = file.read_bytes()
        except OSError:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        ctype = CONTENT_TYPES.get(file.suffix, "application/octet-stream")
        return self._send(HTTPStatus.OK, body, ctype, cache=UI_SDK_PATH in path)

    def _page(self, name, values, status=HTTPStatus.OK, headers=None):
        template = (STATIC_DIR / name).read_text(encoding="utf-8")
        values = {**values, "ui": UI_SDK_PATH}
        for key, value in values.items():
            template = template.replace("{{" + key + "}}", _html_escape(str(value)))
        self._send(status, self._scrub(template), "text/html; charset=utf-8", headers)

    def _wants_phone_view(self):
        """True for a phone that has not chosen the full dashboard (cookie set by /?view=desktop)."""
        if self._cookie(VIEW_COOKIE) == "desktop":
            return False
        agent = self.headers.get("User-Agent", "")
        return bool(PHONE_AGENT.search(agent)) and not TABLET_AGENT.search(agent)

    def _scrub(self, data):
        """Last line of defence: no configured secret value leaves in any response."""
        if isinstance(data, str):
            return self.app.redact(data)
        if isinstance(data, dict):
            return {key: self._scrub(value) for key, value in data.items()}
        if isinstance(data, list):
            return [self._scrub(value) for value in data]
        return data


_SAFE_EVENT = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_SAFE_ID = re.compile(r"[0-9a-fA-F-]{8,64}")


def _describe_trigger(body):
    """' (<event>, asset <id>)' from a JSON webhook payload, else ''.

    The body is never validated or rejected; only these two fields are read, and only
    when they look like an event name and an ID (never file names or paths).
    """
    try:
        data = json.loads(body.decode("utf-8")) if body else None
    except (ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    parts = []
    event = data.get("trigger")
    if isinstance(event, str) and _SAFE_EVENT.fullmatch(event):
        parts.append(event)
    asset = data["data"].get("asset") if isinstance(data.get("data"), dict) else None
    asset_id = asset.get("id") if isinstance(asset, dict) else None
    if isinstance(asset_id, str) and _SAFE_ID.fullmatch(asset_id):
        parts.append(f"asset {asset_id}")
    return f" ({', '.join(parts)})" if parts else ""


def _html_escape(value):
    return (value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#x27;"))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, address, app):
        self.app = app
        super().__init__(address, Handler)


def make_server(config, command, env=None, host=None, port=None):
    scheduler = Scheduler(command, config, env=env)
    app = Dashboard(config, scheduler)
    server = Server((host if host is not None else config.bind, config.port if port is None else port), app)
    return server, app, scheduler


def ensure_settings(environ=None):
    """First start with the dashboard: copy the container variables into settings.json once."""
    environ = dict(os.environ if environ is None else environ)
    state_dir = Path(_env("STATE_DIR", "/data", environ))
    passwords = PasswordStore(state_dir)
    if not passwords.load()[0]:
        password = _env("DASHBOARD_PASSWORD", None, environ)
        if password:
            passwords.save(hash_password(password))
            print(f"dashboard: the dashboard password is now kept (hashed) in {passwords.path}; change or "
                  "remove it on the Settings tab. DASHBOARD_PASSWORD is no longer read", flush=True)
    store = SettingsStore(state_dir)
    if store.exists():
        return False
    store.save(initial_settings(environ, state_dir))
    print(f"dashboard: settings are now kept in {store.path} and changed on the dashboard's Settings tab; "
          "container variables for them are no longer read", flush=True)
    return True


def main():
    try:
        ensure_settings()
        config = Config()
    except OSError as e:
        print(f"Error: cannot write the settings file: {e}", file=sys.stderr)
        if isinstance(e, PermissionError):
            print(f"The Data folder ({os.environ.get('STATE_DIR', '/data')}) must be writable by the container's "
                  f"user ({os.getuid()}:{os.getgid()}). On Unraid: chown 99:100 /mnt/user/appdata/folder-amazon-sync, "
                  "then start the container again.", file=sys.stderr)
        return 1
    except ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    if config.webhook_problem:
        print(f"Warning: {config.webhook_problem}", file=sys.stderr)
    command = [sys.executable, str(APP_DIR / "folder_sync.py")]
    try:
        server, app, scheduler = make_server(config, command)
    except OSError as e:
        print(f"Error: cannot listen on port {config.port}: {e.strerror}", file=sys.stderr)
        return 1

    stop_requested = []

    def on_signal(signum, _frame):
        stop_requested.append(signum)  # only set a flag: the main loop does the work

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    app.version.start()
    sched_thread = threading.Thread(target=scheduler.loop, name="scheduler", daemon=True)
    sched_thread.start()
    mode = "password required" if app.auth_enabled else "OPEN: no password, anyone who can reach it can use it"
    print(f"{APP_NAME} {app.version.current} starting. Interval: every {config.interval_hours}h. "
          f"Dashboard on port {config.port} ({mode}); webhook trigger "
          f"{'enabled' if config.webhook_secret else 'disabled'}.", flush=True)

    while not stop_requested and sched_thread.is_alive():
        time.sleep(0.2)
    print("Stopping...", flush=True)
    scheduler.stop()
    sched_thread.join(timeout=STOP_GRACE + 2)
    server.shutdown()
    server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
