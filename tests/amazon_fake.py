"""In-memory Amazon Drive v1 used as the urlopen replacement, plus a test base class."""

import gzip
import hashlib
import io
import mimetypes
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import folder_sync  # noqa: E402

DRIVE = "https://www.amazon.de/drive/v1"
CONTENT = "https://content-eu.drive.amazonaws.com/cdproxy"

# Device login used by every test (the only way to sign in to Amazon)
REFRESH = "Atnr|refresh-secret-777"
ACCESS = "Atna|access-secret-888"
CODE = "ANcodeSecret999xyz"
SECRETS = (REFRESH, ACCESS, "fresh-x-secret", "fresh-session-token")


def cookie_list(**values):
    return [{"Name": k.replace("_", "-"), "Value": v, "Path": "/", "Secure": "true"}
            for k, v in values.items()]


def device_file_data(**overrides):
    data = {"version": 1, "tld": "de", "device_serial": "ABC", "device_name": "Tobias' Audible for iPhone",
            "registered_at": "2026-11-03T12:00:00+00:00", "refresh_token": REFRESH,
            "base_cookies": {"session-id": "262-5555555-6666666"}}
    data.update(overrides)
    return data

OLD = time.time() - 3600  # mtime for files that are "settled"


class FakeResponse(io.BytesIO):
    def __init__(self, payload, headers=None):
        if not isinstance(payload, bytes):
            payload = json.dumps(payload).encode()
        super().__init__(payload)
        self.headers = headers or {"Content-Length": str(len(payload))}


def parse_upload(req, body: bytes) -> tuple[dict, bytes]:
    """(metadata, file content) of a multipart upload request."""
    ctype = dict(req.header_items()).get("Content-type", "")
    boundary = ctype.split("boundary=", 1)[1].encode()
    parts = body.split(b"--" + boundary)
    meta = content = None
    for part in parts:
        if b"\r\n\r\n" not in part:
            continue
        head, payload = part.split(b"\r\n\r\n", 1)
        payload = payload[:-2] if payload.endswith(b"\r\n") else payload
        if b'name="metadata"' in head:
            meta = json.loads(payload)
        elif b'name="content"' in head:
            content = payload
    return meta, content


