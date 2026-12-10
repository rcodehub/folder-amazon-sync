"""Two-way sync conflicts: photos deleted on only one side (TWO_WAY_CONFLICTS=ask)."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402

DATA = b"conflict test photo"


class ConflictCase(FolderTestCase):
    def setUp(self):
        super().setUp()
        self.env["TWO_WAY_SYNC"] = "true"

    def sync(self, **env):
        return self.run_sync(**env)

    def conflicts(self):
        data = json.loads((self.state_dir / "conflicts.json").read_text())
        self.assertEqual(data["version"], 1)
        return data["conflicts"]

    def decide(self, **decisions):
        (self.state_dir / "conflict_decisions.json").write_text(json.dumps({"version": 1, "decisions": decisions}))

    def decisions(self):
        return json.loads((self.state_dir / "conflict_decisions.json").read_text())["decisions"]

    def cid(self, kind, rel):
        node = self.state()["synced"][rel]
        return folder_sync._cid(kind, rel, node)

    def deleted_locally(self, rel="a.jpg", **env):
        """Sync a.jpg and b.jpg, delete a.jpg locally, sync again: a conflict."""
        self.put(rel, DATA)
        self.put("b.jpg", b"keep me")
        self.sync(**env)
        (self.src / rel).unlink()
        self.assertEqual(self.sync(**env), folder_sync.EXIT_OK, self.output)
        return self.cid("deleted_locally", rel)

    def deleted_on_amazon(self, rel="a.jpg", gone=False):
        self.put(rel, DATA)
        self.put("b.jpg", b"keep me")
        self.sync()
        node = self.state()["synced"][rel]
        if gone:
            del self.backend.nodes[node]
        else:
            self.backend.nodes[node]["status"] = "TRASH"
        self.backend.calls.clear()
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        return self.cid("deleted_on_amazon", rel)


class TestDetection(ConflictCase):
    def test_deleted_locally_accumulate(self):
        cid = self.deleted_locally()
        [c] = self.conflicts()
        self.assertEqual((c["id"], c["kind"], c["rel"], c["name"], c["amazon_status"], c["last_error"]),
                         (cid, "deleted_locally", "a.jpg", "a.jpg", "AVAILABLE", None))
        self.assertEqual(c["node"], self.state()["synced"]["a.jpg"])
        self.assertEqual(c["size"], len(DATA))
        self.assertTrue(c["taken"] and c["detected_at"])
        self.assertEqual(oct(os.stat(self.state_dir / "conflicts.json").st_mode & 0o777), "0o600")
        self.assertIn("Conflict: a.jpg was deleted locally but is still on Amazon — decide on the Conflicts tab",
                      self.output)
        summary = self.status()["summary"]
        self.assertEqual((summary["conflicts"], summary["conflicts_resolved"]), (1, 0))
        self.assertIn("Conflicts: 1", self.output)
        self.assertIn(cid, self.state()["conflicts"])

    def test_deleted_locally_mirror_is_not_trashed(self):
        self.deleted_locally(SYNC_MODE="mirror")
        self.assertEqual(self.backend.trashed, set())
        self.assertIn("a.jpg", self.state()["synced"])
        self.assertEqual(len(self.conflicts()), 1)

    def test_run_continues_and_conflict_is_left_alone(self):
        self.deleted_locally(SYNC_MODE="mirror", FOLDER_ALBUMS="top")
        self.put("new.jpg", b"brand new")
        self.backend.add_remote("phone.jpg", b"phone")
        first_detected = self.conflicts()[0]["detected_at"]
        self.backend.calls.clear()
        self.assertEqual(self.sync(SYNC_MODE="mirror", FOLDER_ALBUMS="top"), folder_sync.EXIT_OK, self.output)
        self.assertIn("new.jpg", self.state()["synced"])
        self.assertTrue((self.src / "phone.jpg").is_file())  # downloads go on
        self.assertEqual(self.backend.trashed, set())
        [c] = self.conflicts()
        self.assertEqual(c["detected_at"], first_detected)  # not a new conflict
        self.assertEqual(len(self.backend.uploads()), 1)

    def test_deleted_locally_conflict_node_is_not_downloaded(self):
        self.deleted_locally()
        self.backend.redirections.clear()
        self.sync()
        self.assertEqual(self.backend.redirections, [])
        self.assertFalse((self.src / "a.jpg").exists())

    def test_gone_on_both_sides_is_just_forgotten(self):
        self.put("a.jpg", DATA)
        self.put("b.jpg", b"b")
        self.sync()
        node = self.state()["synced"]["a.jpg"]
        (self.src / "a.jpg").unlink()
        self.backend.nodes[node]["status"] = "TRASH"
        self.assertEqual(self.sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertNotIn("a.jpg", self.state()["synced"])
        self.assertEqual(self.conflicts(), [])

    def test_deleted_on_amazon_trash_and_gone(self):
        self.deleted_on_amazon()
        [c] = self.conflicts()
        self.assertEqual((c["kind"], c["rel"], c["amazon_status"]), ("deleted_on_amazon", "a.jpg", "TRASH"))
        self.assertEqual(self.backend.uploads(), [])  # not uploaded again
        self.assertTrue((self.src / "a.jpg").is_file())
        self.assertIn("Conflict: a.jpg was deleted on Amazon", self.output)

    def test_deleted_on_amazon_gone(self):
        self.deleted_on_amazon(gone=True)
        self.assertEqual(self.conflicts()[0]["amazon_status"], "GONE")

    def test_deleted_on_amazon_mirror_mode(self):
        self.put("a.jpg", DATA)
        self.put("b.jpg", b"b")
        self.sync(SYNC_MODE="mirror")
        self.backend.nodes[self.state()["synced"]["a.jpg"]]["status"] = "TRASH"
        self.backend.calls.clear()
        self.sync(SYNC_MODE="mirror")
        self.assertEqual(self.backend.uploads(), [])
        self.assertEqual(self.conflicts()[0]["kind"], "deleted_on_amazon")

    def test_changed_file_with_conflict_is_not_uploaded(self):
        self.deleted_on_amazon()
        self.put("a.jpg", b"edited after the conflict")
        self.sync()
        self.assertEqual(self.backend.uploads(), [])

    def test_folder_mode_and_two_way_off_keep_old_behaviour(self):
        for env in ({"TWO_WAY_CONFLICTS": "folder"}, {"TWO_WAY_SYNC": "false"}):
            with self.subTest(env=env):
                self.setUp()
                self.put("a.jpg", DATA)
                self.put("b.jpg", b"b")
                self.sync(SYNC_MODE="mirror", **env)
                node = self.state()["synced"]["a.jpg"]
                (self.src / "a.jpg").unlink()
                self.sync(SYNC_MODE="mirror", **env)
                self.assertEqual(self.backend.trashed, {node})  # the folder wins: mirrored as before
                self.assertEqual(self.conflicts(), [])
                self.assertEqual(self.state()["conflicts"], {})
                # trashed on Amazon with the file still here: nothing happens, no conflict
                self.backend.nodes[self.state()["synced"]["b.jpg"]]["status"] = "TRASH"
                self.backend.calls.clear()
                self.sync(SYNC_MODE="mirror", **env)
                self.assertEqual(self.conflicts(), [])
                self.assertEqual(self.backend.uploads(), [])

    def test_invalid_setting(self):
        self.assertEqual(self.sync(TWO_WAY_CONFLICTS="maybe"), folder_sync.EXIT_ERROR)

    def test_incomplete_scan_creates_none(self):
        self.put("a.jpg", DATA)
        self.put("b.jpg", b"b")
        self.sync()
        (self.src / "a.jpg").unlink()
        self.backend.nodes[self.state()["synced"]["b.jpg"]]["status"] = "TRASH"
        real = folder_sync.scan_source

        def incomplete():
            scan = real()
            scan.complete = False
            return scan

        with patch("folder_sync.scan_source", incomplete):
            self.sync(SYNC_MODE="mirror")
        self.assertEqual(self.conflicts(), [])
        self.assertEqual(self.backend.trashed, set())  # nothing was deleted on Amazon

    def test_empty_folder_case_creates_none(self):
        self.put("a.jpg", DATA)
        self.sync()
        (self.src / "a.jpg").unlink()
        self.sync(SYNC_MODE="mirror")
        self.assertEqual(self.conflicts(), [])
        self.assertIn("a.jpg", self.state()["synced"])

    def test_confirmations_are_capped(self):
        self.put("a.jpg", b"1")
        self.put("b.jpg", b"2")
        self.put("c.jpg", b"3")
        self.sync()
        for node in self.state()["synced"].values():
            self.backend.nodes[node]["status"] = "TRASH"
        with patch("folder_sync.CONFLICT_CONFIRM_CAP", 1):
            self.sync()
        self.assertEqual(len(self.conflicts()), 1)
        self.assertIn("more than 1 Amazon lookups", self.output)
        self.sync()
        self.assertEqual(len(self.conflicts()), 3)

    def test_listing_failure_skips_amazon_side_detection(self):
        self.put("a.jpg", DATA)
        self.sync()
        self.backend.nodes[self.state()["synced"]["a.jpg"]]["status"] = "TRASH"
        self.backend.fail_next = [(lambda m, u: "contentType" in u, 400, None)] * 5
        self.sync()
        self.assertEqual(self.conflicts(), [])
        self.assertIn("skipped", self.output)

    def test_gone_nodes_in_album_updates_become_conflicts(self):
        self.put("a.jpg", DATA)
        self.put("gone.jpg", b"x")
        self.sync()
        state = folder_sync._empty_state()
        state["synced"] = {"a.jpg": "n1", "gone.jpg": "n2", "x#replaced-1": "n3"}
        state["files"] = {"a.jpg": {"size": 3, "mtime_ns": 1, "md5": "m"}}
        (self.src / "gone.jpg").unlink()
        with patch("folder_sync.CONFLICTS_ASK", True), patch("folder_sync.STATE_DIR", self.state_dir), \
                patch("folder_sync.SOURCE_DIR", self.src):
            folder_sync._forget_gone_nodes(state, {"n1", "n2", "n3"})
        self.assertEqual([c["kind"] + c["rel"] + c["amazon_status"] for c in state["conflicts"].values()],
                         ["deleted_on_amazona.jpgGONE"])
        self.assertEqual(state["synced"], {"a.jpg": "n1"})
        with patch("folder_sync.CONFLICTS_ASK", False):
            folder_sync._forget_gone_nodes(state, {"n1"})
        self.assertEqual(state["synced"], {})


class TestSelfResolving(ConflictCase):
    def test_file_comes_back(self):
        self.deleted_locally()
        self.put("a.jpg", DATA)
        self.backend.calls.clear()
        self.sync()
        self.assertEqual(self.conflicts(), [])
        self.assertEqual(self.state()["conflicts"], {})
        self.assertEqual(self.backend.uploads(), [])

    def test_node_comes_back_on_amazon(self):
        self.deleted_on_amazon()
        self.backend.nodes[self.state()["synced"]["a.jpg"]]["status"] = "AVAILABLE"
        self.sync()
        self.assertEqual(self.conflicts(), [])

    def test_gone_on_both_sides_later(self):
        self.deleted_on_amazon()
        (self.src / "a.jpg").unlink()
        self.sync()
        self.assertEqual(self.conflicts(), [])
        self.assertNotIn("a.jpg", self.state()["synced"])

    def test_deleted_locally_node_trashed_meanwhile(self):
        self.deleted_locally()
        self.backend.nodes[self.state()["synced"]["a.jpg"]]["status"] = "TRASH"
        self.sync()
        self.assertEqual(self.conflicts(), [])
        self.assertNotIn("a.jpg", self.state()["synced"])


class TestDecisions(ConflictCase):
    def test_delete_on_amazon(self):
        cid = self.deleted_locally(SYNC_MODE="mirror")
        node = self.state()["synced"]["a.jpg"]
        self.decide(**{cid: "delete_on_amazon"})
        self.assertEqual(self.sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, {node})
        state = self.state()
        self.assertNotIn("a.jpg", state["synced"])
        self.assertIn(node, state["remote_known"])
        self.assertEqual(self.conflicts(), [])
        self.assertEqual(self.decisions(), {})
        summary = self.status()["summary"]
        self.assertEqual((summary["conflicts"], summary["conflicts_resolved"]), (0, 1))
        self.assertIn("Conflicts resolved: 1", self.output)
        self.backend.nodes[node]["status"] = "AVAILABLE"
        self.backend.redirections.clear()
        self.sync()
        self.assertFalse((self.src / "a.jpg").exists())
        self.assertEqual(self.backend.redirections, [])

    def test_restore_locally(self):
        cid = self.deleted_locally()
        node = self.state()["synced"]["a.jpg"]
        self.decide(**{cid: "restore_locally"})
        old_umask = os.umask(0o077)
        try:
            self.assertEqual(self.sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        finally:
            os.umask(old_umask)
        self.assertEqual((self.src / "a.jpg").read_bytes(), DATA)
        self.assertEqual(os.stat(self.src / "a.jpg").st_mode & 0o777, 0o664)
        self.assertEqual(self.state()["synced"]["a.jpg"], node)
        self.assertEqual(self.conflicts(), [])
        self.assertEqual(self.backend.trashed, set())  # not mistaken for a deletion in this run
        self.assertEqual(self.decisions(), {})
        self.assertEqual(len(self.backend.uploads()), 2)  # only the two from the first run

    def test_restore_uses_collision_suffix_when_rel_is_taken(self):
        cid = self.deleted_locally()
        node = self.state()["synced"]["a.jpg"]
        self.put("a.jpg", b"a different photo with the same name")
        self.decide(**{cid: "restore_locally"})
        self.sync()
        suffix = f"a (amazon {node[:8]}).jpg"
        self.assertEqual((self.src / suffix).read_bytes(), DATA)
        self.assertEqual((self.src / "a.jpg").read_bytes(), b"a different photo with the same name")
        self.assertEqual(self.state()["synced"][suffix], node)
        self.assertEqual(self.conflicts(), [])

    def test_keep_on_amazon_only(self):
        cid = self.deleted_locally()
        node = self.state()["synced"]["a.jpg"]
        self.decide(**{cid: "keep_on_amazon_only"})
        self.sync(SYNC_MODE="mirror")
        state = self.state()
        self.assertNotIn("a.jpg", state["synced"])
        self.assertIn(node, state["remote_known"])
        self.assertEqual(self.backend.trashed, set())
        self.assertEqual(self.backend.nodes[node]["status"], "AVAILABLE")
        self.assertEqual(self.conflicts(), [])
        self.backend.redirections.clear()
        self.sync(SYNC_MODE="mirror")
        self.assertEqual(self.backend.redirections, [])
        self.assertFalse((self.src / "a.jpg").exists())

    def test_upload_again(self):
        cid = self.deleted_on_amazon()
        old = self.state()["synced"]["a.jpg"]
        self.decide(**{cid: "upload_again"})
        self.backend.calls.clear()
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual(len(self.backend.uploads()), 1)
        new = self.state()["synced"]["a.jpg"]
        self.assertNotEqual(new, old)
        self.assertEqual(self.backend.content[new], DATA)
        self.assertEqual(self.conflicts(), [])

    def test_delete_locally_moves_to_hidden_trash_and_never_overwrites(self):
        cid = self.deleted_on_amazon()
        self.decide(**{cid: "delete_locally"})
        self.backend.calls.clear()
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        trash = self.src / ".folder-amazon-sync-trash"
        self.assertEqual((trash / "a.jpg").read_bytes(), DATA)
        self.assertFalse((self.src / "a.jpg").exists())
        self.assertEqual(os.stat(trash).st_mode & 0o777, 0o775)
        self.assertNotIn("a.jpg", self.state()["synced"])
        self.assertEqual(self.backend.uploads(), [])  # the scanner ignores the hidden folder
        self.assertEqual(self.conflicts(), [])
        # a second photo with the same name: the first one is never overwritten
        self.put("a.jpg", b"second a")
        self.sync()
        node = self.state()["synced"]["a.jpg"]
        self.backend.nodes[node]["status"] = "TRASH"
        self.sync()
        self.decide(**{self.cid("deleted_on_amazon", "a.jpg"): "delete_locally"})
        self.sync()
        self.assertEqual((trash / "a.jpg").read_bytes(), DATA)
        self.assertEqual((trash / "a (2).jpg").read_bytes(), b"second a")

    def test_delete_locally_in_subfolder(self):
        self.put("Trip/a.jpg", DATA)
        self.put("b.jpg", b"b")
        self.sync()
        self.backend.nodes[self.state()["synced"]["Trip/a.jpg"]]["status"] = "TRASH"
        self.sync()
        self.decide(**{self.cid("deleted_on_amazon", "Trip/a.jpg"): "delete_locally"})
        self.sync()
        self.assertTrue((self.src / ".folder-amazon-sync-trash" / "Trip" / "a.jpg").is_file())

    def test_delete_locally_refuses_a_changed_file(self):
        cid = self.deleted_on_amazon()
        self.put("a.jpg", b"edited")
        self.decide(**{cid: "delete_locally"})
        self.assertEqual(self.sync(), folder_sync.EXIT_ERROR, self.output)
        self.assertEqual((self.src / "a.jpg").read_bytes(), b"edited")
        self.assertIn("changed after it was synced", self.conflicts()[0]["last_error"])
        self.assertEqual(list(self.decisions()), [cid])  # kept

    def test_keep_locally_only(self):
        cid = self.deleted_on_amazon()
        self.decide(**{cid: "keep_locally_only"})
        self.backend.calls.clear()
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        state = self.state()
        self.assertEqual(state["local_only"], ["a.jpg"])
        self.assertNotIn("a.jpg", state["synced"])
        self.assertEqual(self.backend.uploads(), [])
        self.assertEqual(self.conflicts(), [])
        self.sync()
        self.assertEqual(self.backend.uploads(), [])  # never uploaded, no new conflict
        self.assertEqual(self.conflicts(), [])
        (self.src / "a.jpg").unlink()
        self.sync()
        self.assertEqual(self.state()["local_only"], [])

    def test_dry_run_applies_nothing(self):
        cid = self.deleted_locally(SYNC_MODE="mirror")
        self.decide(**{cid: "delete_on_amazon"})
        before = self.state()
        self.assertEqual(self.sync(SYNC_MODE="mirror", FORCE_DRY_RUN="true"), folder_sync.EXIT_OK, self.output)
        self.assertIn("[dry-run] Would apply 'delete_on_amazon' to a.jpg", self.output)
        self.assertEqual(self.backend.trashed, set())
        self.assertEqual(self.state(), before)
        self.assertEqual(self.decisions(), {cid: "delete_on_amazon"})
        self.assertEqual(len(self.conflicts()), 1)

    def test_unknown_and_unfitting_decisions_are_dropped(self):
        cid = self.deleted_locally()
        self.decide(**{cid: "upload_again", "0123456789abcdef": "delete_on_amazon"})
        self.sync()
        self.assertEqual(self.decisions(), {})
        self.assertIn("does not fit", self.output)
        self.assertIn("no longer exists", self.output)
        self.assertEqual(len(self.conflicts()), 1)  # still undecided

    def test_decision_for_resolved_conflict_is_dropped(self):
        cid = self.deleted_locally()
        self.put("a.jpg", DATA)
        self.sync()
        self.decide(**{cid: "delete_on_amazon"})
        self.sync()
        self.assertEqual(self.decisions(), {})
        self.assertEqual(self.backend.trashed, set())

    def test_failed_decision_is_kept_with_error(self):
        cid = self.deleted_locally()
        self.decide(**{cid: "restore_locally"})
        node = self.state()["synced"]["a.jpg"]
        del self.backend.nodes[node]
        self.assertEqual(self.sync(FORCE_RESOLVE_ONLY="true"), folder_sync.EXIT_ERROR, self.output)
        self.assertEqual(list(self.decisions()), [cid])
        self.assertIn("no longer available", self.conflicts()[0]["last_error"])
        self.assertIn("a.jpg", self.state()["synced"])  # tracking untouched

    def test_decisions_in_download_only_run(self):
        cid = self.deleted_locally()
        self.decide(**{cid: "keep_on_amazon_only"})
        self.backend.add_remote("phone.jpg", b"p")
        self.backend.calls.clear()
        self.assertEqual(self.sync(FORCE_DOWNLOAD_ONLY="true"), folder_sync.EXIT_OK, self.output)
        self.assertTrue((self.src / "phone.jpg").is_file())
        self.assertEqual(self.conflicts(), [])
        self.assertEqual(self.decisions(), {})
        self.assertEqual(self.backend.uploads(), [])


class TestResolveOnly(ConflictCase):
    def test_only_decisions_are_applied(self):
        cid = self.deleted_locally(SYNC_MODE="mirror")
        node = self.state()["synced"]["a.jpg"]
        self.put("new.jpg", b"new")
        self.backend.add_remote("phone.jpg", b"p")
        (self.src / "b.jpg").unlink()
        self.decide(**{cid: "delete_on_amazon"})
        self.backend.calls.clear()
        self.assertEqual(self.sync(SYNC_MODE="mirror", FORCE_RESOLVE_ONLY="true"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, {node})  # a.jpg only: b.jpg's deletion is not looked at
        self.assertEqual(self.backend.uploads(), [])
        self.assertFalse((self.src / "phone.jpg").exists())
        self.assertIn("b.jpg", self.state()["synced"])
        self.assertEqual(self.conflicts(), [])
        summary = self.status()["summary"]
        self.assertEqual((summary["uploaded"], summary["deleted"], summary["conflicts_resolved"]), (0, 0, 1))
        self.assertEqual(self.decisions(), {})

    def test_resolve_only_without_decisions_rewrites_conflicts_file(self):
        self.deleted_locally()
        (self.state_dir / "conflicts.json").unlink()
        self.assertEqual(self.sync(FORCE_RESOLVE_ONLY="true"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(len(self.conflicts()), 1)

    def test_resolve_only_needs_sign_in(self):
        self.device_file.unlink()
        self.assertEqual(self.sync(FORCE_RESOLVE_ONLY="true"), folder_sync.EXIT_AUTH)

    def test_decisions_from_a_new_scan_respect_restore_in_resolve_only(self):
        cid = self.deleted_locally()
        self.decide(**{cid: "restore_locally"})
        self.sync(FORCE_RESOLVE_ONLY="true")
        self.assertEqual((self.src / "a.jpg").read_bytes(), DATA)


if __name__ == "__main__":
    import unittest
    unittest.main()
