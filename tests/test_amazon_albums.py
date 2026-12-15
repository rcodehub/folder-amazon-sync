"""Albums from Amazon folders: one album per folder on Amazon that holds photos."""
import io
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402
from test_dashboard import DashboardCase  # noqa: E402

PHOTO = b"\xff\xd8\xff\xe0photo"


class AlbumsCase(FolderTestCase):
    def setUp(self):
        super().setUp()
        b = self.backend
        self.bday = b.add_folder("(BIRTHDAY) 2007 - Elsie's 25th")
        self.trip = b.add_folder("Trip")
        self.p1 = b.add_remote("a.jpg", PHOTO + b"1", parent=self.bday)
        self.p2 = b.add_remote("b.jpg", PHOTO + b"2", parent=self.bday)
        self.p3 = b.add_remote("c.jpg", PHOTO + b"3", parent=self.trip)
        self.loose = b.add_remote("root.jpg", PHOTO + b"4")  # in the Amazon root: no album
        b.add_folder("Empty")

    def run_albums(self, **env):
        return self.run_sync(FORCE_AMAZON_ALBUMS="true", **env)

    def albums(self):
        return {n["name"]: self.backend.album_children[n["id"]] for n in self.backend.nodes.values()
                if n["kind"] == "VISUAL_COLLECTION"}

    def report(self):
        return json.loads((self.state_dir / "run_report.json").read_text())


