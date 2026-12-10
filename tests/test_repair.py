"""Re-upload missing: photos gone from Amazon are uploaded again, trashed ones are listed."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402


class RepairCase(FolderTestCase):
    def setUp(self):
        super().setUp()
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            self.put(f"Trip/{name}")
        self.assertEqual(self.run_sync(FOLDER_ALBUMS="top"), folder_sync.EXIT_OK, self.output)
        self.synced = self.state()["synced"]

    def purge(self, rel):
        node = self.synced[rel]
        del self.backend.nodes[node]
        for members in self.backend.album_children.values():
            members.discard(node)
        return node

    def trash(self, rel):
        node = self.synced[rel]
        self.backend.nodes[node]["status"] = "TRASH"
        self.backend.touch(node)
        return node

    def conflicts(self):
        path = self.state_dir / "conflicts.json"
        return json.loads(path.read_text())["conflicts"] if path.exists() else []

    def album_names(self, node):
        return {self.backend.nodes[a]["name"] for a, m in self.backend.album_children.items() if node in m}


class TestRepair(RepairCase):
    def test_off_by_default_nothing_happens(self):
        self.purge("Trip/a.jpg")
        self.trash("Trip/b.jpg")
        uploads = len(self.backend.uploads())
        self.assertEqual(self.run_sync(FOLDER_ALBUMS="top"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(len(self.backend.uploads()), uploads)
        self.assertEqual(self.conflicts(), [])

    def test_button_reuploads_gone_and_lists_trashed(self):
        gone = self.purge("Trip/a.jpg")
        trashed = self.trash("Trip/b.jpg")
        self.assertEqual(self.run_sync(FOLDER_ALBUMS="top", FORCE_REPAIR="true"), folder_sync.EXIT_OK, self.output)
        state = self.state()
        new = state["synced"]["Trip/a.jpg"]
        self.assertNotEqual(new, gone)
        self.assertEqual(self.backend.nodes[new]["status"], "AVAILABLE")
        self.assertIn("Trip", self.album_names(new))  # back in its folder album
        self.assertEqual(state["synced"]["Trip/b.jpg"], trashed)  # not uploaded: waits for a decision
        self.assertEqual([(c["kind"], c["rel"], c["amazon_status"]) for c in self.conflicts()],
                         [("deleted_on_amazon", "Trip/b.jpg", "TRASH")])
        summary = self.status()["summary"]
        self.assertEqual((summary["reuploaded_missing"], summary["trashed_on_amazon"]), (1, 1))
        self.assertEqual(summary["uploaded"], 1)

        # a normal run afterwards (one-way, button not pressed) keeps the trash finding listed
        self.assertEqual(self.run_sync(FOLDER_ALBUMS="top"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(len(self.conflicts()), 1)

    def test_album_removal_alone_is_left_alone(self):
        node = self.synced["Trip/c.jpg"]
        for members in self.backend.album_children.values():
            members.discard(node)
        uploads = len(self.backend.uploads())
        self.run_sync(FOLDER_ALBUMS="top", FORCE_REPAIR="true")
        self.assertEqual(len(self.backend.uploads()), uploads)
        self.assertEqual(self.album_names(node), set())
        self.assertEqual(self.conflicts(), [])

    def test_decisions_for_trashed(self):
        self.trash("Trip/a.jpg")
        self.trash("Trip/b.jpg")
        self.run_sync(FOLDER_ALBUMS="top", FORCE_REPAIR="true")
        by_rel = {c["rel"]: c["id"] for c in self.conflicts()}
        (self.state_dir / "conflict_decisions.json").write_text(json.dumps(
            {"version": 1, "decisions": {by_rel["Trip/a.jpg"]: "upload_again",
                                         by_rel["Trip/b.jpg"]: "delete_locally"}}))
        self.assertEqual(self.run_sync(FOLDER_ALBUMS="top"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.nodes[self.state()["synced"]["Trip/a.jpg"]]["status"], "AVAILABLE")
        self.assertFalse((self.src / "Trip/b.jpg").exists())
        self.assertTrue((self.src / ".folder-amazon-sync-trash/Trip/b.jpg").exists())
        self.assertNotIn("Trip/b.jpg", self.state()["synced"])
        self.assertEqual(self.conflicts(), [])

    def test_trash_emptied_later_becomes_a_reupload(self):
        self.trash("Trip/a.jpg")
        self.run_sync(FOLDER_ALBUMS="top", FORCE_REPAIR="true")
        self.assertEqual(len(self.conflicts()), 1)
        self.purge("Trip/a.jpg")
        self.run_sync(FOLDER_ALBUMS="top", FORCE_REPAIR="true")
        self.assertEqual(self.conflicts(), [])
        self.assertEqual(self.backend.nodes[self.state()["synced"]["Trip/a.jpg"]]["status"], "AVAILABLE")

    def test_restored_from_trash_clears_the_finding(self):
        node = self.trash("Trip/a.jpg")
        self.run_sync(FOLDER_ALBUMS="top", FORCE_REPAIR="true")
        self.backend.nodes[node]["status"] = "AVAILABLE"
        self.backend.touch(node)
        self.run_sync(FOLDER_ALBUMS="top", FORCE_REPAIR="true")
        self.assertEqual(self.conflicts(), [])
        self.assertEqual(self.state()["synced"]["Trip/a.jpg"], node)

    def test_deleted_in_folder_too_is_forgotten(self):
        self.trash("Trip/a.jpg")
        self.run_sync(FOLDER_ALBUMS="top", FORCE_REPAIR="true")
        (self.src / "Trip/a.jpg").unlink()
        self.run_sync(FOLDER_ALBUMS="top")
        self.assertEqual(self.conflicts(), [])
        self.assertNotIn("Trip/a.jpg", self.state()["synced"])

    def test_setting_runs_it_every_time(self):
        gone = self.purge("Trip/a.jpg")
        self.run_sync(FOLDER_ALBUMS="top", REUPLOAD_MISSING="true")
        self.assertNotEqual(self.state()["synced"]["Trip/a.jpg"], gone)

    def test_dry_run_changes_nothing(self):
        gone = self.purge("Trip/a.jpg")
        self.trash("Trip/b.jpg")
        uploads = len(self.backend.uploads())
        self.run_sync(FOLDER_ALBUMS="top", FORCE_REPAIR="true", DRY_RUN="true")
        self.assertIn("Would upload Trip/a.jpg again", self.output)
        self.assertEqual(len(self.backend.uploads()), uploads)
        self.assertEqual(self.state()["synced"]["Trip/a.jpg"], gone)
        self.assertEqual(self.conflicts(), [])

    def test_ask_mode_gone_conflict_becomes_reupload(self):
        env = {"FOLDER_ALBUMS": "top", "TWO_WAY_SYNC": "true", "TWO_WAY_CONFLICTS": "ask",
               "AMAZON_FULL_RESCAN_DAYS": "0"}  # purged photos only show up in full reads
        self.run_sync(**env)
        self.purge("Trip/a.jpg")
        self.trash("Trip/b.jpg")
        self.run_sync(**env)
        self.assertEqual(sorted(c["rel"] for c in self.conflicts()), ["Trip/a.jpg", "Trip/b.jpg"])
        self.run_sync(**env, FORCE_REPAIR="true")
        self.assertEqual([c["rel"] for c in self.conflicts()], ["Trip/b.jpg"])
        self.assertEqual(self.backend.nodes[self.state()["synced"]["Trip/a.jpg"]]["status"], "AVAILABLE")

    def test_button_reads_the_whole_library(self):
        self.run_sync(FOLDER_ALBUMS="top", TWO_WAY_SYNC="true")  # builds the index
        gone = self.purge("Trip/a.jpg")  # purged: never shows up as a change
        self.run_sync(FOLDER_ALBUMS="top", TWO_WAY_SYNC="true", REUPLOAD_MISSING="true")
        self.assertEqual(self.state()["synced"]["Trip/a.jpg"], gone)  # the index still has it
        self.run_sync(FOLDER_ALBUMS="top", TWO_WAY_SYNC="true", FORCE_REPAIR="true")
        self.assertIn("Re-upload missing was asked for on the dashboard", self.output)
        self.assertNotEqual(self.state()["synced"]["Trip/a.jpg"], gone)
