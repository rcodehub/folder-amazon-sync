#!/usr/bin/env python3
"""
Folder-Amazon-Sync: back up a local folder to Amazon Photos.

Backs up photos (and optionally videos) from a local folder to Amazon Photos
using the (unofficial) Amazon Drive v1 API directly. Zero external
dependencies - stdlib only.

Features:
  - One-way sync from SOURCE_DIR (e.g. an Unraid share mounted read-only)
    into Amazon Photos, optionally into a destination folder
    (AP_PARENT_FOLDER), one combined album (AP_ALBUM_NAME) and one album per
    subfolder (FOLDER_ALBUMS=top|full)
  - Two sync modes: 'accumulate' (default: files stay on Amazon after they are
    deleted locally) and 'mirror' (local deletions are moved to the Amazon
    trash) - guarded by a deletion brake and by a check that the folder scan
    was complete. In accumulate mode nothing is deleted unless an explicit
    PRUNE_MODE policy selects it.
  - Changed files are uploaded again; moved or renamed files are recognised by
    size + MD5 and keep their Amazon copy instead of being uploaded twice
  - Filters (media types, RAW, size, exclude patterns), files still being
    copied are left for a later run (MIN_FILE_AGE_SECONDS)
  - Upload window, bandwidth cap, video budget, parallel uploads, retries
  - State tracking: maps relative file paths → Amazon node IDs in a JSON file
  - Deduplication: upload conflicts are resolved by MD5 so existing Amazon
    nodes are adopted, not duplicated
  - Region aware: amazon.de by default, any TLD via AP_TLD
  - Amazon sign-in: register once as a device of the Amazon account (dashboard
    "Sign in to Amazon"); fresh cookies are fetched before every run
"""

import base64
import errno
import fnmatch
import getpass
import gzip
import hashlib
import json
import logging
import logging.handlers
import math
import mimetypes
import os
import random
import re
import shutil
import signal
import stat
import zlib
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.request import HTTPRedirectHandler, Request, build_opener, install_opener, urlopen

# Constants

APP_NAME = "Folder-Amazon-Sync"


def read_version() -> str:
    """The release in the VERSION file (/app/VERSION in the image, the repo root otherwise)."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "VERSION", here.parent / "VERSION"):
        try:
            return candidate.read_text(encoding="utf-8").strip() or "unknown"
        except OSError:
            continue
    return "unknown"


__version__ = read_version()

AMAZON_BASE_PARAMS = "asset=ALL&tempLink=false&resourceVersion=V2&ContentType=JSON"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)

# Upload hosts per region, taken from the amazon-photos library
# (trevorhobenshield/amazon_photos, AmazonPhotos.determine_cdproxy).
AMAZON_CONTENT_NA = "https://content-na.drive.amazonaws.com/cdproxy"
AMAZON_CONTENT_EU = "https://content-eu.drive.amazonaws.com/cdproxy"
NA_TLDS = {"com", "ca"}
EU_TLDS = {
    "at", "be", "bg", "hr", "ch", "cy", "cz", "dk", "ee", "fi", "fr", "de",
    "gr", "hu", "is", "ie", "it", "li", "lv", "lt", "lu", "mt", "no", "nl",
    "pl", "pt", "ro", "sk", "si", "es", "se", "uk", "co.uk",
}

AMAZON_PAGE_SIZE = 200  # max nodes per GET /nodes request
AMAZON_MAX_OFFSET = 9999  # Amazon refuses offset + limit > 9999
# Amazon caps the `value` array of an album-children PATCH at 25 members
# ("Member must have length less than or equal to 25"). Exceeding it returns
# HTTP 400 and forces a slow one-by-one fallback, so stay at the real limit.
AMAZON_BATCH_SIZE = 25  # nodes per album/trash PATCH (Amazon hard cap is 25)
DOWNLOAD_CHUNK = 1024 * 1024
DOWNLOAD_MIN_FREE_BYTES = 1024 ** 3  # two-way sync keeps at least this much free, plus the file itself
DOWNLOAD_WINDOW_MAX = 9000  # a createdDate window with more nodes than this is split in two
DOWNLOAD_MAX_FOLDER_DEPTH = 10
DOWNLOAD_COMPONENT_MAX = 120
DOWNLOAD_SAVE_EVERY = 25  # files between state saves while downloading
READ_ONLY_MESSAGE = ("The photos folder is mounted read-only. In Unraid, edit the Folder-Amazon-Sync container "
                     "and set the Photos folder's Access Mode to Read/Write, or turn off two-way sync.")
STATE_VERSION = 1

# What happens when a photo is deleted on one side only; one pair per mode, so switching
# between one-way backup and two-way sync never loses either mode's choices.
LOCAL_DELETE_RULES = ("keep", "delete", "ask")  # deleted in the folder, still on Amazon
AMAZON_DELETE_RULES = ("ask", "reupload", "leave")  # deleted on Amazon, still in the folder
DELETE_RULE_KEYS = ("BACKUP_LOCAL_DELETE", "BACKUP_AMAZON_DELETE", "TWO_WAY_LOCAL_DELETE", "TWO_WAY_AMAZON_DELETE")
DELETE_RULE_DEFAULTS = {"BACKUP_LOCAL_DELETE": "keep", "BACKUP_AMAZON_DELETE": "ask",
                        "TWO_WAY_LOCAL_DELETE": "ask", "TWO_WAY_AMAZON_DELETE": "ask"}
FOLDER_ALBUM_MODES = ("off", "top", "full")
MAX_UPLOAD_WORKERS = 8

# Camera RAW extensions (skipped with SKIP_RAW=true)
RAW_EXTENSIONS = frozenset({
    ".3fr", ".ari", ".arw", ".bay", ".cr2", ".cr3", ".crw", ".dcr", ".dng", ".erf",
    ".fff", ".gpr", ".iiq", ".k25", ".kdc", ".mef", ".mos", ".mrw", ".nef", ".nrw",
    ".orf", ".pef", ".raf", ".raw", ".rw2", ".rwl", ".sr2", ".srf", ".srw", ".x3f",
})
IMAGE_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".jpe", ".png", ".gif", ".heic", ".heif", ".webp", ".tif", ".tiff",
    ".bmp", ".avif", ".jxl",
}) | RAW_EXTENSIONS
VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".mts", ".m2ts", ".3gp", ".3g2", ".wmv",
    ".webm", ".mpg", ".mpeg", ".flv",
})
# Folders that NAS systems and operating systems create; never synced
SKIPPED_DIRS = frozenset({"@eaDir", "#recycle", "#snapshot", "$RECYCLE.BIN",
                          "System Volume Information", "lost+found"})

# Amazon calls that are safe to repeat (reads, and set-style PATCHes on album
# children / trash) are retried on these statuses with exponential backoff.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_MAX_DELAY = 300.0  # longest single wait while Amazon is busy
BUSY_GIVE_UP_SECONDS = 20 * 60  # Amazon busy this long without a single answer: stop the run
PRUNE_MODES = ("none", "max_count", "keep_recent", "both")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DELETE_BLOCKED = 2
EXIT_AUTH = 3
EXIT_STOPPED = 4  # the user stopped the run on the dashboard; what was done is kept

# Runtime config (populated by _configure())

SOURCE_DIR: Path = Path("/photos")
EXCLUDE_PATTERNS: list[str] = []
MIN_FILE_AGE_SECONDS: float = 120
FOLDER_ALBUMS: str = "full"
MIRROR_FOLDERS: bool = True  # put each photo into the Amazon folder matching its folder (else one flat folder)
FOLDER_ALBUM_PREFIX: str = ""
AP_HEADERS: dict[str, str] = {}
AMAZON_DRIVE_URL: str = ""
AMAZON_CONTENT_URL: str = ""
AP_ALBUM_NAME: str = ""
DELETE_MODE: str = "trash"
SYNC_MODE: str = "accumulate"
PRUNE_MODE: str = "none"
PRUNE_MAX_COUNT: int = 0
PRUNE_KEEP_RECENT_DAYS: float = 0
DRY_RUN: bool = False
MAX_DELETE_FRACTION: float = 0.2
# The fraction limit only applies once more than this many deletions are planned, so
# deleting a few files from a small library is never held back by the percentage.
# Removing *everything* that is tracked is always checked against the fraction.
DELETE_FRACTION_MIN_COUNT = 10
MAX_DELETE_COUNT: int = 50
MAX_FILE_BYTES: int = 2048 * 1024 * 1024
SYNC_TYPES: set[str] = {"IMAGE"}
HEALTHCHECK_URL: str = ""
STATE_DIR: Path = Path("/data")
STATE_FILE: Path = Path("/data/state.json")
AMAZON_TLD: str = "de"
DEVICE_FILE: Path = Path("/data/amazon_device.json")
AUTH_MODE: str = "none"  # "device" once the device login exists (dashboard: Sign in to Amazon)
SKIP_RAW: bool = False
TRANSFER_WINDOW: tuple[int, int] | None = None  # (start, end) in minutes after local midnight
TRANSFER_TZ: ZoneInfo | None = None
AMAZON_MAX_RETRIES: int = 3
AP_PARENT_FOLDER: str = ""  # upload into this folder under the Amazon root instead of the root
MAX_UPLOAD_BYTES_PER_SEC: float = 0  # 0 = unlimited
VIDEO_USAGE_LIMIT_BYTES: int = 0  # 0 = no video budget
UPLOAD_WORKERS: int = 1
ALLOW_EMPTY_FOLDER: bool = False  # allow deleting the last file(s): an empty folder is really empty
AMAZON_FULL_RESCAN_DAYS: int = 7  # read the whole Amazon library again after this long
LOCAL_RULE: str = "keep"  # the active mode's LOCAL_DELETE rule
AMAZON_RULE: str = "leave"  # the active mode's AMAZON_DELETE rule
ASK_LOCAL: bool = False  # LOCAL_RULE == "ask": local deletions become conflicts
PRUNE_IGNORED: str = ""  # PRUNE_MODE is set but the active mode does not keep local deletions
REPAIR_FORCED: bool = False  # FORCE_REPAIR: the button; this run also reads the whole Amazon library
FOLLOW_ALBUMS: bool = True  # two-way: a photo moved to one album on Amazon moves to that album's folder
IGNORE_ALBUMS: frozenset = frozenset()  # album names (lower case) that never decide a photo's folder
DOWNLOAD_WAIT_DAYS: int = 0  # two-way: photos in no album wait this long before they are downloaded
SAME_NAME_RULES = ("ask", "skip", "copy")
SAME_NAME_RULE = "ask"  # downloads: Amazon has another photo under a name taken in the folder
_MOVED_LOCALLY: set = set()  # nodes whose file was moved in the folder this run (detect_moves)
_ALBUM_MAP: dict | None = None  # node -> album memberships, read once per run
VERIFY: bool = False  # FORCE_VERIFY (dashboard "Verify" button): compare contents with Amazon
AMAZON_ALBUMS: bool = False  # FORCE_AMAZON_ALBUMS (dashboard): make albums from the folders on Amazon
WIPE_AMAZON: bool = False  # FORCE_WIPE_AMAZON (dashboard, typed confirmation): everything on Amazon to the trash
WIPE_FRESH: bool = False  # FORCE_WIPE_FRESH: afterwards forget the sync state (the next sync uploads everything)
WIPE_PURGE: bool = False  # FORCE_WIPE_PURGE: afterwards also empty the Amazon trash (for good)
EMPTY_TRASH: bool = False  # FORCE_EMPTY_TRASH (dashboard, typed confirmation): empty the Amazon trash for good
REPAIR: bool = False  # this run checks for photos missing on Amazon (setting or FORCE_REPAIR)
REPAIR_CONFIRM_CAP = 5000  # Amazon lookups per run for that check
TWO_WAY_SYNC: bool = False  # also download photos that are on Amazon but were never in the folder
DOWNLOAD_ONLY: bool = False  # FORCE_DOWNLOAD_ONLY (dashboard button): this run only downloads
RESOLVE_ONLY: bool = False  # FORCE_RESOLVE_ONLY (dashboard): this run only applies conflict decisions
CONFLICTS_FILE_NAME = "conflicts.json"
DECISIONS_FILE_NAME = "conflict_decisions.json"
CONFLICT_TRASH_DIR = ".folder-amazon-sync-trash"
CONFLICT_CONFIRM_CAP = 500  # Amazon lookups per run to confirm that a node is really gone
CONFLICT_KINDS = {
    "deleted_locally": ("delete_on_amazon", "restore_locally", "keep_on_amazon_only"),
    "deleted_on_amazon": ("upload_again", "delete_locally", "keep_locally_only"),
    # Verify found different content in the folder and on Amazon
    "different": ("use_local", "use_amazon", "accept"),
    # two-way: the photo was put into several albums on Amazon; actions also "move:<album id>"
    "album_choice": ("keep_here",),
    # downloads: Amazon has a different photo under a name taken in the folder. `node` is that
    # Amazon photo, not the one tracked for `rel` (the folder's file keeps syncing as usual)
    "same_name": ("keep_folder", "download_copy"),
}
DELETE_HINTS: list[str] = []  # this run: what to change to let held-back deletions through

# Values that must never show up in logs (see _RedactingFormatter)
_SECRETS: set[str] = set()

log = logging.getLogger("folder_sync")


class ConfigError(Exception):
    """Invalid or missing configuration."""


class FatalError(Exception):
    """Unrecoverable problem - abort the run before touching anything."""


class SkipAsset(Exception):
    """Asset is deliberately not synced in this run (e.g. too large)."""


class AmazonError(Exception):
    """Non-2xx response from Amazon. `body` holds (a prefix of) the response."""

    def __init__(self, code: int, body: str = ""):
        self.code = code
        self.body = body
        super().__init__(f"HTTP {code}: {body[:200]}")


class NotSignedIn(Exception):
    """No device login yet: nothing can be synced until the user signs in to Amazon."""


class AmazonAuthError(AmazonError):
    """401/403 from Amazon - the device login was revoked or its session was refused."""


class AmazonNoAccess(AmazonError):
    """403 APP_ID_DOES_NOT_HAVE_ACCESS: the item belongs to another Amazon app (for example an
    album or file made by Alexa, a Fire TV, Kindle or a family vault) that Amazon Photos' web
    app may not open. The sign-in is fine; only that item is skipped."""

    def __init__(self, code: int, body: str = ""):
        super().__init__(code, body)
        self.args = (f"HTTP {code}: Amazon doesn't let Amazon Photos open this item "
                     "(it belongs to another Amazon app)",)


NO_ACCESS_CODE = "APP_ID_DOES_NOT_HAVE_ACCESS"
# Amazon answers 403 for a write on an item in the Amazon trash ("Cannot move a node with status
# TRASH"). That is about the item, not about the sign-in: the sign-in must not be dropped for it.
NODE_STATUS_ERROR = re.compile(r"cannot [a-z ]+ a node with status", re.I)


def _is_node_state_error(code: int, body: str) -> bool:
    return code == 403 and bool(NODE_STATUS_ERROR.search(body or ""))


# Configuration


# Settings made on the dashboard (STATE_DIR/settings.json). When the file exists it is
# the only source for these settings: container variables with the same names are
# ignored, and a setting missing from it takes its default.
SETTINGS_FILE_NAME = "settings.json"
SETTING_KEYS = (
    "DRY_RUN", "TWO_WAY_SYNC", *DELETE_RULE_KEYS, "TWO_WAY_FOLLOW_ALBUMS", "TWO_WAY_IGNORE_ALBUMS",
    "TWO_WAY_DOWNLOAD_WAIT_DAYS", "DOWNLOAD_SAME_NAME", "SYNC_TYPES", "FOLDER_ALBUMS", "MIRROR_FOLDERS", "FOLDER_ALBUM_PREFIX", "AP_ALBUM_NAME", "AP_PARENT_FOLDER",
    "SYNC_INTERVAL_HOURS",
    "MAX_DELETE_COUNT", "MAX_DELETE_FRACTION", "ALLOW_EMPTY_FOLDER", "AP_DELETE_MODE",
    "PRUNE_MODE", "PRUNE_MAX_COUNT", "PRUNE_KEEP_RECENT_DAYS",
    "SKIP_RAW", "MAX_FILE_MB", "EXCLUDE_PATTERNS", "MIN_FILE_AGE_SECONDS",
    "UPLOAD_WORKERS", "MAX_UPLOAD_KBPS", "TRANSFER_WINDOW", "TRANSFER_TIMEZONE", "VIDEO_USAGE_LIMIT_GB",
    "AMAZON_MAX_RETRIES",
    "AP_TLD", "AP_USER_AGENT", "AMAZON_FULL_RESCAN_DAYS",
    "HEALTHCHECK_URL", "METRICS", "VERSION_CHECK", "DASHBOARD_ALLOWED_HOSTS",
)
_SETTINGS: dict[str, str] | None = None


def load_settings(state_dir: Path) -> dict[str, str] | None:
    """The dashboard's saved settings, or None when there are none (container variables apply)."""
    path = Path(state_dir) / SETTINGS_FILE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path} is unreadable ({e}); fix or delete it") from None
    values = data.get("values") if isinstance(data, dict) else None
    if not isinstance(values, dict):
        raise ConfigError(f"{path} is not a settings file; fix or delete it")
    return {k: str(v) for k, v in values.items() if k in SETTING_KEYS and isinstance(v, (str, int, float, bool))}


def _env(name: str, default: str | None = None) -> str | None:
    """Read a setting: the dashboard's settings file first (for SETTING_KEYS), else NAME,
    or the contents of the file named by NAME_FILE (Docker secrets)."""
    if _SETTINGS is not None and name in SETTING_KEYS:
        value = _SETTINGS.get(name)
        return value if value else default
    file_path = os.getenv(f"{name}_FILE")
    if file_path:
        try:
            return Path(file_path).read_text(encoding="utf-8").strip()
        except OSError as e:
            raise ConfigError(f"cannot read {name}_FILE: {e.strerror}") from None
    value = os.getenv(name)
    return value if value else default


def _env_bool(name: str, default: bool = False) -> bool:
    value = _env(name)
    if value is None:
        return default
    if value.lower() in ("1", "true", "yes", "on"):
        return True
    if value.lower() in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false")


def _env_number(name: str, default: float, cast=float):
    value = _env(name)
    if value is None:
        return default
    try:
        number = cast(value)
    except ValueError:
        raise ConfigError(f"{name} must be a number") from None
    if not math.isfinite(number) or number < 0:
        raise ConfigError(f"{name} must be a finite, non-negative number")
    return number


def _http_url(name: str, value: str, *, https_only: bool = False) -> str:
    parts = urlsplit(value)
    allowed = ("https",) if https_only else ("http", "https")
    if parts.scheme not in allowed or not parts.netloc:
        raise ConfigError(f"{name} must be an {' or '.join(allowed)} URL")
    return value.rstrip("/")


def region_settings(tld: str) -> dict[str, str | None]:
    """Derive Amazon hosts and cookie names from a TLD such as 'de' or 'co.uk'."""
    tld = tld.strip().lower().lstrip(".")
    if not re.fullmatch(r"[a-z]{2,3}(\.[a-z]{2,3})?", tld):
        raise ConfigError(f"AP_TLD '{tld}' is not a valid Amazon top-level domain")
    # amazon.com uses "-main", every other marketplace "-acb<country>"
    # (e.g. amazon.de → ubid-acbde / at-acbde, amazon.co.uk → ubid-acbuk / at-acbuk)
    suffix = "main" if tld == "com" else "acb" + tld.rsplit(".", 1)[-1]
    if tld in NA_TLDS:
        content_url = AMAZON_CONTENT_NA
    elif tld in EU_TLDS:
        content_url = AMAZON_CONTENT_EU
    else:
        content_url = None
    return {
        "tld": tld,
        "drive_url": f"https://www.amazon.{tld}/drive/v1",
        "content_url": content_url,
        "ubid_key": f"ubid-{suffix}",
        "at_key": f"at-{suffix}",
    }


def _parse_transfer_window(value: str | None, tz_name: str):
    """'23:00-06:00' → ((1380, 360), ZoneInfo). Start inclusive, end exclusive."""
    if not value:
        return None, None
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", value)
    if not m:
        raise ConfigError("TRANSFER_WINDOW must look like 23:00-06:00")
    h1, m1, h2, m2 = (int(g) for g in m.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        raise ConfigError("TRANSFER_WINDOW times must be between 00:00 and 23:59")
    start, end = h1 * 60 + m1, h2 * 60 + m2
    if start == end:
        raise ConfigError("TRANSFER_WINDOW start and end must differ")
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"TRANSFER_TIMEZONE '{tz_name}' is not a known time zone") from None
    return (start, end), tz


def transfer_window_open(now: datetime | None = None) -> bool:
    """True when uploads may start. Windows may cross midnight (23:00-06:00)."""
    if TRANSFER_WINDOW is None:
        return True
    local = (now or datetime.now(timezone.utc)).astimezone(TRANSFER_TZ)
    minute = local.hour * 60 + local.minute
    start, end = TRANSFER_WINDOW
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end



def _parse_exclude_patterns(value: str) -> list[str]:
    patterns = [p.strip() for p in value.split(",") if p.strip()]
    for p in patterns:
        if not p.isprintable():
            raise ConfigError("EXCLUDE_PATTERNS contains control characters")
    return patterns


def _configure() -> None:
    """Read env vars and set up module-level config. Called once from main()."""
    global SOURCE_DIR, EXCLUDE_PATTERNS, MIN_FILE_AGE_SECONDS, FOLDER_ALBUMS, FOLDER_ALBUM_PREFIX, MIRROR_FOLDERS
    global AP_HEADERS, AMAZON_DRIVE_URL, AMAZON_CONTENT_URL, AP_ALBUM_NAME, DELETE_MODE, DRY_RUN
    global SYNC_MODE, PRUNE_MODE, PRUNE_MAX_COUNT, PRUNE_KEEP_RECENT_DAYS
    global MAX_DELETE_FRACTION, MAX_DELETE_COUNT, MAX_FILE_BYTES, SYNC_TYPES
    global HEALTHCHECK_URL, STATE_DIR, STATE_FILE, AMAZON_TLD, DEVICE_FILE, AUTH_MODE
    global SKIP_RAW, TRANSFER_WINDOW, TRANSFER_TZ, AMAZON_MAX_RETRIES, AP_PARENT_FOLDER
    global MAX_UPLOAD_BYTES_PER_SEC, VIDEO_USAGE_LIMIT_BYTES, UPLOAD_WORKERS, ALLOW_EMPTY_FOLDER, AMAZON_FULL_RESCAN_DAYS
    global REPAIR, REPAIR_FORCED, VERIFY, AMAZON_ALBUMS, WIPE_AMAZON, WIPE_FRESH, WIPE_PURGE, EMPTY_TRASH, FOLLOW_ALBUMS, IGNORE_ALBUMS, DOWNLOAD_WAIT_DAYS, SAME_NAME_RULE, LOCAL_RULE, AMAZON_RULE, ASK_LOCAL, PRUNE_IGNORED
    global _UPLOAD_LIMITER, TWO_WAY_SYNC, DOWNLOAD_ONLY, RESOLVE_ONLY

    _SECRETS.clear()

    source = _env("SOURCE_DIR", "/photos")
    if not os.path.isabs(source):
        raise ConfigError("SOURCE_DIR must be an absolute path")
    SOURCE_DIR = Path(os.path.normpath(source))
    EXCLUDE_PATTERNS = _parse_exclude_patterns(_env("EXCLUDE_PATTERNS", "") or "")
    MIN_FILE_AGE_SECONDS = _env_number("MIN_FILE_AGE_SECONDS", 120)
    FOLDER_ALBUMS = (_env("FOLDER_ALBUMS", "full") or "full").lower()
    MIRROR_FOLDERS = _env_bool("MIRROR_FOLDERS", True)
    if FOLDER_ALBUMS not in FOLDER_ALBUM_MODES:
        raise ConfigError("FOLDER_ALBUMS must be 'off', 'top' or 'full'")
    FOLDER_ALBUM_PREFIX = _env("FOLDER_ALBUM_PREFIX", "") or ""
    if not FOLDER_ALBUM_PREFIX.isprintable():
        raise ConfigError("FOLDER_ALBUM_PREFIX contains control characters")

    region = region_settings(_env("AP_TLD", "com"))
    AMAZON_TLD = region["tld"]
    _device_marketplace(AMAZON_TLD)  # only marketplaces the Amazon sign-in supports
    AMAZON_DRIVE_URL = region["drive_url"]
    content_override = _env("AP_CONTENT_URL")
    if content_override:
        content_override = _http_url("AP_CONTENT_URL", content_override, https_only=True)
        AMAZON_CONTENT_URL = re.sub(r"/nodes$", "", content_override)
    elif region["content_url"]:
        AMAZON_CONTENT_URL = region["content_url"]
    else:
        raise ConfigError(
            f"no known upload host for AP_TLD={_env('AP_TLD')}; set AP_CONTENT_URL"
        )

    STATE_DIR = Path(_env("STATE_DIR", "/data"))
    STATE_FILE = STATE_DIR / "state.json"
    DEVICE_FILE = STATE_DIR / DEVICE_FILE_NAME
    if os.path.normpath(STATE_DIR.resolve()).startswith(os.path.normpath(SOURCE_DIR.resolve()) + os.sep) \
            or STATE_DIR.resolve() == SOURCE_DIR.resolve():
        raise ConfigError("STATE_DIR must not be inside SOURCE_DIR")

    user_agent = _env("AP_USER_AGENT", DEFAULT_USER_AGENT)
    if not user_agent.isprintable():
        raise ConfigError("AP_USER_AGENT contains control characters")
    AP_HEADERS = {"User-Agent": user_agent}

    # The only way to sign in is the device login (dashboard: "Sign in to Amazon", or
    # the amazon-login command). Fresh cookies are fetched from it at the start of
    # every run. Without it, run() stops with NotSignedIn (exit code 3).
    if DEVICE_FILE.exists():
        AUTH_MODE = "device"
        device = load_device(DEVICE_FILE)
        if device["tld"] != AMAZON_TLD:
            raise ConfigError(
                f"The Amazon sign-in belongs to amazon.{device['tld']}, but AP_TLD is {AMAZON_TLD}. "
                f"Set AP_TLD={device['tld']} or sign in again on the dashboard."
            )
    else:
        AUTH_MODE = "none"

    AP_ALBUM_NAME = (_env("AP_ALBUM_NAME") or "").strip()
    if AP_ALBUM_NAME and not AP_ALBUM_NAME.isprintable():
        raise ConfigError("AP_ALBUM_NAME contains control characters")
    AP_PARENT_FOLDER = (_env("AP_PARENT_FOLDER") or "").strip()
    if AP_PARENT_FOLDER and (
            "/" in AP_PARENT_FOLDER or "\\" in AP_PARENT_FOLDER or AP_PARENT_FOLDER in (".", "..")
            or not AP_PARENT_FOLDER.isprintable() or len(AP_PARENT_FOLDER) > 200):
        raise ConfigError("AP_PARENT_FOLDER must be a single folder name (no slashes)")
    DELETE_MODE = _env("AP_DELETE_MODE", "trash").lower()
    if DELETE_MODE not in ("trash", "album_only"):
        raise ConfigError("AP_DELETE_MODE must be 'trash' or 'album_only'")

    # Mode and what happens when a photo is deleted on one side only
    TWO_WAY_SYNC = _env_bool("TWO_WAY_SYNC")
    rules = {k: _env(k) for k in DELETE_RULE_KEYS}
    for key in DELETE_RULE_KEYS:
        value = (rules.get(key) or DELETE_RULE_DEFAULTS[key]).lower()
        allowed = LOCAL_DELETE_RULES if "LOCAL" in key else AMAZON_DELETE_RULES
        if value not in allowed:
            raise ConfigError(f"{key} must be one of: {', '.join(allowed)}")
        rules[key] = value
    prefix = "TWO_WAY" if TWO_WAY_SYNC else "BACKUP"
    LOCAL_RULE, AMAZON_RULE = rules[f"{prefix}_LOCAL_DELETE"], rules[f"{prefix}_AMAZON_DELETE"]
    ASK_LOCAL = LOCAL_RULE == "ask"
    SYNC_MODE = "mirror" if LOCAL_RULE == "delete" else "accumulate"  # the deletion engine's view

    PRUNE_MODE = _env("PRUNE_MODE", "none").lower()
    if PRUNE_MODE not in PRUNE_MODES:
        raise ConfigError(
            "PRUNE_MODE must be 'none', 'max_count', 'keep_recent' or 'both'"
        )
    PRUNE_MAX_COUNT = _env_number("PRUNE_MAX_COUNT", 0, int)
    PRUNE_KEEP_RECENT_DAYS = _env_number("PRUNE_KEEP_RECENT_DAYS", 0)
    if PRUNE_MODE in ("max_count", "both") and PRUNE_MAX_COUNT < 1:
        raise ConfigError("PRUNE_MODE needs PRUNE_MAX_COUNT >= 1")
    if PRUNE_MODE in ("keep_recent", "both") and PRUNE_KEEP_RECENT_DAYS <= 0:
        raise ConfigError("PRUNE_MODE needs PRUNE_KEEP_RECENT_DAYS > 0")
    PRUNE_IGNORED = ""
    if PRUNE_MODE != "none" and LOCAL_RULE != "keep":
        # clean-up belongs to "keep it on Amazon"; the other mode may still use it, so no error
        PRUNE_IGNORED = PRUNE_MODE
        PRUNE_MODE = "none"

    # FORCE_DRY_RUN: set by the dashboard's "Dry run now" button; wins over the saved setting
    DRY_RUN = _env_bool("DRY_RUN") or (os.getenv("FORCE_DRY_RUN") or "").lower() in ("1", "true", "yes", "on")
    # FORCE_DOWNLOAD_ONLY: set by the dashboard's one-off "Download now" button. Read from
    # the environment on purpose: settings.json overrides setting keys and this is not one.
    DOWNLOAD_ONLY = (os.getenv("FORCE_DOWNLOAD_ONLY") or "").lower() in ("1", "true", "yes", "on")
    RESOLVE_ONLY = (os.getenv("FORCE_RESOLVE_ONLY") or "").lower() in ("1", "true", "yes", "on")
    # FORCE_REPAIR: the dashboard's "Re-upload missing" button (not a setting name, see above)
    REPAIR_FORCED = (os.getenv("FORCE_REPAIR") or "").lower() in ("1", "true", "yes", "on")
    AMAZON_ALBUMS = (os.getenv("FORCE_AMAZON_ALBUMS") or "").lower() in ("1", "true", "yes", "on")
    WIPE_AMAZON = (os.getenv("FORCE_WIPE_AMAZON") or "").lower() in ("1", "true", "yes", "on")
    WIPE_FRESH = (os.getenv("FORCE_WIPE_FRESH") or "").lower() in ("1", "true", "yes", "on")
    WIPE_PURGE = (os.getenv("FORCE_WIPE_PURGE") or "").lower() in ("1", "true", "yes", "on")
    EMPTY_TRASH = (os.getenv("FORCE_EMPTY_TRASH") or "").lower() in ("1", "true", "yes", "on")
    REPAIR = AMAZON_RULE != "leave" or REPAIR_FORCED
    VERIFY = (os.getenv("FORCE_VERIFY") or "").lower() in ("1", "true", "yes", "on")
    FOLLOW_ALBUMS = _env_bool("TWO_WAY_FOLLOW_ALBUMS", True)
    IGNORE_ALBUMS = frozenset(n.strip().lower() for n in (_env("TWO_WAY_IGNORE_ALBUMS", "") or "").split(",") if n.strip())
    DOWNLOAD_WAIT_DAYS = _env_number("TWO_WAY_DOWNLOAD_WAIT_DAYS", 0, int)
    SAME_NAME_RULE = (_env("DOWNLOAD_SAME_NAME", "ask") or "ask").strip().lower()
    if SAME_NAME_RULE not in SAME_NAME_RULES:
        raise ConfigError(f"DOWNLOAD_SAME_NAME must be one of {', '.join(SAME_NAME_RULES)}")
    if DOWNLOAD_WAIT_DAYS > 365:
        raise ConfigError("TWO_WAY_DOWNLOAD_WAIT_DAYS must be 0 to 365")
    MAX_DELETE_FRACTION = _env_number("MAX_DELETE_FRACTION", 0.2)
    MAX_DELETE_COUNT = _env_number("MAX_DELETE_COUNT", 50, int)
    MAX_FILE_BYTES = int(_env_number("MAX_FILE_MB", 2048) * 1024 * 1024)
    ALLOW_EMPTY_FOLDER = _env_bool("ALLOW_EMPTY_FOLDER")
    AMAZON_FULL_RESCAN_DAYS = _env_number("AMAZON_FULL_RESCAN_DAYS", 7, int)
    if AMAZON_FULL_RESCAN_DAYS > 365:
        raise ConfigError("AMAZON_FULL_RESCAN_DAYS must be between 0 and 365")

    SYNC_TYPES = {t.strip().upper() for t in _env("SYNC_TYPES", "IMAGE").split(",") if t.strip()}
    if not SYNC_TYPES or not SYNC_TYPES <= {"IMAGE", "VIDEO"}:
        raise ConfigError("SYNC_TYPES must be IMAGE, VIDEO or IMAGE,VIDEO")

    SKIP_RAW = _env_bool("SKIP_RAW")
    TRANSFER_WINDOW, TRANSFER_TZ = _parse_transfer_window(
        _env("TRANSFER_WINDOW"), _env("TRANSFER_TIMEZONE") or _env("TZ") or "UTC"
    )
    AMAZON_MAX_RETRIES = _env_number("AMAZON_MAX_RETRIES", 3, int)
    if AMAZON_MAX_RETRIES > 10:
        raise ConfigError("AMAZON_MAX_RETRIES must be between 0 and 10")

    MAX_UPLOAD_BYTES_PER_SEC = _env_number("MAX_UPLOAD_KBPS", 0) * 1024
    _UPLOAD_LIMITER = _RateLimiter(MAX_UPLOAD_BYTES_PER_SEC) if MAX_UPLOAD_BYTES_PER_SEC else None
    video_limit_gb = _env_number("VIDEO_USAGE_LIMIT_GB", 0)
    if _env("VIDEO_USAGE_LIMIT_GB") is not None and video_limit_gb <= 0:
        raise ConfigError("VIDEO_USAGE_LIMIT_GB must be greater than 0 (leave it unset to disable)")
    VIDEO_USAGE_LIMIT_BYTES = int(video_limit_gb * 1024 ** 3)
    UPLOAD_WORKERS = _env_number("UPLOAD_WORKERS", 1, int)
    if not 1 <= UPLOAD_WORKERS <= MAX_UPLOAD_WORKERS:
        raise ConfigError(f"UPLOAD_WORKERS must be between 1 and {MAX_UPLOAD_WORKERS}")

    HEALTHCHECK_URL = _env("HEALTHCHECK_URL", "")
    if HEALTHCHECK_URL:
        HEALTHCHECK_URL = _http_url("HEALTHCHECK_URL", HEALTHCHECK_URL)
        _SECRETS.add(HEALTHCHECK_URL)  # ping URLs usually embed a token


