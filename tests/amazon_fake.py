"""In-memory Amazon Drive v1 used as the urlopen replacement, plus a test base class."""

import gzip
import hashlib
import io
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

SECRETS = {
    "AP_SESSION_ID": "262-1111111-2222222",
    "AP_UBID_VALUE": "ubid-secret-333",
    "AP_AT_VALUE": "Atza|at-secret-444",
}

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
    """Amazon Drive: root, files (with MD5), folders, albums, trash, usage, rename."""

    def __init__(self):
        self._lock = threading.RLock()
        self.nodes = {"root": {"id": "root", "kind": "FOLDER", "isRoot": True, "status": "AVAILABLE"}}
        self.content = {}  # node id -> bytes
        self.album_children = {}  # album node id -> set(node ids)
        self.trashed = set()
        self.calls = []  # (method, url, body)
        self.fail_next = []  # (predicate(method, url), status, headers)
        self.amazon_status = None  # every Amazon call fails with this code
        self.gzip_children = False
        self.usage = {"lastCalculated": "2026-12-01T00:00:00Z",
                      "photo": {"total": {"bytes": 5 * 1024 ** 3, "count": 1200}},
                      "video": {"billable": {"bytes": 0}, "total": {"bytes": 0, "count": 0}},
                      "other": {"total": {"bytes": 0, "count": 0}}}
        self._n = 0

    def __call__(self, req, timeout=None):
        with self._lock:
            return self.route(req)

    def route(self, req):
        url = req.full_url
        method = req.get_method()
        data = req.data
        if data is not None and not isinstance(data, bytes):
            data = data.read()
        self.calls.append((method, url, data))
        if url.startswith("https://hc.test/"):
            return FakeResponse(b"OK")
        for i, (pred, status, headers) in enumerate(self.fail_next):
            if pred(method, url):
                del self.fail_next[i]
                raise HTTPError(url, status, "scripted", headers or {}, io.BytesIO(b"{}"))
        if self.amazon_status:
            raise HTTPError(url, self.amazon_status, "err", {}, io.BytesIO(b'{"message":"denied"}'))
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
                               "contentProperties": {"md5": hashlib.md5(content).hexdigest(),
                                                     "size": len(content)}}
        self.content[node_id] = content
        return FakeResponse({"id": node_id})

    # drive API

    def drive(self, method, url, data):
        parts = urlsplit(url)
        path = parts.path[len("/drive/v1/"):]
        body = json.loads(data) if data else None
        if method == "GET" and path == "account/usage":
            return FakeResponse(self.usage)
        if method == "GET" and path == "nodes":
            filters = unquote(parse_qs(parts.query)["filters"][0])
            found = self.query(filters)
            return FakeResponse({"count": len(found), "data": found})
        if method == "GET" and path.startswith("nodes/"):
            node = self.nodes.get(path.split("/")[1])
            if not node:
                raise HTTPError(url, 404, "nf", {}, io.BytesIO(b"{}"))
            return FakeResponse(node)
        if method == "POST" and path == "nodes":
            if body["kind"] == "FOLDER":
                node = {"id": f"folder{len(self.nodes)}", "name": body["name"], "kind": "FOLDER",
                        "status": "AVAILABLE", "parents": body["parents"]}
            else:
                assert body["kind"] == "VISUAL_COLLECTION"
                node = {"id": f"album{len(self.album_children) + 1}", "name": body["name"],
                        "kind": "VISUAL_COLLECTION", "status": "AVAILABLE"}
                self.album_children[node["id"]] = set()
            self.nodes[node["id"]] = node
            return FakeResponse(node)
        if method == "PATCH" and path.endswith("/children"):
            children = self.album_children[path.split("/")[1]]
            if body["op"] == "add":
                children.update(body["value"])
            else:
                children.difference_update(body["value"])
            if self.gzip_children:
                raw = gzip.compress(json.dumps({"op": body["op"]}).encode())
                return FakeResponse(raw, {"Content-Length": str(len(raw)), "Content-Encoding": "gzip"})
            return FakeResponse({})
        if method == "PATCH" and path == "trash":
            assert body["op"] == "add"
            self.trashed.update(body["value"])
            for n in body["value"]:
                if n in self.nodes:
                    self.nodes[n]["status"] = "TRASH"
            return FakeResponse({})
        if method == "PATCH" and path.startswith("nodes/"):
            node = self.nodes.get(path.split("/")[1])
            if node is None:
                raise HTTPError(url, 404, "nf", {}, io.BytesIO(b"{}"))
            if "name" in body:
                node["name"] = body["name"]
            return FakeResponse(node)
        raise AssertionError(f"unexpected Amazon call {method} {path}")

    def query(self, filters):
        if filters == "isRoot:true":
            return [self.nodes["root"]]
        if filters == "kind:VISUAL_COLLECTION":
            return [n for n in self.nodes.values() if n["kind"] == "VISUAL_COLLECTION"]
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

    # helpers

    def uploads(self):
        return [c for c in self.calls if c[0] == "POST" and c[1].startswith(CONTENT)]

    def amazon_writes(self):
        return [(m, u) for m, u, _ in self.calls if m in ("POST", "PATCH", "PUT", "DELETE")]

    def files(self):
        return {n["name"]: n for n in self.nodes.values() if n["kind"] == "FILE"}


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
        self.env = {"SOURCE_DIR": str(self.src), "STATE_DIR": str(self.state_dir), **SECRETS}

    def tearDown(self):
        folder_sync._teardown_logging()

    def put(self, rel, data=None, mtime=OLD):
        """Create a settled file under SOURCE_DIR."""
        path = self.src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if data is not None else f"content of {rel}".encode())
        os.utime(path, (mtime, mtime))
        return path

    def run_sync(self, **env):
        with patch.dict(os.environ, {**self.env, **env}, clear=True), \
                patch("folder_sync.urlopen", self.backend), \
                patch("folder_sync.time.sleep", self.sleeps.append), \
                patch("sys.stdout", new_callable=io.StringIO) as out, \
                patch("sys.stderr", new_callable=io.StringIO) as err:
            code = folder_sync.main()
        self.output = out.getvalue() + err.getvalue()
        return code

    def state(self):
        return json.loads((self.state_dir / "state.json").read_text())
