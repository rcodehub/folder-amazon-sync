"""The Amazon library index: full read, "changed since" reads, full re-reads, album cache."""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402

PHONE = b"\xff\xd8phone" * 40
OTHER = b"\xff\xd8other" * 40


class IndexCase(FolderTestCase):
    def setUp(self):
        super().setUp()
        self.env.update({"TWO_WAY_SYNC": "true", "TWO_WAY_CONFLICTS": "folder"})
        self.put("local.jpg")

    def filters(self):
        out = []
        for method, url, _ in self.backend.calls:
            if method == "GET" and "/nodes?" in url and "filters=" in url:
                out.append(parse_qs(urlsplit(url).query)["filters"][0])
        return out

    def listing_filters(self):
        return [f for f in self.filters() if "contentType" in f and "status:(TRASH*)" not in f]

    def index(self):
        return json.loads((self.state_dir / "amazon_index.json").read_text())

    def info(self):
        return json.loads((self.state_dir / "amazon_index_info.json").read_text())

    def run_and_reset(self, **env):
        self.backend.calls.clear()
        return self.run_sync(**env)


class TestIndex(IndexCase):
    def test_first_full_then_changes_only(self):
        first = self.backend.add_remote("IMG_1.jpg", PHONE)
        self.assertEqual(self.run_and_reset(), folder_sync.EXIT_OK, self.output)
        self.assertIn("Reading the whole Amazon Photos library (first read)", self.output)
        self.assertNotIn("modifiedDate", " ".join(self.listing_filters()))
        self.assertIn(first, self.index()["nodes"])
        self.assertEqual(self.info()["last_mode"], "full")
        self.assertEqual(oct((self.state_dir / "amazon_index.json").stat().st_mode & 0o777), "0o600")

        second = self.backend.add_remote("IMG_2.jpg", OTHER)
        self.assertEqual(self.run_and_reset(), folder_sync.EXIT_OK, self.output)
        listing = self.listing_filters()
        self.assertTrue(listing and all("modifiedDate:[" in f for f in listing), listing)
        self.assertTrue((self.src / "IMG_2.jpg").exists())  # the new phone photo came down
        self.assertIn(second, self.index()["nodes"])
        self.assertEqual(self.info()["last_mode"], "changes")

    def test_unchanged_items_are_not_asked_for_again(self):
        old = self.backend.add_remote("IMG_1.jpg", PHONE)
        self.run_and_reset()
        # everything already known is older than the "changed since" point
        for node in self.backend.nodes.values():
            node["modifiedDate"] = "2020-01-01T00:00:00.000Z"
        self.run_and_reset()
        self.assertIn("0 changed since", self.output)
        self.assertIn(old, self.index()["nodes"])  # still remembered

    def test_trashed_on_amazon_leaves_the_index(self):
        other = self.backend.add_remote("IMG_1.jpg", PHONE)
        self.run_and_reset()
        self.backend.nodes[other]["status"] = "TRASH"
        self.backend.touch(other)
        self.run_and_reset()
        self.assertNotIn(other, self.index()["nodes"])
        self.assertIn("1 removed since the last read", self.output)

    def test_trashed_without_showing_up_as_changed_is_not_downloaded(self):
        """Trashing doesn't always change a photo's modifiedDate, so "changed since" misses it; a
        two-way sync must not download the photo from the Amazon trash."""
        self.run_and_reset()
        gone = self.backend.add_remote("IMG_5.jpg", PHONE)
        for node in self.backend.nodes.values():
            node["modifiedDate"] = "2020-01-01T00:00:00.000Z"
        self.backend.nodes[gone]["status"] = "TRASH"  # no touch(): nothing "changed"
        index = self.index()
        index["nodes"][gone] = {"id": gone, "name": "IMG_5.jpg", "kind": "FILE", "status": "AVAILABLE",
                                "parents": ["root"], "contentProperties": {"md5": "x", "size": 1, "contentType": "image/jpeg"}}
        (self.state_dir / "amazon_index.json").write_text(json.dumps(index))
        self.assertEqual(self.run_and_reset(), folder_sync.EXIT_OK, self.output)
        self.assertFalse((self.src / "IMG_5.jpg").exists())
        self.assertIn("1 photo(s) are in the Amazon trash and are left out", self.output)
        self.assertNotIn(gone, self.index()["nodes"])
        self.run_and_reset()  # the trash is only read again when its size changes
        self.assertEqual(len([f for f in self.filters() if "TRASH" in f]), 1)  # just the count

    def test_full_read_after_the_set_days(self):
        self.run_and_reset()
        index = self.index()
        index["full_at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")
        (self.state_dir / "amazon_index.json").write_text(json.dumps(index))
        self.run_and_reset()
        self.assertIn("7 day(s) since the last full read", self.output)
        self.run_and_reset(AMAZON_FULL_RESCAN_DAYS="0")
        self.assertIn("set to read everything every run", self.output)

    def test_rescan_flag_from_the_dashboard(self):
        self.run_and_reset()
        (self.state_dir / "amazon_rescan").write_text("")
        self.run_and_reset()
        self.assertIn("asked for on the dashboard", self.output)
        self.assertFalse((self.state_dir / "amazon_rescan").exists())
        self.run_and_reset()
        self.assertEqual(self.info()["last_mode"], "changes")

    def test_upload_types_change_reads_everything(self):
        self.run_and_reset()
        self.run_and_reset(SYNC_TYPES="IMAGE,VIDEO")
        self.assertIn("What to upload changed", self.output)

    def test_amazon_without_changed_since(self):
        self.run_and_reset()
        self.backend.no_changes_filter = True
        late = self.backend.add_remote("IMG_9.jpg", PHONE)
        self.assertEqual(self.run_and_reset(), folder_sync.EXIT_OK, self.output)
        self.assertIn("reading the whole library", self.output)
        self.assertTrue((self.src / "IMG_9.jpg").exists())
        self.assertIn(late, self.index()["nodes"])
        self.assertFalse(self.info()["incremental"])
        self.run_and_reset()  # does not ask again
        self.assertNotIn("modifiedDate", " ".join(self.filters()))
        self.assertIn("does not answer", self.output)

    def test_unchanged_albums_are_not_read_again(self):
        album = self.backend.add_album("Beach")
        other = self.backend.add_album("Snow")
        self.backend.add_remote("IMG_1.jpg", PHONE, albums=[album])
        self.run_and_reset()
        children_calls = lambda: [u for m, u, _ in self.backend.calls if m == "GET" and u.split("?")[0].endswith("/children")]  # noqa: E731
        self.run_and_reset()
        self.assertEqual(children_calls(), [])  # nothing changed: both albums from the index
        self.backend.add_remote("IMG_2.jpg", OTHER, albums=[other])  # changes the Snow album
        self.run_and_reset()
        calls = children_calls()
        self.assertEqual(len(calls), 1)
        self.assertIn(other, calls[0])
        self.assertTrue((self.src / "Snow" / "IMG_2.jpg").exists())


class TestIndexWithConflicts(IndexCase):
    def test_deleted_on_amazon_is_seen_through_the_index(self):
        self.env["TWO_WAY_CONFLICTS"] = "ask"
        self.run_and_reset()
        node = self.state()["synced"]["local.jpg"]
        self.backend.nodes[node]["status"] = "TRASH"
        self.backend.touch(node)
        self.run_and_reset()
        conflicts = json.loads((self.state_dir / "conflicts.json").read_text())["conflicts"]
        self.assertEqual([(c["kind"], c["rel"]) for c in conflicts], [("deleted_on_amazon", "local.jpg")])