# Logging


class _RedactingFormatter(logging.Formatter):
    """Formatter that masks every configured secret, including in tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in _SECRETS:
            if len(secret) >= 4:
                text = text.replace(secret, "***")
        return text


def _setup_logging() -> None:
    _teardown_logging()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log_file = STATE_DIR / "folder-sync.log"
    # create the log file 0600 before the handler opens it
    os.close(os.open(log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
    os.chmod(log_file, 0o600)
    formatter = _RedactingFormatter("%(asctime)s [%(levelname)s] %(message)s")
    handlers = [
        logging.StreamHandler(sys.stdout),
        logging.handlers.RotatingFileHandler(
            log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        ),
    ]
    for handler in handlers:
        handler.setFormatter(formatter)
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def _teardown_logging() -> None:
    for handler in list(log.handlers):
        if isinstance(handler.formatter, _RedactingFormatter):
            log.removeHandler(handler)
            handler.close()


# HTTP helpers


class _NoRedirect(HTTPRedirectHandler):
    """Never follow redirects: an expired Amazon session redirects to the sign-in
    page, and following it would forward the Cookie header to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


install_opener(build_opener(_NoRedirect))


def _url_with_params(base: str, extra_params: str = "") -> str:
    params = AMAZON_BASE_PARAMS
    if extra_params:
        params += f"&{extra_params}"
    return f"{base}?{params}"


def _request(
    url: str,
    *,
    headers: dict | None = None,
    data=None,
    method: str | None = None,
    timeout: int = 30,
) -> bytes:
    """Make an HTTP request and return the decoded response body. Raises on non-2xx.

    Amazon's edge intermittently returns a gzip body (``Content-Encoding: gzip``)
    even when the request did not advertise ``Accept-Encoding``. urllib does not
    decompress, so without this the caller sees the raw ``\x1f\x8b`` magic and
    fails with "'utf-8' codec can't decode byte 0x8b" while parsing JSON.
    """
    req = Request(url, data=data, headers=headers or {}, method=method)
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        encoding = (resp.headers.get("Content-Encoding") or "").lower().strip()
        return _decode_body(raw, encoding)


def _decode_body(raw: bytes, encoding: str = "") -> bytes:
    """Transparently undo Content-Encoding and sniff gzip/deflate by magic bytes."""
    if not raw:
        return raw
    if encoding in ("gzip", "x-gzip") or raw[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(raw)
        except (OSError, EOFError, zlib.error):
            if encoding:
                raise
    if encoding == "deflate" or raw[:1] == b"\x78":
        try:
            return zlib.decompress(raw)
        except zlib.error:
            try:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
            except zlib.error:
                if encoding:
                    raise
    return raw


def _error_body(e: HTTPError, limit: int = 4096) -> str:
    """Error payload as text. Amazon gzips some error bodies, so decode first."""
    try:
        raw = e.read()
    except Exception:
        return ""
    try:
        raw = _decode_body(raw, (e.headers.get("Content-Encoding") if e.headers else "") or "")
    except Exception:
        pass
    return raw[:limit].decode("utf-8", "replace")


# Streaming multipart form-data encoder


class _RateLimiter:
    """Caps the combined upload rate of every upload stream (MAX_UPLOAD_KBPS).

    A shared "free at" timeline: each chunk reserves len/rate seconds on it and
    the reading thread sleeps until its reservation ends. Idle time is not
    banked, so a pause between files never turns into a burst.
    """

    def __init__(self, bytes_per_sec: float):
        self.rate = float(bytes_per_sec)
        self._free_at = 0.0
        self._lock = threading.Lock()

    def consume(self, n: int) -> None:
        if n <= 0:
            return
        with self._lock:
            now = time.monotonic()
            self._free_at = max(self._free_at, now) + n / self.rate
            delay = self._free_at - now
        if delay > 0:
            time.sleep(delay)


_UPLOAD_LIMITER: _RateLimiter | None = None


class _MultipartStream:
    """File-like multipart body that streams file parts instead of loading them."""

    def __init__(self, parts: list, limiter: _RateLimiter | None = None):
        self._parts = parts
        self._limiter = limiter
        self._length = 0
        for part in parts:
            if isinstance(part, bytes):
                self._length += len(part)
            else:
                self._length += os.fstat(part.fileno()).st_size - part.tell()

    def __len__(self) -> int:
        return self._length

    def read(self, size: int = -1) -> bytes:
        _stop_now()
        out = bytearray()
        while self._parts and (size < 0 or len(out) < size):
            part = self._parts[0]
            want = -1 if size < 0 else size - len(out)
            if isinstance(part, bytes):
                chunk = part if want < 0 else part[:want]
                rest = part[len(chunk):]
                if rest:
                    self._parts[0] = rest
                else:
                    self._parts.pop(0)
            else:
                chunk = part.read(want)
                if not chunk:
                    self._parts.pop(0)
                    continue
            out += chunk
        if self._limiter is not None:
            self._limiter.consume(len(out))
        return bytes(out)


def _encode_multipart(fields: dict, limiter: _RateLimiter | None = None) -> tuple[_MultipartStream, str]:
    """Encode fields as a streaming multipart/form-data body.

    Each field value is a tuple of (filename | None, bytes | binary file, content_type).
    Returns (body_stream, content_type_header); len(body_stream) is the exact size.
    """
    boundary = f"----FormBoundary{uuid.uuid4().hex[:16]}"
    parts: list = []

    for field_name, (filename, data, content_type) in fields.items():
        disposition = f'form-data; name="{field_name}"'
        if filename:
            disposition += f'; filename="{filename}"'

        parts.append(
            (
                f"--{boundary}\r\n"
                f"Content-Disposition: {disposition}\r\n"
                f"Content-Type: {content_type}\r\n"
                f"\r\n"
            ).encode()
        )
        parts.append(data)
        parts.append(b"\r\n")

    parts.append(f"--{boundary}--\r\n".encode())
    return _MultipartStream(parts, limiter), f"multipart/form-data; boundary={boundary}"


# File names


def safe_filename(raw: str | None, asset_id: str, mime_type: str | None = None) -> str:
    """Turn a file name into a harmless Amazon display name.

    Strips directories, control characters and quotes. Falls back to
    <asset_id>.<ext> when nothing usable is left.
    """
    name = PurePosixPath((raw or "").replace("\\", "/")).name
    name = "".join(ch for ch in name if ch.isprintable() and ch != '"').strip()
    if name in ("", ".", ".."):
        ext = ""
        if raw:
            ext = PurePosixPath(raw.replace("\\", "/")).suffix
        if not re.fullmatch(r"\.[A-Za-z0-9]{1,10}", ext or ""):
            ext = mimetypes.guess_extension(mime_type or "") or ".jpg"
        return f"{asset_id}{ext}"
    if len(name) > 200:
        stem, dot, ext = name.rpartition(".")
        name = f"{stem[:190]}.{ext[:9]}" if dot and len(ext) <= 9 else name[:200]
    return name


def _disambiguated_name(name: str, asset_id: str) -> str:
    path = PurePosixPath(name)
    return f"{path.stem}_{asset_id[:8]}{path.suffix}"



def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)




# State
# state.json schema (v1):
# {"version": 1, "album_node_id": "<amazon album id>" | null,
#  "synced": {"<relative path>": "<amazon_node_id>", ...},
#  "files": {"<relative path>": {"size": <bytes>, "mtime_ns": <int>, "md5": "<hex>"}, ...},
#  "pending_album_add": ["<amazon_node_id>", ...],
#  "adopted_nodes": ["<amazon_node_id>", ...],
#  "first_added": {"<key>": "<iso8601 utc>", ...},
#  "last_seen": {"<key>": "<iso8601 utc>", ...},
#  "parent_folder": {"name": "<AP_PARENT_FOLDER>", "id": "<folder node id>"} | null,
#  "mirror_albums": {"<album key>": {"node_id": "<amazon album id>",
#                    "name": "<name this tool gave it>", "members": ["<node id>", ...],
#                    "owned": false  (only when adopted: an album of the user's that two-way
#                    sync downloaded from; never trashed)}},
#  "remote_known": ["<amazon node id>", ...],  (nodes two-way sync never downloads again:
#                    downloaded before, deleted locally, or duplicates of local files)
#  "album_sources": {"<folder key>": "<user's album node id>"},
#  "conflicts": {"<cid>": {"id", "kind", "rel", "node", "name", "size", "taken", "detected_at",
#                "amazon_status", "last_error"}},  (photos deleted on only one side, "Ask me")
#  "local_only": ["<rel>", ...]}  (files the user chose to keep locally only: never uploaded)
#
# Keys of `synced` are paths relative to SOURCE_DIR with "/" separators. When a
# file's content changes, its old Amazon copy is kept under the key
# "<path>#replaced-<old md5 prefix>", which is never present in the folder:
# accumulate mode keeps it, mirror mode trashes it like a deleted file.
# `mirror_albums` holds the per-folder albums (FOLDER_ALBUMS) this tool
# created, so it never changes Amazon albums it does not own.


def _empty_state() -> dict:
    return {"version": STATE_VERSION, "album_node_id": None, "synced": {}, "files": {},
            "pending_album_add": [], "adopted_nodes": [],
            "first_added": {}, "last_seen": {},
            "parent_folder": None, "mirror_albums": {}, "remote_known": [], "album_sources": {},
            "conflicts": {}, "local_only": [], "verify_ok": {}, "album_seen": {},
            # MIRROR_FOLDERS: {"<folder path>": "<Amazon folder id>"} of the folders made or
            # found for it, and {"<node>": "<folder path it sits in>"} of the photos placed
            "remote_folders": {}, "placed": {}}


def _dict_field(data: dict, key: str) -> dict:
    value = data.get(key)
    return dict(value) if isinstance(value, dict) else {}


def load_state() -> dict:
    """Load the state file. Raises FatalError if unreadable or from a newer version."""
    global _ACTIVE_STATE
    _ACTIVE_STATE = _load_state()
    return _ACTIVE_STATE


def _load_state() -> dict:
    if not STATE_FILE.exists():
        return _empty_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        raise FatalError(
            f"State file {STATE_FILE} is unreadable ({e}). Fix or remove it - "
            "refusing to continue so tracked files are not lost."
        ) from None
    if data.get("version") != STATE_VERSION:
        raise FatalError(f"State file version {data.get('version')} is not supported by this tool.")
    state = _empty_state()
    state["album_node_id"] = data.get("album_node_id")
    state["synced"] = {k: v for k, v in _dict_field(data, "synced").items() if isinstance(v, str)}
    for rel, rec in _dict_field(data, "files").items():
        if isinstance(rec, dict) and isinstance(rec.get("size"), int) and isinstance(rec.get("mtime_ns"), int):
            state["files"][rel] = {"size": rec["size"], "mtime_ns": rec["mtime_ns"],
                                   "md5": str(rec.get("md5") or "")}
    state["pending_album_add"] = [n for n in data.get("pending_album_add") or [] if isinstance(n, str)]
    state["adopted_nodes"] = [n for n in data.get("adopted_nodes") or [] if isinstance(n, str)]
    state["first_added"] = _dict_field(data, "first_added")
    state["last_seen"] = _dict_field(data, "last_seen")
    folder = data.get("parent_folder")
    if isinstance(folder, dict) and isinstance(folder.get("id"), str) and isinstance(folder.get("name"), str):
        state["parent_folder"] = {"name": folder["name"], "id": folder["id"]}
    for key, entry in _dict_field(data, "mirror_albums").items():
        if isinstance(entry, dict) and isinstance(entry.get("node_id"), str):
            state["mirror_albums"][key] = {
                "node_id": entry["node_id"],
                "name": str(entry.get("name") or ""),
                "members": [n for n in entry.get("members") or [] if isinstance(n, str)],
            }
            if entry.get("owned") is False:
                state["mirror_albums"][key]["owned"] = False
    state["remote_known"] = [n for n in data.get("remote_known") or [] if isinstance(n, str)]
    state["remote_folders"] = {k: v for k, v in _dict_field(data, "remote_folders").items() if isinstance(v, str)}
    state["placed"] = {k: v for k, v in _dict_field(data, "placed").items() if isinstance(v, str)}
    state["album_sources"] = {k: v for k, v in _dict_field(data, "album_sources").items() if isinstance(v, str)}
    state["local_only"] = [r for r in data.get("local_only") or [] if isinstance(r, str)]
    state["album_seen"] = {k: sorted(x for x in v if isinstance(x, str)) for k, v in _dict_field(data, "album_seen").items()
                           if isinstance(v, list)}
    state["verify_ok"] = {k: v for k, v in _dict_field(data, "verify_ok").items()
                          if isinstance(v, dict) and isinstance(v.get("local"), str) and isinstance(v.get("amazon"), str)}
    for cid, rec in _dict_field(data, "conflicts").items():
        if (isinstance(rec, dict) and rec.get("kind") in CONFLICT_KINDS
                and isinstance(rec.get("rel"), str) and isinstance(rec.get("node"), str)):
            state["conflicts"][cid] = rec
    return state


def save_state(state: dict) -> None:
    """Atomically write the state file (0600). No-op in dry-run mode."""
    if DRY_RUN:
        return
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=STATE_FILE.parent, prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, STATE_FILE)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


# Pause / stop (sent by the dashboard as signals)
#
# SIGUSR1 pauses, SIGUSR2 resumes, SIGTERM stops. They only set flags; the run looks at
# them at safe points (`checkpoint()`: between folders, files, Amazon pages, albums and
# decisions), so a pause never cuts a file in half. A stop also aborts a transfer in
# progress (its temp file is removed) and the run ends with everything done so far saved.


class StopRequested(BaseException):
    """The user stopped the run. BaseException so `except Exception` handlers let it pass."""


class AmazonUnavailable(StopRequested):
    """Amazon kept answering "busy" (HTTP 429/5xx) for BUSY_GIVE_UP_SECONDS: the run stops the
    way a Stop does (everything done so far is kept) and the next run carries on."""


_PAUSE = threading.Event()
_STOP = threading.Event()
_ACTIVE_STATE: dict | None = None  # the state being worked on, saved when the run is stopped


def _on_pause(_sig, _frame) -> None:
    _PAUSE.set()


def _on_resume(_sig, _frame) -> None:
    _PAUSE.clear()


def _on_stop(_sig, _frame) -> None:
    _STOP.set()
    _PAUSE.clear()


def install_control_signals() -> dict:
    """Install the pause/resume/stop handlers; returns the previous ones (restore_signals)."""
    _PAUSE.clear()
    _STOP.clear()
    if threading.current_thread() is not threading.main_thread():
        return {}
    previous = {}
    for sig, handler in ((signal.SIGUSR1, _on_pause), (signal.SIGUSR2, _on_resume), (signal.SIGTERM, _on_stop)):
        previous[sig] = signal.signal(sig, handler)
    return previous


def restore_signals(previous: dict) -> None:
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def checkpoint() -> None:
    """A safe point: stop here if asked to, or wait here while paused."""
    if _STOP.is_set():
        raise StopRequested()
    if not _PAUSE.is_set():
        return
    log.info("Paused (the dashboard's Resume button carries on)")
    status_update(force=True, paused=True)
    while _PAUSE.is_set() and not _STOP.is_set():
        time.sleep(0.5)
    status_update(force=True, paused=False)
    if _STOP.is_set():
        raise StopRequested()
    log.info("Resumed")


def _stop_now() -> None:
    """Inside a transfer: only stopping is checked (pausing waits for the file to finish)."""
    if _STOP.is_set():
        raise StopRequested()


# Amazon Drive API


def _retry_after(e: HTTPError) -> float | None:
    value = (e.headers.get("Retry-After") if e.headers else None) or ""
    try:
        return max(0.0, float(value.strip()))
    except ValueError:
        return None


_clock = time.monotonic  # the busy governor's clock (tests drive it)


class _Busy:
    """When Amazon answers "busy" (HTTP 429 or 5xx) the whole run slows down, not just the one
    request: every request waits until Amazon's cool-down is over, the waits grow while it
    stays busy (5 s, 10 s, 20 s … up to 5 minutes, or what Amazon's Retry-After asks), requests
    are spaced out for a while afterwards, and after BUSY_GIVE_UP_SECONDS without a single
    answer the run stops cleanly (AmazonUnavailable)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.level = 0          # how busy: 0 = fine
        self.until = 0.0        # no request before this (monotonic)
        self.since = None       # first "busy" answer of this stretch (monotonic)
        self.calm = 0           # answers in a row since the last "busy"
        self.last = 0.0         # time of the last request (for spacing)
        self.shown = False

    def before(self) -> None:
        while True:
            with self.lock:
                now = _clock()
                gap = 0.5 * self.level  # space requests out while Amazon recovers
                wait = max(self.until - now, self.last + gap - now if self.level else 0.0)
                if wait <= 0:
                    self.last = now
                    return
            _sleep_checked(min(wait, 5.0))

    def busy(self, code: int, retry_after: float | None) -> float:
        with self.lock:
            now = _clock()
            if self.since is None:
                self.since = now
            if now - self.since >= BUSY_GIVE_UP_SECONDS:
                raise AmazonUnavailable()
            self.level = min(self.level + 1, 8)
            self.calm = 0
            if retry_after is not None:  # Amazon said how long
                delay = min(RETRY_MAX_DELAY, retry_after)
            else:  # 5 s, 10 s, 20 s … spread a little so parallel uploads don't return together
                delay = min(RETRY_MAX_DELAY, 5.0 * 2 ** (self.level - 1)) * random.uniform(0.85, 1.15)
            self.until = max(self.until, now + delay)
            self.shown = True
        status_update(force=True, amazon_busy={"code": code, "wait": round(delay), "level": self.level,
                                               "since": _now_iso()})
        return delay

    def ok(self) -> None:
        if not self.level and not self.shown:
            return
        with self.lock:
            self.since = None
            self.calm += 1
            if self.calm >= 25 and self.level:  # calm again: space requests less and less
                self.level -= 1
                self.calm = 0
            clear, self.shown = self.shown, False
        if clear:  # the dashboard's "Amazon is busy" notice goes; the slower pace stays a while
            status_update(force=True, amazon_busy=None)


BUSY = _Busy()


def _sleep_checked(seconds: float) -> None:
    """Sleep, but let a Stop on the dashboard through (from the main thread)."""
    end = _clock() + seconds
    while (left := end - _clock()) > 0:
        if threading.current_thread() is threading.main_thread():
            checkpoint()
        time.sleep(min(left, 1.0))


def _amazon_call(url: str, *, data=None, method: str | None = None,
                 headers: dict | None = None, timeout: int = 30, repeatable: bool | None = None) -> bytes:
    # Only requests that are safe to repeat are retried: reads, PATCHes that add/remove a set
    # of members, and calls that say so (moves). Uploads and album creation are never repeated
    # here (a lost reply may hide a write that already happened).
    if repeatable is None:
        repeatable = method in (None, "GET") or (method == "PATCH" and isinstance(data, bytes))
    attempt = 0
    while True:
        BUSY.before()
        try:
            raw = _request(url, headers={**AP_HEADERS, **(headers or {})},
                           data=data, method=method, timeout=timeout)
            BUSY.ok()
            return raw
        except HTTPError as e:
            body = _error_body(e)
            if e.code == 403 and NO_ACCESS_CODE in body:
                raise AmazonNoAccess(e.code, body) from None
            if _is_node_state_error(e.code, body):
                raise AmazonError(e.code, body) from None
            if e.code in (401, 403) or 300 <= e.code < 400:
                # 3xx: Amazon sends expired sessions to the sign-in page
                raise AmazonAuthError(e.code, body) from None
            if e.code in RETRY_STATUSES:
                delay = BUSY.busy(e.code, _retry_after(e))  # the whole run waits (see _Busy)
                if repeatable and attempt < AMAZON_MAX_RETRIES:
                    attempt += 1
                    log.warning(f"Amazon is busy (HTTP {e.code}); waiting {delay:.0f}s, then retry "
                                f"{attempt}/{AMAZON_MAX_RETRIES}")
                    continue
            raise AmazonError(e.code, body) from None


def ap_get(path: str, extra_params: str = "") -> dict:
    url = _url_with_params(f"{AMAZON_DRIVE_URL}/{path.lstrip('/')}", extra_params)
    raw = _amazon_call(url)
    return json.loads(raw) if raw.strip() else {}


def ap_write(method: str, path: str, body: dict, repeatable: bool | None = None) -> dict:
    """JSON write request, shaped like the amazon-photos library sends it."""
    payload = json.dumps({**body, "resourceVersion": "V2", "ContentType": "JSON"}).encode()
    raw = _amazon_call(
        f"{AMAZON_DRIVE_URL}/{path.lstrip('/')}",
        data=payload,
        method=method,
        headers={"Content-Type": "application/json"},
        repeatable=repeatable,
    )
    return json.loads(raw) if raw.strip() else {}


# progress of a long Amazon listing (shown on the dashboard): set up by the caller that
# knows the total, counted page by page in list_nodes
_LISTING_PROGRESS: dict = {}


def _listing_page(count: int) -> None:
    p = _LISTING_PROGRESS
    if not p:
        return
    p["done"] = min(p["total"], p["done"] + count) if p["total"] else p["done"] + count
    status_update(phase="listing", progress={"kind": "listing", "what": p["what"], "done": p["done"],
                                             "total": p["total"]})


def list_nodes(filters: str) -> list[dict]:
    """GET /nodes with an Amazon filter expression, following offset pagination."""
    nodes: list[dict] = []
    offset = 0
    while offset < AMAZON_MAX_OFFSET:
        limit = min(AMAZON_PAGE_SIZE, AMAZON_MAX_OFFSET - offset)
        checkpoint()
        page = ap_get("nodes", f"filters={quote(filters, safe='')}&limit={limit}&offset={offset}")
        data = page.get("data") or []
        nodes.extend(data)
        _listing_page(len(data))
        offset += len(data)
        if not data or offset >= int(page.get("count") or 0):
            break
    return nodes


def _escape_filter(value: str) -> str:
    return "".join("\\" + ch if ch in '+-&|!(){}[]^"~*?:\\/\' ' else ch for ch in value)


def get_root_node() -> dict:
    return ap_get("nodes", "filters=isRoot%3Atrue")["data"][0]


def get_root_id() -> str:
    return get_root_node()["id"]


def find_or_create_album(name: str, known_id: str | None, exclude: set | frozenset = frozenset()) -> str | None:
    """Return the node ID of the Amazon Photos album called `name`, creating it if needed.

    `exclude` holds album IDs that must never be picked by name (the albums
    MIRROR_ALBUMS manages). Returns None only in dry-run mode when the album
    would have to be created.
    """
    if known_id:
        try:
            node = ap_get(f"nodes/{quote(known_id, safe='')}")
        except AmazonAuthError:
            raise
        except AmazonError as e:
            if e.code != 404:
                raise
            node = {}
        if (node.get("kind") == "VISUAL_COLLECTION" and node.get("status", "AVAILABLE") == "AVAILABLE"
                and node.get("name") == name):
            return known_id
        log.info(f"Stored album node {known_id} is gone or renamed - looking up '{name}'")

    matches = [
        n for n in list_nodes("kind:VISUAL_COLLECTION")
        if n.get("name") == name and n.get("status", "AVAILABLE") == "AVAILABLE"
        and n.get("id") not in exclude
    ]
    if matches:
        matches.sort(key=lambda n: n.get("createdDate", ""))
        if len(matches) > 1:
            log.warning(f"{len(matches)} Amazon albums are named '{name}' - using the oldest")
        return matches[0]["id"]

    if DRY_RUN:
        log.info(f"[dry-run] Would create Amazon Photos album '{name}'")
        REPORT.add("albums", name, "new album")
        return None
    created = ap_write("POST", "nodes", {"kind": "VISUAL_COLLECTION", "name": name})
    log.info(f"Created Amazon Photos album '{name}' → {created['id']}")
    REPORT.add("albums", name, "new album")
    return created["id"]


def get_node(node_id: str) -> dict | None:
    """GET a node; None when Amazon answers 404."""
    try:
        node = ap_get(f"nodes/{quote(node_id, safe='')}")
    except AmazonAuthError:
        raise
    except AmazonError as e:
        if e.code == 404:
            return None
        raise
    return node if isinstance(node, dict) else None


def _available(node: dict | None, kind: str) -> bool:
    return bool(node) and node.get("kind") == kind and node.get("status", "AVAILABLE") == "AVAILABLE"


def create_album(name: str) -> str:
    """POST a new album (never retried: a lost reply may hide a created album)."""
    created = ap_write("POST", "nodes", {"kind": "VISUAL_COLLECTION", "name": name})
    if not isinstance(created.get("id"), str) or not created["id"]:
        raise AmazonError(200, "album creation reply without node id")
    return created["id"]


def rename_node(node_id: str, name: str) -> None:
    """PATCH /nodes/{id} {"name": ...} (amazon-photos RenameNode). Idempotent."""
    ap_write("PATCH", f"nodes/{quote(node_id, safe='')}", {"name": name})


def resolve_parent_folder(state: dict, root_id: str) -> str | None:
    """Node ID of AP_PARENT_FOLDER directly under the Amazon root, created if missing.

    The stored ID is re-read first: Amazon's node search can lag behind a
    fresh create, so looking up by name alone could create a second folder.
    Refuses (FatalError) when several folders with that name exist. Returns
    None only in dry-run mode when the folder would have to be created.
    """
    name = AP_PARENT_FOLDER
    known = state.get("parent_folder") or {}
    if known.get("name") == name and known.get("id"):
        node = get_node(known["id"])
        if _available(node, "FOLDER") and node.get("name") == name and root_id in (node.get("parents") or []):
            return known["id"]
        log.info(f"Stored folder {known['id']} is gone, moved or renamed - looking up '{name}'")
    matches = [
        n for n in list_nodes(f"kind:FOLDER AND parents:{root_id} AND name:{_escape_filter(name)}")
        if _available(n, "FOLDER") and n.get("name") == name and n.get("id")
        and root_id in (n.get("parents") or [root_id])
    ]
    if len(matches) > 1:
        raise FatalError(f"AP_PARENT_FOLDER: {len(matches)} folders named '{name}' exist in the Amazon "
                         "root - rename or remove the extra ones; nothing was uploaded")
    if matches:
        folder_id = matches[0]["id"]
    elif DRY_RUN:
        log.info(f"[dry-run] Would create folder '{name}' in the Amazon root")
        return None
    else:
        created = ap_write("POST", "nodes", {"kind": "FOLDER", "name": name, "parents": [root_id]})
        folder_id = created.get("id")
        if not isinstance(folder_id, str) or not folder_id:
            raise AmazonError(200, "folder creation reply without node id")
        log.info(f"Created folder '{name}' → {folder_id}")
    state["parent_folder"] = {"name": name, "id": folder_id}
    save_state(state)
    return folder_id


def album_children(album_id: str, op: str, node_ids: list[str]) -> None:
    ap_write("PATCH", f"nodes/{quote(album_id, safe='')}/children", {"op": op, "value": node_ids})


def album_members(album_id: str) -> list[dict]:
    """Every node in an album (GET nodes/{id}/children, following offset pagination)."""
    nodes: list[dict] = []
    offset = 0
    while offset < AMAZON_MAX_OFFSET:
        limit = min(AMAZON_PAGE_SIZE, AMAZON_MAX_OFFSET - offset)
        checkpoint()
        page = ap_get(f"nodes/{quote(album_id, safe='')}/children", f"limit={limit}&offset={offset}")
        data = page.get("data") or []
        nodes.extend(data)
        offset += len(data)
        if not data or offset >= int(page.get("count") or 0):
            break
    else:
        raise AmazonError(200, "album too large to list completely")
    return nodes


def trash_album(album_id: str) -> None:
    """Move an (already emptied) album or folder to the trash. recurse=false: never its photos."""
    ap_write("PATCH", "trash", {
        "recurse": "false",
        "op": "add",
        "filters": "",
        "conflictResolution": "RENAME",
        "value": [album_id],
    })


def trash_nodes(node_ids: list[str]) -> None:
    ap_write("PATCH", "trash", {
        "recurse": "true",
        "op": "add",
        "filters": "",
        "conflictResolution": "RENAME",
        "value": node_ids,
    })


PURGE_BATCH_SIZE = 50  # nodes per permanent delete (what the amazon-photos library sends)


def purge_nodes(node_ids: list[str]) -> None:
    """Delete trashed nodes for good (Amazon's "Permanently delete" in the Trash). No way back."""
    ap_write("POST", "bulk/nodes/purge", {"recurse": "false", "nodeIds": node_ids}, repeatable=True)


def _apply_in_batches(action, node_ids: list[str], what: str, on_batch=None,
                      size: int = AMAZON_BATCH_SIZE) -> tuple[set, set, set]:
    """Run `action(batch)` in batches; on failure retry nodes one by one.

    Returns (done, gone, failed) node ID sets. "gone" means Amazon answered 404.
    `on_batch(handled, batch)`, when given, is called before each batch with the number of
    nodes handled so far (for progress).
    """
    done: set[str] = set()
    gone: set[str] = set()
    failed: set[str] = set()
    for i in range(0, len(node_ids), size):
        batch = node_ids[i:i + size]
        if on_batch is not None:
            on_batch(i, batch)
        try:
            action(batch)
            done.update(batch)
            continue
        except AmazonAuthError:
            raise
        except Exception as e:
            if len(batch) > 1:
                log.warning(f"  {what} failed for a batch of {len(batch)} ({e}); retrying one by one")
        for node_id in batch:
            try:
                action([node_id])
                done.add(node_id)
            except AmazonAuthError:
                raise
            except AmazonError as e:
                if e.code == 404:
                    gone.add(node_id)
                else:
                    log.error(f"  {what} failed for node {node_id}: {e}")
                    failed.add(node_id)
            except Exception as e:
                log.error(f"  {what} failed for node {node_id}: {e}")
                failed.add(node_id)
    return done, gone, failed


def upload_to_amazon(local_path: Path, name: str, parent_id: str) -> str:
    """Stream a file into an Amazon folder (the root or AP_PARENT_FOLDER) and return its node ID.

    Raises AmazonError (code 409 on name/content conflict).
    """
    metadata = json.dumps({"name": name, "kind": "FILE", "parents": [parent_id]}).encode()
    with open(local_path, "rb") as f:
        body, content_type = _encode_multipart(
            {
                "metadata": (None, metadata, "application/json"),
                "content": (name, f, "application/octet-stream"),
            },
            _UPLOAD_LIMITER,
        )
        raw = _amazon_call(
            _url_with_params(f"{AMAZON_CONTENT_URL}/nodes"),
            data=body,
            method="POST",
            headers={"Content-Type": content_type, "Content-Length": str(len(body))},
            timeout=120,
        )
    return json.loads(raw)["id"]


def _conflict_node_id(body: str) -> str | None:
    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    if isinstance(data, dict):
        info = data.get("info") if isinstance(data.get("info"), dict) else {}
        for candidate in (data.get("id"), info.get("nodeId")):
            if isinstance(candidate, str) and candidate:
                return candidate
    match = re.search(r"NodeId:?\s*([A-Za-z0-9_-]{8,})", body)
    return match.group(1) if match else None


def find_existing_node(conflict_body: str, name: str, md5: str, parent_id: str) -> str | None:
    """After a 409, find an AVAILABLE node with identical content (MD5).

    `parent_id` is the folder the upload went to: a name conflict can only
    happen there. The MD5 lookup is account-wide, so a copy elsewhere (e.g.
    the phone's own backup in the root) is adopted, not duplicated.
    """
    candidates: list[dict] = []
    node_id = _conflict_node_id(conflict_body)
    if node_id:
        try:
            candidates.append(ap_get(f"nodes/{quote(node_id, safe='')}"))
        except AmazonAuthError:
            raise
        except AmazonError:
            pass
    for label, filters in (
        ("md5", f"kind:FILE AND contentProperties.md5:{md5}"),
        ("name", f"kind:FILE AND parents:{parent_id} AND name:{_escape_filter(name)}"),
    ):
        try:
            candidates.extend(list_nodes(filters))
        except AmazonAuthError:
            raise
        except AmazonError as e:
            log.info(f"  Conflict lookup by {label} failed: {e}")
    for node in candidates:
        props = node.get("contentProperties") or {}
        if (props.get("md5", "").lower() == md5 and node.get("status", "AVAILABLE") == "AVAILABLE"
                and node.get("id")):
            return node["id"]
    return None


# Amazon device login
#
# Browser cookies die as soon as the browser (or Amazon) rotates the session: at-acbde is
# replaced together with x-acbde/session-token, and the copy the sync holds becomes invalid,
# sometimes after minutes, sometimes after days. Instead, the sync can register itself once as
# a device of the Amazon account, the way Amazon's mobile apps sign in (OAuth with PKCE, then
# /auth/register). That yields a refresh token which stays valid until the device is removed
# from the account. At the start of every run the sync trades it for a fresh set of ordinary
# amazon.<tld> website cookies (/ap/exchangetoken/cookies), so nothing has to be copied by hand.
#
# Flow and parameters follow the "external login" of the audible library (mkb79/Audible),
# which registers as the Audible iOS app. The device then shows up in the Amazon account under
# "Manage Content and Devices" → "Devices" (as "<first name>'s Audible for iPhone") and can be
# removed there at any time; `amazon-logout` removes it too.

DEVICE_FILE_NAME = "amazon_device.json"
DEVICE_TYPE = "A2CZJZGLK2JJVM"
DEVICE_APP = {
    "app_name": "Audible",
    "app_version": "3.56.2",
    "software_version": "35602678",
    "os_version": "15.0.0",
    "device_model": "iPhone",
}
DEVICE_NAME = "%FIRST_NAME%%FIRST_NAME_POSSESSIVE_STRING%%DUPE_STRATEGY_1ST%Audible for iPhone"
DEVICE_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
)
# Amazon TLD → (country code of the sign-in page, marketplace id), from the audible library
DEVICE_MARKETPLACES = {
    "de": ("de", "AN7V1F1VY261K"),
    "com": ("us", "AF2M0KC94RCEA"),
    "co.uk": ("uk", "A2I9A3Q2GNFNGQ"),
    "fr": ("fr", "A2728XDNODOQ8T"),
    "it": ("it", "A2N7FU2W2BU2ZC"),
    "es": ("es", "ALMIKO4SZCSAR"),
    "ca": ("ca", "A2CQZ5RBY40XE"),
}
LOGIN_COMMAND = "docker exec -it Folder-Amazon-Sync python3 /app/folder_sync.py amazon-login"
SIGN_IN_AGAIN = f'Sign in again on the dashboard ("Sign in to Amazon"), or run: {LOGIN_COMMAND}'
NOT_SIGNED_IN = ('Not signed in to Amazon yet. Open the dashboard and click "Sign in to Amazon" '
                 f"(needs DASHBOARD_PASSWORD), or run: {LOGIN_COMMAND}.")
