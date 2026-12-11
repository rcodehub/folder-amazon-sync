"""Content comparison (0.9.4): identical copies instead of conflicts, Verify, "different"
conflicts and their decisions, and previews."""

import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"photo-one" * 50
JPEG2 = b"\xff\xd8\xff\xe0" + b"photo-two" * 50
ENV = {"BACKUP_LOCAL_DELETE": "ask", "BACKUP_AMAZON_DELETE": "ask"}


class VerifyCase(FolderTestCase):
    def setUp(self):
        super().setUp()
        self.put("a.jpg", JPEG)
        self.put("b.jpg", JPEG2)
        self.assertEqual(self.run_sync(**ENV), folder_sync.EXIT_OK, self.output)
        self.node = self.state()["synced"]["a.jpg"]

    def conflicts(self):
        path = self.state_dir / "conflicts.json"
        return json.loads(path.read_text())["conflicts"] if path.exists() else []

    def decide(self, cid, action):
        (self.state_dir / "conflict_decisions.json").write_text(
            json.dumps({"version": 1, "decisions": {cid: action}}))


class TestIdenticalCopies(VerifyCase):
    def test_deleted_on_amazon_but_an_identical_copy_is_there(self):
        twin = self.backend.add_remote("PXL_0001.jpg", JPEG)  # e.g. the phone app's backup
        self.backend.nodes[self.node]["status"] = "TRASH"
        self.backend.touch(self.node)
        uploads = len(self.backend.uploads())
        self.assertEqual(self.run_sync(**ENV), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.conflicts(), [])  # nothing to ask
        self.assertEqual(len(self.backend.uploads()), uploads)  # nothing uploaded again
        state = self.state()
        self.assertEqual(state["synced"]["a.jpg"], twin)
        self.assertIn(twin, state["adopted_nodes"])  # never trashed automatically
        self.assertEqual(self.status()["summary"]["relinked"], 1)

    def test_deleted_locally_with_a_copy_still_in_the_folder(self):
        self.put("Copies/a.jpg", JPEG)
        self.run_sync(**ENV)
        (self.src / "a.jpg").unlink()
        self.run_sync(**ENV)
        [c] = self.conflicts()
        self.assertEqual(c["kind"], "deleted_locally")
        self.assertEqual(c["note"], "An identical copy is still in your folder: Copies/a.jpg")


class TestVerify(VerifyCase):
    def test_all_the_same(self):
        self.assertEqual(self.run_sync(**ENV, FORCE_VERIFY="true"), folder_sync.EXIT_OK, self.output)
        v = self.status()["summary"]["verify"]
        self.assertEqual((v["checked"], v["same"], v["different"]), (2, 2, 0))
        self.assertIn("Verify was asked for on the dashboard", self.output)  # full Amazon read

    def test_changed_without_new_date(self):
        path = self.src / "a.jpg"
        st = path.stat()
        path.write_bytes(JPEG2[:len(JPEG)] if len(JPEG2) >= len(JPEG) else JPEG2)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))  # same size and date: a normal run misses it
        self.assertEqual(path.stat().st_size, st.st_size)
        uploads = len(self.backend.uploads())
        self.run_sync(**ENV)
        self.assertEqual(len(self.backend.uploads()), uploads)
        self.run_sync(**ENV, FORCE_VERIFY="true")
        [c] = self.conflicts()
        self.assertEqual((c["kind"], c["rel"]), ("different", "a.jpg"))
        self.assertIn("size and date did not", c["note"])
        self.assertEqual(c["amazon_md5"], hashlib.md5(JPEG).hexdigest())
        self.assertEqual(len(self.backend.uploads()), uploads)  # never automatic

    def amazon_copy_replaced(self):
        self.backend.nodes[self.node]["contentProperties"]["md5"] = "0" * 32
        self.run_sync(**ENV, FORCE_VERIFY="true")
        [c] = self.conflicts()
        self.assertIn("Amazon's copy is not the one", c["note"])
        return c

    def test_amazon_copy_replaced(self):
        self.amazon_copy_replaced()

    def test_use_local(self):
        c = self.amazon_copy_replaced()
        self.decide(c["id"], "use_local")
        self.assertEqual(self.run_sync(**ENV), folder_sync.EXIT_OK, self.output)
        new = self.state()["synced"]["a.jpg"]
        self.assertNotEqual(new, self.node)
        self.assertEqual(self.backend.content[new], JPEG)
        self.assertEqual(self.conflicts(), [])

    def test_use_amazon(self):
        path = self.src / "a.jpg"
        self.backend.content[self.node] = JPEG2  # Amazon holds another version
        self.backend.nodes[self.node]["contentProperties"].update(md5=hashlib.md5(JPEG2).hexdigest(), size=len(JPEG2))
        self.run_sync(**ENV, FORCE_VERIFY="true")
        [c] = self.conflicts()
        self.decide(c["id"], "use_amazon")
        self.assertEqual(self.run_sync(**ENV), folder_sync.EXIT_OK, self.output)
        self.assertEqual(path.read_bytes(), JPEG2)
        self.assertEqual((self.src / ".folder-amazon-sync-trash" / "a.jpg").read_bytes(), JPEG)
        self.assertEqual(self.state()["synced"]["a.jpg"], self.node)
        self.assertEqual(self.conflicts(), [])

    def test_accept_stops_asking(self):
        c = self.amazon_copy_replaced()
        self.decide(c["id"], "accept")
        self.run_sync(**ENV)
        self.assertEqual(self.conflicts(), [])
        self.run_sync(**ENV, FORCE_VERIFY="true")
        self.assertEqual(self.conflicts(), [])  # the same pair: not asked again
        self.assertEqual(self.status()["summary"]["verify"]["different"], 0)

    def test_dry_run_records_nothing(self):
        self.backend.nodes[self.node]["contentProperties"]["md5"] = "0" * 32
        self.run_sync(**ENV, FORCE_VERIFY="true", DRY_RUN="true")
        self.assertEqual(self.conflicts(), [])
        self.assertIn("differs from its Amazon copy", self.output)


class TestPreviewCommand(VerifyCase):
    def test_writes_pictures_and_none(self):
        out = self.state_dir / "previews"
        bogus = self.backend.add_remote("notes.jpg", b"not a picture")
        code = self.run_sync_args(["preview", str(out), self.node, bogus, "missing1", "../evil"])
        self.assertEqual(code, folder_sync.EXIT_OK, self.output)
        raw = (out / f"{self.node}.img").read_bytes()
        self.assertEqual(raw, b"image/jpeg\n" + JPEG)
        # not a picture itself (e.g. RAW): kept for the dashboard to look inside
        self.assertEqual((out / f"{bogus}.img").read_bytes(), b"application/octet-stream\nnot a picture")
        self.assertTrue((out / "missing1.none").exists())
        self.assertFalse(any("evil" in p.name for p in out.iterdir()))
        self.assertTrue(any("viewBox" in q for _, q in self.backend.redirections))

    def run_sync_args(self, argv):
        import io
        from unittest.mock import patch
        with patch.dict(os.environ, {**self.env}, clear=True), patch("folder_sync.urlopen", self.backend), \
                patch("sys.stdout", new_callable=io.StringIO) as o, patch("sys.stderr", new_callable=io.StringIO) as e:
            code = folder_sync.main(argv)
        self.output = o.getvalue() + e.getvalue()
        return code
