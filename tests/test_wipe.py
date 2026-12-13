"""Delete everything on Amazon: everything to the Amazon trash, typed confirmation, fresh start."""
import json
import sys
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402
from test_dashboard import DashboardCase  # noqa: E402

PHOTO = b"\xff\xd8\xff\xe0photo"


class WipeCase(FolderTestCase):
    def setUp(self):
        super().setUp()
        b = self.backend
        self.put("trip/mine.jpg", b"my photo")
        self.run_sync(FOLDER_ALBUMS="top")  # uploads it and makes album "trip"
        self.p_drive = b.add_folder("P:")
        self.event = b.add_folder("(BIRTHDAY) 2007", parent=self.p_drive)
        self.deep = b.add_remote("a.jpg", PHOTO + b"1", parent=self.event)
        self.loose = b.add_remote("phone.jpg", PHOTO + b"2")
        self.mine_album = b.add_album("My album")
        # like the phone app's photos: in no folder at all
        self.orphan = b.add_remote("phone_orphan.jpg", PHOTO + b"3")
        b.nodes[self.orphan]["parents"] = []

    def available(self):
        return sorted(n["id"] for n in self.backend.nodes.values()
                      if n["id"] != "root" and n.get("status", "AVAILABLE") == "AVAILABLE")

    def report(self):
        return {c["key"]: c for c in json.loads((self.state_dir / "run_report.json").read_text())["categories"]}


class TestWipe(WipeCase):
    def test_preview_changes_nothing(self):
        before = self.available()
        self.assertEqual(self.run_sync(FORCE_WIPE_AMAZON="true", FORCE_DRY_RUN="true"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.available(), before)
        items = [i[0] for i in self.report()["wiped"]["items"]]
        self.assertIn("P:/", items)
        self.assertIn("Album: My album", items)
        self.assertIn("Album: trip", items)
        self.assertTrue(any("file(s) at the top" in i for i in items))
        self.assertTrue(any("on the account in all" in i for i in items))
        self.assertTrue(self.state()["synced"])  # nothing forgotten

    def test_everything_to_the_trash_then_fresh_start(self):
        code = self.run_sync(FORCE_WIPE_AMAZON="true", FORCE_WIPE_FRESH="true")
        self.assertEqual(code, folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.available(), [])  # folders, nested photos, loose files, albums, orphans
        self.assertEqual(self.backend.nodes[self.orphan]["status"], "TRASH")
        items = [i[0] for i in self.report()["wiped"]["items"]]
        self.assertIn("1 photo(s) and file(s) in no folder", items)
        self.assertEqual(self.state()["synced"], {})
        self.assertFalse((self.state_dir / "amazon_index.json").exists())
        self.assertTrue((self.src / "trip" / "mine.jpg").exists())  # the folder is never touched
        # the next sync uploads the folder again
        uploads = len(self.backend.uploads())
        self.run_sync(FOLDER_ALBUMS="top")
        self.assertEqual(len(self.backend.uploads()), uploads + 1)
        self.assertIn("trip/mine.jpg", self.state()["synced"])

    def test_without_fresh_start_the_state_is_kept(self):
        self.run_sync(FORCE_WIPE_AMAZON="true")
        self.assertEqual(self.available(), [])
        self.assertIn("trip/mine.jpg", self.state()["synced"])

    def test_only_trash_never_purge(self):
        self.run_sync(FORCE_WIPE_AMAZON="true", FORCE_WIPE_FRESH="true")
        self.assertTrue(all(b["op"] == "add" for b in self.backend.trash_bodies))
        self.assertTrue(all(n["status"] == "TRASH" for n in self.backend.nodes.values() if n["id"] != "root"))


class TestWipeProgress(WipeCase):
    """The live status box gets named steps, counts and the folder being moved."""

    def progress_while(self, **env):
        seen = []
        real = folder_sync.status_update

        def record(force=False, **fields):
            real(force=force, **fields)
            if isinstance(fields.get("progress"), dict) and fields["progress"].get("kind") == "wipe":
                seen.append(dict(folder_sync._STATUS["progress"]))

        with mock.patch.object(folder_sync, "status_update", record):
            self.assertEqual(self.run_sync(FORCE_WIPE_AMAZON="true", **env), folder_sync.EXIT_OK, self.output)
        return seen

    def test_steps_counts_and_current_folder(self):
        seen = self.progress_while()
        self.assertEqual(seen[0]["steps"], ["Read your Amazon library", "Albums", "Folders and files",
                                            "Photos in no folder"])
        self.assertEqual(sorted({p["step"] for p in seen}), [1, 2, 3, 4])
        albums = [p for p in seen if p.get("what") == "albums" and p.get("current")]
        self.assertTrue(albums and all(p["total"] == 2 for p in albums))
        self.assertIn("My album", {p["current"] for p in albums})
        items = [p for p in seen if p.get("what") == "items" and p.get("current")]
        self.assertTrue(items)
        self.assertIn("P:/", items[0]["current"])
        self.assertTrue(all(p["total"] >= p["done"] for p in items))
        self.assertTrue(all(isinstance(p.get("photos"), int) for p in seen if p["step"] > 1))

    def test_preview_has_its_own_steps(self):
        seen = self.progress_while(FORCE_DRY_RUN="true")
        self.assertEqual(seen[-1]["steps"], ["Read your Amazon library", "List what would be deleted"])
        self.assertEqual(seen[-1]["step"], 2)


class TestWipeApi(DashboardCase):
    def post(self, data, cookie=None):
        cookie = cookie or self.login()
        headers = {**cookie, "X-CSRF-Token": self.csrf_for(cookie), "Content-Type": "application/json"}
        code, _, body = self.request("POST", "/api/wipe-amazon", headers, json.dumps(data).encode())
        return code, json.loads(body or b"{}")

    def test_needs_the_typed_phrase(self):
        for confirm in ("", "delete everything", "DELETE"):
            with self.subTest(confirm=confirm):
                code, body = self.post({"dry_run": "false", "confirm": confirm})
                self.assertEqual(code, 400)
                self.assertIn("DELETE EVERYTHING", body["error"])
        self.assertIsNone(self.scheduler.pending)
        code, body = self.post({"dry_run": "false", "confirm": "DELETE EVERYTHING", "fresh": "true"})
        self.assertEqual((code, body["fresh"]), (202, True))
        self.assertTrue(self.scheduler.pending["wipe"] and self.scheduler.pending["wipe_fresh"])
        self.assertFalse(self.scheduler.pending["dry_run"])

    def test_preview_needs_no_phrase_and_never_fresh(self):
        code, body = self.post({"dry_run": "true", "fresh": "true"})
        self.assertEqual((code, body["dry_run"], body["fresh"]), (202, True, False))
        self.assertFalse(self.scheduler.pending["wipe_fresh"])

    def test_page_has_the_panel(self):
        page = self.request("GET", "/", self.login())[2]
        self.assertIn(b'id="wipe-open"', page)