_COOKIE_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
_AUTH_CODE_RE = re.compile(r"[A-Za-z0-9_-]{8,1024}")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _device_marketplace(tld: str) -> tuple[str, str]:
    try:
        return DEVICE_MARKETPLACES[tld]
    except KeyError:
        raise ConfigError(
            f"Amazon sign-in is not available for amazon.{tld}; "
            f"AP_TLD must be one of: {', '.join(sorted(DEVICE_MARKETPLACES))}"
        ) from None


def device_client_id(serial: str) -> str:
    return (f"{serial}#{DEVICE_TYPE}").encode().hex()


def device_login_url(tld: str, serial: str, code_verifier: str) -> str:
    """Amazon sign-in page that ends on /ap/maplanding with an authorization code."""
    country, marketplace = _device_marketplace(tld)
    challenge = _b64url(hashlib.sha256(code_verifier.encode()).digest())
    params = {
        "openid.oa2.response_type": "code",
        "openid.oa2.code_challenge_method": "S256",
        "openid.oa2.code_challenge": challenge,
        "openid.return_to": f"https://www.amazon.{tld}/ap/maplanding",
        "openid.assoc_handle": f"amzn_audible_ios_{country}",
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "pageId": "amzn_audible_ios",
        "accountStatusPolicy": "P1",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.mode": "checkid_setup",
        "openid.ns.oa2": "http://www.amazon.com/ap/ext/oauth/2",
        "openid.oa2.client_id": f"device:{device_client_id(serial)}",
        "openid.ns.pape": "http://specs.openid.net/extensions/pape/1.0",
        "marketPlaceId": marketplace,
        "openid.oa2.scope": "device_auth_access",
        "forceMobileLayout": "true",
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.pape.max_auth_age": "0",
    }
    return f"https://www.amazon.{tld}/ap/signin?{urlencode(params)}"


def parse_authorization_code(pasted: str, tld: str) -> str:
    """Take the address Amazon ended on after sign-in (or just the code) and return the code."""
    text = pasted.strip()
    if "://" in text:
        parts = urlsplit(text)
        if parts.scheme != "https" or parts.netloc != f"www.amazon.{tld}" \
                or parts.path != "/ap/maplanding":
            raise ValueError(
                f"expected the address https://www.amazon.{tld}/ap/maplanding?... "
                "from the browser's address bar after signing in"
            )
        values = parse_qs(parts.query).get("openid.oa2.authorization_code") or []
        if not values:
            raise ValueError("the address contains no openid.oa2.authorization_code")
        text = values[0]
    if not _AUTH_CODE_RE.fullmatch(text):
        raise ValueError("the authorization code has an unexpected format")
    return text


def _identity_error(text: str) -> str:
    """Amazon's error code and message from an identity reply, never the whole body."""
    try:
        err = json.loads(text)["response"]["error"]
        return f"{err.get('code')}: {err.get('message')}"[:300]
    except (ValueError, KeyError, TypeError):
        return text[:300]


def _identity_call(url: str, *, json_body: dict | None = None, form: dict | None = None,
                   headers: dict | None = None) -> dict:
    """POST to Amazon's identity endpoints. A 3xx/4xx (except 429) means the login is not valid."""
    if json_body is not None:
        data, content_type = json.dumps(json_body).encode(), "application/json"
    else:
        data, content_type = urlencode(form or {}).encode(), "application/x-www-form-urlencoded"
    all_headers = {"Content-Type": content_type, "Accept": "application/json",
                   "User-Agent": DEVICE_USER_AGENT, **(headers or {})}
    try:
        body = _request(url, headers=all_headers, data=data, method="POST")
    except HTTPError as e:
        text = _identity_error(_error_body(e))
        if e.code != 429 and 300 <= e.code < 500:
            raise AmazonAuthError(e.code, text) from None
        raise AmazonError(e.code, text) from None
    try:
        reply = json.loads(body) if body.strip() else {}
    except ValueError:
        raise AmazonError(200, f"unreadable reply from {urlsplit(url).path}") from None
    return reply if isinstance(reply, dict) else {}


def _cookie_dict(items) -> dict[str, str]:
    """[{"Name": ..., "Value": ...}, ...] → {name: value}; every value is treated as a secret."""
    cookies: dict[str, str] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name, value = item.get("Name"), item.get("Value")
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        if not _COOKIE_NAME_RE.fullmatch(name) or any(ch in value for ch in "\r\n;") \
                or not value.isprintable():
            raise AmazonError(200, f"Amazon returned an unusable cookie ({name[:40]!r})")
        cookies[name] = value
        _SECRETS.add(value)
    return cookies


def register_device(tld: str, authorization_code: str, code_verifier: str, serial: str) -> dict:
    """Register this sync as a device. Returns refresh token, device name and first cookies."""
    body = {
        "requested_token_type": ["bearer", "mac_dms", "website_cookies",
                                 "store_authentication_cookie"],
        "cookies": {"website_cookies": [], "domain": f".amazon.{tld}"},
        "registration_data": {
            "domain": "Device",
            "app_version": DEVICE_APP["app_version"],
            "device_serial": serial,
            "device_type": DEVICE_TYPE,
            "device_name": DEVICE_NAME,
            "os_version": DEVICE_APP["os_version"],
            "software_version": DEVICE_APP["software_version"],
            "device_model": DEVICE_APP["device_model"],
            "app_name": DEVICE_APP["app_name"],
        },
        "auth_data": {
            "client_id": device_client_id(serial),
            "authorization_code": authorization_code,
            "code_verifier": code_verifier,
            "code_algorithm": "SHA-256",
            "client_domain": "DeviceLegacy",
        },
        "requested_extensions": ["device_info", "customer_info"],
    }
    reply = _identity_call(f"https://api.amazon.{tld}/auth/register", json_body=body)
    response = reply.get("response") or {}
    if "success" not in response:
        raise AmazonAuthError(200, _identity_error(json.dumps(reply)))
    success = response["success"] or {}
    tokens = success.get("tokens") or {}
    refresh_token = (tokens.get("bearer") or {}).get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise AmazonError(200, f"registration reply without refresh token (parts: {sorted(tokens)})")
    _SECRETS.add(refresh_token)
    info = (success.get("extensions") or {}).get("device_info") or {}
    return {
        "refresh_token": refresh_token,
        "device_name": str(info.get("device_name") or "")[:100],
        "cookies": _cookie_dict(tokens.get("website_cookies")),
    }


def exchange_cookies(tld: str, refresh_token: str) -> dict[str, str]:
    """Trade the refresh token for a fresh set of amazon.<tld> website cookies."""
    reply = _identity_call(
        f"https://www.amazon.{tld}/ap/exchangetoken/cookies",
        form={
            "app_name": DEVICE_APP["app_name"],
            "app_version": DEVICE_APP["app_version"],
            "source_token": refresh_token,
            "source_token_type": "refresh_token",
            "requested_token_type": "auth_cookies",
            "domain": f".amazon.{tld}",
        },
        headers={"x-amzn-identity-auth-domain": f"api.amazon.{tld}"},
    )
    jar = ((reply.get("response") or {}).get("tokens") or {}).get("cookies") or {}
    cookies = _cookie_dict(jar.get(f".amazon.{tld}") if isinstance(jar, dict) else None)
    if not cookies:
        raise AmazonAuthError(200, f"Amazon returned no cookies for .amazon.{tld}")
    return cookies


def deregister_device(tld: str, refresh_token: str) -> None:
    """Remove the device from the account (the refresh token stops working)."""
    reply = _identity_call(
        f"https://api.amazon.{tld}/auth/token",
        form={
            "app_name": DEVICE_APP["app_name"],
            "app_version": DEVICE_APP["app_version"],
            "source_token": refresh_token,
            "source_token_type": "refresh_token",
            "requested_token_type": "access_token",
        },
    )
    access_token = reply.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise AmazonError(200, "no access token to deregister with")
    _SECRETS.add(access_token)
    _identity_call(
        f"https://api.amazon.{tld}/auth/deregister",
        json_body={"deregister_all_existing_accounts": False},
        headers={"Authorization": f"Bearer {access_token}"},
    )


