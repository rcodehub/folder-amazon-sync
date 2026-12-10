"""Dashboard: previews of conflicting photos and the Verify button."""
import json
import os
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dashboard import DashboardCase, dashboard  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 200
PREVIEW_SYNC = textwrap.dedent("""
    import os, sys
    if sys.argv[1:2] == ["preview"]:
        out = sys.argv[2]
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(os.environ["STATE_DIR"], "preview_calls.txt"), "a") as f:
            f.write(" ".join(sys.argv[3:]) + "\\n")
        for node in sys.argv[3:]:
            if node == "nopic":
                open(os.path.join(out, node + ".none"), "w").close()
            else:
                with open(os.path.join(out, node + ".img"), "wb") as f:
                    f.write(b"image/jpeg\\n\\xff\\xd8\\xff\\xe0amazon")
    sys.exit(0)
""")


class PreviewCase(DashboardCase):
    def setUp(self):
        super().setUp()
        self.photos = self.dir / "photos"
        (self.photos / "Trip").mkdir(parents=True)
        (self.photos / "Trip" / "a.jpg").write_bytes(JPEG)
        (self.photos / "Trip" / "notes.jpg").write_bytes(b"not a picture")
        self.env["SOURCE_DIR"] = str(self.photos)
        self.config.environ["SOURCE_DIR"] = str(self.photos)
        (self.dir / "fake_sync.py").write_text(PREVIEW_SYNC)
        items = [{"id": "aaaaaaaaaaaaaaaa", "kind": "different", "rel": "Trip/a.jpg", "node": "node1"},
                 {"id": "bbbbbbbbbbbbbbbb", "kind": "deleted_on_amazon", "rel": "Trip/notes.jpg", "node": "nopic"},
                 {"id": "cccccccccccccccc", "kind": "deleted_on_amazon", "rel": "../outside.jpg", "node": "n3"}]
        (self.state / "conflicts.json").write_text(json.dumps({"version": 1, "conflicts": items}))
        (self.dir / "outside.jpg").write_bytes(JPEG)
        self.cookie = self.login()

    def get(self, cid, side, headers=None):
        return self.request("GET", f"/api/preview?id={cid}&side={side}", self.cookie if headers is None else headers)


class TestPreviews(PreviewCase):
    def test_local_and_amazon(self):
        status, headers, body = self.get("aaaaaaaaaaaaaaaa", "local")
        self.assertEqual((status, body), (200, JPEG))
        self.assertEqual(headers["content-type"], "image/jpeg")
        status, headers, body = self.get("aaaaaaaaaaaaaaaa", "amazon")
        self.assertEqual((status, body), (200, b"\xff\xd8\xff\xe0amazon"))
        self.get("aaaaaaaaaaaaaaaa", "amazon")  # cached: no second fetch
        self.assertEqual((self.state / "preview_calls.txt").read_text().split(), ["node1"])

    def test_refusals(self):
        self.assertEqual(self.get("aaaaaaaaaaaaaaaa", "local", headers={})[0], 401)
        self.assertEqual(self.get("bbbbbbbbbbbbbbbb", "local")[0], 404)  # not a picture
        self.assertEqual(self.get("bbbbbbbbbbbbbbbb", "amazon")[0], 404)  # Amazon had none
        self.assertEqual(self.get("cccccccccccccccc", "local")[0], 404)  # outside the photos folder
        self.assertEqual(self.get("dddddddddddddddd", "local")[0], 404)  # not a conflict
        self.assertEqual(self.get("aaaaaaaaaaaaaaaa", "other")[0], 404)
        self.assertEqual(self.get("../x", "local")[0], 404)
        os.symlink(self.dir / "outside.jpg", self.photos / "Trip" / "link.jpg")
        items = [{"id": "eeeeeeeeeeeeeeee", "kind": "different", "rel": "Trip/link.jpg", "node": "n4"}]
        (self.state / "conflicts.json").write_text(json.dumps({"version": 1, "conflicts": items}))
        self.assertEqual(self.get("eeeeeeeeeeeeeeee", "local")[0], 404)  # symlink out of the folder

    def test_decisions_for_different(self):
        headers = {**self.cookie, "X-CSRF-Token": self.csrf_for(self.cookie)}
        status, _, body = self.request("POST", "/api/conflicts", headers, {"decisions": {"aaaaaaaaaaaaaaaa": "use_amazon"}})
        self.assertEqual(status, 200, body)
        status, _, body = self.request("POST", "/api/conflicts", headers, {"decisions": {"aaaaaaaaaaaaaaaa": "upload_again"}})
        self.assertEqual(status, 400)


class TestVerifyButton(DashboardCase):
    def test_endpoint(self):
        cookie = self.login()
        self.assertEqual(self.request("POST", "/api/verify", cookie, {})[0], 403)
        status, _, body = self.request("POST", "/api/verify", {**cookie, "X-CSRF-Token": self.csrf_for(cookie)}, {})
        self.assertEqual((status, json.loads(body)), (202, {"status": "queued"}))
        pending = self.scheduler.snapshot()["pending"]
        self.assertEqual((pending["verify"], pending["reason"]), (True, "verify button"))
        self.assertIn(b'id="btn-verify"', self.request("GET", "/", cookie)[2])

    def test_progress_kind(self):
        self.assertEqual(dashboard._clean_progress({"kind": "verify", "done": 3, "total": 9, "bytes": 10,
                                                    "total_bytes": 99}),
                         {"kind": "verify", "done": 3, "total": 9, "bytes": 10, "total_bytes": 99})
