"""End to end across both halves: the sync writes conflicts.json, the dashboard API saves
decisions over HTTP, the next sync applies them (fake Amazon in-process)."""

import http.client
import json
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import dashboard  # noqa: E402
import folder_sync  # noqa: E402


class TestConflictRoundTrip(FolderTestCase):
    def setUp(self):
        super().setUp()
        self.env.update({"TWO_WAY_SYNC": "true", "SYNC_MODE": "mirror"})
        for i in range(3):
            self.put(f"Trip/p{i}.jpg")
        self.put("Home/h.jpg")
        env = {"STATE_DIR": str(self.state_dir), "VERSION_CHECK": "false", "TWO_WAY_SYNC": "true", "PATH": ""}
        self.out = patch("sys.stdout", new=open("/dev/null", "w"))
        self.out.start()
        self.addCleanup(self.out.stop)
        config = dashboard.Config(env)
        fake = Path(tempfile.mkdtemp()) / "noop.py"
        fake.write_text("pass\n")
        self.server, self.app, self.sched = dashboard.make_server(
            config, [sys.executable, str(fake)], env=env, host="127.0.0.1", port=0)
        self.sched.next_run = __import__("time").time() + 3600
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def http(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request(method, path, body=json.dumps(body) if body is not None else None,
                     headers={"Content-Type": "application/json", **(headers or {})})
        res = conn.getresponse()
        data = res.read()
        conn.close()
        return res.status, data

    def csrf(self):
        page = self.http("GET", "/")[1].decode()
        start = page.index('name="csrf-token" content="') + len('name="csrf-token" content="')
        return page[start:page.index('"', start)]

    def test_deleted_locally_then_delete_on_amazon(self):
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)
        node = self.state()["synced"]["Trip/p0.jpg"]
        (self.src / "Trip" / "p0.jpg").unlink()
        self.run_sync()
        self.assertNotIn(node, self.backend.trashed)  # ask mode: not deleted automatically
        status, data = self.http("GET", "/api/conflicts")
        conflicts = json.loads(data)["conflicts"]
        self.assertEqual([(c["kind"], c["rel"]) for c in conflicts], [("deleted_locally", "Trip/p0.jpg")])
        self.assertEqual(json.loads(self.http("GET", "/api/status")[1])["conflicts_open"], 1)
        status, data = self.http("POST", "/api/conflicts", {"decisions": {conflicts[0]["id"]: "delete_on_amazon"}},
                                 {"X-CSRF-Token": self.csrf()})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.run_sync(FORCE_RESOLVE_ONLY="true"), folder_sync.EXIT_OK, self.output)
        self.assertIn(node, self.backend.trashed)
        self.assertEqual(json.loads(self.http("GET", "/api/conflicts")[1])["conflicts"], [])
        decisions = json.loads((self.state_dir / "conflict_decisions.json").read_text())["decisions"]
        self.assertEqual(decisions, {})

    def test_deleted_on_amazon_then_delete_locally(self):
        self.run_sync()
        node = self.state()["synced"]["Home/h.jpg"]
        self.backend.nodes[node]["status"] = "TRASH"  # someone deleted it in Amazon Photos
        self.run_sync()
        conflicts = json.loads(self.http("GET", "/api/conflicts")[1])["conflicts"]
        self.assertEqual([(c["kind"], c["amazon_status"]) for c in conflicts], [("deleted_on_amazon", "TRASH")])
        self.assertTrue((self.src / "Home" / "h.jpg").exists())  # nothing local touched yet
        self.http("POST", "/api/conflicts", {"decisions": {conflicts[0]["id"]: "delete_locally"}},
                  {"X-CSRF-Token": self.csrf()})
        self.run_sync()  # a normal run applies decisions too
        self.assertFalse((self.src / "Home" / "h.jpg").exists())
        self.assertTrue((self.src / ".folder-amazon-sync-trash" / "Home" / "h.jpg").exists())
        self.assertNotIn("Home/h.jpg", self.state()["synced"])
        self.assertEqual(json.loads(self.http("GET", "/api/conflicts")[1])["conflicts"], [])


class TestExplicitDeleteOfAdoptedCopy(FolderTestCase):
    def test_delete_on_amazon_trashes_an_adopted_copy(self):
        import hashlib
        self.env.update({"TWO_WAY_SYNC": "true"})
        self.backend.nodes["phone"] = {"id": "phone", "name": "dup.jpg", "kind": "FILE", "status": "AVAILABLE",
                                       "parents": ["root"], "contentProperties": {
                                           "md5": hashlib.md5(b"same").hexdigest(), "size": 4,
                                           "contentType": "image/jpeg"}}
        self.put("dup.jpg", b"same")
        self.put("other.jpg")  # so the folder is not empty afterwards (that guard holds everything)
        self.run_sync()
        self.assertEqual(self.state()["synced"]["dup.jpg"], "phone")  # adopted, not uploaded
        (self.src / "dup.jpg").unlink()
        self.run_sync()
        conflicts = json.loads((self.state_dir / "conflicts.json").read_text())["conflicts"]
        self.assertEqual(len(conflicts), 1)
        (self.state_dir / "conflict_decisions.json").write_text(json.dumps(
            {"version": 1, "decisions": {conflicts[0]["id"]: "delete_on_amazon"}}))
        self.assertEqual(self.run_sync(FORCE_RESOLVE_ONLY="true"), folder_sync.EXIT_OK, self.output)
        self.assertIn("phone", self.backend.trashed)