def device_session_headers(cookies: dict[str, str], tld: str) -> dict[str, str]:
    """Cookie and session headers for the Drive API from a set of website cookies."""
    at_key = region_settings(tld)["at_key"]
    if at_key not in cookies:
        raise AmazonAuthError(200, f"Amazon returned no {at_key} cookie")
    headers = {"Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())}
    if cookies.get("session-id"):
        headers["x-amzn-sessionid"] = cookies["session-id"]
    return headers


def load_device(path: Path) -> dict:
    """Read the device file written by amazon-login. Raises ConfigError if it is unusable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"device file {path} is unreadable ({e}); run amazon-login again") from None
    if not isinstance(data, dict) or data.get("version") != 1 \
            or not isinstance(data.get("refresh_token"), str) or not data["refresh_token"] \
            or data.get("tld") not in DEVICE_MARKETPLACES:
        raise ConfigError(f"device file {path} is incomplete; run amazon-login again")
    base = data.get("base_cookies")
    if not isinstance(base, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in base.items()):
        data["base_cookies"] = {}
    _SECRETS.add(data["refresh_token"])
    _SECRETS.update(data["base_cookies"].values())
    return data


def save_device(path: Path, data: dict) -> None:
    """Atomically write the device file (0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".device-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def refresh_device_session() -> None:
    """Start of a run in device mode: fresh website cookies from the refresh token."""
    device = load_device(DEVICE_FILE)
    cookies = {**device["base_cookies"], **exchange_cookies(AMAZON_TLD, device["refresh_token"])}
    AP_HEADERS.pop("x-amzn-sessionid", None)
    AP_HEADERS.update(device_session_headers(cookies, AMAZON_TLD))
    log.info(f"Amazon session: {len(cookies)} fresh cookies from the device login "
             f"({device.get('device_name') or 'device'}, registered {device.get('registered_at', '?')})")


def _redact(text: str) -> str:
    for secret in _SECRETS:
        if len(secret) >= 4:
            text = text.replace(secret, "***")
    return text


class DeviceLoginError(Exception):
    """A device login step failed; the message is safe to show (no secrets).

    `amazon` is True when Amazon refused (exit code 3), False for bad input or config.
    """

    def __init__(self, message: str, amazon: bool = False):
        super().__init__(message)
        self.amazon = amazon


def start_device_login(tld_setting: str | None) -> dict:
    """Step 1: a fresh serial and PKCE verifier, and the Amazon sign-in address.

    The returned dict holds the verifier: keep it server-side until finish.
    """
    try:
        tld = region_settings(tld_setting or "de")["tld"]
        _device_marketplace(tld)
    except ConfigError as e:
        raise DeviceLoginError(str(e)) from None
    serial = uuid.uuid4().hex.upper()
    code_verifier = _b64url(os.urandom(32))
    return {"tld": tld, "serial": serial, "code_verifier": code_verifier,
            "url": device_login_url(tld, serial, code_verifier)}


def finish_device_login(pending: dict, pasted: str, device_file: Path, user_agent: str) -> dict:
    """Step 2: register the device with the code from the pasted address and save it.

    Checks access to Amazon Photos before saving; if that fails the device is
    removed from the account again and nothing is saved. Replaces (and
    deregisters) an older device login. Returns {"device_name", "notes": [..]}.
    Raises DeviceLoginError with a message that contains no secrets.
    """
    global AMAZON_DRIVE_URL, AP_HEADERS
    tld = pending["tld"]
    try:
        code = parse_authorization_code(pasted, tld)
    except ValueError as e:
        message = str(e) or "that is not the address Amazon showed after sign-in"
        raise DeviceLoginError(message[:1].upper() + message[1:]) from None
    _SECRETS.add(code)
    try:
        registration = register_device(tld, code, pending["code_verifier"], pending["serial"])
    except AmazonError as e:
        raise DeviceLoginError(f"Registration failed (HTTP {e.code}): {_redact(e.body)}", amazon=True) from None
    refresh_token = registration["refresh_token"]
    _SECRETS.add(refresh_token)
    name = registration["device_name"] or "Audible for iPhone"

    region = region_settings(tld)
    base_cookies = {k: v for k, v in registration["cookies"].items()
                    if k in ("session-id", region["ubid_key"])}
    try:
        cookies = {**base_cookies, **exchange_cookies(tld, refresh_token)}
        AMAZON_DRIVE_URL = region["drive_url"]
        AP_HEADERS = {"User-Agent": user_agent, **device_session_headers(cookies, tld)}
        get_root_id()
    except (AmazonError, KeyError, IndexError, TypeError, ValueError) as e:
        message = f"Amazon Photos did not accept the new session: {_redact(str(e))}."
        try:
            deregister_device(tld, refresh_token)
            message += " The device was removed from the account again. Nothing was saved."
        except AmazonError as e2:
            message += (f" Could not remove the device ({_redact(str(e2))}): remove \"{name}\" under "
                        "Manage Content and Devices → Devices. Nothing was saved.")
        raise DeviceLoginError(message, amazon=True) from None

    previous = None
    if device_file.exists():
        try:
            previous = load_device(device_file)
        except ConfigError:
            previous = None
    save_device(device_file, {
        "version": 1,
        "tld": tld,
        "device_serial": pending["serial"],
        "device_name": name,
        "registered_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "refresh_token": refresh_token,
        "base_cookies": base_cookies,
    })
    notes = []
    if previous and previous["refresh_token"] != refresh_token and previous["tld"] == tld:
        old = previous.get("device_name") or "?"
        try:
            deregister_device(tld, previous["refresh_token"])
            notes.append(f"Removed the previous device \"{old}\" from the account.")
        except AmazonError:
            notes.append(f"The previous device \"{old}\" could not be removed (probably gone already). "
                         "If it is still listed under Manage Content and Devices → Devices, remove it there.")
    return {"device_name": name, "notes": notes}


def remove_device_login(device_file: Path) -> tuple[bool, str]:
    """Remove the device from the Amazon account and delete the device file.

    Returns (removed_from_account, message). The file is deleted either way.
    """
    if not device_file.exists():
        return True, "There is no device login."
    try:
        device = load_device(device_file)
    except ConfigError as e:
        raise DeviceLoginError(str(e)) from None
    name = device.get("device_name") or "Audible for iPhone"
    try:
        deregister_device(device["tld"], device["refresh_token"])
        ok, message = True, f"Removed device \"{name}\" from the Amazon account."
    except AmazonError as e:
        ok, message = False, (f"Could not remove the device ({_redact(str(e))}). Remove \"{name}\" under "
                              "Manage Content and Devices → Devices.")
    device_file.unlink()
    return ok, message + " The sync stops until you sign in to Amazon again."


def device_login_status(device_file: Path) -> dict:
    """What the dashboard shows: whether a device login exists, its name and date (no secrets)."""
    if not device_file.exists():
        return {"active": False}
    try:
        device = load_device(device_file)
    except ConfigError:
        return {"active": True, "valid": False}
    return {"active": True, "valid": True, "device_name": device.get("device_name") or "",
            "registered_at": device.get("registered_at") or "", "tld": device.get("tld") or ""}


def amazon_login() -> int:
    """Interactive: sign in once in a browser, register the device, save the refresh token."""
    try:
        pending = start_device_login(_env("AP_TLD", "com"))
        device_file = Path(_env("STATE_DIR", "/data")) / DEVICE_FILE_NAME
        user_agent = _env("AP_USER_AGENT", DEFAULT_USER_AGENT)
    except (ConfigError, DeviceLoginError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_ERROR
    tld = pending["tld"]
    print(
        "Amazon device login\n\n"
        "1. Open this address in a browser (a private window is fine) and sign in with the\n"
        "   Amazon account to back up to, including the second factor if asked:\n\n"
        f"{pending['url']}\n\n"
        f"2. Amazon then shows an error page (\"page not found\") at https://www.amazon.{tld}/ap/maplanding?...\n"
        "   That is expected. Copy the complete address from the address bar.\n"
        "3. Paste it below and press Enter. The input stays hidden. The code in it is valid for a few minutes.\n"
        "   (Easier: the dashboard's \"Sign in to Amazon\" button does the same in the browser.)\n"
    )
    try:
        pasted = getpass.getpass("Address after sign-in: ")
    except (EOFError, KeyboardInterrupt) as e:
        print(f"\nAborted: {e or 'no input'}", file=sys.stderr)
        return EXIT_ERROR
    try:
        result = finish_device_login(pending, pasted, device_file, user_agent)
    except DeviceLoginError as e:
        print(str(e), file=sys.stderr)
        return EXIT_AUTH if e.amazon else EXIT_ERROR
    print(f"Registered as device \"{result['device_name']}\" and checked access to Amazon Photos.")
    print(f"Saved to {device_file}. From the next run on the sync signs in with it.")
    for note in result["notes"]:
        print(note)
    print("Start a run now with the dashboard's Sync now button (or: docker restart Folder-Amazon-Sync)")
    return EXIT_OK


def amazon_logout() -> int:
    """Remove the device from the Amazon account and delete the device file."""
    try:
        device_file = Path(_env("STATE_DIR", "/data")) / DEVICE_FILE_NAME
        if not device_file.exists():
            print(f"No device login ({device_file} does not exist).")
            return EXIT_OK
        ok, message = remove_device_login(device_file)
    except (ConfigError, DeviceLoginError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_ERROR
    print(message, file=sys.stdout if ok else sys.stderr)
    return EXIT_OK if ok else EXIT_AUTH


# Local source folder


def media_type(name: str) -> str | None:
    """IMAGE / VIDEO by file extension, or None for anything else."""
    ext = PurePosixPath(name).suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        return "IMAGE"
    if ext in VIDEO_EXTENSIONS:
        return "VIDEO"
    return None


def file_uid(rel: str) -> str:
    """Short stable ID of a relative path, used to make Amazon file names unique."""
    return hashlib.sha1(rel.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


def file_md5(path: Path) -> str:
    md5 = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        while chunk := f.read(DOWNLOAD_CHUNK):
            md5.update(chunk)
    return md5.hexdigest()


def album_key(rel: str) -> str | None:
    """Folder album a file belongs to (FOLDER_ALBUMS), or None for files in the top folder."""
    parent = posixpath_dirname(rel)
    if FOLDER_ALBUMS == "off" or not parent:
        return None
    return parent.split("/", 1)[0] if FOLDER_ALBUMS == "top" else parent


def posixpath_dirname(rel: str) -> str:
    return rel.rpartition("/")[0]


class _Scan:
    """Everything one run learned from SOURCE_DIR."""

    def __init__(self):
        self.present: dict[str, dict] = {}  # every regular file (filters do not matter)
        self.wanted: dict[str, dict] = {}  # present and eligible for upload
        self.excluded: dict[str, int] = {}  # filter reason -> count (never deletion evidence)
        self.settling = 0  # files modified too recently, left for a later run
        self.album_members: dict[str, set[str]] = {}  # album key -> present file keys
        self.album_complete: dict[str, bool] = {}
        self.complete = True
        self.errors = 0


def _skip_dir(name: str) -> bool:
    return name.startswith(".") or name in SKIPPED_DIRS


def scan_source() -> _Scan:
    """Walk SOURCE_DIR. The scan counts as complete only if every folder could be read.

    Symlinks are never followed, hidden files and NAS system folders are
    ignored. An incomplete scan blocks every deletion in this run.
    """
    if not SOURCE_DIR.is_dir():
        raise FatalError(f"SOURCE_DIR {SOURCE_DIR} does not exist or is not a folder - "
                         "is the share mounted? Nothing was changed.")
    scan = _Scan()
    now = time.time()

    def on_error(e: OSError) -> None:
        log.error(f"Cannot read folder {getattr(e, 'filename', '?')}: {e.strerror or e}")
        scan.complete = False
        scan.errors += 1

    root = str(SOURCE_DIR)
    folders = 0
    status_update(force=True, phase="scanning", progress={"kind": "scan", "folders": 0, "files": 0, "current": ""})
    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error, followlinks=False):
        checkpoint()
        dirnames[:] = sorted(d for d in dirnames if not _skip_dir(d))
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        rel_dir = "" if rel_dir == "." else rel_dir
        folders += 1
        status_update(phase="scanning", progress={"kind": "scan", "folders": folders, "files": len(scan.present),
                                                  "current": rel_dir})
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            rel = f"{rel_dir}/{name}" if rel_dir else name
            try:
                rel.encode("utf-8")
            except UnicodeEncodeError:
                log.error(f"Skipping a file with an invalid (non-UTF-8) name in '{rel_dir or '.'}'")
                scan.complete = False
                scan.errors += 1
                continue
            if not rel.isprintable():
                log.warning(f"Skipping a file with control characters in its name in '{rel_dir or '.'}'")
                continue
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except OSError as e:
                log.error(f"Cannot read {rel}: {e.strerror or e}")
                scan.complete = False
                scan.errors += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                continue  # symlinks, devices, sockets
            info = {"rel": rel, "path": path, "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                    "type": media_type(name)}
            scan.present[rel] = info
            key = album_key(rel)
            if key is not None:
                scan.album_members.setdefault(key, set()).add(rel)
            reason = exclusion_reason(info, now)
            if reason is None:
                scan.wanted[rel] = info
            elif reason == "settling":
                scan.settling += 1
            elif reason != "type":
                scan.excluded[reason] = scan.excluded.get(reason, 0) + 1
    for key in scan.album_members:
        scan.album_complete[key] = scan.complete
    status_update(force=True, progress={"kind": "scan", "folders": folders, "files": len(scan.present),
                                        "current": "", "finished": True})
    return scan


def exclusion_reason(info: dict, now: float) -> str | None:
    """Why a file is not uploaded in this run, or None if it is eligible.

    Filters only decide what gets uploaded. A filtered file still counts as
    present, so it is never deleted from Amazon because of a filter.
    """
    rel = info["rel"]
    if any(fnmatch.fnmatchcase(rel, p) or fnmatch.fnmatchcase(PurePosixPath(rel).name, p)
           for p in EXCLUDE_PATTERNS):
        return "pattern"
    if info["type"] not in SYNC_TYPES:
        return "type"
    if SKIP_RAW and PurePosixPath(rel).suffix.lower() in RAW_EXTENSIONS:
        return "raw"
    if info["size"] == 0:
        return "empty"
    if info["size"] > MAX_FILE_BYTES:
        return "size"
    if now - info["mtime_ns"] / 1e9 < MIN_FILE_AGE_SECONDS:
        return "settling"
    return None


def upload_file(info: dict, name: str, parent_id: str, md5: str | None) -> tuple[str, str, int, str]:
    """Upload one local file into `parent_id`, straight from the source folder.

    Returns (node_id, how, size, md5) with how in uploaded/adopted. Safe to
    call from several threads: it only reads the file and the caller applies
    the result to the state.
    """
    path = Path(info["path"])
    st = os.stat(path)
    if st.st_size != info["size"] or st.st_mtime_ns != info["mtime_ns"]:
        raise SkipAsset("file changed since the scan; it is picked up next run")
    if md5 is None:
        md5 = file_md5(path)
    upload_name = name
    for attempt in range(2):
        try:
            return upload_to_amazon(path, upload_name, parent_id), "uploaded", info["size"], md5
        except AmazonError as e:
            if isinstance(e, AmazonAuthError) or e.code != 409:
                raise
            existing = find_existing_node(e.body, upload_name, md5, parent_id)
            if existing:
                return existing, "adopted", info["size"], md5
            if attempt == 0:
                upload_name = _disambiguated_name(name, file_uid(info["rel"]))
                log.info(f"  Name conflict with different content, retrying as {upload_name}")
    raise AmazonError(409, "conflict persists after renaming")


def ping_healthcheck() -> None:
    if not HEALTHCHECK_URL:
        return
    try:
        _request(HEALTHCHECK_URL, headers={"User-Agent": "Folder-Amazon-Sync"}, timeout=10)
    except Exception as e:
        log.warning(f"Healthcheck ping failed: {type(e).__name__}")


# Run status for the dashboard (STATE_DIR/status.json, shape documented in docs/dashboard.md)

STATUS_FILE_NAME = "status.json"
STATUS_VERSION = 1
_STATUS: dict = {}
_status_written = 0.0


# the steps of a run with a few distinct stages (shown as a stepper on the dashboard); every
# progress update carries them while set
_STEPS: dict = {}


def set_steps(names: list[str] | None, at: int = 1) -> None:
    """Start the step list (names) at step `at` (1-based), or clear it with None."""
    _STEPS.clear()
    if names:
        _STEPS.update(names=list(names), at=at)


def step(at: int, **progress) -> None:
    """Move to step `at` and report its starting progress right away."""
    if _STEPS:
        _STEPS["at"] = at
    status_update(force=True, progress=progress or {"kind": "step"})


def status_update(force: bool = False, **fields) -> None:
    """Merge fields into the run status and write it atomically (0600).

    Unforced writes are throttled to one every 2 s so per-asset progress costs
    nothing. Also written in dry-run mode. Never raises: the status file is
    informational and must not break a sync.
    """
    global _status_written
    if isinstance(fields.get("progress"), dict) and _STEPS:
        fields["progress"] = {**fields["progress"], "steps": _STEPS["names"], "step": _STEPS["at"]}
    _STATUS.update(fields)
    now = time.monotonic()
    if not force and now - _status_written < 2:
        return
    _status_written = now
    tmp_name = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=STATE_DIR, prefix=".status-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": STATUS_VERSION, "updated_at": _now_iso(), **_STATUS}, f)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, STATE_DIR / STATUS_FILE_NAME)
    except Exception as e:  # noqa: BLE001 - informational only
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)
        log.warning(f"Could not write {STATUS_FILE_NAME}: {type(e).__name__}")


# Run report: what a run did (in a dry run: would do), photo by photo, for the dashboard's
# summary (STATE_DIR/run_report.json, rewritten at the end of every run).

REPORT_FILE_NAME = "run_report.json"
REPORT_VERSION = 1
REPORT_MAX_ITEMS = 20000  # per category; the counts stay exact
REPORT_CATEGORIES = (
    "upload", "update", "adopted", "moved", "download", "linked", "album_move", "reupload",
    "wiped", "purged", "folders", "folders_removed", "placed", "delete_amazon", "albums", "albums_ok", "conflicts", "decisions", "skipped", "held_back", "errors", "warnings")


class _RunReport(logging.Handler):
    """Collects the run's actions (REPORT.add) and its warnings and errors (as a log handler)."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.reset()

    def reset(self) -> None:
        self.items: dict[str, list] = {}
        self.counts: dict[str, int] = {}
        self.reuploads: set[str] = set()
        self.scan: dict = {}

    def add(self, category: str, path: str, detail: str = "") -> None:
        self.counts[category] = self.counts.get(category, 0) + 1
        items = self.items.setdefault(category, [])
        if len(items) < REPORT_MAX_ITEMS:
            items.append([str(path), str(detail)[:300]] if detail else [str(path)])

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage().strip().splitlines()[0][:500]
        except Exception:  # noqa: BLE001 - a report line must never break the run
            return
        if text.startswith("Deletions held back:"):
            return  # listed under held_back
        self.add("errors" if record.levelno >= logging.ERROR else "warnings", text)

    def save(self, status: dict) -> None:
        kind = ("resolve" if RESOLVE_ONLY else "download" if DOWNLOAD_ONLY else "repair" if REPAIR_FORCED
                else "verify" if VERIFY else "amazon_albums" if AMAZON_ALBUMS else "wipe" if WIPE_AMAZON
                else "empty_trash" if EMPTY_TRASH else "sync")
        report = {
            "version": REPORT_VERSION, "app_version": __version__, "kind": kind, "dry_run": DRY_RUN,
            "two_way": TWO_WAY_SYNC, "started_at": status.get("started_at"),
            "finished_at": status.get("finished_at"), "exit_code": status.get("exit_code"),
            "scan": self.scan,
            "categories": [{"key": k, "count": self.counts[k], "items": self.items.get(k, []),
                            "truncated": self.counts[k] > len(self.items.get(k, []))}
                           for k in REPORT_CATEGORIES if self.counts.get(k)],
        }
        tmp_name = None
        try:
            fd, tmp_name = tempfile.mkstemp(dir=STATE_DIR, prefix=".report-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(report, f, separators=(",", ":"))
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, STATE_DIR / REPORT_FILE_NAME)
        except Exception as e:  # noqa: BLE001 - informational only
            if tmp_name:
                Path(tmp_name).unlink(missing_ok=True)
            print(f"Could not write {REPORT_FILE_NAME}: {type(e).__name__}", file=sys.stderr)


REPORT = _RunReport()


# Main


def flush_pending_album_adds(state: dict) -> int:
    """Add uploaded-but-not-yet-linked nodes to the album. Returns number of failures."""
    pending = list(dict.fromkeys(state["pending_album_add"]))  # de-duplicate, keep order
    album_id = state["album_node_id"]
    if not pending or not AP_ALBUM_NAME:
        return 0  # without a target album, pending links wait until one is configured again
    if DRY_RUN or not album_id:
        log.info(f"[dry-run] Would add {len(pending)} node(s) to the Amazon album")
        return 0
    done, gone, failed = _apply_in_batches(
        lambda ids: album_children(album_id, "add", ids), pending, "Add to album"
    )
    if gone:
        # node no longer exists on Amazon → forget it so the asset is uploaded again
        _forget_gone_nodes(state, gone)
    if done:
        log.info(f"  Added {len(done)} node(s) to album")
    state["pending_album_add"] = [n for n in pending if n in failed]
    save_state(state)
    return len(failed)



def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def log_storage_usage() -> None:
    """Log what Amazon reports as used, by category. Informational only, never fails the run."""
    try:
        usage = ap_get("account/usage")
    except Exception as e:
        log.info(f"Amazon storage usage unavailable ({type(e).__name__})")
        return
    parts = []
    for category in ("photo", "video", "other"):
        total = (usage.get(category) or {}).get("total") or {}
        if isinstance(total.get("bytes"), (int, float)) and isinstance(total.get("count"), int):
            parts.append(f"{category}s {total['count']} ({_fmt_bytes(total['bytes'])})")
            status_update(storage={**_STATUS.get("storage", {}), category: {
                "count": total["count"], "bytes": total["bytes"]}})
    if parts:
        when = usage.get("lastCalculated")
        log.info("Amazon storage: " + ", ".join(parts) + (f" [as of {when}]" if when else ""))


def _retired_timestamp(state: dict, asset_id: str) -> datetime:
    """When this file was last seen in the source folder."""
    for key in ("last_seen", "first_added"):
        parsed = _parse_iso(state[key].get(asset_id))
        if parsed:
            return parsed
    return datetime.min.replace(tzinfo=timezone.utc)


def select_prune_candidates(state: dict, retired: list[str]) -> list[str]:
    """Pick retired assets to recycle according to PRUNE_MODE, oldest first.

    Only files that are no longer in the folder are candidates. Pruning a
    file that is still in the folder would just re-upload it on the next run
    and defeat the whole point of pruning.
    """
    if PRUNE_MODE == "none":
        return []
    ordered = sorted(retired, key=lambda a: (_retired_timestamp(state, a), a))
    chosen: set[str] = set()
    if PRUNE_MODE in ("max_count", "both"):
        # The limit applies to the whole accumulated Amazon set, not just this
        # run's retired files. Never prune files still in the folder.
        overflow = max(0, len(state["synced"]) - PRUNE_MAX_COUNT)
        prune_count = min(overflow, len(ordered))
        if prune_count:
            chosen.update(ordered[:prune_count])
        if prune_count < overflow:
            active_count = len(state["synced"]) - len(ordered)
            log.warning(
                f"PRUNE_MAX_COUNT={PRUNE_MAX_COUNT} cannot be met: {active_count} asset(s) "
                "are still in the folder and will not be pruned"
            )
    if PRUNE_MODE in ("keep_recent", "both"):
        cutoff = datetime.now(timezone.utc) - timedelta(days=PRUNE_KEEP_RECENT_DAYS)
        chosen.update(a for a in ordered if _retired_timestamp(state, a) < cutoff)
    return sorted(chosen, key=lambda a: (_retired_timestamp(state, a), a))



def amazon_video_usage() -> int | None:
    """Bytes of video Amazon reports (billable, else total), or None if unknown."""
    try:
        usage = ap_get("account/usage")
    except AmazonAuthError:
        raise
    except Exception as e:
        log.info(f"Amazon video usage unavailable ({type(e).__name__})")
        return None
    video = usage.get("video") if isinstance(usage, dict) else None
    if not isinstance(video, dict):
        return None
    for key in ("billable", "total"):
        value = (video.get(key) or {}).get("bytes") if isinstance(video.get(key), dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            return int(value)
    return None


class _VideoBudget:
    """VIDEO_USAGE_LIMIT_GB: hold new video uploads once Amazon's video usage reaches it.

    Usage is read once per run (lazily, only if a video is about to be
    uploaded); videos uploaded during the run are added to it. If the usage
    cannot be read, videos are held for this run rather than risk the budget.
    """

    def __init__(self):
        self.loaded = False
        self.observed: int | None = None
        self.added = 0
        self.announced = False

    def held(self) -> bool:
        if not VIDEO_USAGE_LIMIT_BYTES:
            return False
        if not self.loaded:
            self.loaded = True
            self.observed = amazon_video_usage()
            if self.observed is None:
                log.warning("Amazon video usage unknown - holding new video uploads this run "
                            "(VIDEO_USAGE_LIMIT_GB)")
            else:
                log.info(f"Amazon video usage {_fmt_bytes(self.observed)} of "
                         f"VIDEO_USAGE_LIMIT_GB {_fmt_bytes(VIDEO_USAGE_LIMIT_BYTES)}")
        if self.observed is None:
            return True
        if self.observed + self.added >= VIDEO_USAGE_LIMIT_BYTES:
            if not self.announced:
                self.announced = True
                log.warning("Video budget reached (VIDEO_USAGE_LIMIT_GB): holding new video uploads")
            return True
        return False



def _allows_everything() -> bool:
    """The user said an emptied folder (or album) is really meant to be empty."""
    return ALLOW_EMPTY_FOLDER or MAX_DELETE_FRACTION >= 1


def deletion_brake(count: int, total: int, what: str) -> str | None:
    """None if `count` of `total` deletions may go ahead, else what to change to allow them.

    MAX_DELETE_COUNT always applies. MAX_DELETE_FRACTION applies once more than
    DELETE_FRACTION_MIN_COUNT deletions are planned, and whenever *everything* would
    go - unless ALLOW_EMPTY_FOLDER=true says that is intended.
    """
    fraction = count / max(total, 1)
    everything = count >= total > 0
    if count > MAX_DELETE_COUNT:
        return (f"{count} {what} would be deleted, but MAX_DELETE_COUNT is {MAX_DELETE_COUNT}. "
                f"To allow it, set MAX_DELETE_COUNT to {count} or more for one run.")
    if fraction > MAX_DELETE_FRACTION and (count > DELETE_FRACTION_MIN_COUNT
                                           or (everything and not _allows_everything())):
        if everything:
            return (f"All {total} {what} would be deleted. If you really removed them all, "
                    "set ALLOW_EMPTY_FOLDER=true.")
        needed = math.ceil(fraction * 100) / 100
        return (f"{count} of {total} {what} ({fraction:.0%}) would be deleted, but MAX_DELETE_FRACTION "
                f"is {MAX_DELETE_FRACTION:g}. To allow it, set MAX_DELETE_FRACTION to {needed:g} or more "
                "for one run.")
    return None


def _hold_back(hint: str) -> None:
    DELETE_HINTS.append(hint)
    REPORT.add("held_back", hint)
    log.error(f"Deletions held back: {hint}")


def _retire_key(state: dict, rel: str, md5: str) -> str:
    """Key under which an old version of `rel` is kept once its content changed."""
    base = f"{rel}#replaced-{(md5 or 'unknown')[:8]}"
    key, n = base, 1
    while key in state["synced"]:
        n += 1
        key = f"{base}-{n}"
    return key


def detect_moves(state: dict, scan: _Scan) -> int:
    """Files that were moved or renamed keep their Amazon copy instead of a new upload.

    A new path whose size and MD5 match a tracked file that is no longer in the
    folder takes over that file's Amazon node. Returns the number of moves.
    """
    synced, files = state["synced"], state["files"]
    missing_by_size: dict[int, list[str]] = {}
    for rel, rec in files.items():
        if rel in synced and rel not in scan.present and rec.get("md5"):
            missing_by_size.setdefault(rec["size"], []).append(rel)
    if not missing_by_size:
        return 0
    moves = 0
    for rel, info in scan.wanted.items():
        if rel in synced or info["size"] not in missing_by_size:
            continue
        try:
            md5 = file_md5(Path(info["path"]))
        except OSError:
            continue
        info["md5"] = md5
        candidates = missing_by_size[info["size"]]
        old = next((o for o in candidates if files[o]["md5"] == md5), None)
        if old is None:
            continue
        candidates.remove(old)
        node_id = synced[old]
        if DRY_RUN:
            log.info(f"  [dry-run] Would treat {rel} as moved from {old} (no new upload)")
            REPORT.add("moved", rel, f"from {old}")
            info["dry_moved"] = True
            moves += 1
            continue
        synced[rel] = synced.pop(old)
        files.pop(old)
        files[rel] = {"size": info["size"], "mtime_ns": info["mtime_ns"], "md5": md5}
        REPORT.add("moved", rel, f"from {old}")
        for field in ("first_added", "last_seen"):
            if old in state[field]:
                state[field][rel] = state[field].pop(old)
        new_name = safe_filename(PurePosixPath(rel).name, file_uid(rel))
        if new_name != safe_filename(PurePosixPath(old).name, file_uid(old)) \
                and node_id not in state["adopted_nodes"]:
            try:
                rename_node(node_id, new_name)
            except AmazonAuthError:
                raise
            except Exception as e:
                log.info(f"  Could not rename the Amazon copy of {rel} ({e}); keeping its old name")
        log.info(f"  Moved: {old} → {rel} (Amazon copy {node_id} kept)")
        _MOVED_LOCALLY.add(node_id)
        save_state(state)
        moves += 1
    return moves


def adopt_identical(state: dict, scan: _Scan) -> int:
    """New photos that Amazon already has byte for byte (same size and MD5, for example from
    the phone app or an earlier backup) are linked to that copy instead of uploaded. Only new
    files whose size matches a photo on Amazon are hashed. Returns how many were linked (in a
    dry run: would be). Without the Amazon listing nothing is lost: Amazon refuses the duplicate
    upload and the copy is linked then."""
    synced = state["synced"]
    new = {rel: info for rel, info in scan.wanted.items()
           if rel not in synced and not info.get("dry_moved")}
    if not new:
        return 0
    try:
        listing = get_listing()
    except (AmazonAuthError, StopRequested):
        raise
    except Exception as e:  # noqa: BLE001
        log.warning(f"Could not look for copies of new photos on Amazon ({e}); they are matched while uploading")
        return 0
    by_size: dict[int, dict[str, str]] = {}
    for node_id, node in listing.items():
        props = node.get("contentProperties") or {}
        md5, size = str(props.get("md5") or "").lower(), _node_size(props)
        if md5 and size is not None and node.get("kind", "FILE") == "FILE":
            by_size.setdefault(size, {}).setdefault(md5, node_id)
    linked = 0
    for rel in sorted(new):
        info = new[rel]
        candidates = by_size.get(info["size"])
        if not candidates:
            continue
        checkpoint()
        md5 = info.get("md5")
        if md5 is None:
            try:
                md5 = file_md5(Path(info["path"]))
            except OSError:
                continue
            info["md5"] = md5
        node_id = candidates.get(md5)
        if not node_id:
            continue
        linked += 1
        REPORT.add("adopted", rel, "an identical copy is already on Amazon")
        if DRY_RUN:
            info["dry_adopted"] = True
            log.info(f"  [dry-run] {rel}: would link to the identical copy already on Amazon ({node_id})")
            continue
        now = _now_iso()
        synced[rel] = node_id
        state["files"][rel] = {"size": info["size"], "mtime_ns": info["mtime_ns"], "md5": md5}
        state["first_added"].setdefault(rel, now)
        state["last_seen"][rel] = now
        if node_id not in state["adopted_nodes"]:
            state["adopted_nodes"].append(node_id)  # not uploaded by us: never trashed automatically
        if AP_ALBUM_NAME:
            state["pending_album_add"].append(node_id)
        log.info(f"  Linked {rel} to the identical copy already on Amazon ({node_id})")
    if linked:
        save_state(state)
        log.info(f"{linked} new photo(s) are already on Amazon: "
                 + ("would be linked, not uploaded [DRY RUN]" if DRY_RUN else "linked, not uploaded"))
    return linked


def plan_jobs(state: dict, scan: _Scan) -> tuple[list[dict], int]:
    """Upload work for this run: new files and files whose content changed.

    Returns (jobs, unchanged_updates). A file whose size or modification time
    changed is hashed: same content only refreshes the record.
    """
    jobs: list[dict] = []
    synced, files = state["synced"], state["files"]
    refreshed = 0
    for rel, info in scan.wanted.items():
        name = safe_filename(PurePosixPath(rel).name, file_uid(rel))
        if info.get("dry_moved") or info.get("dry_adopted"):
            continue
        if rel not in synced:
            jobs.append({"rel": rel, "info": info, "name": name, "kind": "new", "md5": info.get("md5")})
            continue
        rec = files.get(rel)
        if rec and rec["size"] == info["size"] and rec["mtime_ns"] == info["mtime_ns"]:
            continue
        try:
            md5 = file_md5(Path(info["path"]))
        except OSError as e:
            log.error(f"  Cannot read {rel}: {e.strerror or e}")
            scan.complete = False
            scan.errors += 1
            continue
        if rec and rec.get("md5") == md5:
            if not DRY_RUN:
                files[rel] = {"size": info["size"], "mtime_ns": info["mtime_ns"], "md5": md5}
                refreshed += 1
            continue
        jobs.append({"rel": rel, "info": info, "name": name, "kind": "changed", "md5": md5})
    if refreshed:
        save_state(state)
    return jobs, refreshed


PLACED_ELSEWHERE = "\u0000elsewhere"  # state["placed"]: a photo in a folder that isn't ours (left alone)


class _FolderTree:
    """MIRROR_FOLDERS: the Amazon folders that match the photos folder's sub-folders, under
    `base` (AP_PARENT_FOLDER, or the top of Amazon Drive). Each one is found by name or created
    when first needed; their IDs are kept in state["remote_folders"] and checked once per run.
    In a dry run nothing is created: a missing folder is reported and gives None."""

    def __init__(self, state: dict, base: str | None):
        self.state = state
        self.base = base
        self.checked: set[str] = set()
        self.missing: set[str] = set()

    def folder(self, path: str) -> str | None:
        if not path:
            return self.base
        known = self.state["remote_folders"].get(path)
        if known and known in self.checked:
            return known
        if path in self.missing:
            return None
        parent_path, _, name = path.rpartition("/")
        name = name.replace("\\", "-")  # Amazon refuses "\\" in names
        parent = self.folder(parent_path)
        if parent is None:
            self.missing.add(path)
            if DRY_RUN:
                REPORT.add("folders", path)
            return None
        if known:
            node = get_node(known)
            if _available(node, "FOLDER") and node.get("name") == name and parent in (node.get("parents") or []):
                self.checked.add(known)
                return known
            log.info(f"Amazon folder '{path}' ({known}) is gone, moved or renamed - looking it up again")
        folder_id = self._find(parent, name)
        if folder_id is None:
            if DRY_RUN:
                log.info(f"[dry-run] Would create the Amazon folder '{path}'")
                REPORT.add("folders", path)
                self.missing.add(path)
                return None
            try:
                created = ap_write("POST", "nodes", {"kind": "FOLDER", "name": name, "parents": [parent]})
            except AmazonError as e:
                # Amazon compares names without case: a folder that differs only in case is taken
                folder_id = self._find(parent, name, any_case=True) if e.code == 409 else None
                if folder_id is None:
                    raise
            else:
                folder_id = created.get("id")
                if not isinstance(folder_id, str) or not folder_id:
                    raise AmazonError(200, "folder creation reply without node id")
                log.info(f"Created the Amazon folder '{path}'")
                REPORT.add("folders", path)
        self.state["remote_folders"][path] = folder_id
        self.checked.add(folder_id)
        return folder_id

    @staticmethod
    def _find(parent: str, name: str, any_case: bool = False) -> str | None:
        same = (lambda a: a.lower() == name.lower()) if any_case else (lambda a: a == name)
        matches = [n for n in list_nodes(f"kind:FOLDER AND parents:{parent} AND name:{_escape_filter(name)}")
                   if _available(n, "FOLDER") and same(str(n.get("name") or "")) and n.get("id")
                   and parent in (n.get("parents") or [parent])]
        matches.sort(key=lambda n: (str(n.get("createdDate") or ""), n["id"]))  # the oldest, every time
        return matches[0]["id"] if matches else None


def move_node(node_id: str, from_id: str, to_id: str) -> None:
    """Move a node from one Amazon folder into another (Amazon Drive's Move)."""
    try:
        # safe to repeat: a move that already happened only fails to find the node in from_id
        ap_write("POST", f"nodes/{quote(to_id, safe='')}/children", {"fromParent": from_id, "childId": node_id},
                 repeatable=True)
    except AmazonError as e:
        if isinstance(e, AmazonAuthError) or e.code not in (404, 409):
            raise
        node = get_node(node_id)  # did an earlier try get through (its reply lost to a "busy")?
        if not (node and to_id in (node.get("parents") or [])):
            raise


def place_in_folders(state: dict, tree: _FolderTree) -> int:
    """MIRROR_FOLDERS: move tracked photos that aren't in the Amazon folder of their folder there
    (photos uploaded flat by older versions, and photos moved to another folder locally).
    Only photos in the upload folder or in a folder made for this are moved; a photo found
    anywhere else (an identical copy adopted from another upload) is left where it is.
    Returns the number of errors."""
    placed = state["placed"]
    synced = {rel: node for rel, node in state["synced"].items() if "#replaced-" not in rel}
    for node in [n for n in placed if n not in set(synced.values())]:
        del placed[node]
    folder_ids = {path: fid for path, fid in state["remote_folders"].items()}

    def folder_id(path: str) -> str | None:
        return tree.base if not path else folder_ids.get(path)

    # one Amazon photo can stand for identical copies in several folders here (Amazon keeps one):
    # it stays in the folder of any of them, and only its first copy decides where it goes
    rels_of: dict[str, list[str]] = {}
    for rel, node in sorted(synced.items()):
        rels_of.setdefault(node, []).append(rel)
    todo: list[tuple[str, str, str]] = []  # rel, node, the folder it is in now
    unknown: list[tuple[str, str]] = []
    for node, rels in rels_of.items():
        wants = [rel.rpartition("/")[0] for rel in rels]
        have = placed.get(node)
        if have in wants or have == PLACED_ELSEWHERE:
            continue
        rel = rels[0]
        if have is None or folder_id(have) is None:
            unknown.append((rel, node))
        else:
            todo.append((rel, node, folder_id(have)))
    if unknown:
        try:
            listing = get_listing()
        except (AmazonAuthError, StopRequested):
            raise
        except Exception as e:  # noqa: BLE001 - placing can wait for the next run
            log.warning(f"Could not read the Amazon library to put photos into their folders: {e}")
            listing = None
        if listing is not None:
            ours = {fid for fid in [tree.base, *folder_ids.values()] if fid}
            for rel, node in unknown:
                parents = (listing.get(node) or {}).get("parents") or []
                if not parents:
                    continue  # not listed (yet): next run
                already = [w for w in (r.rpartition("/")[0] for r in rels_of[node]) if folder_id(w) in parents]
                if already:
                    placed[node] = already[0]
                    continue
                now_in = next((p for p in parents if p in ours), None)
                if now_in is None:
                    placed[node] = PLACED_ELSEWHERE
                else:
                    todo.append((rel, node, now_in))
    if not todo:
        save_state(state)
        return 0
    log.info(f"{len(todo):,} photo(s) to {'move' if not DRY_RUN else 'be moved'} into their Amazon folders")
    errors = 0
    for i, (rel, node, now_in) in enumerate(todo):
        checkpoint()
        want = rel.rpartition("/")[0]
        status_update(phase="placing", progress={"kind": "placing", "done": i, "total": len(todo), "current": rel})
        where = want or "the top folder"
        if DRY_RUN:
            tree.folder(want)  # reports the folders that would be made
            REPORT.add("placed", rel, f"into {where}")
            continue
        try:
            target = tree.folder(want)
            if target != now_in:
                move_node(node, now_in, target)
        except (AmazonAuthError, StopRequested):
            save_state(state)
            raise
        except AmazonError as e:
            if not _is_node_state_error(e.code, e.body):
                log.error(f"  Moving {rel} into the Amazon folder '{where}' failed: {e}")
                REPORT.add("errors", rel, f"move into its Amazon folder: {e}")
                errors += 1
                continue
            # the photo is in the Amazon trash: Amazon doesn't move it. It is not an error of this
            # run and not a reason to retry every run; the Conflicts tab handles photos in the trash
            log.warning(f"  Not moving {rel} into the Amazon folder '{where}': it is in the Amazon trash")
            placed[node] = PLACED_ELSEWHERE
            continue
        except Exception as e:  # noqa: BLE001 - one photo failing must not stop the others
            log.error(f"  Moving {rel} into the Amazon folder '{where}' failed: {e}")
            REPORT.add("errors", rel, f"move into its Amazon folder: {e}")
            errors += 1
            continue
        placed[node] = want
        REPORT.add("placed", rel, f"into {where}")
        if i % 50 == 49:
            save_state(state)
    save_state(state)
    log.info(f"Put {len(todo) - errors:,} photo(s) into their Amazon folders")
    return errors


def remove_empty_folders(state: dict, scan: "_Scan") -> int:
    """MIRROR_FOLDERS: an Amazon folder made for a folder that is gone here goes to the Amazon
    trash once it is empty there (deepest first, so a parent can follow its last sub-folder).
    A folder that still holds anything (photos kept on Amazon, or added there) stays.
    Returns the number of errors."""
    folders = state["remote_folders"]
    alive = set()
    for rel in list(scan.present) + list(scan.wanted):
        parts = rel.split("/")[:-1]
        alive.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    errors = 0
    for path in sorted(folders, key=lambda p: (-p.count("/"), p)):
        if path in alive or (Path(SOURCE_DIR) / path).is_dir():
            continue
        checkpoint()
        folder_id = folders[path]
        try:
            node = get_node(folder_id)
            if not _available(node, "FOLDER"):
                if not DRY_RUN:
                    del folders[path]
                continue
            if any((c.get("status") or "AVAILABLE") == "AVAILABLE" for c in album_members(folder_id)):
                log.info(f"Amazon folder '{path}': its folder is gone here, but it still holds files, so it stays")
                continue
            if DRY_RUN:
                log.info(f"[dry-run] Would move the empty Amazon folder '{path}' to the trash (its folder is gone)")
                REPORT.add("folders_removed", path)
                continue
            trash_album(folder_id)  # recurse=false: only the (empty) folder itself, never what is in it
        except (AmazonAuthError, StopRequested):
            raise
        except Exception as e:  # noqa: BLE001 - one folder must not stop the others
            log.error(f"Amazon folder '{path}' could not be removed: {e}")
            errors += 1
            continue
        del folders[path]
        save_state(state)
        log.info(f"Moved the empty Amazon folder '{path}' to the trash (its folder is gone)")
        REPORT.add("folders_removed", path)
    return errors


def run_job(job: dict, parent_id: str) -> dict:
    """Upload one file. Never raises; touches no state."""
    try:
        node_id, how, size, md5 = upload_file(job["info"], job["name"], parent_id, job["md5"])
    except AmazonAuthError as e:
        return {"job": job, "auth": e}
    except SkipAsset as e:
        return {"job": job, "skip": str(e)}
    except Exception as e:
        return {"job": job, "error": e}
    return {"job": job, "node": node_id, "how": how, "size": size, "md5": md5}


def _admit(job: dict, budget: _VideoBudget, totals: dict) -> dict | None:
    """Main thread, before a job starts: dry-run and video budget."""
    if DRY_RUN:
        what = "upload" if job["kind"] == "new" else "upload the changed version of"
        log.info(f"  [dry-run] Would {what} {job['rel']}")
        REPORT.add("upload" if job["kind"] == "new" else "update", job["rel"])
        return None
    if job["info"]["type"] == "VIDEO" and budget.held():
        totals["deferred"] += 1
        return None
    return job


def _apply(state: dict, out: dict, totals: dict, budget: _VideoBudget) -> None:
    """Main thread: record one finished job in the state (saved immediately)."""
    job = out["job"]
    rel, info = job["rel"], job["info"]
    if "auth" in out:
        raise out["auth"]
    if "skip" in out:
        log.info(f"  Skipped {rel}: {out['skip']}")
        REPORT.add("skipped", rel, out["skip"])
        totals["skipped"] += 1
        return
    if "error" in out:
        log.error(f"  Failed {rel}: {out['error']}")
        totals["errors"] += 1
        return
    node_id, how = out["node"], out["how"]
    synced = state["synced"]
    old_node = synced.get(rel)
    if TWO_WAY_SYNC and FOLLOW_ALBUMS and how != "adopted":
        state["album_seen"].setdefault(node_id, [])  # just uploaded: in no album yet
    if job["kind"] == "changed" and old_node and old_node != node_id:
        # keep the previous version under its own key: never present again, so
        # mirror mode trashes it like a deleted file and accumulate mode keeps it
        old_key = _retire_key(state, rel, state["files"].get(rel, {}).get("md5", ""))
        synced[old_key] = old_node
        for field in ("first_added", "last_seen"):
            if rel in state[field]:
                state[field][old_key] = state[field][rel]
        log.info(f"  Updated: {rel} → {node_id} (previous version {old_node} kept as {old_key})")
        state["first_added"][rel] = _now_iso()
    else:
        log.info(f"  {how.capitalize()}: {rel} → {node_id}")
        state["first_added"].setdefault(rel, _now_iso())
    if job["kind"] == "changed":
        REPORT.add("update", rel)
    elif how == "adopted":
        REPORT.add("adopted", rel, "an identical copy was already on Amazon")
    elif rel not in REPORT.reuploads:
        REPORT.add("upload", rel)
    synced[rel] = node_id
    if job.get("folder") is not None and how != "adopted":
        state["placed"][node_id] = job["folder"]  # uploaded straight into its Amazon folder
    state["files"][rel] = {"size": info["size"], "mtime_ns": info["mtime_ns"], "md5": out["md5"]}
    state["last_seen"][rel] = _now_iso()
    if AP_ALBUM_NAME:
        state["pending_album_add"].append(node_id)
    if how == "adopted" and node_id not in state["adopted_nodes"]:
        # not uploaded by us (could be the user's own backup): never trash it
        state["adopted_nodes"].append(node_id)
    if info["type"] == "VIDEO":
        budget.added += out["size"]
    save_state(state)
    totals["uploaded"] += 1
    if AP_ALBUM_NAME and len(state["pending_album_add"]) >= AMAZON_BATCH_SIZE:
        totals["errors"] += flush_pending_album_adds(state)


def transfer(state: dict, jobs: list[dict], parent_id: str | None, tree: "_FolderTree | None" = None) -> dict:
    """Run the upload jobs, UPLOAD_WORKERS at a time.

    Workers only read and upload; every state change, save and album link
    happens on this (main) thread, one result at a time, so the state file
    stays consistent. A rejected Amazon login stops new jobs; the ones
    already running are finished and recorded before the error is raised.
    """
    totals = {"uploaded": 0, "skipped": 0, "deferred": 0, "errors": 0}
    budget = _VideoBudget()
    auth_error: AmazonAuthError | None = None

    def target(job: dict) -> str | None:
        """The Amazon folder this upload goes into (MIRROR_FOLDERS: its own folder, made if
        needed), or None when that folder can't be had (the job is then skipped as an error)."""
        if tree is None:
            return parent_id
        folder = job["rel"].rpartition("/")[0]
        try:
            folder_id = tree.folder(folder)
        except (AmazonAuthError, StopRequested):
            raise
        except Exception as e:  # noqa: BLE001 - one folder failing must not stop the others
            log.error(f"  Amazon folder '{folder}' for {job['rel']}: {e}")
            totals["errors"] += 1
            REPORT.add("errors", job["rel"], f"Amazon folder: {e}")
            return None
        job["folder"] = folder
        return folder_id

    def progress(done: int, current: str = "") -> None:
        status_update(phase="uploading", progress={
            "done": done, "total": len(jobs), "uploaded": totals["uploaded"],
            "skipped": totals["skipped"], "errors": totals["errors"], "current": current})

    if UPLOAD_WORKERS == 1:
        for index, job in enumerate(jobs):
            checkpoint()
            progress(index, job["rel"])
            if not transfer_window_open():
                totals["deferred"] += len(jobs) - index
                log.info(f"Upload window closed: {len(jobs) - index} upload(s) deferred to a later run")
                break
            folder_id = target(job)
            if folder_id is None and not DRY_RUN:
                continue
            job = _admit(job, budget, totals)
            if job is not None:
                _apply(state, run_job(job, folder_id), totals, budget)
    else:
        with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS, thread_name_prefix="upload") as pool:
            queue = iter(enumerate(jobs))
            running: set = set()
            future_rel: dict = {}
            stop = False
            finished = 0
            while True:
                while not stop and len(running) < UPLOAD_WORKERS:
                    checkpoint()
                    item = next(queue, None)
                    if item is None:
                        stop = True
                        break
                    index, job = item
                    if not transfer_window_open():
                        totals["deferred"] += len(jobs) - index
                        log.info(f"Upload window closed: {len(jobs) - index} upload(s) deferred to a later run")
                        stop = True
                        break
                    try:
                        folder_id = target(job)
                        if folder_id is None and not DRY_RUN:
                            continue
                        job = _admit(job, budget, totals)
                    except AmazonAuthError as e:
                        auth_error, stop = e, True
                        break
                    if job is not None:
                        future = pool.submit(run_job, job, folder_id)
                        future_rel[future] = job["rel"]
                        running.add(future)
                if not running:
                    break
                done, running = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    try:
                        _apply(state, future.result(), totals, budget)
                    except AmazonAuthError as e:
                        auth_error = auth_error or e
                        stop = True
                    finished += 1
                    progress(finished, future_rel.get(future, ""))
        if auth_error is not None:
            raise auth_error
    totals["errors"] += flush_pending_album_adds(state)
    return totals


_USER_ALBUMS: dict | None = None  # per run: album name -> [album ids, oldest first]


def _albums_by_name() -> dict:
    """Every available Amazon album by name (read once per run)."""
    global _USER_ALBUMS
    if _USER_ALBUMS is None:
        by_name: dict[str, list] = {}
        nodes = [n for n in list_nodes("kind:VISUAL_COLLECTION AND status:(AVAILABLE*)")
                 if n.get("status", "AVAILABLE") == "AVAILABLE" and n.get("id") and n.get("name")]
        for n in sorted(nodes, key=lambda n: n.get("createdDate", "")):
            by_name.setdefault(n["name"], []).append(n["id"])
        _USER_ALBUMS = by_name
    return _USER_ALBUMS


_ALBUM_CHECKED: dict = {}  # album id -> really available (read once per run)


def _live_albums(name: str, skip=()) -> list[str]:
    """The albums named `name` that really are available, oldest first. Amazon's search lags
    behind (an album moved to the trash a moment ago can still be listed as available, or
    listed without a status), so each one is read on its own before it is used: photos added
    to an album in the trash would never be seen."""
    live = []
    for album_id in _albums_by_name().get(name, []):
        if album_id in skip:
            continue
        if album_id not in _ALBUM_CHECKED:
            node = get_node(album_id)
            _ALBUM_CHECKED[album_id] = _available(node, "VISUAL_COLLECTION") and node.get("name") == name
            if not _ALBUM_CHECKED[album_id]:
                log.info(f"Album '{name}' ({album_id}) is in the trash or gone - not used")
        if _ALBUM_CHECKED[album_id]:
            live.append(album_id)
    return live


def _mirror_album_name(key: str, _unused: str = "") -> str:
    # Amazon refuses "/" (and "\\") in names: sub-folders are joined with " › "
    name = "".join(ch for ch in f"{FOLDER_ALBUM_PREFIX}{key.replace('/', ' › ')}" if ch.isprintable())
    name = name.replace("/", "-").replace("\\", "-").strip()
    return name[:200] or f"Folder {file_uid(key)[:8]}"


def _forget_gone_nodes(state: dict, gone: set) -> set:
    """Amazon answered 404 for these nodes (deleted for good). Unless photos deleted on Amazon are
    left alone, they are forgotten so the files are uploaded again. Returns the nodes kept."""
    if not gone:
        return set()
    if AMAZON_RULE == "leave" and not REPAIR_FORCED:
        log.warning(f"  {len(gone)} photo(s) no longer exist on Amazon; left as they are "
                    "(When a photo is deleted on Amazon: Leave it)")
        return set(gone)
    log.warning(f"  {len(gone)} photo(s) no longer exist on Amazon; uploading them again")
    for rel, node in list(state["synced"].items()):
        if node in gone:
            _forget_tracking(state, rel)
            _remember_node(state, node)
    return set()


def sync_mirror_albums(state: dict, target_albums: list[tuple[str, str]], src: _Scan) -> tuple[int, bool]:
    """FOLDER_ALBUMS: one Amazon album per subfolder, created and owned by this tool.

    Only albums recorded in state["mirror_albums"] (created here) are ever
    changed, and only memberships this tool added are ever removed. Removals
    need a complete listing of that album and pass the deletion brake.
    Albums that drop out of the sources are left as they are.
    Returns (errors, removals_blocked).
    """
    errors = 0
    blocked = False
    mirrors = state["mirror_albums"]
    current = {aid for _, aid in target_albums}
    left = [aid for aid in mirrors if aid not in current]
    if left and SYNC_MODE != "mirror":
        log.info(f"{len(left)} folder album(s) whose folder is gone are kept on Amazon (photos deleted in the "
                 "folder are not deleted on Amazon)")
    for album_label, album_key_id in target_albums:
        checkpoint()
        name = _mirror_album_name(album_label, album_key_id)
        entry = mirrors.get(album_key_id)
        if entry is not None:
            node = get_node(entry["node_id"])
            if not _available(node, "VISUAL_COLLECTION"):
                log.warning(f"Folder album '{entry['name']}' ({entry['node_id']}) is gone on Amazon - recreating it")
                entry = None
            elif entry.get("owned", True) is False:
                pass  # the user's own album (two-way sync): never renamed
            elif entry["name"] != name:
                if node.get("name") != entry["name"]:
                    log.info(f"Folder album {entry['node_id']} was renamed on Amazon to "
                             f"'{node.get('name')}' - keeping that name")
                    if not DRY_RUN:
                        entry["name"] = name
                        save_state(state)
                elif DRY_RUN:
                    log.info(f"[dry-run] Would rename folder album '{entry['name']}' to '{name}'")
                    REPORT.add("albums", name, f"renamed from {entry['name']}")
                else:
                    try:
                        rename_node(entry["node_id"], name)
                    except AmazonAuthError:
                        raise
                    except Exception as e:
                        log.error(f"Renaming folder album '{entry['name']}' failed: {e}")
                        errors += 1
                    else:
                        log.info(f"Renamed folder album '{entry['name']}' → '{name}'")
                        REPORT.add("albums", name, f"renamed from {entry['name']}")
                        entry["name"] = name
                        save_state(state)
        if entry is None:
            source_id = state["album_sources"].get(album_key_id)
            source = get_node(source_id) if source_id else None
            if _available(source, "VISUAL_COLLECTION"):
                # photos of this folder were downloaded from the user's own album of that
                # name: use it instead of creating a duplicate (and never trash it)
                entry = {"node_id": source_id, "name": source.get("name") or name, "members": [], "owned": False}
                if DRY_RUN:
                    log.info(f"[dry-run] Would use your Amazon album '{entry['name']}' for folder '{album_key_id}'")
                else:
                    log.info(f"Using your Amazon album '{entry['name']}' ({source_id}) for folder '{album_key_id}'")
                    mirrors[album_key_id] = entry
                    save_state(state)
        if entry is None:
            # an album you already made with exactly this name (for example from the folder on
            # Amazon): photos are added to it, but it is never renamed, emptied or deleted
            used = {e.get("node_id") for e in mirrors.values()}
            try:
                same = _live_albums(name, skip=used)
            except AmazonAuthError:
                raise
            except Exception as e:  # noqa: BLE001 - then a new album is made, as before
                log.warning(f"Could not look for an existing album named '{name}': {e}")
                same = []
            if same:
                if len(same) > 1:
                    log.warning(f"{len(same)} Amazon albums are named '{name}' - using the oldest")
                entry = {"node_id": same[0], "name": name, "members": [], "owned": False}
                REPORT.add("albums", name, "your existing album with this name")
                if DRY_RUN:
                    log.info(f"[dry-run] Would use your Amazon album '{name}' for folder '{album_key_id}'")
                else:
                    log.info(f"Using your Amazon album '{name}' ({same[0]}) for folder '{album_key_id}'")
                    mirrors[album_key_id] = entry
                    save_state(state)
        if entry is None:
            if DRY_RUN:
                log.info(f"[dry-run] Would create folder album '{name}'")
                REPORT.add("albums", name, "new album")
                entry = {"node_id": None, "name": name, "members": []}
            else:
                try:
                    node_id = create_album(name)
                except AmazonAuthError:
                    raise
                except Exception as e:
                    log.error(f"Creating folder album '{name}' failed: {e}")
                    errors += 1
                    continue
                log.info(f"Created folder album '{name}' → {node_id}")
                REPORT.add("albums", name, "new album")
                entry = mirrors[album_key_id] = {"node_id": node_id, "name": name, "members": []}
                save_state(state)

        album_node = entry["node_id"]
        members = set(entry["members"])
        synced = state["synced"]
        live = set(synced.values())
        held = {c["rel"]: c for c in state["conflicts"].values()}  # undecided photos: albums stay as they are
        desired = {synced[a] for a in src.album_members.get(album_key_id, ()) if a in synced and a not in held}
        protected = {c["node"] for c in held.values()}
        to_add = sorted(desired - members)
        to_remove = sorted(members - desired - protected)
        if to_remove and not src.album_complete.get(album_key_id):
            log.error(f"Folder album '{name}': not removing {len(to_remove)} photo(s) - "
                      "the folder scan was incomplete")
            blocked, to_remove = True, []
        elif (moved := [n for n in to_remove if n in live]) and (
                hint := deletion_brake(len(moved), len(members), f"photos of folder album '{name}'")):
            # files deleted from Amazon already passed the brake; only still-synced
            # photos leaving the album (moved to another folder) are counted here
            _hold_back(hint)
            blocked, to_remove = True, []
        if DRY_RUN:
            if to_add or to_remove:
                log.info(f"[dry-run] Folder album '{name}': would add {len(to_add)}, remove {len(to_remove)}")
                REPORT.add("albums", name, f"+{len(to_add)} photos, −{len(to_remove)} photos")
            continue
        if to_add:
            done, gone, failed = _apply_in_batches(
                lambda ids: album_children(album_node, "add", ids), to_add, f"Add to album '{name}'")
            members |= done | _forget_gone_nodes(state, gone)  # kept ones: not tried again
            if TWO_WAY_SYNC and FOLLOW_ALBUMS:
                for n in done:  # we put it there: not a move made on Amazon
                    if n in state["album_seen"] and album_node not in state["album_seen"][n]:
                        state["album_seen"][n] = sorted([*state["album_seen"][n], album_node])
            errors += len(failed)
        if to_remove:
            done, gone, failed = _apply_in_batches(
                lambda ids: album_children(album_node, "remove", ids), to_remove, f"Remove from album '{name}'")
            members -= done | gone
            errors += len(failed)
        if to_add or to_remove:
            log.info(f"Folder album '{name}': {len(desired)} photo(s), "
                     f"added {len(to_add)}, removed {len(to_remove)}")
            REPORT.add("albums", name, f"+{len(to_add)} photos, −{len(to_remove)} photos")
        entry["members"] = sorted(members)
        save_state(state)
    if target_albums:
        log.info(f"Folder albums: {len(target_albums)} folder(s) checked"
                 + (f", {errors} error(s)" if errors else ", all up to date"))
    return errors, blocked


# Two-way sync: download photos that are on Amazon but were never in the folder


def _safe_component(raw, *, keep_extension: bool = False) -> str:
    """One path component made safe for the photos folder (see TWO_WAY_SYNC)."""
    text = "".join("_" if (ch in '/\\<>:"|?*' or ord(ch) < 32 or ord(ch) == 127) else ch
                   for ch in str(raw or "")).strip()
    text = re.sub(r"^\.+", lambda m: "_" * len(m.group(0)), text)  # no leading dot: never hidden
    if len(text) > DOWNLOAD_COMPONENT_MAX:
        suffix = PurePosixPath(text).suffix if keep_extension else ""
        if len(suffix) > 20:
            suffix = ""
        text = text[:DOWNLOAD_COMPONENT_MAX - len(suffix)].rstrip() + suffix
    if not text:
        return "Amazon"
    if text in SKIPPED_DIRS:
        text += "_"
    return text


def _created_stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _node_count(filters: str) -> int:
    page = ap_get("nodes", f"filters={quote(filters, safe='')}&limit=1&offset=0")
    return int(page.get("count") or 0)


_LISTING: dict = {}  # this run's listing of the AVAILABLE photos/videos on Amazon (see get_listing)
_listing_incomplete = False


# The Amazon library index (STATE_DIR/amazon_index.json) remembers what the last listing
# found, so later runs only ask Amazon for what changed since (modifiedDate), and read the
# whole library again every AMAZON_FULL_RESCAN_DAYS days, when the dashboard asks for it
# (STATE_DIR/amazon_rescan) or when the "changed since" question is not answered.
INDEX_FILE_NAME = "amazon_index.json"
INDEX_INFO_FILE_NAME = "amazon_index_info.json"  # small summary for the dashboard
RESCAN_FLAG_NAME = "amazon_rescan"
INDEX_VERSION = 1
INDEX_SLACK = timedelta(minutes=10)  # overlap between "changed since" windows (clock differences)
_NODE_FIELDS = ("id", "name", "kind", "status", "parents", "createdDate", "modifiedDate", "contentProperties",
                "settings")


def _slim_node(node: dict) -> dict:
    slim = {k: node[k] for k in _NODE_FIELDS if k in node}
    props = slim.get("contentProperties")
    if isinstance(props, dict):
        slim["contentProperties"] = {k: props[k] for k in ("md5", "size", "contentType", "contentDate") if k in props}
    settings = slim.get("settings")
    if isinstance(settings, dict):
        slim["settings"] = {"hidden": settings.get("hidden")} if "hidden" in settings else {}
    return slim


def _index_paths() -> tuple[Path, Path, Path]:
    return STATE_DIR / INDEX_FILE_NAME, STATE_DIR / INDEX_INFO_FILE_NAME, STATE_DIR / RESCAN_FLAG_NAME


def load_index() -> dict | None:
    path = _index_paths()[0]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning(f"The Amazon library index is unreadable ({e}); reading the whole library again")
        return None
    if not isinstance(data, dict) or data.get("version") != INDEX_VERSION or not isinstance(data.get("nodes"), dict):
        return None
    return data


def save_index(index: dict) -> None:
    path, info_path, _flag = _index_paths()
    for target, payload in ((path, index), (info_path, {
            "version": INDEX_VERSION, "items": len(index["nodes"]), "albums": len(index.get("albums") or {}),
            "full_at": index.get("full_at"), "updated_at": index.get("updated_at"),
            "last_mode": index.get("last_mode"), "incremental": index.get("incremental", True),
            "full_rescan_days": AMAZON_FULL_RESCAN_DAYS})):
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=".index-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, separators=(",", ":"))
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
        except OSError as e:
            if tmp:
                Path(tmp).unlink(missing_ok=True)
            log.warning(f"Could not save the Amazon library index ({e})")
            return


def _full_due(index: dict | None, types: str) -> str | None:
    """Why the whole library has to be read this run, or None."""
    flag = _index_paths()[2]
    if flag.exists():
        return "asked for on the dashboard"
    if REPAIR_FORCED:
        # photos deleted from the Amazon trash for good never show up as changes
        return "Re-upload missing was asked for on the dashboard"
    if VERIFY:
        return "Verify was asked for on the dashboard"
    if index is None:
        return "first read"
    if index.get("types") != types:
        return "What to upload changed"
    if AMAZON_FULL_RESCAN_DAYS == 0:
        return "set to read everything every run"
    if not index.get("incremental", True):
        return "Amazon does not answer \"changed since\" questions"
    try:
        last_full = datetime.fromisoformat(index["full_at"])
    except (KeyError, TypeError, ValueError):
        return "first read"
    if datetime.now(timezone.utc) - last_full >= timedelta(days=AMAZON_FULL_RESCAN_DAYS):
        return f"{AMAZON_FULL_RESCAN_DAYS} day(s) since the last full read"
    return None


def get_listing() -> dict[str, dict]:
    """Every AVAILABLE image (and video, with SYNC_TYPES) node on Amazon, once per run, using
    the library index where possible (see above).

    Raises what the first attempt raised (an Amazon login problem is never cached).
    """
    if "error" in _LISTING:
        raise _LISTING["error"]
    if "nodes" in _LISTING:
        return _LISTING["nodes"]
    types = ",".join(sorted(SYNC_TYPES))
    index = load_index()
    reason = _full_due(index, types)
    started = datetime.now(timezone.utc)
    if reason is None:
        try:
            nodes = _changed_listing(index, types)
            index["updated_at"] = started.isoformat(timespec="seconds")
            index["since"] = (started - INDEX_SLACK).isoformat(timespec="seconds")
            index["last_mode"] = "changes"
            save_index(index)
            _LISTING["nodes"] = nodes
            _LISTING["complete"] = True
            return nodes
        except (AmazonAuthError, StopRequested):
            raise
        except Exception as e:
            log.warning(f"Amazon did not answer the \"changed since\" question ({e}); reading the whole library")
            index["incremental"] = False if isinstance(e, AmazonError) and e.code == 400 else index.get("incremental", True)
            reason = "the changes could not be read"
    log.info(f"Reading the whole Amazon Photos library ({reason})")
    nodes = _full_listing()
    complete = _LISTING.get("complete", False)
    albums = (index or {}).get("albums") if (index or {}).get("types") == types else None
    new_index = {"version": INDEX_VERSION, "types": types, "nodes": {i: _slim_node(n) for i, n in nodes.items()},
                 "albums": albums or {}, "full_at": started.isoformat(timespec="seconds") if complete else
                 (index or {}).get("full_at"),
                 "updated_at": started.isoformat(timespec="seconds"),
                 "since": (started - INDEX_SLACK).isoformat(timespec="seconds"), "last_mode": "full",
                 "incremental": (index or {}).get("incremental", True) if reason != "asked for on the dashboard"
                 else True}
    if reason == "asked for on the dashboard":
        new_index["albums"] = {}  # re-read every album too
    save_index(new_index)
    if complete:
        _index_paths()[2].unlink(missing_ok=True)
    return nodes


def _changed_listing(index: dict, types: str) -> dict[str, dict]:
    """Bring the index up to date with what changed on Amazon since the last read."""
    since = datetime.fromisoformat(index["since"])
    stamp = f"modifiedDate:[{_created_stamp(since)} TO {_created_stamp(datetime.now(timezone.utc) + timedelta(days=2))}]"
    filters = [f"kind:(FILE*) AND contentProperties.contentType:({prefix}*) AND {stamp}"
               for prefix, wanted in (("image", "IMAGE"), ("video", "VIDEO")) if wanted in SYNC_TYPES]
    total = sum(_node_count(f) for f in filters)
    log.info(f"Amazon Photos library: {len(index['nodes'])} item(s) remembered; {total} changed since "
             f"{since.isoformat(timespec='minutes')}")
    _LISTING_PROGRESS.update({"what": "changes on Amazon Photos", "done": 0, "total": total})
    status_update(force=True, phase="listing", progress={
        "kind": "listing", "what": "changes on Amazon Photos", "done": 0, "total": total})
    added = removed = 0
    try:
        for f in filters:
            for node in list_nodes_windowed(f):
                if not isinstance(node, dict) or not node.get("id"):
                    continue
                if node.get("status") == "AVAILABLE":
                    added += node["id"] not in index["nodes"]
                    index["nodes"][node["id"]] = _slim_node(node)
                elif index["nodes"].pop(node["id"], None) is not None:
                    removed += 1
    finally:
        _LISTING_PROGRESS.clear()
    if added or removed:
        log.info(f"Amazon Photos library: {added} new, {removed} removed since the last read")
    _drop_trashed(index, types)
    return {i: dict(n) for i, n in index["nodes"].items()}


def _drop_trashed(index: dict, types: str) -> None:
    """Photos moved to the Amazon trash do not always show up as "changed since": the index would
    keep them as available (and a two-way sync would download them again). The trash is read
    whenever its size differs from the last time; photos found in it leave the index."""
    filters = [f"kind:(FILE*) AND contentProperties.contentType:({prefix}*) AND status:(TRASH*)"
               for prefix, wanted in (("image", "IMAGE"), ("video", "VIDEO")) if wanted in SYNC_TYPES]
    try:
        count = sum(_node_count(f) for f in filters)
        if count == index.get("trash_count"):
            return
        ids = {n["id"] for f in filters for n in list_nodes_windowed(f) if isinstance(n, dict) and n.get("id")}
    except (AmazonAuthError, StopRequested):
        raise
    except Exception as e:  # noqa: BLE001 - the next run asks again
        log.warning(f"Could not read the Amazon trash to leave its photos out ({e})")
        return
    dropped = sum(index["nodes"].pop(i, None) is not None for i in ids)
    index["trash_count"] = count
    if dropped:
        log.info(f"Amazon Photos library: {dropped} photo(s) are in the Amazon trash and are left out")


def _full_listing() -> dict[str, dict]:
    """Every AVAILABLE image (and video, with SYNC_TYPES) node on Amazon, read in full."""
    global _listing_incomplete
    _listing_incomplete = False
    nodes: dict[str, dict] = {}
    filters = [f"kind:(FILE*) AND contentProperties.contentType:({prefix}*) AND status:(AVAILABLE*)"
               for prefix, wanted in (("image", "IMAGE"), ("video", "VIDEO")) if wanted in SYNC_TYPES]
    try:
        total = sum(_node_count(f) for f in filters)
        log.info(f"Reading the Amazon Photos library: {total} item(s)")
        _LISTING_PROGRESS.update({"what": "Amazon Photos library", "done": 0, "total": total})
        status_update(force=True, phase="listing", progress={
            "kind": "listing", "what": "Amazon Photos library", "done": 0, "total": total})
        for f in filters:
            for node in list_nodes_windowed(f):
                if isinstance(node, dict) and node.get("id"):
                    nodes.setdefault(node["id"], node)
    except AmazonAuthError:
        raise
    except StopRequested:
        raise
    except Exception as e:
        _LISTING["error"] = e
        raise
    finally:
        _LISTING_PROGRESS.clear()
    _LISTING["nodes"] = nodes
    _LISTING["complete"] = not _listing_incomplete
    return nodes


def list_nodes_windowed(filters: str) -> list[dict]:
    """Every node matching `filters`, even beyond Amazon's offset limit (9999).

    A result that is too large is split into createdDate windows, halving a window
    until each holds at most DOWNLOAD_WINDOW_MAX nodes. Windows overlap at their
    edges (so no node falls between two); nodes are de-duplicated by ID.
    """
    if _node_count(filters) <= DOWNLOAD_WINDOW_MAX:
        return list_nodes(filters)
    found: dict[str, dict] = {}
    start = datetime(1990, 1, 1, tzinfo=timezone.utc)
    end = datetime.now(timezone.utc) + timedelta(days=2)

    def window(lo: datetime, hi: datetime) -> None:
        clause = f"{filters} AND createdDate:[{_created_stamp(lo)} TO {_created_stamp(hi)}]"
        count = _node_count(clause)
        if count == 0:
            return
        if count <= DOWNLOAD_WINDOW_MAX or (hi - lo) <= timedelta(seconds=1):
            if count > AMAZON_MAX_OFFSET:
                global _listing_incomplete
                _listing_incomplete = True
                log.warning(f"{count} Amazon nodes were created within one second; only {AMAZON_MAX_OFFSET} "
                            "can be listed")
            for node in list_nodes(clause):
                if isinstance(node, dict) and node.get("id"):
                    found[node["id"]] = node
            return
        mid = lo + (hi - lo) / 2
        window(lo, mid)
        window(mid, hi)

    window(start, end)
    return list(found.values())


def _album_folder_map(state: dict) -> dict[str, list[tuple[str, str, str | None]]]:
    """node id -> [(album id, album name, folder key when it is one of our folder albums)].
    Read once per run (album following and downloads share it)."""
    global _ALBUM_MAP
    if _ALBUM_MAP is None:
        _ALBUM_MAP = _read_album_folder_map(state)
    return _ALBUM_MAP


def _read_album_folder_map(state: dict) -> dict[str, list[tuple[str, str, str | None]]]:
    ours = {e["node_id"]: key for key, e in state["mirror_albums"].items()}
    skip = {state["album_node_id"]} if AP_ALBUM_NAME and state["album_node_id"] else set()
    mapping: dict[str, list[tuple[str, str, str | None]]] = {}
    albums = list_nodes("kind:VISUAL_COLLECTION AND status:AVAILABLE")
    # albums unchanged since the last run (same modifiedDate) come from the library index
    index = load_index()
    cache = index.setdefault("albums", {}) if index is not None else {}
    fresh: dict[str, dict] = {}
    reread = 0
    for position, album in enumerate(albums):
        checkpoint()
        status_update(phase="listing", progress={"kind": "albums", "what": "albums", "done": position,
                                                 "total": len(albums)})
        album_id = album.get("id")
        if not album_id or not _available(album, "VISUAL_COLLECTION") or album_id in skip:
            continue
        modified = album.get("modifiedDate")
        cached = cache.get(album_id)
        if cached and modified and cached.get("modified") == modified:
            member_ids = list(cached.get("members") or [])
            if cached.get("no_access"):
                fresh[album_id] = cached
                continue
        else:
            try:
                member_ids = [m["id"] for m in album_members(album_id)
                              if m.get("id") and (m.get("status") or "AVAILABLE") == "AVAILABLE"]
            except AmazonAuthError:
                raise
            except AmazonNoAccess:
                # remembered until the album changes, so later runs don't ask again
                log.info(f"Skipping album '{album.get('name')}': it belongs to another Amazon app, "
                         "which Amazon doesn't let Amazon Photos open")
                fresh[album_id] = {"name": str(album.get("name") or ""), "modified": modified,
                                   "members": [], "no_access": True}
                continue
            except Exception as e:
                log.warning(f"Could not list album '{album.get('name')}' ({e}); its photos are placed by Drive folder")
                continue
            reread += 1
        fresh[album_id] = {"name": str(album.get("name") or ""), "modified": modified, "members": member_ids}
        for member_id in member_ids:
            mapping.setdefault(member_id, []).append((album_id, str(album.get("name") or ""), ours.get(album_id)))
    if index is not None:
        index["albums"] = fresh
        save_index(index)
        if albums:
            log.info(f"Amazon albums: {len(fresh)}, {reread} read again (the others had not changed)")
    return mapping


class _LocalIndex:
    """What is already in the photos folder, for duplicate detection (hashes are made lazily)."""

    def __init__(self, state: dict, scan: _Scan):
        self.tracked = {rec["md5"] for rec in state["files"].values() if rec.get("md5")}
        self.by_size: dict[int, list[str]] = {}
        for rel, info in scan.present.items():
            self.by_size.setdefault(info["size"], []).append(rel)
        self.md5s: dict[str, str | None] = {}

    def md5_of(self, rel: str) -> str | None:
        if rel not in self.md5s:
            try:
                self.md5s[rel] = file_md5(SOURCE_DIR / rel)
            except OSError:
                self.md5s[rel] = None
        return self.md5s[rel]

    def has_content(self, md5: str, size: int) -> bool:
        if md5 in self.tracked:
            return True
        return any(self.md5_of(rel) == md5 for rel in self.by_size.get(size, ()))

    def add(self, rel: str, size: int, md5: str) -> None:
        self.tracked.add(md5)
        self.by_size.setdefault(size, []).append(rel)
        self.md5s[rel] = md5


class _ReadOnly(Exception):
    """The photos folder cannot be written to."""


class _OutOfSpace(Exception):
    """Not enough free disk space to keep downloading."""


def _content_time(props: dict, node: dict) -> float | None:
    for value in (props.get("contentDate"), node.get("createdDate")):
        moment = _parse_iso(value)
        if moment is not None:
            try:
                ts = moment.timestamp()
            except (OverflowError, OSError, ValueError):
                continue
            if 0 < ts < time.time() + 86400:
                return ts
    return None


def _node_size(props: dict) -> int | None:
    size = props.get("size")
    return size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None


def _drive_folder_names(node: dict, root_id: str, state: dict, cache: dict) -> list[str]:
    """Names of the Amazon Drive folders above `node` (outermost first); our upload folder and the root end the walk."""
    own = (state.get("parent_folder") or {}).get("id")
    names: list[str] = []
    parents = node.get("parents") or []
    pid = parents[0] if parents else None
    for _ in range(DOWNLOAD_MAX_FOLDER_DEPTH):
        if not pid or pid == root_id or pid == own:
            break
        if pid not in cache:
            try:
                cache[pid] = get_node(pid)
            except AmazonNoAccess:  # a folder of another Amazon app: the path ends here
                cache[pid] = None
        folder = cache[pid]
        if not folder or folder.get("isRoot") or not _available(folder, "FOLDER"):
            break
        names.append(str(folder.get("name") or ""))
        ups = folder.get("parents") or []
        pid = ups[0] if ups else None
    names.reverse()
    return names


class _Downloader:
    """One run of the download step (two-way sync). All state changes happen on this object."""

    def __init__(self, state: dict, scan: _Scan):
        self.state, self.scan = state, scan
        self.index = _LocalIndex(state, scan)
        self.totals = {"downloaded": 0, "bytes": 0, "skipped": 0, "errors": 0}
        self.album_map: dict | None = None
        self.node_cache: dict = {}
        self.root: dict | None = None
        self.unsaved = 0
        self.known = set(state["synced"].values()) | set(state["adopted_nodes"]) | set(state["remote_known"])
        self.known |= {c["node"] for c in state["conflicts"].values()}  # undecided: left alone
        self.last_rel: str | None = None

    # what to download

    def candidates(self) -> list[dict]:
        nodes = get_listing()
        todo = []
        for node in nodes.values():
            props = node.get("contentProperties") or {}
            ctype = str(props.get("contentType") or "").lower()
            if node["id"] in self.known or not _available(node, "FILE"):
                continue
            if (node.get("settings") or {}).get("hidden"):
                continue
            kind = "IMAGE" if ctype.startswith("image/") else "VIDEO" if ctype.startswith("video/") else None
            if kind not in SYNC_TYPES or not node.get("name"):
                continue
            size = _node_size(props)
            if size == 0:
                continue
            if size is not None and size > MAX_FILE_BYTES:
                self.skip(node, "larger than MAX_FILE_MB")
                continue
            if SKIP_RAW and PurePosixPath(str(node["name"])).suffix.lower() in RAW_EXTENSIONS:
                self.skip(node, "RAW file (SKIP_RAW)")
                continue
            todo.append(node)
        if DOWNLOAD_WAIT_DAYS and todo:
            # photos in no album yet (e.g. straight from the phone) wait, so they can be put into an
            # album first and land in its folder right away
            if self.album_map is None:
                self.album_map = _album_folder_map(self.state)
            cutoff = datetime.now(timezone.utc) - timedelta(days=DOWNLOAD_WAIT_DAYS)
            waiting = [n for n in todo if not self.album_map.get(n["id"])
                       and (_parse_iso(n.get("createdDate")) or cutoff) > cutoff]
            if waiting:
                log.info(f"Two-way sync: {len(waiting)} photo(s) in no album yet wait up to {DOWNLOAD_WAIT_DAYS} day(s) "
                         "before they are downloaded")
                ids = {n["id"] for n in waiting}
                todo = [n for n in todo if n["id"] not in ids]
        todo.sort(key=lambda n: (str(n.get("createdDate") or ""), n["id"]))
        return todo

    def skip(self, node: dict, why: str) -> None:
        log.debug(f"  Not downloading {node.get('name')}: {why}")
        self.totals["skipped"] += 1

    def remember(self, node_id: str) -> None:
        self.known.add(node_id)
        self.state["remote_known"] = sorted(set(self.state["remote_known"]) | {node_id})
        self.unsaved += 1

    # where it goes

    def folder_for(self, node: dict) -> list[str]:
        if self.album_map is None:
            self.album_map = _album_folder_map(self.state)
        memberships = self.album_map.get(node["id"], [])
        mine = sorted(m for m in memberships if m[2])
        if mine:
            return [_safe_component(part) for part in mine[0][2].split("/") if part] or ["Amazon"]
        others = sorted(memberships, key=lambda m: (m[1].lower(), m[0]))
        if others:
            album_id, name, _ = others[0]
            folder = _safe_component(name)
            self.state["album_sources"][folder] = album_id
            return [folder]
        return [_safe_component(n) for n in _drive_folder_names(node, self.root_id(), self.state, self.node_cache)]

    def root_node(self) -> dict:
        if self.root is None:
            self.root = get_root_node()
        return self.root

    def root_id(self) -> str:
        return self.root_node()["id"]

    # steps

    def check_space(self, size: int) -> None:
        try:
            free = shutil.disk_usage(SOURCE_DIR).free
        except OSError:
            return
        if free < DOWNLOAD_MIN_FREE_BYTES + size:
            raise _OutOfSpace(f"Not enough free space in {SOURCE_DIR} ({_fmt_bytes(free)} free; two-way sync "
                              f"keeps at least {_fmt_bytes(DOWNLOAD_MIN_FREE_BYTES)} free plus the file). "
                              "Downloading stopped for this run.")

    def make_folder(self, parts: list[str]) -> Path:
        path = SOURCE_DIR
        for part in parts:
            path = path / part
            if path.is_dir():
                continue
            try:
                os.mkdir(path, 0o775)
                os.chmod(path, 0o775)  # the umask would have taken the group bits away
            except FileExistsError:
                pass
            except OSError as e:
                if e.errno in (errno.EROFS, errno.EACCES, errno.EPERM):
                    raise _ReadOnly() from None
                raise
        return path

    def fetch(self, node: dict, tmp: Path) -> tuple[int, str]:
        """Download the node's content into `tmp`. Returns (size, md5)."""
        root = self.root_node()
        url = (f"{AMAZON_DRIVE_URL}/nodes/{quote(node['id'], safe='')}/contentRedirection"
               "?querySuffix=%3Fdownload%3Dtrue")
        if root.get("ownerId"):
            url += f"&ownerId={quote(str(root['ownerId']), safe='')}"
        resp = None
        try:
            resp = _open_content_url(url)
            return _stream_response(resp, tmp)
        finally:
            if resp is not None:
                resp.close()

    def download_one(self, node: dict, parts: list[str], *, restore_name: str | None = None) -> str:
        """Download one node. Returns "downloaded", "duplicate" or "skipped". Raises on errors.

        `restore_name` (a conflict decision) downloads to exactly that file name in `parts`: no
        EXCLUDE_PATTERNS and no duplicate check, only the collision rules.
        """
        state = self.state
        props = node.get("contentProperties") or {}
        want_md5 = str(props.get("md5") or "").lower() or None
        want_size = _node_size(props)
        name = _safe_component(restore_name or node["name"], keep_extension=True)
        rel = "/".join([*parts, name])
        self.last_rel = rel
        if not restore_name and any(fnmatch.fnmatchcase(rel, p) or fnmatch.fnmatchcase(name, p) for p in EXCLUDE_PATTERNS):
            self.skip(node, "matches EXCLUDE_PATTERNS")
            return "skipped"

        target = SOURCE_DIR / rel
        if os.path.lexists(target):
            local_md5 = self.index.md5_of(rel) if rel in self.scan.present else _hash_or_none(target)
            if want_md5 and local_md5 == want_md5:
                if rel in state["synced"]:
                    self.remember(node["id"])
                    log.info(f"  Already have {rel}; ignoring the Amazon copy {node['id']}")
                    return "duplicate"
                if DRY_RUN:
                    log.info(f"  [dry-run] {rel} is already in the folder; would link it to {node['id']}")
                else:
                    self.record(rel, node["id"], target, local_md5)
                    log.info(f"  Linked existing {rel} to Amazon node {node['id']}")
                REPORT.add("linked", rel, "already in the folder")
                return "duplicate"
            if not restore_name and SAME_NAME_RULE != "copy":
                # a different photo (other content) under a name the folder already uses
                self.skip(node, "different photo with that name in the folder")
                if SAME_NAME_RULE == "skip":
                    if not DRY_RUN:
                        self.remember(node["id"])
                    log.info(f"  Not downloading {node['name']} ({node['id']}): {rel} in the folder is a "
                             "different photo with the same name; the folder's is kept")
                    REPORT.add("skipped", rel, "Amazon has a different photo with this name; the folder's is kept")
                elif DRY_RUN:
                    log.info(f"  [dry-run] {rel}: Amazon has a different photo with this name ({node['id']}); "
                             "would ask on the Conflicts tab")
                    REPORT.add("conflicts", rel, "Amazon has a different photo with this name")
                else:
                    _add_conflict(state, "same_name", rel, node["id"], "AVAILABLE", node,
                                  note="Amazon has a different photo (other content) with the same name as this "
                                       "file in your folder.", local_md5=local_md5, amazon_md5=want_md5)
                    self.unsaved += 1
                return "skipped"
            stem = PurePosixPath(name).stem
            suffix = PurePosixPath(name).suffix
            name = _safe_component(f"{stem} (amazon {node['id'][:8]}){suffix}", keep_extension=True)
            rel = "/".join([*parts, name])
            self.last_rel = rel
            target = SOURCE_DIR / rel
            if os.path.lexists(target):
                self.skip(node, "name taken")
                log.info(f"  Not downloading {name}: that name is taken")
                REPORT.add("skipped", rel, "not downloaded: that name is taken in the folder")
                return "skipped"

        if not restore_name and want_md5 and want_size is not None and self.index.has_content(want_md5, want_size):
            self.remember(node["id"])
            log.info(f"  Duplicate of a file in the folder, not downloading: {node['name']} ({node['id']})")
            return "duplicate"

        if DRY_RUN:
            log.info(f"  [dry-run] Would download {node['name']} → {rel}")
            REPORT.add("download", rel)
            self.totals["downloaded"] += 1
            return "downloaded"

        self.check_space(want_size or 0)
        folder = self.make_folder(parts)
        tmp = folder / f".{name}.fas-download"
        try:
            size, md5 = self.fetch(node, tmp)
            if want_size is not None and size != want_size:
                raise AmazonError(200, f"size mismatch ({size} bytes, expected {want_size})")
            if want_md5 and md5 != want_md5:
                raise AmazonError(200, "MD5 mismatch (the download is damaged)")
            if not restore_name and not want_md5 and self.index.has_content(md5, size):
                self.remember(node["id"])
                log.info(f"  Duplicate of a file in the folder, not keeping: {node['name']} ({node['id']})")
                return "duplicate"
            ts = _content_time(props, node)
            if ts is not None:
                os.utime(tmp, (ts, ts))
            os.chmod(tmp, 0o664)
            if os.path.lexists(target):
                raise AmazonError(200, "the target appeared while downloading; not overwriting it")
            os.replace(tmp, target)
        except OSError as e:
            if e.errno in (errno.EROFS, errno.EACCES, errno.EPERM):
                raise _ReadOnly() from None
            raise
        finally:
            tmp.unlink(missing_ok=True)
        self.record(rel, node["id"], target, md5)
        self.totals["downloaded"] += 1
        self.totals["bytes"] += size
        log.info(f"  Downloaded: {node['name']} → {rel} ({_fmt_bytes(size)})")
        REPORT.add("download", rel, _fmt_bytes(size))
        return "downloaded"

    def record(self, rel: str, node_id: str, path: Path, md5: str) -> None:
        state = self.state
        st = os.stat(path)
        state["synced"][rel] = node_id
        state["files"][rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "md5": md5}
        if self.album_map is not None:  # where it was when downloaded: later moves are compared with this
            state["album_seen"][node_id] = sorted(a for a, _n, _k in self.album_map.get(node_id, []))
        stamp = _now_iso()
        state["first_added"].setdefault(rel, stamp)
        state["last_seen"][rel] = stamp
        self.known.add(node_id)
        self.index.add(rel, st.st_size, md5)
        self.unsaved += 1

    def save(self, force: bool = False) -> None:
        if self.unsaved and (force or self.unsaved >= DOWNLOAD_SAVE_EVERY):
            save_state(self.state)
            self.unsaved = 0

    def run(self) -> dict:
        todo = self.candidates()
        total = len(todo)
        if not total:
            log.info("Two-way sync: nothing new to download from Amazon Photos")
            return self.totals
        log.info(f"Two-way sync: {total} photo(s) on Amazon are not in the folder"
                 + (" [DRY RUN]" if DRY_RUN else ""))
        totals = self.totals

        def progress(done: int, current: str = "") -> None:
            status_update(phase="downloading", progress={
                "kind": "download", "done": done, "total": total, "downloaded": totals["downloaded"],
                "skipped": totals["skipped"], "errors": totals["errors"], "current": current})

        try:
            for index, node in enumerate(todo):
                checkpoint()
                progress(index, str(node.get("name") or ""))
                if not DRY_RUN and not transfer_window_open():
                    left = total - index
                    totals["skipped"] += left
                    log.info(f"Transfer window closed: {left} download(s) deferred to a later run")
                    break
                try:
                    outcome = self.download_one(node, self.folder_for(node))
                except AmazonAuthError:
                    raise
                except AmazonNoAccess:
                    log.info(f"  Skipped {node.get('name')}: it belongs to another Amazon app, "
                             "which Amazon doesn't let Amazon Photos open")
                    REPORT.add("skipped", str(node.get("name")), "on Amazon: belongs to another Amazon app")
                    totals["skipped"] += 1
                    continue
                except _ReadOnly:
                    log.error(READ_ONLY_MESSAGE)
                    totals["errors"] += 1
                    break
                except _OutOfSpace as e:
                    log.error(str(e))
                    totals["errors"] += 1
                    break
                except Exception as e:
                    log.error(f"  Download of {node.get('name')} failed: {e}")
                    totals["errors"] += 1
                    continue
                if outcome == "duplicate":
                    totals["skipped"] += 1
                self.save()
            progress(total)
        finally:
            self.save(force=True)
        return totals


def _hash_or_none(path: Path) -> str | None:
    try:
        return file_md5(path)
    except OSError:
        return None


def _open_content_url(url: str):
    """Open `contentRedirection` with the Amazon session. Redirects are never followed:
    the signed link in the Location header is fetched by a second, cookie-less request."""
    attempt = 0
    while True:
        BUSY.before()
        try:
            resp = urlopen(Request(url, headers=dict(AP_HEADERS)), timeout=60)
            BUSY.ok()
        except HTTPError as e:
            location = e.headers.get("Location") if e.headers else None
            if e.code in (301, 302, 303, 307, 308) and location:
                target = urljoin(url, location)
                parts = urlsplit(target)
                if parts.scheme != "https" or not parts.netloc:
                    raise AmazonError(e.code, "Amazon sent the download to a non-https address; refused") from None
                if "/signin" in parts.path or parts.path.startswith("/ap/"):
                    raise AmazonAuthError(e.code, "redirected to the Amazon sign-in page") from None
                return _follow_download(target)
            body = _error_body(e)
            if e.code == 403 and NO_ACCESS_CODE in body:
                raise AmazonNoAccess(e.code, body) from None
            if e.code in (401, 403) or 300 <= e.code < 400:
                raise AmazonAuthError(e.code, body) from None
            if e.code in RETRY_STATUSES:
                delay = BUSY.busy(e.code, _retry_after(e))
                if attempt < AMAZON_MAX_RETRIES:
                    attempt += 1
                    log.warning(f"Amazon is busy (HTTP {e.code}); waiting {delay:.0f}s, then retry "
                                f"{attempt}/{AMAZON_MAX_RETRIES}")
                    continue
            raise AmazonError(e.code, body) from None
        return resp  # 200: the content itself


DOWNLOAD_MAX_HOPS = 5


def _amazon_site_host(host: str) -> bool:
    """True for the Amazon site the session belongs to (amazon.<tld> and its subdomains)."""
    site = f"amazon.{AMAZON_TLD}"
    host = (host or "").lower().split(":")[0]
    return host == site or host.endswith("." + site)


def _follow_download(url: str):
    """Follow the download link's redirects like a browser would, at most DOWNLOAD_MAX_HOPS.

    Amazon's link usually redirects again (to the storage or CDN host that serves the file).
    Every hop must be https. The Amazon session (cookies) is sent only to the Amazon site
    itself (amazon.<tld>), never to any other host; elsewhere only a User-Agent goes along,
    as the signed address carries its own authorisation.
    """
    user_agent = AP_HEADERS.get("User-Agent") or DEFAULT_USER_AGENT
    for _hop in range(DOWNLOAD_MAX_HOPS + 1):
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.netloc:
            raise AmazonError(200, f"the download went to a non-https address ({parts.scheme}://{parts.netloc}); refused")
        on_site = _amazon_site_host(parts.hostname or "")
        if on_site and ("/signin" in parts.path or parts.path.startswith("/ap/")):
            raise AmazonAuthError(302, "redirected to the Amazon sign-in page")
        headers = dict(AP_HEADERS) if on_site else {"User-Agent": user_agent}
        try:
            return urlopen(Request(url, headers=headers), timeout=60)
        except HTTPError as e:
            location = e.headers.get("Location") if e.headers else None
            if e.code in (301, 302, 303, 307, 308) and location:
                url = urljoin(url, location)
                continue
            raise AmazonError(e.code, f"the download server {parts.hostname} answered HTTP {e.code}") from None
    raise AmazonError(310, f"the download was redirected more than {DOWNLOAD_MAX_HOPS} times; giving up")


_open_signed_url = _follow_download  # name used by the tests and older code


# Previews for the Conflicts tab ------------------------------------------------------------

PREVIEW_MAX_BYTES = 30 * 1024 * 1024
PREVIEW_BOX = 800  # pixels: Amazon scales the picture down to fit
_NODE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def image_type(head: bytes) -> str | None:
    """Content type of a picture a browser shows, from its first bytes; None otherwise."""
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


def _read_capped(resp, limit: int) -> bytes | None:
    data = bytearray()
    while chunk := resp.read(DOWNLOAD_CHUNK):
        data += chunk
        if len(data) > limit:
            return None
    return bytes(data)


def fetch_preview(node_id: str, owner_id: str | None) -> tuple[str, bytes] | None:
    """A browser-viewable picture of an Amazon photo: Amazon's scaled-down version, else the
    file itself (up to PREVIEW_MAX_BYTES). None when there is nothing to show."""
    for suffix in (f"?viewBox={PREVIEW_BOX}", "?download=true"):
        url = (f"{AMAZON_DRIVE_URL}/nodes/{quote(node_id, safe='')}/contentRedirection"
               f"?querySuffix={quote(suffix, safe='')}")
        if owner_id:
            url += f"&ownerId={quote(str(owner_id), safe='')}"
        resp = None
        try:
            resp = _open_content_url(url)
            data = _read_capped(resp, PREVIEW_MAX_BYTES)
        except AmazonAuthError:
            raise
        except Exception as e:  # noqa: BLE001 - try the next way, else no preview
            log.warning(f"Preview of {node_id}: {e}")
            continue
        finally:
            if resp is not None:
                resp.close()
        if not data:
            continue
        kind = image_type(data[:16])
        if kind:
            return kind, data
        if suffix.startswith("?download"):
            # e.g. a camera RAW file: the dashboard looks for the picture inside it
            return "application/octet-stream", data
    return None


def folder_info_command(name: str) -> int:
    """`folder_sync.py folder-info NAME`: what Amazon holds in the folder(s) of that name and what
    Albums from Amazon folders does with them. Read-only; prints nothing secret."""
    try:
        _configure()
        if AUTH_MODE != "device":
            raise NotSignedIn()
        refresh_device_session()
        wanted = name.strip().casefold()
        folders = [n for n in list_nodes("kind:FOLDER") if n.get("name") and n.get("id")]
        exact = [n for n in folders if n["name"].strip().casefold() == wanted]
        if not exact:
            words = [w for w in re.split(r"\W+", wanted) if len(w) > 2]
            close = sorted({n["name"] for n in folders if words and all(w in n["name"].casefold() for w in words)})
            print(f"No folder named '{name}' on Amazon ({len(folders)} folders in all).")
            if close:
                print("Folders with the same words: " + "; ".join(close[:20]))
            return EXIT_ERROR
        index = load_index() or {}
        indexed = index.get("nodes") or {}
        albums = _albums_by_name()
        root_id = get_root_id()
        names = {n["id"]: n["name"] for n in folders}
        for folder in exact:
            path, parent, seen = [], (folder.get("parents") or [None])[0], set()
            while parent and parent != root_id and parent not in seen and len(path) < 30:
                seen.add(parent)
                node = get_node(parent) or {}
                path.insert(0, node.get("name") or names.get(parent) or parent)
                parent = (node.get("parents") or [None])[0]
            print(f"Folder '{folder['name']}' ({folder['id']}), in: /{'/'.join(path)}, status {folder.get('status')}")
            children = album_members(folder["id"])
            kinds: dict[str, int] = {}
            photos = []
            for c in children:
                ctype = str((c.get("contentProperties") or {}).get("contentType") or "")
                key = ("folder" if c.get("kind") == "FOLDER" else ctype.split("/")[0] or "other file")
                if c.get("status", "AVAILABLE") != "AVAILABLE":
                    key += f" ({c.get('status')})"
                kinds[key] = kinds.get(key, 0) + 1
                if c.get("kind") == "FILE" and c.get("status", "AVAILABLE") == "AVAILABLE" and (
                        ctype.startswith("image/") or ("VIDEO" in SYNC_TYPES and ctype.startswith("video/"))):
                    photos.append(c["id"])
            print("  Directly inside: " + (", ".join(f"{v} {k}" for k, v in sorted(kinds.items())) or "nothing"))
            subs = [c.get("name") for c in children if c.get("kind") == "FOLDER"]
            if subs:
                print("  Subfolders (each gets its own album, named like the subfolder): " + "; ".join(map(str, subs[:20])))
            in_index = [p for p in photos if p in indexed]
            here = [p for p in in_index if folder["id"] in (indexed[p].get("parents") or [])]
            print(f"  Photos counted (types: {', '.join(sorted(SYNC_TYPES))}): {len(photos)}; in the Amazon library "
                  f"index: {len(in_index)}, of them listed in this folder: {len(here)}")
            if len(here) < len(photos):
                print("  -> Some photos are missing from the index or listed under another folder: click "
                      "'Read everything on the next run' (Settings), run a sync, then try again.")
            same = albums.get(folder["name"]) or []
            for album_id in same:
                members = {m.get("id") for m in album_members(album_id)}
                print(f"  Album '{folder['name']}' ({album_id}) exists: {len(members)} items, "
                      f"{len(set(photos) & members)} of this folder's {len(photos)} photos in it")
            if not same:
                print(f"  No album named '{folder['name']}' yet: Albums from Amazon folders would make one"
                      + ("" if here else " once its photos are in the index"))
    except (ConfigError, NotSignedIn, FatalError, AmazonError) as e:
        print(f"Error: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_AUTH if isinstance(e, (NotSignedIn, AmazonAuthError)) else EXIT_ERROR
    return EXIT_OK


def preview_command(out_dir: Path, node_ids: list[str]) -> int:
    """`folder_sync.py preview DIR NODE...` (the dashboard): writes DIR/<node>.img with the
    picture (first line: its content type) or DIR/<node>.none. Prints nothing secret."""
    try:
        _configure()
        if AUTH_MODE != "device":
            raise NotSignedIn()
        refresh_device_session()
        owner = get_root_node().get("ownerId")
    except (ConfigError, NotSignedIn, FatalError, AmazonError) as e:
        print(f"Error: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_AUTH if isinstance(e, (NotSignedIn, AmazonAuthError)) else EXIT_ERROR
    out_dir.mkdir(parents=True, exist_ok=True)
    for node_id in node_ids:
        if not _NODE_ID.match(node_id):
            continue
        try:
            found = fetch_preview(node_id, owner)
        except AmazonAuthError as e:
            print(f"Error: {e}", file=sys.stderr)
            return EXIT_AUTH
        tmp = out_dir / f".{node_id}.tmp"
        if found:
            tmp.write_bytes(found[0].encode() + b"\n" + found[1])
            os.replace(tmp, out_dir / f"{node_id}.img")
            (out_dir / f"{node_id}.none").unlink(missing_ok=True)
        else:
            (out_dir / f"{node_id}.none").write_text("", encoding="utf-8")
    return EXIT_OK


def _stream_response(resp, tmp: Path) -> tuple[int, str]:
    md5 = hashlib.md5(usedforsecurity=False)
    size = 0
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o664)
    with os.fdopen(fd, "wb") as out:
        while chunk := resp.read(DOWNLOAD_CHUNK):
            _stop_now()
            out.write(chunk)
            md5.update(chunk)
            size += len(chunk)
    return size, md5.hexdigest()


def download_step(state: dict, scan: _Scan) -> dict:
    """Two-way sync: download what is on Amazon but never was in the folder.

    Returns {"downloaded", "bytes", "skipped", "errors"}. Never raises except for a
    rejected Amazon login. A read-only folder is one clear error, not one per file.
    """
    if not DRY_RUN and not os.access(SOURCE_DIR, os.W_OK):
        log.error(READ_ONLY_MESSAGE)
        return {"downloaded": 0, "bytes": 0, "skipped": 0, "errors": 1}
    try:
        return _Downloader(state, scan).run()
    except AmazonAuthError:
        raise
    except Exception as e:
        log.error(f"Two-way sync failed: {type(e).__name__}: {e}")
        return {"downloaded": 0, "bytes": 0, "skipped": 0, "errors": 1}


# Conflicts: photos deleted on only one side, when the active mode's rule is "Ask me"
# (BACKUP_/TWO_WAY_LOCAL_DELETE=ask for the folder side, *_AMAZON_DELETE=ask for the Amazon trash)
#
# A tracked photo that vanished from the folder while Amazon still has it, or that vanished from
# Amazon while the file is still in the folder, cannot be judged automatically: which side is the
# master? Such items are recorded as conflicts (state["conflicts"], mirrored to conflicts.json for
# the dashboard) and left completely alone - no upload, deletion, album change or download - until
# the user decides on the dashboard (conflict_decisions.json). Nothing here ever stops a run.


def _cid(kind: str, rel: str, node: str) -> str:
    return hashlib.sha1(f"{kind}\0{rel}\0{node}".encode("utf-8"), usedforsecurity=False).hexdigest()[:16]


def _forget_tracking(state: dict, rel: str) -> str | None:
    """Drop everything the state knows about `rel`. Returns the node it pointed to."""
    node = state["synced"].pop(rel, None)
    for field in ("files", "first_added", "last_seen"):
        state[field].pop(rel, None)
    if node and node not in state["synced"].values():
        state["pending_album_add"] = [n for n in state["pending_album_add"] if n != node]
        for entry in state["mirror_albums"].values():
            if node in entry["members"]:
                entry["members"] = [n for n in entry["members"] if n != node]
    return node


def _remember_node(state: dict, node: str | None) -> None:
    if node:
        state["remote_known"] = sorted(set(state["remote_known"]) | {node})


def _photo_date(node: dict | None) -> str | None:
    props = (node or {}).get("contentProperties") or {}
    for value in (props.get("contentDate"), (node or {}).get("createdDate")):
        if _parse_iso(value) is not None:
            return value
    return None


def _add_conflict(state: dict, kind: str, rel: str, node_id: str, status: str, node: dict | None = None,
                  **extra) -> bool:
    """Record a conflict (once). Returns True when it is new. `extra`: note (shown on the
    Conflicts tab), local_md5 / amazon_md5 (kind "different")."""
    cid = _cid(kind, rel, node_id)
    existing = state["conflicts"].get(cid)
    if existing:
        existing["amazon_status"] = status
        existing.update({k: v for k, v in extra.items() if v is not None})
        return False
    rec = state["files"].get(rel) or {}
    taken = _photo_date(node)
    if taken is None and rec.get("mtime_ns"):
        taken = datetime.fromtimestamp(rec["mtime_ns"] / 1e9, timezone.utc).isoformat(timespec="seconds")
    size = rec.get("size")
    if size is None:
        size = _node_size((node or {}).get("contentProperties") or {})
    state["conflicts"][cid] = {
        "id": cid, "kind": kind, "rel": rel, "node": node_id, "name": PurePosixPath(rel).name,
        "size": size, "taken": taken, "detected_at": _now_iso(), "amazon_status": status, "last_error": None,
        **{k: v for k, v in extra.items() if v is not None}}
    REPORT.add("conflicts", rel, {"different": "different in the folder and on Amazon",
                                  "deleted_locally": "deleted in the folder, still on Amazon",
                                  "deleted_on_amazon": "deleted on Amazon, still in the folder",
                                  "album_choice": "put into several albums on Amazon",
                                  "same_name": "Amazon has a different photo with this name"}.get(kind, kind))
    if kind == "same_name":
        log.info(f"Conflict: Amazon has a different photo named like {rel} ({node_id}) — decide on the "
                 "Conflicts tab")
    elif kind == "different":
        log.info(f"Conflict: {rel} is different in the folder and on Amazon — decide on the Conflicts tab")
    elif kind == "deleted_locally":
        log.info(f"Conflict: {rel} was deleted locally but is still on Amazon — decide on the Conflicts tab")
    else:
        log.info(f"Conflict: {rel} was deleted on Amazon but is still in the folder — decide on the Conflicts tab")
    return True


def _conflict_folder_counts(state: dict, items: list) -> dict[str, int]:
    """Tracked photos per folder ("" = the top of the photos folder), for every folder under a
    top-level folder that holds a conflict. The Conflicts tab uses it to tell when a whole folder
    (album) is in conflict."""
    top = lambda rel: rel.split("/", 1)[0] if "/" in rel else ""  # noqa: E731
    tops = {top(c["rel"]) for c in items}
    counts: dict[str, int] = {}
    for rel in state["synced"]:
        if "#replaced-" in rel or top(rel) not in tops:
            continue
        folder = rel.rsplit("/", 1)[0] if "/" in rel else ""
        counts[folder] = counts.get(folder, 0) + 1
    return counts


def write_conflicts_file(state: dict) -> None:
    """STATE_DIR/conflicts.json for the dashboard (atomic, 0600). Never raises; skipped in dry runs."""
    if DRY_RUN:
        return
    tmp_name = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=STATE_DIR, prefix=".conflicts-", suffix=".tmp")
        items = sorted(state["conflicts"].values(), key=lambda c: (c.get("detected_at") or "", c["id"]))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "updated_at": _now_iso(), "folders": _conflict_folder_counts(state, items),
                       "conflicts": [
                {"id": c["id"], "kind": c["kind"], "rel": c["rel"], "node": c["node"],
                 "name": c.get("name") or PurePosixPath(c["rel"]).name, "size": c.get("size"),
                 "taken": c.get("taken"), "detected_at": c.get("detected_at"),
                 "amazon_status": c.get("amazon_status") or "AVAILABLE", "last_error": c.get("last_error"),
                 "note": c.get("note"), "local_md5": c.get("local_md5"), "amazon_md5": c.get("amazon_md5"),
                 "options": [[str(x) for x in o[:3]] for o in c.get("options") or [] if isinstance(o, list) and len(o) == 3]}
                for c in items]}, f)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, STATE_DIR / CONFLICTS_FILE_NAME)
    except Exception as e:  # noqa: BLE001 - informational
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)
        log.warning(f"Could not write {CONFLICTS_FILE_NAME}: {type(e).__name__}")