class TestAmazonFolderAlbums(AlbumsCase):
    def test_a_same_named_album_in_the_trash_is_not_used(self):
        old = self.backend.add_album("Trip")
        self.backend.nodes[old]["status"] = "TRASH"
        self.backend.stale_album_search = "AVAILABLE"  # search still lists it as available
        trip2 = self.backend.add_folder("Trip", parent=self.bday)  # same name: shares the album
        p5 = self.backend.add_remote("d.jpg", PHOTO + b"5", parent=trip2)
        self.assertEqual(self.run_albums(), folder_sync.EXIT_OK, self.output)
        live = [n["id"] for n in self.backend.nodes.values()
                if n["kind"] == "VISUAL_COLLECTION" and n["name"] == "Trip" and n["status"] == "AVAILABLE"]
        self.assertEqual(len(live), 1)
        self.assertEqual(self.backend.album_children[live[0]], {self.p3, p5})
        self.assertEqual(self.backend.album_children[old], set())

    def test_preview_changes_nothing(self):
        self.assertEqual(self.run_albums(FORCE_DRY_RUN="true"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.exchanges, 1)  # the preview signs in too
        self.assertEqual(self.albums(), {})
        report = self.report()
        self.assertEqual(report["kind"], "amazon_albums")
        items = dict(next(c for c in report["categories"] if c["key"] == "albums")["items"])
        self.assertEqual(items, {"(BIRTHDAY) 2007 - Elsie's 25th": "new album, 2 photos", "Trip": "new album, 1 photo"})

    def test_makes_one_album_per_folder(self):
        self.assertEqual(self.run_albums(), folder_sync.EXIT_OK, self.output)
        # signed in like every other run: a fresh session first, then cookies on every Drive call
        self.assertEqual(self.backend.exchanges, 1)
        drive = [h for url, h in self.backend.headers if "/drive/" in url]
        self.assertTrue(drive)
        self.assertTrue(all(any(k.lower() == "cookie" and v for k, v in h.items()) for h in drive))
        self.assertEqual(self.albums(), {"(BIRTHDAY) 2007 - Elsie's 25th": {self.p1, self.p2}, "Trip": {self.p3}})
        self.assertEqual(self.backend.uploads(), [])
        # again: nothing to do, no duplicates
        self.run_albums()
        self.assertEqual(len(self.albums()), 2)
        self.assertEqual([c["key"] for c in self.report()["categories"]], ["albums_ok"])

    def test_existing_album_only_gets_missing_photos(self):
        mine = self.backend.add_album("Trip")
        self.backend.album_children[mine] = {"other"}
        self.run_albums()
        trips = [n for n in self.backend.nodes.values() if n["kind"] == "VISUAL_COLLECTION" and n["name"] == "Trip"]
        self.assertEqual(len(trips), 1)
        self.assertEqual(self.backend.album_children[mine], {"other", self.p3})

    def test_new_photo_in_a_folder_is_added_next_time(self):
        self.run_albums()
        p5 = self.backend.add_remote("d.jpg", PHOTO + b"5", parent=self.trip)
        self.run_albums()
        self.assertEqual(self.albums()["Trip"], {self.p3, p5})

    def test_folder_names_shared_by_two_folders_make_one_album(self):
        other = self.backend.add_folder("Trip", parent=self.bday)
        p6 = self.backend.add_remote("e.jpg", PHOTO + b"6", parent=other)
        self.run_albums()
        self.assertEqual(self.albums()["Trip"], {self.p3, p6})

    def test_local_folder_untouched(self):
        self.put("mine.jpg", b"local")
        self.run_albums()
        self.assertEqual(sorted(p.name for p in self.src.iterdir()), ["mine.jpg"])
        self.assertEqual(self.backend.uploads(), [])


class TestFolderInfo(AlbumsCase):
    """`folder_sync.py folder-info NAME`: why a folder did or didn't get an album."""

    def info(self, name):
        env = {**self.env, "AP_TLD": "de"}
        with patch.dict(os.environ, env, clear=True), patch("folder_sync.urlopen", self.backend), \
                patch("sys.stdout", new_callable=io.StringIO) as out, patch("sys.stderr", new_callable=io.StringIO) as err:
            code = folder_sync.main(["folder-info", name])
        return code, out.getvalue() + err.getvalue()

    def test_counts_and_album_state(self):
        self.run_albums()
        code, text = self.info("(birthday) 2007 - elsie's 25th")  # case does not matter
        self.assertEqual(code, folder_sync.EXIT_OK, text)
        self.assertIn("Directly inside: 2 image", text)
        self.assertIn("listed in this folder: 2", text)
        self.assertIn("2 of this folder's 2 photos in it", text)

    def test_photos_only_in_subfolders(self):
        manny = self.backend.add_folder("(BIRTHDAY) 2023 - Manny's 18th")
        cam = self.backend.add_folder("Camera", parent=manny)
        self.backend.add_remote("m.jpg", PHOTO + b"m", parent=cam)
        code, text = self.info("(BIRTHDAY) 2023 - Manny's 18th")
        self.assertIn("Directly inside: 1 folder", text)
        self.assertIn("Subfolders (each gets its own album, named like the subfolder): Camera", text)
        self.assertIn("Photos counted (types: IMAGE): 0", text)

    def test_unknown_name_suggests_close_ones(self):
        code, text = self.info("Elsie 25th birthday party")
        self.assertEqual(code, folder_sync.EXIT_ERROR)
        self.assertIn("No folder named", text)
        code, text = self.info("Elsie 25th")
        self.assertIn("(BIRTHDAY) 2007 - Elsie's 25th", text)

    def test_complete_album_is_listed_in_the_summary(self):
        self.run_albums()
        self.run_albums()
        cats = {c["key"]: c for c in self.report()["categories"]}
        self.assertEqual(dict(cats["albums_ok"]["items"])["Trip"], "already has all 1 photo")
        self.assertNotIn("albums", cats)


class TestAmazonAlbumsApi(DashboardCase):
    def test_queues_a_run_with_the_flag(self):
        cookie = self.login()
        headers = {**cookie, "X-CSRF-Token": self.csrf_for(cookie), "Content-Type": "application/json"}
        code, _, body = self.request("POST", "/api/amazon-albums", headers, json.dumps({"dry_run": "true"}).encode())
        self.assertEqual(code, 202, body)
        self.assertEqual(json.loads(body), {"status": "queued", "dry_run": True})
        pending = self.scheduler.pending
        self.assertTrue(pending["amazon_albums"] and pending["dry_run"])
        self.assertEqual(self.request("POST", "/api/amazon-albums", headers, b"{}")[0], 409)
        self.assertEqual(self.request("POST", "/api/amazon-albums", cookie, b"{}")[0], 403)
