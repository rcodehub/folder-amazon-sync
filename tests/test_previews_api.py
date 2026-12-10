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


def jpeg(body=b"x" * 50, sof=0xC0):
    """A structurally valid JPEG: SOI, APP0, SOF, SOS, data, EOI."""
    seg = lambda m, payload: bytes([0xFF, m]) + (len(payload) + 2).to_bytes(2, "big") + payload  # noqa: E731
    return (b"\xff\xd8" + seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
            + seg(sof, b"\x08\x00\x10\x00\x10\x01\x01\x11\x00") + seg(0xDA, b"\x01\x01\x00\x00\x3f\x00")
            + body + b"\xff\xd9")


class TestEmbeddedJpeg(DashboardCase):
    def test_finds_the_largest_viewable_picture(self):
        thumb, big = jpeg(b"t" * 20), jpeg(b"B" * 5000)
        lossless = jpeg(b"L" * 9000, sof=0xC3)  # DNG raw data: not for browsers
        raw = b"II*\x00" + b"\x00" * 100 + thumb + b"\x00" * 50 + lossless + b"\x01" * 30 + big + b"\x02" * 10
        self.assertEqual(dashboard.embedded_jpeg(raw), big)
        self.assertIsNone(dashboard.embedded_jpeg(b"no pictures here \xff\xd8\xff broken"))
        # a thumbnail inside the APP1 of the main picture: the main picture wins
        app1 = b"\xff\xe1" + (len(thumb) + 2).to_bytes(2, "big") + thumb
        main = big[:2] + app1 + big[2:]
        self.assertEqual(dashboard.embedded_jpeg(b"\x00" * 8 + main), main)


class TestRawAndHeicPreviews(PreviewCase):
    def setUp(self):
        super().setUp()
        self.big = jpeg(b"B" * 5000)
        (self.photos / "Trip" / "shot.cr2").write_bytes(b"II*\x00" + b"\x00" * 64 + jpeg(b"t" * 30) + b"\x00" * 9 + self.big)
        (self.photos / "Trip" / "phone.heic").write_bytes(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 100)
        items = [{"id": "1111111111111111", "kind": "deleted_on_amazon", "rel": "Trip/shot.cr2", "node": "rawnode"},
                 {"id": "2222222222222222", "kind": "deleted_on_amazon", "rel": "Trip/phone.heic", "node": "heicnode"}]
        (self.state / "conflicts.json").write_text(json.dumps({"version": 1, "conflicts": items}))
        # a stand-in for libheif's heif-thumbnailer: writes a PNG
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        tool = bin_dir / "heif-thumbnailer"
        tool.write_text("#!/bin/sh\nprintf '\\211PNG\\r\\n\\032\\nfake-png' > \"$4\"\necho \"$@\" >> \"$(dirname \"$0\")/calls\"\n")
        tool.chmod(0o755)
        self.bin_dir = bin_dir
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{self.old_path}"

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        super().tearDown()

    def test_raw_shows_its_embedded_picture(self):
        status, headers, body = self.get("1111111111111111", "local")
        self.assertEqual((status, headers["content-type"], body), (200, "image/jpeg", self.big))
        self.assertTrue(list((self.state / "previews").glob("local-*.img")))  # kept for next time

    def test_heic_is_converted(self):
        status, headers, body = self.get("2222222222222222", "local")
        self.assertEqual((status, headers["content-type"]), (200, "image/png"))
        self.assertTrue(body.startswith(b"\x89PNG"))
        self.get("2222222222222222", "local")
        self.assertEqual(len((self.bin_dir / "calls").read_text().splitlines()), 1)  # converted once

    def test_heic_without_the_tool(self):
        os.environ["PATH"] = self.old_path
        self.assertEqual(self.get("2222222222222222", "local")[0], 404)

    def test_amazon_raw_download_is_converted(self):
        cache = self.state / "previews"
        cache.mkdir()
        (cache / "rawnode.img").write_bytes(b"application/octet-stream\n" + b"\x00" * 40 + self.big)
        status, headers, body = self.get("1111111111111111", "amazon")
        self.assertEqual((status, body), (200, self.big))
        self.assertTrue((cache / "rawnode.img").read_bytes().startswith(b"image/jpeg\n"))