class _NodeStatus:
    """AVAILABLE / TRASH / GONE of Amazon nodes. The run's listing answers for free; anything
    else is looked up (at most CONFLICT_CONFIRM_CAP lookups per run)."""

    def __init__(self, available: set, cap: int | None = None):
        self.available = available
        self.cap = cap or CONFLICT_CONFIRM_CAP
        self.left = self.cap
        self.capped = False
        self.cache: dict[str, str | None] = {}
        self.nodes: dict[str, dict] = {}

    def of(self, node_id: str) -> str | None:
        if node_id in self.available:
            return "AVAILABLE"
        if node_id in self.cache:
            return self.cache[node_id]
        if self.left <= 0:
            self.capped = True
            return None
        checkpoint()
        self.left -= 1
        status_update(phase="checking", progress={"kind": "checking", "what": "photos missing on one side",
                                                  "done": self.cap - self.left})
        try:
            node = get_node(node_id)
        except AmazonAuthError:
            raise
        except Exception as e:
            log.warning(f"Could not look up Amazon node {node_id}: {e}")
            self.cache[node_id] = None
            return None
        if node is None:
            status = "GONE"
        else:
            self.nodes[node_id] = node
            raw = node.get("status", "AVAILABLE")
            status = {"AVAILABLE": "AVAILABLE", "TRASH": "TRASH", "PURGED": "GONE"}.get(raw)
        self.cache[node_id] = status
        return status