class AmazonBackend:
    """Amazon Drive (root, files with MD5, folders, albums, trash, usage, rename) plus
    Amazon's identity endpoints for the device login (register, exchange, token, deregister)."""

    def __init__(self):
        self._lock = threading.RLock()
        self.exchange_status = None
        self.register_status = None
        self.drive_rejects = False
        self.deregistered = []
        self.headers = []  # (url, headers) of every request
        self.exchanges = 0
        self.nodes = {"root": {"id": "root", "kind": "FOLDER", "isRoot": True, "status": "AVAILABLE",
                               "ownerId": "owner-1"}}
        self.content = {}  # node id -> bytes
        self.album_children = {}  # album node id -> set(node ids)
        self.trashed = set()
        self.trash_bodies = []
        self.purge_bodies = []
        self.moves = []
        self.stale_album_search = None
        self.reject_slash_names = False  # Amazon refuses "/" in names (HTTP 400 invalid node name)  # "AVAILABLE" or "-" (no status field): see query()
        self.calls = []  # (method, url, body)
        self.fail_next = []  # (predicate(method, url), status, headers[, body])
        self.move_refused = set()  # node ids Amazon trashed since the library was read: moving one is a 403
        self.no_access = set()  # node ids another Amazon app owns: 403 APP_ID_DOES_NOT_HAVE_ACCESS
        self.amazon_status = None  # every Amazon call fails with this code
        self.gzip_children = False
        self.usage = {"lastCalculated": "2026-12-01T00:00:00Z",
                      "photo": {"total": {"bytes": 5 * 1024 ** 3, "count": 1200}},
                      "video": {"billable": {"bytes": 0}, "total": {"bytes": 0, "count": 0}},
                      "other": {"total": {"bytes": 0, "count": 0}}}
        self._n = 0
        self.redirections = []  # (node id, query string) of every contentRedirection call
        self.signed = {}  # signed URL -> node id (downloads)
        self.signed_requests = []  # (url, headers) of every signed-URL request
        self.redirect_to = None  # override the Location of contentRedirection
        self.serve_inline = False
        self.extra_hops = []
        self.no_changes_filter = False  # answer "modifiedDate:" filters with HTTP 400  # further redirects of the download link, e.g. "https://cdn.fake{path}"  # answer contentRedirection with the content itself (200)
        self.corrupt = set()  # node ids whose served content is altered

    def __call__(self, req, timeout=None):
        with self._lock:
            identity = self.identity(req)
            if identity is not None:
                return identity
            return self.route(req)

    def identity(self, req):
        url = req.full_url
        self.headers.append((url, dict(req.header_items())))
        data = req.data
        if url.startswith("https://api.amazon.de/auth/register"):
            body = json.loads(data)
            self.register_body = body
            if self.register_status:
                raise HTTPError(url, self.register_status, "bad", {}, io.BytesIO(json.dumps(
                    {"response": {"error": {"code": "InvalidValue", "message": "code expired"}}}).encode()))
            return FakeResponse({"response": {"success": {
                "tokens": {
                    "bearer": {"access_token": ACCESS, "refresh_token": REFRESH, "expires_in": "3600"},
                    "website_cookies": cookie_list(session_id="262-5555555-6666666",
                                                   ubid_acbde="ubid-from-registration",
                                                   at_acbde="Atza|at-from-registration"),
                },
                "extensions": {"device_info": {"device_name": "Tobias' Audible for iPhone"}},
            }}})
        if url == "https://www.amazon.de/ap/exchangetoken/cookies":
            self.exchanges += 1
            form = parse_qs(data.decode())
            self.exchange_form = form
            if self.exchange_status:
                raise HTTPError(url, self.exchange_status, "bad", {}, io.BytesIO(json.dumps(
                    {"response": {"error": {"code": "InvalidToken", "message": "token revoked"}}}).encode()))
            assert form["source_token"] == [REFRESH]
            return FakeResponse({"response": {"tokens": {"cookies": {".amazon.de": cookie_list(
                at_acbde=f"Atza|fresh-at-{self.exchanges}",
                x_acbde='"fresh-x-secret"',
                sess_at_acbde='"fresh-sess-at"',
                session_token="fresh-session-token",
                ubid_acbde="ubid-fresh",
            )}}}})
        if url == "https://api.amazon.de/auth/token":
            return FakeResponse({"access_token": ACCESS, "token_type": "bearer", "expires_in": 3600})
        if url == "https://api.amazon.de/auth/deregister":
            self.deregistered.append(dict(req.header_items()).get("Authorization"))
            return FakeResponse({"response": {"success": {}}})
        if self.drive_rejects and url.startswith("https://www.amazon.de/drive/"):
            raise HTTPError(url, 401, "no", {}, io.BytesIO(b'{"message":"Unauthorized"}'))
        return None

    def drive_headers(self):
        return [h for u, h in self.headers if u.startswith("https://www.amazon.de/drive/")]

    def route(self, req):
        url = req.full_url
        method = req.get_method()
        data = req.data
        if data is not None and not isinstance(data, bytes):
            data = data.read()
        self.calls.append((method, url, data))
        if url.startswith("https://hc.test/"):
            return FakeResponse(b"OK")
        for i, (pred, status, headers, *body) in enumerate(self.fail_next):
            if pred(method, url):
                del self.fail_next[i]
                raise HTTPError(url, status, "scripted", headers or {}, io.BytesIO(body[0] if body else b"{}"))
        if self.amazon_status:
            raise HTTPError(url, self.amazon_status, "err", {}, io.BytesIO(b'{"message":"denied"}'))
        if url.startswith("https://download.fake/") and self.extra_hops:
            # like the real service: the download link redirects on to the host with the file
            self.signed_requests.append((url, dict(req.header_items())))
            hop = self.extra_hops.pop(0)
            target = hop.replace("{path}", urlsplit(url).path + "?" + urlsplit(url).query)
            self.signed[target] = self.signed[url]
            raise HTTPError(url, 302, "Found", {"Location": target}, io.BytesIO(b""))
        if url.startswith(("https://download.fake/", "https://cdn.fake/", "https://www.amazon.de/hop/")):
            return self.signed_download(req, url)
        if url.startswith(CONTENT):
            return self.upload(req, data)
        if url.startswith(DRIVE):
            return self.drive(method, url, data)
        raise AssertionError(f"unexpected URL {url}")

    # uploads

    def upload(self, req, body):
        meta, content = parse_upload(req, body)
        parent = meta["parents"][0]
        same = [n for n in self.nodes.values() if n["kind"] == "FILE" and n.get("name") == meta["name"]
                and parent in n.get("parents", []) and n["status"] == "AVAILABLE"]
        if same:
            raise HTTPError("u", 409, "conflict", {}, io.BytesIO(json.dumps(
                {"code": "NAME_ALREADY_EXISTS", "info": {"nodeId": same[0]["id"]}}).encode()))
        self._n += 1
        node_id = f"node{self._n}"
        self.nodes[node_id] = {"id": node_id, "name": meta["name"], "kind": "FILE", "status": "AVAILABLE",
                               "parents": meta["parents"],
                               "createdDate": self.next_date(), "modifiedDate": self.now_stamp(),
                               "contentProperties": {"md5": hashlib.md5(content).hexdigest(),
                                                     "size": len(content),
                                                     "contentType": mimetypes.guess_type(meta["name"])[0]
                                                     or "application/octet-stream"}}
        self.content[node_id] = content
        return FakeResponse({"id": node_id})

    def next_date(self):
        return "2026-12-01T00:00:00.000Z"

    _last_stamp = None

    def now_stamp(self):
        """modifiedDate: the real current time in milliseconds, as Amazon stamps changes
        (strictly increasing, so two changes in the same millisecond still differ)."""
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc).replace(microsecond=datetime.now(timezone.utc).microsecond // 1000 * 1000)
        if self._last_stamp is not None and now <= self._last_stamp:
            now = self._last_stamp + timedelta(milliseconds=1)
        self._last_stamp = now
        return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"

    def touch(self, node_id, stamp=None):
        self.nodes[node_id]["modifiedDate"] = stamp or self.now_stamp()

    def add_remote(self, name, data, *, parent="root", albums=(), created="2025-06-01T12:00:00.000Z",
                   content_date="2025-05-20T08:30:00.000Z", content_type=None, node_id=None, **extra):
        """A photo that exists on Amazon only (e.g. uploaded from a phone). `albums` are album ids."""
        self._n += 1
        node_id = node_id or f"remote{self._n}"
        props = {"md5": hashlib.md5(data).hexdigest(), "size": len(data),
                 "contentType": content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"}
        if content_date:
            props["contentDate"] = content_date
        self.nodes[node_id] = {"id": node_id, "name": name, "kind": "FILE", "status": "AVAILABLE",
                               "parents": [parent], "createdDate": created, "modifiedDate": self.now_stamp(),
                               "contentProperties": props, **extra}
        self.content[node_id] = data
        for album in albums:
            self.album_children[album].add(node_id)
            self.touch(album)
        return node_id

    def add_album(self, name):
        album_id = f"album{len(self.album_children) + 1}"
        self.nodes[album_id] = {"id": album_id, "name": name, "kind": "VISUAL_COLLECTION", "status": "AVAILABLE",
                                "modifiedDate": self.now_stamp()}
        self.album_children[album_id] = set()
        return album_id

    def add_folder(self, name, parent="root"):
        folder_id = f"folder{len(self.nodes)}"
        self.nodes[folder_id] = {"id": folder_id, "name": name, "kind": "FOLDER", "status": "AVAILABLE",
                                 "parents": [parent]}
        return folder_id

    def content_redirection(self, node_id, query):
        if node_id not in self.content:
            raise HTTPError("u", 404, "nf", {}, io.BytesIO(b"{}"))
        self.redirections.append((node_id, query))
        data = self.content[node_id]
        if node_id in self.corrupt:
            data = data[:-1] + bytes([data[-1] ^ 1])
        if self.serve_inline:
            return FakeResponse(data)
        location = self.redirect_to or f"https://download.fake/{node_id}?sig=abc123"
        self.signed[location] = data
        raise HTTPError("u", 302, "Found", {"Location": location}, io.BytesIO(b""))

    def signed_download(self, req, url):
        self.signed_requests.append((url, dict(req.header_items())))
        return FakeResponse(self.signed[url])

    # drive API

    def drive(self, method, url, data):
        parts = urlsplit(url)
        path = parts.path[len("/drive/v1/"):]
        body = json.loads(data) if data else None
        if method == "GET" and path == "account/usage":
            return FakeResponse(self.usage)
        if method == "GET" and path == "nodes":
            params = parse_qs(parts.query)
            filters = unquote(params["filters"][0])
            found = self.query(filters)
            limit = int(params.get("limit", ["200"])[0])
            offset = int(params.get("offset", ["0"])[0])
            if offset + limit > 9999:
                raise HTTPError(url, 400, "bad", {}, io.BytesIO(b'{"message":"offset + limit > 9999"}'))
            return FakeResponse({"count": len(found), "data": found[offset:offset + limit]})
        if method == "GET" and path.startswith("nodes/") and path.split("/")[1] in self.no_access:
            node_id = path.split("/")[1]
            raise HTTPError(url, 403, "Forbidden", {}, io.BytesIO(json.dumps({
                "code": "APP_ID_DOES_NOT_HAVE_ACCESS",
                "message": f"Node with customerId: A1 Id {node_id} cannot be accessed by the given "
                           "application: CloudDriveWeb"}).encode()))
        if method == "GET" and path.startswith("nodes/") and path.endswith("/contentRedirection"):
            return self.content_redirection(path.split("/")[1], parts.query)
        if method == "GET" and path.startswith("nodes/") and path.endswith("/children"):
            album = path.split("/")[1]
            if self.nodes.get(album, {}).get("kind") == "FOLDER":  # a folder's contents
                members = [n for n in self.nodes.values() if album in (n.get("parents") or [])]
                return FakeResponse({"count": len(members), "data": members})
            if album not in self.album_children:
                raise HTTPError(url, 404, "nf", {}, io.BytesIO(b"{}"))
            members = [self.nodes[n] for n in sorted(self.album_children[album]) if n in self.nodes]
            return FakeResponse({"count": len(members), "data": members})
        if method == "GET" and path.startswith("nodes/"):
            node = self.nodes.get(path.split("/")[1])
            if not node:
                raise HTTPError(url, 404, "nf", {}, io.BytesIO(b"{}"))
            return FakeResponse(node)
        if method == "POST" and path.startswith("nodes/") and path.endswith("/children"):
            target, child = path.split("/")[1], body["childId"]
            assert self.nodes[target]["kind"] == "FOLDER", "moves go into folders"
            node = self.nodes.get(child)
            if node is None or body["fromParent"] not in (node.get("parents") or []):
                raise HTTPError(url, 404, "nf", {}, io.BytesIO(b"{}"))
            if node.get("status") == "TRASH" or child in self.move_refused:  # what Amazon answers: 403, but nothing about the sign-in
                raise HTTPError(url, 403, "Forbidden", {}, io.BytesIO(
                    b'{"message":"Cannot move a node with status TRASH"}'))
            node["parents"] = [target if p == body["fromParent"] else p for p in node["parents"]]
            self.moves.append((child, body["fromParent"], target))
            return FakeResponse(node)
        if method in ("POST", "PATCH") and self.reject_slash_names and "/" in str((body or {}).get("name", "")):
            msg = json.dumps({"message": f"{body['name']} is an invalid node name."}).encode()
            raise HTTPError(url, 400, "bad", {}, io.BytesIO(msg))
        if method == "POST" and path == "nodes":
            if body["kind"] == "FOLDER":
                node = {"id": f"folder{len(self.nodes)}", "name": body["name"], "kind": "FOLDER",
                        "status": "AVAILABLE", "parents": body["parents"]}
            else:
                assert body["kind"] == "VISUAL_COLLECTION"
                node = {"id": f"album{len(self.album_children) + 1}", "name": body["name"],
                        "kind": "VISUAL_COLLECTION", "status": "AVAILABLE", "modifiedDate": self.now_stamp()}
                self.album_children[node["id"]] = set()
            self.nodes[node["id"]] = node
            return FakeResponse(node)
        if method == "PATCH" and path.endswith("/children"):
            children = self.album_children[path.split("/")[1]]
            if body["op"] == "add":
                children.update(body["value"])
            else:
                children.difference_update(body["value"])
            self.touch(path.split("/")[1])
            if self.gzip_children:
                raw = gzip.compress(json.dumps({"op": body["op"]}).encode())
                return FakeResponse(raw, {"Content-Length": str(len(raw)), "Content-Encoding": "gzip"})
            return FakeResponse({})
        if method == "GET" and path == "trash":
            params = parse_qs(parts.query)
            found = self.generic_query(unquote(params["filters"][0]))
            limit = int(params.get("limit", ["200"])[0])
            offset = int(params.get("offset", ["0"])[0])
            return FakeResponse({"count": len(found), "data": found[offset:offset + limit]})
        if method == "POST" and path == "bulk/nodes/purge":
            assert len(body["nodeIds"]) <= 50 and body["recurse"] == "false"
            self.purge_bodies.append(body)
            for n in body["nodeIds"]:
                if n not in self.nodes:
                    raise HTTPError(url, 404, "gone", {}, io.BytesIO(b"{}"))
                assert self.nodes[n].get("status") == "TRASH", "only trashed nodes can be purged"
            for n in body["nodeIds"]:
                self.nodes[n]["status"] = "PURGED"
                self.trashed.discard(n)
            return FakeResponse({})
        if method == "PATCH" and path == "trash":
            assert body["op"] == "add"
            self.trash_bodies.append(body)
            for n in list(body["value"]):
                if n in self.album_children and body.get("recurse") == "true":
                    # pessimistic: a recursive trash of an album takes its photos with it
                    self.trashed.update(self.album_children[n])
            if body.get("recurse") == "true":  # a folder takes what it holds with it
                todo = [n for n in body["value"] if self.nodes.get(n, {}).get("kind") == "FOLDER"]
                while todo:
                    folder = todo.pop()
                    for child in [c for c in self.nodes.values() if folder in (c.get("parents") or [])]:
                        child["status"] = "TRASH"
                        self.trashed.add(child["id"])
                        if child["kind"] == "FOLDER":
                            todo.append(child["id"])
            self.trashed.update(body["value"])
            for n in body["value"]:
                if n in self.nodes:
                    self.nodes[n]["status"] = "TRASH"
                    self.touch(n)
            return FakeResponse({})
        if method == "PATCH" and path.startswith("nodes/"):
            node = self.nodes.get(path.split("/")[1])
            if node is None:
                raise HTTPError(url, 404, "nf", {}, io.BytesIO(b"{}"))
            if "name" in body:
                node["name"] = body["name"]
                node["modifiedDate"] = self.now_stamp()
            return FakeResponse(node)
        raise AssertionError(f"unexpected Amazon call {method} {path}")

    def query(self, filters):
        if filters == "isRoot:true":
            return [self.nodes["root"]]
        if "modifiedDate:" in filters and self.no_changes_filter:
            raise HTTPError("u", 400, "bad filter", {}, io.BytesIO(b'{"message":"invalid filter"}'))
        if ("createdDate:" in filters or "contentType:" in filters or filters.endswith("status:AVAILABLE")
                or filters.endswith("status:(AVAILABLE*)")):
            return self.generic_query(filters)
        if filters.startswith("kind:VISUAL_COLLECTION"):
            found = [n for n in self.nodes.values() if n["kind"] == "VISUAL_COLLECTION"]
            if self.stale_album_search:  # Amazon's search lags behind a trash: still "AVAILABLE", or no status
                found = [{**n, "status": self.stale_album_search} if self.stale_album_search != "-" else
                         {k: v for k, v in n.items() if k != "status"} for n in found]
            if "status:(AVAILABLE*)" in filters:
                found = [n for n in found if n.get("status", "AVAILABLE") == "AVAILABLE"]
            return found
        if filters == "kind:FOLDER":
            return [n for n in self.nodes.values() if n["kind"] == "FOLDER"]
        m = re.fullmatch(r"kind:FILE AND contentProperties\.md5:(\w+)", filters)
        if m:
            return [n for n in self.nodes.values() if n["kind"] == "FILE"
                    and n["contentProperties"]["md5"] == m.group(1)]
        m = re.fullmatch(r"kind:(FILE|FOLDER) AND parents:(\S+) AND name:(.*)", filters)
        if m:
            kind, parent, name = m.group(1), m.group(2), re.sub(r"\\(.)", r"\1", m.group(3))
            return [n for n in self.nodes.values() if n["kind"] == kind
                    and parent in n.get("parents", []) and n.get("name") == name]
        return []

    def generic_query(self, filters):
        found = list(self.nodes.values())
        for clause in filters.split(" AND "):
            key, _, value = clause.partition(":")
            if key in ("createdDate", "modifiedDate"):
                lo, hi = re.fullmatch(r"\[(\S+) TO (\S+)\]", value).groups()
                found = [n for n in found if lo <= (n.get(key) or n.get("createdDate", "")) <= hi]
                continue
            value = re.fullmatch(r"\((.*)\*\)", value).group(1) if value.endswith("*)") else value
            if key == "kind":
                found = [n for n in found if n["kind"] == value]
            elif key == "status":
                found = [n for n in found if n.get("status") == value]
            elif key == "contentProperties.contentType":
                found = [n for n in found if n.get("contentProperties", {}).get("contentType", "").startswith(value)]
            else:
                raise AssertionError(f"unsupported filter clause {clause}")
        return found

    # helpers

    def uploads(self):
        return [c for c in self.calls if c[0] == "POST" and c[1].startswith(CONTENT)]

    def amazon_writes(self):
        return [(m, u) for m, u, _ in self.calls if m in ("POST", "PATCH", "PUT", "DELETE")]

    def files(self):
        return {n["name"]: n for n in self.nodes.values() if n["kind"] == "FILE"}


RULE_KEYS = ("BACKUP_LOCAL_DELETE", "BACKUP_AMAZON_DELETE", "TWO_WAY_LOCAL_DELETE", "TWO_WAY_AMAZON_DELETE")


def rules_env(env):
    """Tests written with short names for the deletion rules: SYNC_MODE=mirror (delete on Amazon
    what the folder lost), TWO_WAY_CONFLICTS=folder (two-way never asks), REUPLOAD_MISSING=true
    (one-way checks Amazon). Turned into the four real rules; without them one-way leaves photos
    deleted on Amazon alone. Ignored when a test sets a real rule itself."""
    short = {k: env.pop(k) for k in ("SYNC_MODE", "TWO_WAY_CONFLICTS", "REUPLOAD_MISSING") if k in env}
    if any(k in env for k in RULE_KEYS):
        return env
    local = "delete" if short.get("SYNC_MODE") == "mirror" else "keep"
    reupload = short.get("REUPLOAD_MISSING", "").lower() in ("1", "true", "yes", "on")
    ask = short.get("TWO_WAY_CONFLICTS", "ask") != "folder"
    env.update({"BACKUP_LOCAL_DELETE": local, "BACKUP_AMAZON_DELETE": "ask" if reupload else "leave",
                "TWO_WAY_LOCAL_DELETE": "ask" if ask else local,
                "TWO_WAY_AMAZON_DELETE": "ask" if ask or reupload else "leave"})
    return env


class FolderTestCase(unittest.TestCase):
    """Temp SOURCE_DIR + STATE_DIR and a fresh AmazonBackend per test."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.src = base / "photos"
        self.src.mkdir()
        self.state_dir = base / "data"
        self.state_dir.mkdir()
        self.backend = AmazonBackend()
        self.sleeps = []
        self.clock = 1000.0
        self.env = {"SOURCE_DIR": str(self.src), "STATE_DIR": str(self.state_dir), "AP_TLD": "de",
                    # the defaults before 1.8.0 (most tests are about those); folder tests set their own
                    "MIRROR_FOLDERS": "false", "FOLDER_ALBUMS": "off"}
        self.device_file = self.state_dir / folder_sync.DEVICE_FILE_NAME
        self.write_device()

    def write_device(self, **overrides):
        """Signed in to Amazon (device login), as after "Sign in to Amazon" on the dashboard."""
        self.device_file.write_text(json.dumps(device_file_data(**overrides)))

    def tearDown(self):
        folder_sync._teardown_logging()

    def put(self, rel, data=None, mtime=OLD):
        """Create a settled file under SOURCE_DIR."""
        path = self.src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if data is not None else f"content of {rel}".encode())
        os.utime(path, (mtime, mtime))
        return path

    def _fake_sleep(self, seconds):
        self.sleeps.append(seconds)
        self.clock += seconds

    def run_sync(self, **env):
        env = rules_env({**self.env, **env})
        with patch.dict(os.environ, env, clear=True), \
                patch("folder_sync.urlopen", self.backend), \
                patch("folder_sync.time.sleep", self._fake_sleep), \
                patch("folder_sync._clock", lambda: self.clock), \
                patch("sys.stdout", new_callable=io.StringIO) as out, \
                patch("sys.stderr", new_callable=io.StringIO) as err:
            code = folder_sync.main()
        self.output = out.getvalue() + err.getvalue()
        return code

    def state(self):
        return json.loads((self.state_dir / "state.json").read_text())

    def status(self):
        return json.loads((self.state_dir / "status.json").read_text())
