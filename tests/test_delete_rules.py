"""Per-mode deletion rules (0.9.1): one-way backup and two-way sync each keep their own
"deleted in the folder" and "deleted on Amazon" rules, switching modes is safe, and the
settings before 0.9.1 carry over unchanged."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402

BACKUP = {"TWO_WAY_SYNC": "false"}
TWO_WAY = {"TWO_WAY_SYNC": "true"}


class RulesCase(FolderTestCase):
    def setUp(self):
        super().setUp()
        for i in range(10):  # enough files that one deletion passes the deletion brake
            self.put(f"p{i}.jpg", f"photo {i}".encode())

    def sync(self, **env):
        code = self.run_sync(**env)
        self.assertIn(code, (folder_sync.EXIT_OK,), self.output)
        return code

    def conflicts(self):
        path = self.state_dir / "conflicts.json"
        return json.loads(path.read_text())["conflicts"] if path.exists() else []

    def kinds(self):
        return sorted((c["kind"], c["rel"]) for c in self.conflicts())


class TestBackupRules(RulesCase):
    def test_defaults_keep_local_ask_amazon(self):
        # new keys present (as the dashboard saves them) but left at their defaults
        env = {**BACKUP, "BACKUP_LOCAL_DELETE": "keep", "BACKUP_AMAZON_DELETE": "ask"}
        self.sync(**env)
        synced = self.state()["synced"]
        (self.src / "p0.jpg").unlink()
        self.backend.nodes[synced["p1.jpg"]]["status"] = "TRASH"
        del self.backend.nodes[synced["p2.jpg"]]
        self.sync(**env)
        self.assertEqual(self.backend.trashed, set())  # kept on Amazon
        self.assertEqual(self.kinds(), [("deleted_on_amazon", "p1.jpg")])  # trash: asked
        self.assertNotEqual(self.state()["synced"]["p2.jpg"], synced["p2.jpg"])  # gone: uploaded again

    def test_delete_and_reupload(self):
        env = {**BACKUP, "BACKUP_LOCAL_DELETE": "delete", "BACKUP_AMAZON_DELETE": "reupload"}
        self.sync(**env)
        synced = self.state()["synced"]
        (self.src / "p0.jpg").unlink()
        self.backend.nodes[synced["p1.jpg"]]["status"] = "TRASH"
        self.sync(**env)
        self.assertEqual(self.backend.trashed, {synced["p0.jpg"]})
        self.assertEqual(self.conflicts(), [])
        self.assertNotEqual(self.state()["synced"]["p1.jpg"], synced["p1.jpg"])  # trash: uploaded again too

    def test_ask_local_and_leave_amazon(self):
        env = {**BACKUP, "BACKUP_LOCAL_DELETE": "ask", "BACKUP_AMAZON_DELETE": "leave"}
        self.sync(**env)
        synced = self.state()["synced"]
        (self.src / "p0.jpg").unlink()
        self.backend.nodes[synced["p1.jpg"]]["status"] = "TRASH"
        uploads = len(self.backend.uploads())
        self.sync(**env)
        self.assertEqual(self.kinds(), [("deleted_locally", "p0.jpg")])
        self.assertEqual(self.backend.trashed, set())
        self.assertEqual(len(self.backend.uploads()), uploads)  # p1 left alone
        self.assertEqual(self.state()["synced"]["p1.jpg"], synced["p1.jpg"])

    def test_leave_needs_no_amazon_listing(self):
        env = {**BACKUP, "BACKUP_LOCAL_DELETE": "keep", "BACKUP_AMAZON_DELETE": "leave"}
        self.sync(**env)
        self.backend.calls.clear()
        self.sync(**env)
        self.assertFalse([u for m, u, _ in self.backend.calls if m == "GET" and "filters=" in u and "contentType" in u])

    def test_prune_is_ignored_unless_keep(self):
        env = {**BACKUP, "BACKUP_LOCAL_DELETE": "delete", "BACKUP_AMAZON_DELETE": "leave",
               "PRUNE_MODE": "max_count", "PRUNE_MAX_COUNT": "5"}
        self.sync(**env)
        self.assertIn("Clean-up (PRUNE_MODE=max_count) is not used", self.output)


class TestModesAreSeparate(RulesCase):
    def test_each_mode_uses_its_own_rules(self):
        env = {"BACKUP_LOCAL_DELETE": "delete", "BACKUP_AMAZON_DELETE": "leave",
               "TWO_WAY_LOCAL_DELETE": "keep", "TWO_WAY_AMAZON_DELETE": "leave"}
        self.sync(**TWO_WAY, **env)
        synced = self.state()["synced"]
        (self.src / "p0.jpg").unlink()
        self.sync(**TWO_WAY, **env)
        self.assertEqual(self.backend.trashed, set())  # two-way: keep
        self.backend.redirections.clear()
        self.sync(**TWO_WAY, **env)
        self.assertEqual(self.backend.redirections, [])  # kept on Amazon, not downloaded again
        self.assertFalse((self.src / "p0.jpg").exists())
        self.sync(**BACKUP, **env)
        self.assertEqual(self.backend.trashed, {synced["p0.jpg"]})  # one-way: delete


class TestSwitchingModes(RulesCase):
    ENV = {"BACKUP_LOCAL_DELETE": "keep", "BACKUP_AMAZON_DELETE": "ask",
           "TWO_WAY_LOCAL_DELETE": "ask", "TWO_WAY_AMAZON_DELETE": "ask"}

    def test_two_way_questions_after_switching_to_backup(self):
        self.sync(**TWO_WAY, **self.ENV)
        synced = self.state()["synced"]
        (self.src / "p0.jpg").unlink()
        self.backend.nodes[synced["p1.jpg"]]["status"] = "TRASH"
        self.sync(**TWO_WAY, **self.ENV)
        self.assertEqual(self.kinds(), [("deleted_locally", "p0.jpg"), ("deleted_on_amazon", "p1.jpg")])
        # one-way backup keeps local deletions: that question is settled by the setting, nothing deleted;
        # the Amazon one is asked in this mode too and stays
        self.sync(**BACKUP, **self.ENV)
        self.assertEqual(self.kinds(), [("deleted_on_amazon", "p1.jpg")])
        self.assertEqual(self.backend.trashed, set())
        self.assertIn("now follow the setting (keep them on Amazon)", self.output)
        # and back: the local deletion is asked about again
        self.sync(**TWO_WAY, **self.ENV)
        self.assertEqual(self.kinds(), [("deleted_locally", "p0.jpg"), ("deleted_on_amazon", "p1.jpg")])

    def test_switch_to_delete_and_reupload(self):
        self.sync(**TWO_WAY, **self.ENV)
        synced = self.state()["synced"]
        (self.src / "p0.jpg").unlink()
        self.backend.nodes[synced["p1.jpg"]]["status"] = "TRASH"
        self.sync(**TWO_WAY, **self.ENV)
        env = {**self.ENV, "BACKUP_LOCAL_DELETE": "delete", "BACKUP_AMAZON_DELETE": "reupload"}
        self.sync(**BACKUP, **env)
        self.assertEqual(self.conflicts(), [])
        self.assertEqual(self.backend.trashed, {synced["p0.jpg"]})
        self.assertNotEqual(self.state()["synced"]["p1.jpg"], synced["p1.jpg"])

    def test_switch_to_leave_keeps_the_open_question(self):
        self.sync(**TWO_WAY, **self.ENV)
        self.backend.nodes[self.state()["synced"]["p1.jpg"]]["status"] = "TRASH"
        self.sync(**TWO_WAY, **self.ENV)
        self.sync(**BACKUP, **{**self.ENV, "BACKUP_AMAZON_DELETE": "leave"})
        self.assertEqual(self.kinds(), [("deleted_on_amazon", "p1.jpg")])  # still yours to decide


class TestMigration(FolderTestCase):
    def test_legacy_rules(self):
        cases = [
            ({}, ("keep", "leave", "ask", "ask")),
            ({"SYNC_MODE": "mirror"}, ("delete", "leave", "ask", "ask")),
            ({"REUPLOAD_MISSING": "true"}, ("keep", "ask", "ask", "ask")),
            ({"SYNC_MODE": "mirror", "TWO_WAY_CONFLICTS": "folder"}, ("delete", "leave", "delete", "leave")),
            ({"TWO_WAY_CONFLICTS": "folder", "REUPLOAD_MISSING": "true"}, ("keep", "ask", "keep", "ask")),
        ]
        for old, expected in cases:
            with self.subTest(old=old):
                rules = folder_sync.legacy_delete_rules(old.get)
                self.assertEqual(tuple(rules[k] for k in folder_sync.DELETE_RULE_KEYS), expected)

    def test_saved_settings_from_0_9_0(self):
        (self.state_dir / "settings.json").write_text(json.dumps({"version": 1, "values": {
            "SYNC_MODE": "mirror", "TWO_WAY_CONFLICTS": "ask", "REUPLOAD_MISSING": "false", "DRY_RUN": "false"}}))
        values = folder_sync.load_settings(self.state_dir)
        self.assertEqual({k: values[k] for k in folder_sync.DELETE_RULE_KEYS},
                         {"BACKUP_LOCAL_DELETE": "delete", "BACKUP_AMAZON_DELETE": "leave",
                          "TWO_WAY_LOCAL_DELETE": "ask", "TWO_WAY_AMAZON_DELETE": "ask"})
        self.assertNotIn("SYNC_MODE", values)
        self.assertIsNone(folder_sync.migrate_settings({"BACKUP_LOCAL_DELETE": "keep"}))

    def test_container_variables_only(self):
        # no dashboard settings and only the old variables: they still decide
        self.put("a.jpg")
        self.put("b.jpg")
        self.assertEqual(self.run_sync(SYNC_MODE="mirror", MAX_DELETE_FRACTION="1"), folder_sync.EXIT_OK)
        node = self.state()["synced"]["a.jpg"]
        (self.src / "a.jpg").unlink()
        self.assertEqual(self.run_sync(SYNC_MODE="mirror", MAX_DELETE_FRACTION="1"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, {node})


class TestConflictFolders(FolderTestCase):
    def test_folder_counts_for_the_conflicts_tab(self):
        for rel in ("Trip/a.jpg", "Trip/b.jpg", "Trip/day2/c.jpg", "Home/d.jpg", "top.jpg"):
            self.put(rel)
        env = {"BACKUP_LOCAL_DELETE": "ask", "BACKUP_AMAZON_DELETE": "leave", "MAX_DELETE_FRACTION": "1"}
        self.run_sync(**env)
        for rel in ("Trip/a.jpg", "Trip/b.jpg"):  # the whole Trip folder (not its subfolder)
            (self.src / rel).unlink()
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        data = json.loads((self.state_dir / "conflicts.json").read_text())
        self.assertEqual(sorted(c["rel"] for c in data["conflicts"]), ["Trip/a.jpg", "Trip/b.jpg"])
        # every folder under a top-level folder with a conflict, with its tracked photos
        self.assertEqual(data["folders"], {"Trip": 2, "Trip/day2": 1})