def _open_conflicts_by_rel(state: dict) -> dict[str, dict]:
    return {c["rel"]: c for c in state["conflicts"].values()}


def apply_conflict_skips(state: dict, scan: _Scan) -> None:
    """Rels with an open conflict, and files kept locally only, are not uploaded."""
    skip = {c["rel"] for c in state["conflicts"].values() if c["kind"] != "same_name"} | set(state["local_only"])
    for rel in skip:
        scan.wanted.pop(rel, None)


def detect_conflicts(state: dict, scan: _Scan) -> None:
    """Re-check the open conflicts; with LOCAL_RULE ask, find photos deleted in the folder.

    Runs before the uploads. Every Amazon problem only skips the check: a conflict is never
    created from a guess.
    """
    synced = state["synced"]
    if scan.complete:
        # a file that is gone again, or never was in the folder, is no longer "kept locally only"
        state["local_only"] = [r for r in state["local_only"] if r in scan.present]
    try:
        listing = get_listing()
    except AmazonAuthError:
        raise
    except Exception as e:
        listing = None
        log.warning(f"Conflict check for photos deleted on Amazon skipped: the Amazon listing failed ({e})")
    listed_ok = listing is not None and _LISTING.get("complete", False)
    if listing is not None and not listed_ok:
        log.warning("Conflict check for photos deleted on Amazon skipped: the Amazon listing was incomplete")
    status = _NodeStatus(set(listing) if listed_ok else set())

    # 1. conflicts from earlier runs that may have resolved themselves
    known = set(synced.values()) | set(state["remote_known"])
    for cid, c in list(state["conflicts"].items()):
        rel, node, kind = c["rel"], c["node"], c["kind"]
        if kind == "same_name":
            if node in known or (scan.complete and rel not in scan.present):
                del state["conflicts"][cid]  # decided, linked, or the folder's file is gone: downloads decide
            elif (now := status.of(node)) in ("TRASH", "GONE"):
                del state["conflicts"][cid]
            continue
        if synced.get(rel) != node:
            del state["conflicts"][cid]  # moved, uploaded again, or decided otherwise
            continue
        if not scan.complete:
            continue
        present = rel in scan.present
        if kind in ("different", "album_choice"):
            if not present:
                del state["conflicts"][cid]  # deleted in the folder since: the deletion rules decide
            continue
        if kind == "deleted_locally":
            if present:
                del state["conflicts"][cid]  # the file is back
                log.info(f"Conflict resolved by itself: {rel} is back in the folder")
            elif (now := status.of(node)) in ("TRASH", "GONE"):
                del state["conflicts"][cid]
                _forget_tracking(state, rel)
                log.info(f"Conflict resolved by itself: {rel} is gone on both sides")
            elif now == "AVAILABLE":
                c["amazon_status"] = "AVAILABLE"
        else:
            if not present:
                del state["conflicts"][cid]
                _forget_tracking(state, rel)
                log.info(f"Conflict resolved by itself: {rel} is gone on both sides")
            elif node in status.available:  # the (complete) listing answers for free
                del state["conflicts"][cid]
                log.info(f"Conflict resolved by itself: {rel} is on Amazon again")

    # 2. photos deleted locally that Amazon still has (When you delete a photo: Ask me)
    open_rels = _open_conflicts_by_rel(state)
    present_by_md5 = {}  # an identical copy still in the folder is worth knowing about
    for other in scan.present:
        md5 = (state["files"].get(other) or {}).get("md5")
        if md5 and other in synced:
            present_by_md5.setdefault(md5, other)
    if scan.complete and ASK_LOCAL:
        for rel in sorted(set(synced) - set(scan.present)):
            if "#replaced-" in rel or rel in open_rels:
                continue
            node = synced[rel]
            now = status.of(node)
            if now == "AVAILABLE":
                same = present_by_md5.get((state["files"].get(rel) or {}).get("md5"))
                _add_conflict(state, "deleted_locally", rel, node, "AVAILABLE",
                              (listing or {}).get(node) or status.nodes.get(node),
                              note=f"An identical copy is still in your folder: {same}" if same else None)
            elif now in ("TRASH", "GONE"):
                _forget_tracking(state, rel)
                log.info(f"  Forgetting {rel}: it is gone on both sides")

    # 3. photos deleted on Amazon that are still in the folder: repair_missing (AMAZON_RULE)
    if status.capped:
        log.info(f"Conflict check: more than {CONFLICT_CONFIRM_CAP} Amazon lookups needed; the rest follows "
                 "in later runs")
    apply_conflict_skips(state, scan)
    save_state(state)


def repair_missing(state: dict, scan: _Scan) -> dict:
    """Photos still in the folder whose Amazon copy was deleted (AMAZON_RULE, or the
    "Re-upload missing" button, which acts as "ask" when the rule is "leave").

    Gone for good: uploaded again (and so back into their albums). In the Amazon trash: with
    "ask" they become "deleted on Amazon" conflicts, because that may have been on purpose;
    with "reupload" they are uploaded again too. Photos only removed from an album are not
    touched. Runs before the uploads are planned. Never decides from an incomplete listing."""
    rule = AMAZON_RULE if AMAZON_RULE != "leave" else "ask"
    result = {"reupload": 0, "trashed": 0, "relinked": 0}
    if not scan.complete:
        log.warning("Check for photos missing on Amazon skipped: the folder could not be read completely")
        return result
    try:
        listing = get_listing()
    except AmazonAuthError:
        raise
    except Exception as e:
        log.warning(f"Check for photos missing on Amazon skipped: the Amazon listing failed ({e})")
        return result
    if not _LISTING.get("complete", False):
        log.warning("Check for photos missing on Amazon skipped: the Amazon listing was incomplete")
        return result
    synced = state["synced"]
    status = _NodeStatus(set(listing), REPAIR_CONFIRM_CAP)
    # identical copies on Amazon (same MD5 and size), e.g. the phone app's backup of the same photo
    used = set(synced.values())
    by_md5: dict[str, str] = {}
    for nid, n in listing.items():
        props = n.get("contentProperties") or {}
        if props.get("md5") and nid not in used:
            by_md5.setdefault(props["md5"], nid)

    def relink(rel: str, node: str) -> bool:
        rec = state["files"].get(rel) or {}
        other = by_md5.get(rec.get("md5") or "")
        if not other or _node_size((listing.get(other) or {}).get("contentProperties") or {}) not in (None, rec.get("size")):
            return False
        del by_md5[rec["md5"]]
        if DRY_RUN:
            log.info(f"  [dry-run] {rel}: would use the identical copy already on Amazon ({other})")
            REPORT.add("linked", rel, "an identical copy is on Amazon")
        else:
            REPORT.add("linked", rel, "an identical copy is on Amazon")
            _forget_tracking(state, rel)
            synced[rel] = other
            state["files"][rel] = rec
            _remember_node(state, node)
            if other not in state["adopted_nodes"]:
                state["adopted_nodes"].append(other)  # not uploaded by us: never trashed automatically
            if AP_ALBUM_NAME:
                state["pending_album_add"].append(other)
            log.info(f"  {rel}: its Amazon copy was deleted, but an identical copy is on Amazon ({other}); using that")
        result["relinked"] += 1
        return True

    # earlier finds: settled by themselves? an emptied trash makes them plain re-uploads
    for cid, c in list(state["conflicts"].items()):
        if c["kind"] != "deleted_on_amazon":
            continue
        rel, node = c["rel"], c["node"]
        if synced.get(rel) != node or rel not in scan.present:
            continue  # the conflict check (or the next run) handles these
        if node in status.available:
            del state["conflicts"][cid]
            log.info(f"{rel} is on Amazon again")
        elif relink(rel, node):
            del state["conflicts"][cid]
        elif rule == "reupload" or c.get("amazon_status") == "GONE" or status.of(node) == "GONE":
            del state["conflicts"][cid]
            _reupload(state, scan, rel, node, result)

    open_rels = _open_conflicts_by_rel(state)
    for rel, node in sorted(synced.items()):
        if (rel not in scan.present or "#replaced-" in rel or rel in open_rels or node in status.available
                or media_type(rel) not in SYNC_TYPES):
            continue
        now = status.of(node)
        if now in ("TRASH", "GONE") and relink(rel, node):
            continue
        if now == "GONE" or (now == "TRASH" and rule == "reupload"):
            _reupload(state, scan, rel, node, result)
        elif now == "TRASH" and _add_conflict(state, "deleted_on_amazon", rel, node, "TRASH"):
            result["trashed"] += 1
    if status.capped:
        log.info(f"Check for photos missing on Amazon: more than {REPAIR_CONFIRM_CAP} lookups needed; "
                 "the rest follows in later runs")
    log.info(f"Photos deleted on Amazon: {result['reupload']} to upload again"
             + (f", {result['relinked']} replaced by identical copies already on Amazon" if result["relinked"] else "")
             + (f", {result['trashed']} newly found in the Amazon trash (decide on the Conflicts tab)"
                if rule == "ask" else ""))
    apply_conflict_skips(state, scan)
    save_state(state)
    return result


# Two-way sync: photos moved to another album on Amazon follow it in the folder

def _album_folder(album_id: str, name: str, key: str | None) -> str:
    """The folder a photo of this album belongs in, as downloads place it: one of our folder
    albums -> its folder; any other album -> a top-level folder named after it."""
    if key:
        return "/".join(_safe_component(p) for p in key.split("/") if p) or "Amazon"
    return _safe_component(name)


def _in_folder(rel: str, folder: str) -> bool:
    parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
    return parent == folder or parent.startswith(folder + "/")


def _deciding_albums(state: dict, memberships: list) -> list[tuple[str, str, str | None]]:
    """The albums that may decide a photo's folder (not TWO_WAY_IGNORE_ALBUMS, not AP_ALBUM_NAME)."""
    skip = {state["album_node_id"]} if AP_ALBUM_NAME and state["album_node_id"] else set()
    return sorted({m for m in memberships if m[0] not in skip and m[1].strip().lower() not in IGNORE_ALBUMS})


def _move_local(state: dict, scan: _Scan | None, rel: str, node: str, folder: str, album_id: str | None,
                album_ids: list | None = None) -> str | None:
    """Move a synced file into `folder` (never overwriting) and carry its tracking along.
    Returns the new path, or None in a dry run."""
    name = PurePosixPath(rel).name
    target = f"{folder}/{name}" if folder else name
    if os.path.lexists(SOURCE_DIR / target):
        p = PurePosixPath(name)
        target = f"{folder}/{p.stem} (amazon {node[:8]}){p.suffix}" if folder else f"{p.stem} (amazon {node[:8]}){p.suffix}"
        if os.path.lexists(SOURCE_DIR / target):
            raise OSError(f"{target} already exists")
    if DRY_RUN:
        log.info(f"  [dry-run] Would move {rel} → {target} (it is in another album on Amazon now)")
        REPORT.add("album_move", rel, f"to {target}")
        return None
    path = SOURCE_DIR
    for part in PurePosixPath(target).parent.parts:
        path = path / part
        if not path.is_dir():
            os.mkdir(path, 0o775)
            os.chmod(path, 0o775)
    os.rename(SOURCE_DIR / rel, SOURCE_DIR / target)
    REPORT.add("album_move", rel, f"to {target}")
    synced = state["synced"]
    synced[target] = synced.pop(rel)
    for field in ("files", "first_added", "last_seen"):
        if rel in state[field]:
            state[field][target] = state[field].pop(rel)
    if album_id and folder and "/" not in folder and not any(e["node_id"] == album_id for e in state["mirror_albums"].values()):
        state["album_sources"].setdefault(folder, album_id)
    if album_ids is not None:
        # our folder albums already show it where it is on Amazon now: nothing to add or take out
        for entry in state["mirror_albums"].values():
            members = set(entry["members"])
            if entry["node_id"] in album_ids:
                members.add(node)
            else:
                members.discard(node)
            entry["members"] = sorted(members)
    if scan is not None and rel in scan.present:
        info = {**scan.present.pop(rel), "rel": target, "path": str(SOURCE_DIR / target)}
        scan.present[target] = info
        if scan.wanted.pop(rel, None) is not None:
            scan.wanted[target] = info
        for members in scan.album_members.values():
            members.discard(rel)
        if (key := album_key(target)) is not None:
            scan.album_members.setdefault(key, set()).add(target)
            scan.album_complete.setdefault(key, scan.complete)
    log.info(f"  Moved {rel} → {target} to follow its album on Amazon")
    return target


def _move_brake(count: int, total: int) -> str | None:
    """The deletion safety limits, applied to files moved to follow their album (nothing is
    deleted, but many moves at once are worth a look first)."""
    fraction = count / max(total, 1)
    if count > MAX_DELETE_COUNT:
        return (f"{count} photos moved to another folder would follow their album, but MAX_DELETE_COUNT is "
                f"{MAX_DELETE_COUNT}. To allow it, set MAX_DELETE_COUNT to {count} or more for one run.")
    if count > DELETE_FRACTION_MIN_COUNT and fraction > MAX_DELETE_FRACTION:
        needed = math.ceil(fraction * 100) / 100
        return (f"{count} of {total} photos moved to another folder ({fraction:.0%}) would follow their album, "
                f"but MAX_DELETE_FRACTION is {MAX_DELETE_FRACTION:g}. To allow it, set MAX_DELETE_FRACTION to "
                f"{needed:g} or more for one run.")
    return None


def follow_album_moves(state: dict, scan: _Scan) -> dict:
    """Two-way sync with TWO_WAY_FOLLOW_ALBUMS: a photo whose albums changed on Amazon so that it
    is now in exactly one album (TWO_WAY_IGNORE_ALBUMS aside) moves to that album's folder.

    Compared with the albums it was in when last seen (state["album_seen"]); a photo seen for the
    first time is only recorded. Left alone: photos still in the album of their folder (another
    album was only added), photos taken out of every album, photos moved or edited in the folder
    this run (the folder wins) and photos with an open question. Several albums at once: an
    "album_choice" conflict. Moves pass the deletion brake and never overwrite.
    """
    out = {"moved": 0, "asked": 0, "blocked": False}
    if not (TWO_WAY_SYNC and FOLLOW_ALBUMS):
        # nothing is followed now: start afresh when it is turned on, so albums changed meanwhile
        # are not taken for moves
        if state["album_seen"] and not DRY_RUN:
            state["album_seen"].clear()
            save_state(state)
        return out
    if not scan.complete:
        log.warning("Following album moves skipped: the folder could not be read completely")
        return out
    try:
        listing = get_listing()
        if not _LISTING.get("complete", False):
            log.warning("Following album moves skipped: the Amazon listing was incomplete")
            return out
        album_map = _album_folder_map(state)
    except AmazonAuthError:
        raise
    except Exception as e:
        log.warning(f"Following album moves skipped: {e}")
        return out
    seen = state["album_seen"]
    open_rels = _open_conflicts_by_rel(state)
    moves = []
    for rel, node in sorted(state["synced"].items()):
        if "#replaced-" in rel or rel not in scan.present or node not in listing:
            continue
        now = _deciding_albums(state, album_map.get(node, []))
        ids = [a for a, _n, _k in now]
        before = seen.get(node)
        if before is None or before == ids:
            seen[node] = ids  # first look, or nothing changed
            continue
        rec, info = state["files"].get(rel) or {}, scan.present[rel]
        changed_here = rec and (rec.get("size"), rec.get("mtime_ns")) != (info["size"], info["mtime_ns"])
        if node in _MOVED_LOCALLY or changed_here or not now or any(_in_folder(rel, _album_folder(*m)) for m in now):
            seen[node] = ids  # the folder wins / only removed / still in its own album (another one added)
            continue
        pending = open_rels.get(rel)
        if pending and pending["kind"] != "album_choice":
            continue  # another question is open for this photo
        if len(now) == 1:
            if pending:
                del state["conflicts"][pending["id"]]  # down to one album again: no question left
            moves.append((rel, node, now[0], ids))
            continue
        options = [[a, n, _album_folder(a, n, k)] for a, n, k in now]
        names = ", ".join(n for _a, n, _k in now)
        if _add_conflict(state, "album_choice", rel, node, "AVAILABLE", listing.get(node),
                         note=f"Put into several albums on Amazon ({names}); choose the folder it belongs in.",
                         options=options):
            out["asked"] += 1
    if moves:
        if hint := _move_brake(len(moves), len(state["synced"])):
            _hold_back(hint)
            out["blocked"] = True
            moves = []
        else:
            log.info(f"Two-way sync: {len(moves)} photo(s) are in another album on Amazon now; moving them")
    for rel, node, (album_id, name, key), ids in moves:
        checkpoint()
        try:
            if _move_local(state, scan, rel, node, _album_folder(album_id, name, key), album_id,
                           [a for a, _n, _k in album_map.get(node, [])]) is not None:
                seen[node] = ids
                out["moved"] += 1
        except OSError as e:
            log.error(f"  Could not move {rel} to follow its album: {e}")
    tracked = set(state["synced"].values())
    for node in [n for n in seen if n not in tracked]:
        del seen[node]  # no longer synced: nothing to follow
    if not DRY_RUN:
        save_state(state)
    return out


def verify_contents(state: dict, scan: _Scan) -> dict:
    """The dashboard's Verify: read every synced photo still in the folder and compare its MD5
    with what was uploaded and with Amazon's copy.

    - all three the same: verified.
    - folder changed and Amazon already has the new content: the record is updated.
    - otherwise the two sides really differ (a file edited without a new date, a damaged or
      replaced copy): a "different" conflict, unless the user accepted exactly this pair before.
    Never uploads or downloads by itself. Photos deleted on one side are left to the deletion rules.
    """
    out = {"checked": 0, "same": 0, "different": 0, "updated": 0, "unreadable": 0, "skipped": 0}
    if not scan.complete:
        log.warning("Verify skipped: the folder could not be read completely")
        return out
    try:
        listing = get_listing()
    except AmazonAuthError:
        raise
    except Exception as e:
        log.warning(f"Verify skipped: the Amazon listing failed ({e})")
        return out
    if not _LISTING.get("complete", False):
        log.warning("Verify skipped: the Amazon listing was incomplete")
        return out
    synced, files = state["synced"], state["files"]
    open_rels = _open_conflicts_by_rel(state)
    todo = sorted(rel for rel in synced if rel in scan.present and "#replaced-" not in rel
                  and media_type(rel) in SYNC_TYPES)
    total_bytes = sum(scan.present[rel]["size"] for rel in todo)
    log.info(f"Verify: comparing {len(todo)} photo(s) ({_fmt_bytes(total_bytes)}) with Amazon")
    done_bytes = 0
    for i, rel in enumerate(todo):
        checkpoint()
        status_update(phase="verifying", progress={"kind": "verify", "done": i, "total": len(todo),
                                                   "bytes": done_bytes, "total_bytes": total_bytes,
                                                   "current": rel})
        info = scan.present[rel]
        done_bytes += info["size"]
        node_id = synced[rel]
        node = listing.get(node_id)
        if node is None or rel in open_rels and open_rels[rel]["kind"] != "different":
            out["skipped"] += 1  # deleted on Amazon or already asked about: the other rules decide
            continue
        local = _hash_or_none(Path(info["path"]))
        if local is None:
            out["unreadable"] += 1
            log.warning(f"  Verify: cannot read {rel}")
            continue
        out["checked"] += 1
        rec = files.get(rel) or {}
        recorded = rec.get("md5")
        amazon = (node.get("contentProperties") or {}).get("md5")
        if not amazon:
            out["skipped"] += 1
            continue
        if local == amazon:
            out["same"] += 1
            if recorded != local and not DRY_RUN:
                files[rel] = {"size": info["size"], "mtime_ns": info["mtime_ns"], "md5": local}
                out["updated"] += 1
            if rel in open_rels and open_rels[rel]["kind"] == "different":
                del state["conflicts"][open_rels[rel]["id"]]  # the same again
            state["verify_ok"].pop(rel, None)
            continue
        accepted = state["verify_ok"].get(rel)
        if accepted and accepted == {"local": local, "amazon": amazon}:
            out["same"] += 1
            continue
        out["different"] += 1
        if local != recorded and amazon == recorded:
            note = "Your folder's copy changed although its size and date did not (edited by a tool that keeps the date, or damaged)."
        elif local == recorded:
            note = "Amazon's copy is not the one that was uploaded (replaced or damaged on Amazon)."
        else:
            note = "Both copies differ from what was uploaded."
        if DRY_RUN:
            log.info(f"  [dry-run] {rel} differs from its Amazon copy: {note}")
            REPORT.add("conflicts", rel, f"different: {note}")
            continue
        _add_conflict(state, "different", rel, node_id, "AVAILABLE", node, note=note,
                      local_md5=local, amazon_md5=amazon)
    status_update(phase="verifying", progress={"kind": "verify", "done": len(todo), "total": len(todo),
                                               "bytes": total_bytes, "total_bytes": total_bytes})
    log.info(f"Verify: {out['same']} the same, {out['different']} different"
             + (f", {out['updated']} records updated" if out["updated"] else "")
             + (f", {out['unreadable']} unreadable" if out["unreadable"] else "")
             + (f", {out['skipped']} left to the deletion rules or open questions" if out["skipped"] else ""))
    apply_conflict_skips(state, scan)
    save_state(state)
    return out


def _reupload(state: dict, scan: _Scan, rel: str, node: str, result: dict) -> None:
    """Forget the dead copy so the planner uploads `rel` as new (albums follow the new copy)."""
    if DRY_RUN:
        log.info(f"  [dry-run] Would upload {rel} again: it is gone from Amazon")
        REPORT.add("reupload", rel)
        result["reupload"] += 1
        return
    _forget_tracking(state, rel)
    _remember_node(state, node)
    if rel in scan.present and rel not in state["local_only"]:
        scan.wanted[rel] = scan.present[rel]  # an open conflict had taken it off the upload list
    result["reupload"] += 1
    REPORT.add("reupload", rel)
    REPORT.reuploads.add(rel)
    log.info(f"  {rel} is gone from Amazon; uploading it again")


def _read_decisions() -> dict | None:
    path = STATE_DIR / DECISIONS_FILE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning(f"{DECISIONS_FILE_NAME} is unreadable ({e}); ignoring it")
        return None
    decisions = data.get("decisions") if isinstance(data, dict) else None
    return decisions if isinstance(decisions, dict) else None


def _drop_decisions(done: set) -> None:
    """Remove the handled decisions from the file, keeping any the dashboard added meanwhile."""
    path = STATE_DIR / DECISIONS_FILE_NAME
    current = _read_decisions()
    if current is None:
        return
    left = {k: v for k, v in current.items() if k not in done}
    tmp_name = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=STATE_DIR, prefix=".decisions-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "decisions": left}, f)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception as e:  # noqa: BLE001
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)
        log.warning(f"Could not rewrite {DECISIONS_FILE_NAME}: {type(e).__name__}")


def _move_to_conflict_trash(rel: str) -> Path:
    """Move SOURCE_DIR/rel to SOURCE_DIR/.folder-amazon-sync-trash/rel (hidden: the scan ignores it).
    Never overwrites: a numeric suffix is added instead."""
    pure = PurePosixPath(rel)
    folder = SOURCE_DIR / CONFLICT_TRASH_DIR
    for part in ("", *pure.parent.parts):
        folder = folder / part if part else folder
        if not folder.is_dir():
            os.mkdir(folder, 0o775)
            os.chmod(folder, 0o775)
    dest, n = folder / pure.name, 1
    while os.path.lexists(dest):
        n += 1
        dest = folder / f"{pure.stem} ({n}){pure.suffix}"
    os.rename(SOURCE_DIR / rel, dest)
    return dest


def _decide_same_name(state: dict, scan: "_Scan | None", c: dict, action: str) -> None:
    rel, node_id = c["rel"], c["node"]
    if node_id in set(state["synced"].values()) | set(state["remote_known"]):
        return  # already settled
    if action == "keep_folder":
        _remember_node(state, node_id)
        log.info(f"  {rel}: the folder's photo is kept; Amazon's photo with that name ({node_id}) is not downloaded")
        return
    # download_copy: next to the folder's file, under the name downloads use for a taken name
    node = get_node(node_id)
    if not _available(node, "FILE"):
        raise AmazonError(404, "the photo is no longer available on Amazon")
    p = PurePosixPath(rel)
    name = _safe_component(f"{p.stem} (amazon {node_id[:8]}){p.suffix}", keep_extension=True)
    loader = _Downloader(state, scan or _Scan())
    try:
        outcome = loader.download_one(node, list(p.parent.parts), restore_name=name)
    except _ReadOnly:
        raise AmazonError(0, READ_ONLY_MESSAGE) from None
    finally:
        loader.save(force=True)
    if outcome != "downloaded":
        raise AmazonError(200, "the photo could not be downloaded")
    log.info(f"  Downloaded Amazon's photo as {loader.last_rel}")


def _apply_one_decision(state: dict, scan: _Scan | None, c: dict, action: str) -> None:
    """Carry out one decision. Raises on failure (nothing is half-done: the tracking is only
    changed after the action worked)."""
    rel, node_id = c["rel"], c["node"]
    synced = state["synced"]
    if c["kind"] == "same_name":
        _decide_same_name(state, scan, c, action)
        return
    if synced.get(rel) != node_id:
        return  # situation changed: nothing left to decide
    if action == "delete_on_amazon":
        # the user's explicit choice, so this also trashes copies that were already on Amazon
        # before this tool (adopted ones), which automatic deletions never touch
        trash_nodes([node_id])
        log.info(f"  Trashed on Amazon: {rel} ({node_id})")
        state["adopted_nodes"] = [n for n in state["adopted_nodes"] if n != node_id]
        _forget_tracking(state, rel)
        _remember_node(state, node_id)
    elif action == "keep_on_amazon_only":
        _forget_tracking(state, rel)
        _remember_node(state, node_id)
        log.info(f"  {rel}: stays on Amazon only; it is not downloaded again")
    elif action == "restore_locally":
        node = get_node(node_id)
        if not _available(node, "FILE"):
            raise AmazonError(404, "the photo is no longer available on Amazon")
        backup = {f: state[f].get(rel) for f in ("synced", "files", "first_added", "last_seen")}
        _forget_tracking(state, rel)
        loader = _Downloader(state, scan or _Scan())
        parts = list(PurePosixPath(rel).parent.parts)
        try:
            outcome = loader.download_one(node, parts, restore_name=PurePosixPath(rel).name)
            if outcome != "downloaded" or state["synced"].get(loader.last_rel) != node_id:
                raise AmazonError(200, "the photo could not be restored")
        except BaseException as e:
            for field, value in backup.items():
                if value is not None:
                    state[field][rel] = value
            if isinstance(e, _ReadOnly):
                raise AmazonError(0, READ_ONLY_MESSAGE) from None
            raise
        finally:
            loader.save(force=True)
        if scan is not None:
            st = os.stat(SOURCE_DIR / loader.last_rel)
            scan.present[loader.last_rel] = {"rel": loader.last_rel, "path": str(SOURCE_DIR / loader.last_rel),
                                             "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                                             "type": media_type(loader.last_rel)}
        log.info(f"  Restored {loader.last_rel} from Amazon")
    elif action == "upload_again":
        _forget_tracking(state, rel)
        _remember_node(state, node_id)  # the dead copy is never "downloaded" if it comes back
        log.info(f"  {rel}: will be uploaded again")
    elif action == "keep_locally_only":
        _forget_tracking(state, rel)
        _remember_node(state, node_id)
        if rel not in state["local_only"]:
            state["local_only"].append(rel)
        if scan is not None:
            scan.wanted.pop(rel, None)
        log.info(f"  {rel}: kept in the folder only; it is never uploaded")
    elif action == "use_local":
        # upload the folder's version like any changed file (the Amazon copy is kept as the
        # previous version: trashed in delete mode, kept in keep mode, as for every edit)
        rec = state["files"].get(rel) or {}
        state["files"][rel] = {**rec, "mtime_ns": -1, "md5": ""}  # forces a fresh hash and upload
        state["verify_ok"].pop(rel, None)
        log.info(f"  {rel}: the folder's version will be uploaded")
    elif action == "use_amazon":
        # the folder's version goes to the hidden trash folder, Amazon's is downloaded in its place
        path = SOURCE_DIR / rel
        moved = None
        if os.path.lexists(path):
            if c.get("local_md5") and _hash_or_none(path) != c["local_md5"]:
                raise OSError("the file was changed after the check; run Verify again")
            moved = _move_to_conflict_trash(rel)
            log.info(f"  Moved {rel} to {moved.relative_to(SOURCE_DIR)}")
        try:
            _apply_one_decision(state, scan, {**c, "kind": "deleted_locally"}, "restore_locally")
        except BaseException:
            if moved is not None and not os.path.lexists(path):
                os.rename(moved, path)  # put the folder's version back
            raise
        state["verify_ok"].pop(rel, None)
    elif c["kind"] == "album_choice":
        options = {o[0]: o for o in c.get("options") or [] if isinstance(o, list) and len(o) == 3}
        ids = sorted(options)
        if action.startswith("move:"):
            option = options.get(action[5:])
            if option is None:
                raise ValueError("that album is not one of the choices")
            _move_local(state, scan, rel, node_id, option[2], option[0], ids)
        state["album_seen"][node_id] = ids
        if action == "keep_here":
            log.info(f"  {rel}: stays where it is")
    elif action == "accept":
        local, amazon = c.get("local_md5"), c.get("amazon_md5")
        if local and amazon:
            state["verify_ok"][rel] = {"local": local, "amazon": amazon}
        log.info(f"  {rel}: both versions kept as they are; Verify won't ask again unless one changes")
    elif action == "delete_locally":
        path = SOURCE_DIR / rel
        if os.path.lexists(path):
            rec = state["files"].get(rel) or {}
            if rec.get("md5") and _hash_or_none(path) != rec["md5"]:
                raise OSError("the file was changed after it was synced; not moving it away")
            dest = _move_to_conflict_trash(rel)
            log.info(f"  Moved {rel} to {dest.relative_to(SOURCE_DIR)}")
        _forget_tracking(state, rel)
        _remember_node(state, node_id)
        if scan is not None:
            scan.present.pop(rel, None)
            scan.wanted.pop(rel, None)


def apply_decisions(state: dict, scan: _Scan | None) -> tuple[int, int]:
    """Carry out the decisions the dashboard wrote. Returns (applied, failed)."""
    decisions = _read_decisions()
    if not decisions:
        return 0, 0
    applied = failed = 0
    done: set[str] = set()
    for cid, action in sorted(decisions.items()):
        checkpoint()
        c = state["conflicts"].get(cid)
        if c is None:
            log.warning(f"Conflict decision {cid} ignored: that conflict no longer exists")
            done.add(cid)
            continue
        if action not in CONFLICT_KINDS[c["kind"]] and not (
                c["kind"] == "album_choice" and action.startswith("move:")
                and any(isinstance(o, list) and o and action == f"move:{o[0]}" for o in c.get("options") or [])):
            log.warning(f"Conflict decision {cid} ignored: '{action}' does not fit a photo '{c['kind']}'")
            done.add(cid)
            continue
        if DRY_RUN:
            log.info(f"[dry-run] Would apply '{action}' to {c['rel']}")
            REPORT.add("decisions", c["rel"], action)
            continue
        try:
            _apply_one_decision(state, scan, c, action)
        except AmazonAuthError:
            raise
        except Exception as e:
            failed += 1
            c["last_error"] = str(e)[:300]
            log.error(f"Could not apply '{action}' to {c['rel']}: {e}")
        else:
            applied += 1
            REPORT.add("decisions", c["rel"], action)
            del state["conflicts"][cid]
            done.add(cid)
            save_state(state)
    if failed:
        save_state(state)
    if not DRY_RUN:
        _drop_decisions(done)
    return applied, failed


def _download_summary(dl: dict, state: dict | None = None, resolved: int = 0) -> dict:
    return {"downloaded": dl["downloaded"], "download_bytes": dl["bytes"],
            "download_skipped": dl["skipped"], "download_errors": dl["errors"],
            "conflicts": len(state["conflicts"]) if state else 0, "conflicts_resolved": resolved}


def _download_done_text(dl: dict, state: dict | None = None, resolved: int = 0) -> str:
    return ((f"Conflicts resolved: {resolved}, " if resolved else "")
            + (f"Conflicts: {len(state['conflicts'])}, " if state and state["conflicts"] else "")
            + (f"Downloaded: {dl['downloaded']}, " if dl["downloaded"] else "")
            + (f"Download skipped: {dl['skipped']}, " if dl["skipped"] else "")
            + (f"Download errors: {dl['errors']}, " if dl["errors"] else ""))


def run_download_only(state: dict, scan: _Scan) -> int:
    """FORCE_DOWNLOAD_ONLY: scan, download, summary. No uploads, album changes or deletions."""
    if AUTH_MODE != "device":
        raise NotSignedIn()
    refresh_device_session()
    resolved, decision_errors = apply_decisions(state, scan)
    _LISTING.clear()
    dl = download_step(state, scan)
    synced = state["synced"]
    errors = dl["errors"] + scan.errors + decision_errors
    write_conflicts_file(state)
    status_update(force=True, phase="finishing", summary={
        "uploaded": 0, "deleted": 0, "skipped": 0, "deferred": 0, "errors": errors, "tracked": len(synced),
        "delete_blocked": False, "source_complete": scan.complete, "delete_hints": [],
        "kept_on_amazon": 0, "albums_removed": 0, **_download_summary(dl, state, resolved)})
    log.info("Done. Uploaded: 0, Deleted: 0, Skipped: 0, " + _download_done_text(dl, state, resolved)
             + f"Errors: {errors}, Tracked: {len(synced)}" + (" [DRY RUN - nothing written]" if DRY_RUN else ""))
    return EXIT_ERROR if errors or not scan.complete else EXIT_OK


def run_resolve_only(state: dict) -> int:
    """FORCE_RESOLVE_ONLY: apply the conflict decisions and rewrite conflicts.json; nothing else."""
    if not SOURCE_DIR.is_dir():
        raise FatalError(f"SOURCE_DIR {SOURCE_DIR} does not exist or is not a folder - "
                         "is the share mounted? Nothing was changed.")
    if AUTH_MODE != "device":
        raise NotSignedIn()
    refresh_device_session()
    resolved, errors = apply_decisions(state, None)
    write_conflicts_file(state)
    status_update(force=True, phase="finishing", summary={
        "uploaded": 0, "deleted": 0, "skipped": 0, "deferred": 0, "errors": errors,
        "tracked": len(state["synced"]), "delete_blocked": False, "source_complete": True, "delete_hints": [],
        "kept_on_amazon": 0, "albums_removed": 0,
        **_download_summary({"downloaded": 0, "bytes": 0, "skipped": 0, "errors": 0}, state, resolved)})
    log.info(f"Done. Uploaded: 0, Deleted: 0, Skipped: 0, Conflicts resolved: {resolved}, Errors: {errors}, "
             f"Tracked: {len(state['synced'])}" + (" [DRY RUN - nothing written]" if DRY_RUN else ""))
    return EXIT_ERROR if errors else EXIT_OK


def _root_children_page(root_id: str, offset: int) -> tuple[list[dict], int]:
    page = ap_get(f"nodes/{quote(root_id, safe='')}/children", f"limit={AMAZON_PAGE_SIZE}&offset={offset}")
    return page.get("data") or [], int(page.get("count") or 0)


def run_wipe_amazon(state: dict) -> int:
    """Everything on the Amazon account to the Amazon trash: every album, and every folder and
    file at the top of Amazon Drive (a folder takes all it holds with it). Nothing is deleted
    for good: Amazon keeps the trash for a while. Your photos folder is not touched. With
    WIPE_FRESH the sync state is forgotten afterwards, so the next sync uploads your folder again.
    The dashboard only starts it after a typed confirmation; the deletion limits don't apply."""
    if AUTH_MODE != "device":
        raise NotSignedIn()
    refresh_device_session()
    root_id = get_root_id()
    if DRY_RUN:
        set_steps(["Read your Amazon library", "List what would be deleted"])
    else:
        set_steps(["Read your Amazon library", "Albums", "Folders and files", "Photos in no folder"]
                  + (["Empty the trash"] if WIPE_PURGE else []))
    status_update(phase="listing")
    step(1, kind="wipe", what="reading")
    by_name = _albums_by_name()
    albums = sorted(((name, a) for name, ids in by_name.items() for a in ids), key=lambda na: na[0].lower())
    try:
        photos = len(get_listing())
    except (AmazonAuthError, StopRequested):
        raise
    except Exception as e:  # noqa: BLE001 - only for the count shown
        log.warning(f"Could not count the photos on Amazon: {e}")
        photos = None
    if DRY_RUN:
        top, offset = [], 0
        step(2, kind="wipe", what="listing", photos=photos)
        while offset < AMAZON_MAX_OFFSET:
            checkpoint()
            data, count = _root_children_page(root_id, offset)
            status_update(progress={"kind": "wipe", "what": "listing", "done": offset + len(data), "total": count,
                                    "photos": photos})
            top += [n for n in data if n.get("status", "AVAILABLE") == "AVAILABLE"]
            offset += len(data)
            if not data or offset >= count:
                break
        folders = [n for n in top if n.get("kind") == "FOLDER"]
        for n in sorted(folders, key=lambda n: str(n.get("name")).lower()):
            REPORT.add("wiped", f"{n.get('name')}/", "folder, with everything in it")
        files = len(top) - len(folders)
        if files:
            REPORT.add("wiped", f"{files:,} file(s) at the top of Amazon Drive", "")
        for name in sorted(_albums_by_name(), key=str.lower):
            REPORT.add("wiped", f"Album: {name}", "the album only (its photos go with their folders)")
        try:
            every = _node_count(WIPE_FILES_FILTER)
            REPORT.add("wiped", f"{every:,} photo(s), video(s) and other files on the account in all",
                       "every one, also those in no folder (for example from the phone app)")
        except (AmazonAuthError, StopRequested):
            raise
        except Exception as e:  # noqa: BLE001 - only for the count shown
            log.warning(f"Could not count all files on Amazon: {e}")
        log.info(f"[dry-run] Would move to the Amazon trash: {len(folders)} folder(s), {files} file(s) at the top, "
                 f"{len(albums)} album(s)" + (f"; {photos:,} photos and videos in all" if photos is not None else "")
                 + ". Nothing was changed.")
        return EXIT_OK
    errors = trashed = 0
    status_update(phase="deleting")
    step(2, kind="wipe", what="albums", done=0, total=len(albums), photos=photos)
    for i, (name, album_id) in enumerate(albums, 1):
        checkpoint()
        status_update(progress={"kind": "wipe", "what": "albums", "done": i - 1, "total": len(albums),
                                "current": name, "photos": photos})
        try:
            trash_album(album_id)
            trashed += 1
        except (AmazonAuthError, StopRequested):
            raise
        except Exception as e:  # noqa: BLE001
            errors += 1
            log.error(f"  Album {album_id} could not be moved to the trash: {e}")
    for name in sorted(by_name, key=str.lower):
        REPORT.add("wiped", f"Album: {name}", "")
    log.info(f"Moved {trashed} album(s) to the Amazon trash")
    attempted: set[str] = set()
    top_trashed = files_trashed = 0
    top_total = None  # what the top of Amazon Drive held when this step started
    step(3, kind="wipe", what="items", done=0, photos=photos)
    for _round in range(10000):
        checkpoint()
        batch, offset = [], 0
        while offset < AMAZON_MAX_OFFSET and len(batch) < 500:
            data, count = _root_children_page(root_id, offset)
            if top_total is None:
                top_total = count
            batch += [n for n in data if n.get("status", "AVAILABLE") == "AVAILABLE" and n.get("id")
                      and n["id"] not in attempted and n["id"] != root_id]
            offset += len(data)
            if not data or offset >= count:
                break
        if not batch:
            break
        ids = [n["id"] for n in batch]
        attempted.update(ids)
        names = {n["id"]: f"{n.get('name')}/" if n.get("kind") == "FOLDER" else str(n.get("name")) for n in batch}
        top_total = max(top_total or 0, top_trashed + len(ids))

        def report(handled, part, base=top_trashed, names=names):
            checkpoint()
            folders = [names[i] for i in part if names[i].endswith("/")]
            status_update(progress={"kind": "wipe", "what": "items", "done": base + handled, "total": top_total,
                                    "photos": photos, "current": ", ".join((folders or [names[part[0]]])[:3])})

        done, _gone, failed = _apply_in_batches(trash_nodes, ids, "Move to the Amazon trash", on_batch=report)
        errors += len(failed)
        top_trashed += len(done)
        for n in batch:
            if n["id"] not in done:
                continue
            if n.get("kind") == "FOLDER":
                REPORT.add("wiped", f"{n.get('name')}/", "folder, with everything in it")
            else:
                files_trashed += 1
        log.info(f"  {top_trashed} item(s) at the top of Amazon Drive moved to the trash so far")
    if files_trashed:
        REPORT.add("wiped", f"{files_trashed:,} file(s) at the top of Amazon Drive", "")
    # photos in no folder (the phone app keeps some outside the Drive folders), and anything a
    # folder didn't take with it: every file still available, found by search, trashed by ID
    step(4, kind="wipe", what="files", done=0, photos=photos)
    loose_trashed, left = _trash_remaining_files(attempted, photos)
    errors += left
    if loose_trashed:
        REPORT.add("wiped", f"{loose_trashed:,} photo(s) and file(s) in no folder", "")
    log.info(f"Moved everything on Amazon Photos to the Amazon trash: {trashed} album(s), {top_trashed} folder(s) "
             f"and file(s) at the top" + (f" ({photos:,} photos and videos in all)" if photos is not None else "")
             + (f"; {errors} item(s) failed" if errors else ""))
    purged = 0
    if WIPE_PURGE:
        step(5, kind="trash", what="reading")
        purged, purge_left = _empty_trash()
        errors += purge_left
    if WIPE_FRESH:
        _forget_sync_state()
    else:
        _forget_amazon_index()
    status_update(force=True, phase="finishing", summary={
        "uploaded": 0, "deleted": top_trashed, "skipped": 0, "deferred": 0, "errors": errors,
        "tracked": 0 if WIPE_FRESH else len(state["synced"]), "delete_blocked": False, "source_complete": True,
        "delete_hints": [], "kept_on_amazon": 0, "albums_removed": trashed})
    return EXIT_ERROR if errors else EXIT_OK


WIPE_FILES_FILTER = "kind:(FILE*) AND status:(AVAILABLE*)"
# what the Amazon Photos Trash shows: files first, then folders (emptied by then)
TRASH_FILTERS = ("kind:(FILE*) AND status:(TRASH*)", "kind:(FOLDER*) AND status:(TRASH*)")


def _trash_page(filters: str, offset: int) -> tuple[list[dict], int]:
    page = ap_get("trash", f"filters={quote(filters, safe='')}&limit={AMAZON_PAGE_SIZE}&offset={offset}"
                           "&sort=%5B%27modifiedDate+DESC%27%5D")
    return page.get("data") or [], int(page.get("count") or 0)


def _trash_count() -> int:
    return sum(_trash_page(f, 0)[1] for f in TRASH_FILTERS)


def _empty_trash() -> tuple[int, int]:
    """Delete everything in the Amazon trash for good, batch by batch. Amazon's listing can lag
    behind for a while, so it asks again a few times. Returns (deleted, still listed)."""
    total = _trash_count()
    log.info(f"Emptying the Amazon trash: {total:,} item(s) to delete for good")
    attempted: set[str] = set()
    purged = 0
    for filters in TRASH_FILTERS:
        quiet_rounds = 0
        while True:
            checkpoint()
            status_update(progress={"kind": "trash", "what": "reading", "done": purged, "total": total})
            new, offset = [], 0
            while offset < AMAZON_MAX_OFFSET and len(new) < 1000:
                data, count = _trash_page(filters, offset)
                new += [n for n in data if isinstance(n, dict) and n.get("id") and n["id"] not in attempted]
                offset += len(data)
                if not data or offset >= count:
                    break
            if not new:
                if offset and quiet_rounds < 4:  # only ones already deleted are still listed
                    quiet_rounds += 1
                    time.sleep(min(30, 5 * quiet_rounds))
                    continue
                break
            quiet_rounds = 0
            total = max(total, purged + len(new))
            ids = [n["id"] for n in new]
            attempted.update(ids)
            names = {n["id"]: str(n.get("name") or "") for n in new}

            def report(handled, part, base=purged, names=names):
                checkpoint()
                status_update(progress={"kind": "trash", "what": "purge", "done": base + handled, "total": total,
                                        "current": names.get(part[0], "")})

            done, gone, failed = _apply_in_batches(purge_nodes, ids, "Delete for good", on_batch=report,
                                                   size=PURGE_BATCH_SIZE)
            purged += len(done) + len(gone)
            log.info(f"  {purged:,} item(s) deleted for good so far")
    try:
        left = _trash_count()
    except (AmazonAuthError, StopRequested):
        raise
    except Exception:  # noqa: BLE001 - only for the message
        left = 0
    if purged:
        REPORT.add("purged", f"{purged:,} photo(s), video(s), file(s) and folder(s)", "deleted for good")
    if left:
        log.warning(f"Amazon still lists {left:,} item(s) in the trash. Its listing can lag behind: "
                    "empty the trash again in a few minutes if any are left.")
    log.info(f"Deleted {purged:,} item(s) from the Amazon trash for good")
    return purged, left


def run_empty_trash(state: dict) -> int:
    """Empty the Amazon trash: everything in it is deleted for good (Amazon's "Permanently
    delete"). The dashboard only starts it after a typed confirmation. Preview only counts."""
    if AUTH_MODE != "device":
        raise NotSignedIn()
    refresh_device_session()
    set_steps(None)
    status_update(phase="deleting")
    status_update(force=True, progress={"kind": "trash", "what": "reading"})
    if DRY_RUN:
        counts = [_trash_page(f, 0)[1] for f in TRASH_FILTERS]
        if counts[0]:
            REPORT.add("purged", f"{counts[0]:,} photo(s), video(s) and other file(s)", "in the Amazon trash")
        if counts[1]:
            REPORT.add("purged", f"{counts[1]:,} folder(s)", "in the Amazon trash")
        log.info(f"[dry-run] Would delete for good: {counts[0]:,} file(s) and {counts[1]:,} folder(s) in the "
                 "Amazon trash. Nothing was changed.")
        return EXIT_OK
    purged, left = _empty_trash()
    status_update(force=True, phase="finishing", summary={
        "uploaded": 0, "deleted": purged, "skipped": 0, "deferred": 0, "errors": left,
        "tracked": len(state["synced"]), "delete_blocked": False, "source_complete": True,
        "delete_hints": [], "kept_on_amazon": 0, "albums_removed": 0})
    return EXIT_ERROR if left else EXIT_OK


def _trash_remaining_files(attempted: set, photos: int | None = None) -> tuple[int, int]:
    """Trash every file Amazon's search still lists as available. Amazon's search can lag behind
    a trash for a while, so it asks again a few times. Returns (trashed, still listed)."""
    trashed = 0
    for round_no in range(1, 6):
        checkpoint()
        status_update(progress={"kind": "wipe", "what": "searching", "done": trashed, "round": round_no,
                                "photos": photos})
        nodes = [n for n in list_nodes_windowed(WIPE_FILES_FILTER)
                 if isinstance(n, dict) and n.get("id") and n.get("status", "AVAILABLE") == "AVAILABLE"]
        new = [n["id"] for n in nodes if n["id"] not in attempted]
        if not nodes:
            return trashed, 0
        if not new:
            if round_no < 5:
                log.info(f"  Amazon still lists {len(nodes)} trashed file(s) as available; asking again shortly")
                time.sleep(min(30, 5 * round_no))
                continue
            break
        attempted.update(new)
        log.info(f"  {len(new)} more file(s) not inside a folder: moving them to the trash")
        names = {n["id"]: str(n.get("name")) for n in nodes}
        total = trashed + len(new)

        def report(handled, part, base=trashed, names=names, total=total):
            checkpoint()
            status_update(progress={"kind": "wipe", "what": "files", "done": base + handled, "total": total,
                                    "current": names.get(part[0], ""), "photos": photos})

        done, _gone, failed = _apply_in_batches(trash_nodes, new, "Move to the Amazon trash", on_batch=report)
        trashed += len(done)
    try:
        left = _node_count(WIPE_FILES_FILTER)
    except (AmazonAuthError, StopRequested):
        raise
    except Exception:  # noqa: BLE001
        left = 0
    if left:
        log.warning(f"Amazon still lists {left} file(s) as available. Its search can lag behind: run Preview "
                    "again in a few minutes and delete once more if any are left.")
    return trashed, left


def _forget_amazon_index() -> None:
    for path in _index_paths()[:2]:
        path.unlink(missing_ok=True)  # the next run reads the (now empty) library again
    _LISTING.clear()


def _forget_sync_state() -> None:
    """After a wipe: start fresh. The next sync treats every photo in the folder as new."""
    state = _empty_state()
    save_state(state)
    write_conflicts_file(state)
    (STATE_DIR / DECISIONS_FILE_NAME).unlink(missing_ok=True)
    _forget_amazon_index()
    log.info("The sync state was reset: the next sync uploads your whole folder again (empty the Amazon trash "
             "first if Amazon refuses uploads as duplicates)")


def run_amazon_folder_albums(state: dict) -> int:
    """One album per folder on Amazon (Amazon Drive) that holds photos, named like the folder:
    what "Create album" from a folder does on the Amazon website, for every folder at once.
    An album that already has that name gets the folder's missing photos added; nothing is
    ever removed from an album. Works on Amazon alone (the photos folder is not read)."""
    if AUTH_MODE != "device":
        raise NotSignedIn()
    refresh_device_session()
    set_steps(["Read your Amazon library", "Preview albums" if DRY_RUN else "Make albums"])
    status_update(phase="listing")
    step(1, kind="albums", what="reading")
    listing = get_listing()  # photos and videos (SYNC_TYPES), each with its parent folders
    skip = {get_root_id()}
    if (state.get("parent_folder") or {}).get("id"):
        skip.add(state["parent_folder"]["id"])  # Folder-Amazon-Sync's own upload folder
    by_folder: dict[str, list[str]] = {}
    for node_id, node in listing.items():
        for parent in node.get("parents") or []:
            if parent not in skip:
                by_folder.setdefault(parent, []).append(node_id)
    if not by_folder:
        log.info("No photos are in folders on Amazon: no albums to make")
        return EXIT_OK
    folders = {n["id"]: n for n in list_nodes("kind:FOLDER") if n.get("id") in by_folder}
    by_name: dict[str, set[str]] = {}
    for folder_id, photos in by_folder.items():
        folder = folders.get(folder_id)
        name = "".join(ch for ch in str((folder or {}).get("name") or "") if ch.isprintable()).strip()[:200]
        if not folder or folder.get("isRoot") or not name or not _available(folder, "FOLDER"):
            continue
        by_name.setdefault(name, set()).update(photos)  # folders with the same name share one album
    log.info(f"{len(by_name)} folder(s) with photos on Amazon")
    errors = made = filled = 0
    total = len(by_name)
    step(2, kind="albums", what="make", done=0, total=total)
    for i, (name, photos) in enumerate(sorted(by_name.items(), key=lambda kv: kv[0].lower()), 1):
        checkpoint()
        status_update(phase="albums", progress={"kind": "albums", "what": "make", "done": i - 1, "total": total,
                                                "current": name})
        existing = (_live_albums(name) or [None])[0]
        try:
            if existing:
                have = {m["id"] for m in album_members(existing) if m.get("id")}
                missing = sorted(photos - have)
                if not missing:
                    REPORT.add("albums_ok", name, f"already has all {len(photos)} photo{'' if len(photos) == 1 else 's'}")
                    continue
                REPORT.add("albums", name, f"+{len(missing)} photo{'' if len(missing) == 1 else 's'} to your existing album")
                if DRY_RUN:
                    log.info(f"  [dry-run] Album '{name}': would add {len(missing)} photo(s) from its folder")
                    continue
                done, _gone, failed = _apply_in_batches(
                    lambda ids: album_children(existing, "add", ids), missing, f"Add to album '{name}'")
                errors += len(failed)
                filled += 1
                log.info(f"  Album '{name}': added {len(done)} photo(s) from its folder")
            else:
                REPORT.add("albums", name, f"new album, {len(photos)} photo{'' if len(photos) == 1 else 's'}")
                if DRY_RUN:
                    log.info(f"  [dry-run] Would make album '{name}' with {len(photos)} photo(s)")
                    continue
                album_id = create_album(name)
                _albums_by_name().setdefault(name, []).append(album_id)
                _ALBUM_CHECKED[album_id] = True
                done, _gone, failed = _apply_in_batches(
                    lambda ids: album_children(album_id, "add", ids), sorted(photos), f"Add to album '{name}'")
                errors += len(failed)
                made += 1
                log.info(f"  Made album '{name}' with {len(done)} photo(s) → {album_id}")
        except (AmazonAuthError, StopRequested):
            raise
        except Exception as e:  # noqa: BLE001 - one album must not stop the others
            errors += 1
            log.error(f"  Album '{name}' failed: {e}")
    status_update(progress={"kind": "albums", "what": "make", "done": total, "total": total})
    status_update(force=True, phase="finishing", summary={
        "uploaded": 0, "deleted": 0, "skipped": 0, "deferred": 0, "errors": errors,
        "tracked": len(state["synced"]), "delete_blocked": False, "source_complete": True, "delete_hints": [],
        "kept_on_amazon": 0, "albums_removed": 0})
    log.info(("[dry-run] " if DRY_RUN else "") + f"Albums from Amazon folders: {made} made, {filled} filled up"
             + (", nothing changed (dry run)" if DRY_RUN else ""))
    return EXIT_ERROR if errors else EXIT_OK


def run() -> int:
    global _ALBUM_MAP, _USER_ALBUMS
    _LISTING.clear()
    _ALBUM_MAP = None
    _USER_ALBUMS = None
    _MOVED_LOCALLY.clear()
    if RESOLVE_ONLY:
        log.info(f"{APP_NAME} {__version__}: applying conflict decisions" + (" [DRY RUN]" if DRY_RUN else ""))
        return run_resolve_only(load_state())
    if WIPE_AMAZON:
        log.info(f"{APP_NAME} {__version__}: moving EVERYTHING on Amazon Photos to the Amazon trash"
                 + (" [DRY RUN]" if DRY_RUN else ""))
        return run_wipe_amazon(load_state())
    if EMPTY_TRASH:
        log.info(f"{APP_NAME} {__version__}: emptying the Amazon trash (for good)"
                 + (" [DRY RUN]" if DRY_RUN else ""))
        return run_empty_trash(load_state())
    if AMAZON_ALBUMS:
        log.info(f"{APP_NAME} {__version__}: making albums from the folders on Amazon"
                 + (" [DRY RUN]" if DRY_RUN else ""))
        return run_amazon_folder_albums(load_state())
    if DOWNLOAD_ONLY:
        log.info(f"{APP_NAME} {__version__}: downloading new photos from Amazon Photos into {SOURCE_DIR} "
                 "(download only)" + (" [DRY RUN]" if DRY_RUN else ""))
    else:
        log.info(f"{APP_NAME} {__version__}: syncing {SOURCE_DIR} to Amazon Photos"
                 + (" [DRY RUN]" if DRY_RUN else "")
                 + (" (two-way)" if TWO_WAY_SYNC else ""))
    state = load_state()
    if TRANSFER_WINDOW is not None:
        start, end = TRANSFER_WINDOW
        log.info(f"Upload window {start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d} "
                 f"{TRANSFER_TZ.key}: currently {'open' if transfer_window_open() else 'closed'}")

    # Scan first: a missing share must stop the run before anything touches Amazon
    scan = scan_source()
    DELETE_HINTS.clear()
    if DOWNLOAD_ONLY:
        log.info(f"{SOURCE_DIR}: {len(scan.present)} files")
        return run_download_only(state, scan)
    empty_folder_held = False
    if state["synced"] and not scan.present:
        if _allows_everything():
            # the user allows deleting everything: an empty folder is taken at face value
            log.warning(f"{SOURCE_DIR} is empty but {len(state['synced'])} files are tracked - "
                        "deleting them is allowed ("
                        + ("ALLOW_EMPTY_FOLDER=true)" if ALLOW_EMPTY_FOLDER else "MAX_DELETE_FRACTION=1)"))
        else:
            log.error(f"{SOURCE_DIR} is empty but {len(state['synced'])} files are tracked - "
                      "is the right share mounted?")
            empty_folder_held = True
            scan.complete = False
    log.info(f"{SOURCE_DIR}: {len(scan.present)} files, {len(scan.wanted)} eligible "
             f"({'/'.join(sorted(SYNC_TYPES))})"
             + (f", {scan.settling} still being written (left for a later run)" if scan.settling else ""))
    REPORT.scan = {"files": len(scan.present), "eligible": len(scan.wanted), "settling": scan.settling,
                   "excluded": dict(scan.excluded)}
    if scan.excluded:
        log.info("Filtered out (not uploaded, not deleted): "
                 + ", ".join(f"{k} {v}" for k, v in sorted(scan.excluded.items())))

    if AUTH_MODE != "device":
        raise NotSignedIn()
    refresh_device_session()
    root_id = get_root_id()
    log.info(f"Amazon Photos root node: {root_id}")
    resolved, decision_errors = apply_decisions(state, scan)
    parent_id: str | None = root_id
    if AP_PARENT_FOLDER:
        parent_id = resolve_parent_folder(state, root_id)
        log.info(f"Upload folder '{AP_PARENT_FOLDER}': {parent_id or '(to be created)'}")

    if AP_ALBUM_NAME:
        mirror_ids = {e["node_id"] for e in state["mirror_albums"].values()}
        album_id = find_or_create_album(AP_ALBUM_NAME, state["album_node_id"], mirror_ids)
        log.info(f"Amazon Photos album '{AP_ALBUM_NAME}': {album_id or '(to be created)'}")
        if album_id != state["album_node_id"]:
            if state["synced"]:
                log.info(f"Album is new to this state - linking {len(state['synced'])} tracked file(s)")
                pending = set(state["pending_album_add"])
                state["pending_album_add"] += [n for n in state["synced"].values() if n not in pending]
            state["album_node_id"] = album_id
            save_state(state)

    errors = flush_pending_album_adds(state) + scan.errors + decision_errors
    moves = detect_moves(state, scan)
    if not ASK_LOCAL:
        # the active mode no longer asks about local deletions (or the mode was switched): those
        # photos follow "When you delete a photo in your folder" from now on
        dropped = [cid for cid, c in state["conflicts"].items() if c["kind"] == "deleted_locally"]
        for cid in dropped:
            del state["conflicts"][cid]
        if dropped:
            log.info(f"{len(dropped)} open question(s) about photos deleted in the folder now follow the "
                     f"setting ({'delete them on Amazon' if LOCAL_RULE == 'delete' else 'keep them on Amazon'})")
    if ASK_LOCAL or state["conflicts"]:
        detect_conflicts(state, scan)  # also settles open questions that resolved themselves
    else:
        apply_conflict_skips(state, scan)
    if PRUNE_IGNORED:
        log.info(f"Clean-up (PRUNE_MODE={PRUNE_IGNORED}) is not used: it applies only when photos deleted in "
                 "the folder are kept on Amazon")
    repaired = repair_missing(state, scan) if REPAIR else {"reupload": 0, "trashed": 0, "relinked": 0}
    verified = verify_contents(state, scan) if VERIFY else None
    followed = follow_album_moves(state, scan)
    adopt_identical(state, scan)
    jobs, _ = plan_jobs(state, scan)
    changed = sum(1 for j in jobs if j["kind"] == "changed")
    log.info(f"{len(jobs) - changed} new, {changed} changed"
             + (f", {moves} moved or renamed" if moves else "") + " file(s) to sync")

    tracked_before = len(state["synced"])  # deletion brake base, excluding this run's uploads
    tree = _FolderTree(state, parent_id) if MIRROR_FOLDERS else None
    totals = transfer(state, jobs, parent_id, tree)
    errors += totals["errors"]
    if tree is not None:
        errors += place_in_folders(state, tree)
    totals["deferred"] += scan.settling

    # Refresh the timestamps used by age-based pruning
    stamp = _now_iso()
    synced = state["synced"]
    for rel in scan.present:
        if rel in synced:
            state["last_seen"][rel] = stamp
            state["first_added"].setdefault(rel, stamp)
    save_state(state)

    delete_blocked = followed["blocked"]
    targets = []
    if FOLDER_ALBUMS != "off":
        targets = [(key, key) for key in sorted(scan.album_members)]
        mirror_errors, album_blocked = sync_mirror_albums(state, targets, scan)
        delete_blocked = delete_blocked or album_blocked
        errors += mirror_errors
    synced = state["synced"]

    # Tracked files (and replaced versions) that are no longer in the folder
    removed = sorted(set(synced) - set(scan.present))
    if ASK_LOCAL:
        # photos missing from the folder are conflicts (or were forgotten): never deleted here
        removed = [r for r in removed if "#replaced-" in r]
    if SYNC_MODE == "mirror":
        candidates = removed
    else:
        if removed:
            log.info(f"Accumulate mode: keeping {len(removed)} file(s) no longer in the folder "
                     f"(PRUNE_MODE={PRUNE_MODE})")
        candidates = select_prune_candidates(state, removed)
        if candidates:
            log.info(f"Prune policy {PRUNE_MODE}: {len(candidates)} file(s) selected")

    total_deleted = 0
    if candidates:
        if empty_folder_held:
            _hold_back(f"{SOURCE_DIR} is empty, so all {len(candidates)} file(s) would be deleted. That is "
                       "what an unmounted share looks like. If you really deleted everything, set "
                       "ALLOW_EMPTY_FOLDER=true.")
            delete_blocked = True
        elif not scan.complete:
            _hold_back(f"{len(candidates)} file(s) would be deleted, but some folders or files could not "
                       "be read this run (see the errors above). Fix their permissions; the deletions "
                       "then go ahead on the next run.")
            delete_blocked = True
        elif SYNC_MODE == "accumulate" and errors:
            _hold_back(f"Pruning {len(candidates)} file(s) waits for a run without errors.")
            delete_blocked = True
        elif hint := deletion_brake(len(candidates), tracked_before, "tracked files"):
            _hold_back(hint)
            delete_blocked = True
        elif DRY_RUN:
            where = "from the album" if AP_ALBUM_NAME else "from tracking"
            for rel in candidates:
                log.info(f"  [dry-run] Would remove {rel} ({synced[rel]}) "
                         f"{where}{' and trash it' if DELETE_MODE == 'trash' else ''}")
                REPORT.add("delete_amazon", rel, "to the Amazon trash" if DELETE_MODE == "trash" else "out of the album")
        else:
            total_deleted, delete_errors = delete_assets(state, candidates)
            errors += delete_errors
            synced = state["synced"]

    albums_removed = 0
    if FOLDER_ALBUMS != "off" and scan.complete and not delete_blocked and not empty_folder_held:
        # albums of folders that are gone here: in mirror mode they go; otherwise they keep the
        # photos still kept on Amazon and lose the ones moved to another folder
        synced = state["synced"]
        current_nodes = frozenset(synced[a] for rels in scan.album_members.values() for a in rels if a in synced)
        albums_removed, album_errors, held = remove_gone_albums(
            state, {key for key, _ in targets}, current_nodes, whole=SYNC_MODE == "mirror")
        errors += album_errors
        delete_blocked = delete_blocked or held
    if MIRROR_FOLDERS and scan.complete and not delete_blocked and not empty_folder_held:
        errors += remove_empty_folders(state, scan)

    dl = {"downloaded": 0, "bytes": 0, "skipped": 0, "errors": 0}
    if TWO_WAY_SYNC:
        # last on purpose: this run's deletion logic never sees the new files as "removed"
        dl = download_step(state, scan)
        errors += dl["errors"]
        synced = state["synced"]

    write_conflicts_file(state)
    log_storage_usage()
    status_update(force=True, phase="finishing", summary={
        "uploaded": totals["uploaded"], "deleted": total_deleted, "skipped": totals["skipped"],
        "deferred": totals["deferred"], "errors": errors, "tracked": len(synced),
        "delete_blocked": delete_blocked, "source_complete": scan.complete,
        "delete_hints": DELETE_HINTS[:5],
        "kept_on_amazon": len(removed) if SYNC_MODE == "accumulate" else 0,
        "albums_removed": albums_removed, "reuploaded_missing": repaired["reupload"],
        "trashed_on_amazon": repaired["trashed"], "relinked": repaired["relinked"],
        "album_moves": followed["moved"], "album_questions": followed["asked"],
        **({"verify": verified} if verified else {}), **_download_summary(dl, state, resolved)})
    log.info(
        f"Done. Uploaded: {totals['uploaded']}, Deleted: {total_deleted}, Skipped: {totals['skipped']}, "
        + (f"Moved: {moves}, " if moves else "")
        + (f"Albums removed: {albums_removed}, " if albums_removed else "")
        + (f"Uploaded again (gone from Amazon): {repaired['reupload']}, " if repaired["reupload"] else "")
        + (f"In the Amazon trash (see Conflicts): {repaired['trashed']}, " if repaired["trashed"] else "")
        + (f"Linked to identical copies on Amazon: {repaired['relinked']}, " if repaired["relinked"] else "")
        + (f"Moved to follow their album: {followed['moved']}, " if followed["moved"] else "")
        + (f"Verified: {verified['same']} same, {verified['different']} different, " if verified else "")
        + (f"Deferred: {totals['deferred']}, " if totals["deferred"] else "")
        + _download_done_text(dl, state, resolved)
        + f"Errors: {errors}, Tracked: {len(synced)}" + (" [DRY RUN - nothing written]" if DRY_RUN else "")
    )
    if delete_blocked:
        return EXIT_DELETE_BLOCKED
    if errors or not scan.complete:
        return EXIT_ERROR
    return EXIT_OK


def remove_gone_albums(state: dict, current_keys: set, current_nodes: frozenset = frozenset(),
                       whole: bool = True) -> tuple[int, int, bool]:
    """Remove the folder albums whose folder is gone. Returns (removed, errors, held).

    Only albums this tool created. An album that holds photos added on Amazon by hand is
    kept (only our photos leave it). Our remaining photos are taken out first and the empty
    album is trashed without recursion, so no photo is ever trashed by this step.
    `whole` (mirror mode): everything in such an album goes. Otherwise (photos deleted here
    are kept on Amazon, or asked about first) an album stays while it still holds photos of
    its folder that are kept on Amazon; only photos now in another folder's album
    (`current_nodes`: moved here) are taken out of it, and once nothing kept is left the
    album goes too.
    """
    mirrors = state["mirror_albums"]
    gone = sorted(key for key in mirrors if key not in current_keys)
    if not gone:
        return 0, 0, False
    # many albums vanishing at once (e.g. FOLDER_ALBUMS switched from top to full) is braked
    # like file deletions; removing the last albums needs no extra setting (photos stay)
    if len(gone) > MAX_DELETE_COUNT or (len(gone) > DELETE_FRACTION_MIN_COUNT
                                        and len(gone) / len(mirrors) > MAX_DELETE_FRACTION):
        hint = deletion_brake(len(gone), len(mirrors), "folder albums") or (
            f"{len(gone)} folder albums would be removed (limits: MAX_DELETE_COUNT={MAX_DELETE_COUNT}, "
            f"MAX_DELETE_FRACTION={MAX_DELETE_FRACTION:g}).")
        _hold_back(hint)
        return 0, 0, True
    removed = errors = 0
    for key in gone:
        checkpoint()
        entry = mirrors[key]
        name, album_id = entry.get("name") or key, entry["node_id"]
        if entry.get("owned", True) is False:
            # the user's own album, adopted by two-way sync: forget it, never trash it
            log.info(f"Folder album '{name}' is your own Amazon album; its folder is gone, so it is no "
                     "longer linked to a folder (the album stays)")
            if not DRY_RUN:
                del mirrors[key]
                save_state(state)
            continue
        if not _available(get_node(album_id), "VISUAL_COLLECTION"):
            log.info(f"Folder album '{name}' is already gone on Amazon")
            if not DRY_RUN:
                del mirrors[key]
                save_state(state)
            continue
        try:
            members = [m for m in album_members(album_id) if (m.get("status") or "AVAILABLE") == "AVAILABLE"]
        except AmazonAuthError:
            raise
        except Exception as e:
            log.warning(f"Folder album '{name}': its folder is gone, but its photos could not be listed "
                        f"({e}); keeping it this run")
            errors += 1
            continue
        ours = set(entry.get("members") or [])
        member_ids = {m.get("id") for m in members if m.get("id")}
        kept = (ours & member_ids) - current_nodes
        if not whole and kept:
            moved = sorted(ours & member_ids & current_nodes)
            if moved and DRY_RUN:
                REPORT.add("albums", name, f"−{len(moved)} photos (moved to another folder)")
            elif moved:
                done, _gone, failed = _apply_in_batches(
                    lambda ids, album_id=album_id: album_children(album_id, "remove", ids), moved,
                    f"Take moved photos out of album '{name}'")
                errors += len(failed)
                entry["members"] = sorted(ours - done)
                save_state(state)
                if done:
                    REPORT.add("albums", name, f"−{len(done)} photos (moved to another folder)")
            log.info(f"Folder album '{name}': its folder is gone, but {len(kept)} of its photo(s) are kept on "
                     "Amazon, so the album stays")
            continue
        foreign = member_ids - ours
        if foreign:
            log.info(f"Folder album '{name}': its folder is gone, but it holds {len(foreign)} photo(s) added "
                     "on Amazon, so the album is kept")
            continue
        if DRY_RUN:
            log.info(f"[dry-run] Would remove folder album '{name}' (its folder is gone)")
            REPORT.add("albums", name, "removed (its folder is gone)")
            continue
        leftover = sorted(member_ids & ours)
        if leftover:
            _done, _gone, failed = _apply_in_batches(
                lambda ids: album_children(album_id, "remove", ids), leftover, f"Empty album '{name}'")
            if failed:
                errors += len(failed)
                log.error(f"Folder album '{name}': {len(failed)} photo(s) could not be taken out; keeping the album")
                continue
        try:
            trash_album(album_id)
        except AmazonAuthError:
            raise
        except Exception as e:
            log.error(f"Folder album '{name}' could not be removed: {e}")
            errors += 1
            continue
        del mirrors[key]
        save_state(state)
        removed += 1
        log.info(f"Removed folder album '{name}' (its folder is gone; the album is in the Amazon trash)")
        REPORT.add("albums", name, "removed (its folder is gone)")
    return removed, errors, False


def _is_trashed(node_id: str) -> bool:
    try:
        return ap_get(f"nodes/{quote(node_id, safe='')}").get("status") == "TRASH"
    except AmazonAuthError:
        raise
    except Exception:
        return False


def delete_assets(state: dict, asset_ids: list[str]) -> tuple[int, int]:
    checkpoint()
    """Remove assets' nodes from the album (and trash them). Returns (deleted, errors).

    Nodes adopted from an existing Amazon file are only removed from the album,
    never trashed. Nodes are also taken out of the folder albums this tool
    added them to. State is saved after every batch.
    """
    synced = state["synced"]
    album_id = state["album_node_id"] if AP_ALBUM_NAME else None
    leaving = set(asset_ids)
    # identical content can map two files to one adopted node - keep shared nodes
    still_used = {n for a, n in synced.items() if a not in leaving}
    node_to_assets: dict[str, list[str]] = {}
    for asset_id in asset_ids:
        if synced[asset_id] in still_used:
            log.info(f"  Forgetting {asset_id}: its Amazon copy is still used by another file")
            del synced[asset_id]
            state["files"].pop(asset_id, None)
            state["first_added"].pop(asset_id, None)
            state["last_seen"].pop(asset_id, None)
        else:
            node_to_assets.setdefault(synced[asset_id], []).append(asset_id)
    node_ids = list(node_to_assets)
    log.info(f"Removing {len(node_ids)} file(s) that are no longer in the source folder")

    adopted = set(state["adopted_nodes"])
    total_finished = 0
    total_failed = 0
    for i in range(0, len(node_ids), AMAZON_BATCH_SIZE):
        batch = node_ids[i:i + AMAZON_BATCH_SIZE]
        # nodes still waiting for "add to album" are not in the album yet
        pending = set(state["pending_album_add"])
        if album_id:
            in_album = [n for n in batch if n not in pending]
            done, gone, failed = _apply_in_batches(
                lambda ids: album_children(album_id, "remove", ids), in_album, "Remove from album"
            )
            removed_ok = [n for n in batch if n in done or n in gone or n in pending]
        else:
            failed = set()
            removed_ok = list(batch)
        for entry in state["mirror_albums"].values():
            members = set(entry["members"])
            linked = [n for n in removed_ok if n in members]
            if linked:
                m_done, m_gone, _ = _apply_in_batches(
                    lambda ids: album_children(entry["node_id"], "remove", ids), linked,
                    f"Remove from album '{entry['name']}'")
                entry["members"] = sorted(members - m_done - m_gone)

        finished = {n for n in removed_ok if DELETE_MODE != "trash" or n in adopted}
        to_trash = [n for n in removed_ok if n not in finished]
        if to_trash:
            t_done, t_gone, t_failed = _apply_in_batches(trash_nodes, to_trash, "Trash")
            already = {n for n in t_failed if _is_trashed(n)}  # e.g. trashed by an interrupted run
            finished |= t_done | t_gone | already
            failed |= t_failed - already

        for node_id in batch:
            if node_id not in finished:
                continue
            action = "Trashed" if node_id in to_trash else ("Removed from album" if album_id else "Forgotten")
            for asset_id in node_to_assets[node_id]:
                del synced[asset_id]
                state["files"].pop(asset_id, None)
                state["first_added"].pop(asset_id, None)
                state["last_seen"].pop(asset_id, None)
                log.info(f"  {action}: {asset_id} ({node_id})")
                if "#replaced-" not in asset_id:
                    REPORT.add("delete_amazon", asset_id, action.lower())
        # two-way sync must never download a node again once it was removed from the folder
        known = set(state["remote_known"])
        state["remote_known"] = sorted(known | finished)
        state["pending_album_add"] = [n for n in state["pending_album_add"] if n not in finished]
        state["adopted_nodes"] = [n for n in state["adopted_nodes"] if n not in finished]
        save_state(state)
        total_finished += len(finished)
        total_failed += len(failed)
    save_state(state)
    return total_finished, total_failed


def check_config() -> int:
    """Validate settings read as JSON from stdin ({"KEY": "value"}) as a run would; used by
    the dashboard before it saves. Prints "ok" or the problem; changes nothing."""
    global _SETTINGS
    try:
        values = json.loads(sys.stdin.read() or "{}")
        if not isinstance(values, dict):
            raise ValueError("expected an object")
    except ValueError as e:
        print(f"Error: settings are not valid JSON ({e})")
        return EXIT_ERROR
    _SETTINGS = {k: str(v) for k, v in values.items() if k in SETTING_KEYS}
    try:
        _configure()
    except ConfigError as e:
        print(f"Error: {e}")
        return EXIT_ERROR
    print("ok")
    return EXIT_OK


def main(argv: list[str] | tuple = ()) -> int:
    global _SETTINGS
    if list(argv) == ["check-config"]:
        return check_config()
    try:
        _SETTINGS = load_settings(Path(os.getenv("STATE_DIR") or "/data"))
    except ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_ERROR
    if list(argv) == ["amazon-login"]:
        return amazon_login()
    if list(argv) == ["amazon-logout"]:
        return amazon_logout()
    if argv and argv[0] == "preview" and len(argv) >= 3:
        return preview_command(Path(argv[1]), list(argv[2:]))
    if argv and argv[0] == "folder-info" and len(argv) == 2:
        return folder_info_command(argv[1])
    if argv:
        print("Usage: folder_sync.py [amazon-login | amazon-logout | check-config | preview DIR NODE... | "
              "folder-info \"FOLDER NAME\"]",
              file=sys.stderr)
        return EXIT_ERROR
    try:
        _configure()
    except ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_ERROR

    _setup_logging()
    REPORT.reset()
    set_steps(None)  # a new run starts without the previous run's steps
    BUSY.reset()
    _ALBUM_CHECKED.clear()
    log.addHandler(REPORT)
    previous_signals = install_control_signals()
    _STATUS.clear()
    status_update(force=True, state="running", phase="starting", pid=os.getpid(), paused=False,
                  started_at=_now_iso(), dry_run=DRY_RUN, sync_mode=SYNC_MODE, app_version=__version__)
    code = EXIT_ERROR
    try:
        code = run()
    except AmazonUnavailable:
        if _ACTIVE_STATE is not None and not DRY_RUN:
            try:
                save_state(_ACTIVE_STATE)
            except Exception as e:  # noqa: BLE001
                log.error(f"Could not save the state: {e}")
        log.error(f"Amazon kept answering \"busy\" for {BUSY_GIVE_UP_SECONDS // 60} minutes, so this run stopped. "
                  "Everything done so far is kept; the next run carries on. If it keeps happening, Amazon may be "
                  "having trouble (or limiting this account for a while): try again later.")
        REPORT.add("errors", "Amazon was unavailable", f"stopped after {BUSY_GIVE_UP_SECONDS // 60} minutes of busy answers")
        code = EXIT_ERROR
    except StopRequested:
        if _ACTIVE_STATE is not None and not DRY_RUN:
            try:
                save_state(_ACTIVE_STATE)
            except Exception as e:  # noqa: BLE001
                log.error(f"Could not save the state after stopping: {e}")
        log.warning("Stopped on the dashboard. Everything done so far is kept; the next run carries on.")
        code = EXIT_STOPPED
    except NotSignedIn:
        log.error(f"{NOT_SIGNED_IN} Nothing was synced.")
        status_update(force=True, summary={"not_signed_in": True})
        code = EXIT_AUTH
    except AmazonAuthError as e:
        log.error(
            f"Amazon rejected the request (HTTP {e.code}): the sign-in expired or the device was "
            f"removed from the Amazon account ({e.body[:200]}). {SIGN_IN_AGAIN} Run aborted."
        )
        code = EXIT_AUTH
    except FatalError as e:
        log.error(str(e))
        code = EXIT_ERROR
    except Exception as e:
        log.error(f"Sync failed: {type(e).__name__}: {e}")
        code = EXIT_ERROR
    else:
        if code == EXIT_OK and not DRY_RUN:
            ping_healthcheck()
    finally:
        status_update(force=True, state="finished", phase="done", paused=False,
                      finished_at=_now_iso(), exit_code=code)
        log.removeHandler(REPORT)
        REPORT.save(_STATUS)
        _teardown_logging()
        restore_signals(previous_signals)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
