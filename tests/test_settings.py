"""Settings on the dashboard: settings.json, seeding, validation, live changes, appearance."""

import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
from test_dashboard import DashboardCase, wait_for  # noqa: E402
import dashboard  # noqa: E402
import folder_sync  # noqa: E402

WEBHOOK_32 = "w" * 40


def write_settings(state_dir, **values):
    (Path(state_dir) / "settings.json").write_text(json.dumps({"version": 1, "values": values}))


class TestSchema(DashboardCase):
    def test_same_keys_as_the_sync(self):
        self.assertEqual(set(dashboard.SETTINGS_BY_KEY), set(folder_sync.SETTING_KEYS))

    def test_every_setting_is_explained(self):
        for field in dashboard.SETTINGS_SCHEMA:
            self.assertTrue(field["label"] and field["help"], field["key"])
            value, problem = dashboard.validate_setting(field, field["default"])
            self.assertIsNone(problem, field["key"])


class TestSeeding(DashboardCase):
    def test_first_start_copies_container_variables(self):
        env = {"STATE_DIR": str(self.state), "SYNC_MODE": "mirror", "MAX_DELETE_COUNT": "75",
               "UPLOAD_WORKERS": "99"}  # out of range: ignored, default used
        self.assertTrue(dashboard.ensure_settings(env))
        values = json.loads((self.state / "settings.json").read_text())["values"]
        # the old SYNC_MODE variable becomes the per-mode rules (0.9.1)
        self.assertEqual((values["BACKUP_LOCAL_DELETE"], values["BACKUP_AMAZON_DELETE"],
                          values["TWO_WAY_LOCAL_DELETE"], values["TWO_WAY_AMAZON_DELETE"]),
                         ("delete", "leave", "ask", "ask"))
        self.assertNotIn("SYNC_MODE", values)
        self.assertEqual(values["MAX_DELETE_COUNT"], "75")
        self.assertEqual(values["UPLOAD_WORKERS"], "1")
        self.assertEqual(values["DRY_RUN"], "true")  # new install: starts with a dry run
        self.assertEqual(values["AP_TLD"], "de")  # from the existing Amazon sign-in
        self.assertEqual(oct((self.state / "settings.json").stat().st_mode & 0o777), "0o600")
        # never overwritten afterwards
        self.assertFalse(dashboard.ensure_settings({"STATE_DIR": str(self.state), "SYNC_MODE": "accumulate"}))
        self.assertEqual(json.loads((self.state / "settings.json").read_text())["values"]["BACKUP_LOCAL_DELETE"],
                         "delete")

    def test_new_install_defaults(self):
        dashboard.ensure_settings({"STATE_DIR": str(self.state)})
        values = json.loads((self.state / "settings.json").read_text())["values"]
        self.assertEqual({k: values[k] for k in dashboard.DELETE_RULE_KEYS},
                         {"BACKUP_LOCAL_DELETE": "keep", "BACKUP_AMAZON_DELETE": "ask",
                          "TWO_WAY_LOCAL_DELETE": "ask", "TWO_WAY_AMAZON_DELETE": "ask"})
        self.assertEqual(values["TWO_WAY_SYNC"], "false")

    def test_saved_settings_from_0_9_0_are_moved_over(self):
        write_settings(self.state, SYNC_MODE="mirror", TWO_WAY_CONFLICTS="folder", REUPLOAD_MISSING="true",
                       TWO_WAY_SYNC="true", MAX_DELETE_COUNT="9")
        self.assertFalse(dashboard.ensure_settings({"STATE_DIR": str(self.state)}))
        values = json.loads((self.state / "settings.json").read_text())["values"]
        self.assertEqual({k: values[k] for k in dashboard.DELETE_RULE_KEYS},
                         {"BACKUP_LOCAL_DELETE": "delete", "BACKUP_AMAZON_DELETE": "ask",
                          "TWO_WAY_LOCAL_DELETE": "delete", "TWO_WAY_AMAZON_DELETE": "ask"})
        self.assertEqual((values["TWO_WAY_SYNC"], values["MAX_DELETE_COUNT"]), ("true", "9"))
        for old in dashboard.LEGACY_DELETE_KEYS:
            self.assertNotIn(old, values)
        # the dashboard and the sync agree on the old rules
        for old in ({}, {"SYNC_MODE": "mirror"}, {"TWO_WAY_CONFLICTS": "folder"}, {"REUPLOAD_MISSING": "on"},
                    {"SYNC_MODE": "mirror", "TWO_WAY_CONFLICTS": "folder", "REUPLOAD_MISSING": "true"}):
            self.assertEqual(dashboard.legacy_delete_rules(old.get), folder_sync.legacy_delete_rules(old.get), old)

    def test_existing_install_keeps_its_dry_run(self):
        (self.state / "state.json").write_text("{}")
        dashboard.ensure_settings({"STATE_DIR": str(self.state)})
        self.assertEqual(json.loads((self.state / "settings.json").read_text())["values"]["DRY_RUN"], "false")


class SettingsCase(DashboardCase):
    extra_env = {"SYNC_MODE": "mirror"}

    def setUp(self):
        super().setUp()
        self.cookie = self.login()
        self.headers = {**self.cookie, "X-CSRF-Token": self.csrf_for(self.cookie),
                        "Origin": f"http://127.0.0.1:{self.port}"}

    def get_view(self):
        status, _, body = self.request("GET", "/api/settings", self.cookie)
        self.assertEqual(status, 200)
        return json.loads(body)

    def save(self, values, headers=None):
        status, _, body = self.request("POST", "/api/settings", headers or self.headers, {"values": values})
        return status, json.loads(body)

    def saved_file(self):
        return json.loads((self.state / "settings.json").read_text())["values"]


class TestSettingsApi(SettingsCase):
    def test_view_lists_sections_and_values(self):
        view = self.get_view()
        self.assertTrue(view["editable"])
        self.assertFalse(view["saved"])
        self.assertEqual(view["values"]["BACKUP_LOCAL_DELETE"], "delete")  # from SYNC_MODE=mirror
        self.assertEqual([s["id"] for s in view["sections"]][:3], ["mode", "backup", "two_way"])
        mode = view["sections"][0]["fields"][0]
        self.assertEqual((mode["key"], mode["display"], len(mode["option_help"])), ("TWO_WAY_SYNC", "cards", 2))
        self.assertNotIn("WEBHOOK_SECRET", view["values"])  # webhook: container variable only (0.9.2)
        keys = [f["key"] for s in view["sections"] for f in s["fields"]]
        self.assertEqual(sorted(keys), sorted(dashboard.SETTINGS_BY_KEY))

    def test_save_applies_without_restart(self):
        before = self.scheduler.next_run
        self.scheduler.scheduled_from = time.time()
        status, body = self.save({"SYNC_INTERVAL_HOURS": "12", "ALLOW_EMPTY_FOLDER": True})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["changed"], ["ALLOW_EMPTY_FOLDER", "SYNC_INTERVAL_HOURS"])
        self.assertIn("SYNC_INTERVAL_HOURS", body["now"])
        self.assertIn("ALLOW_EMPTY_FOLDER", body["next_run"])
        saved = self.saved_file()
        self.assertEqual((saved["SYNC_INTERVAL_HOURS"], saved["ALLOW_EMPTY_FOLDER"]), ("12", "true"))
        self.assertEqual(saved["BACKUP_LOCAL_DELETE"], "delete")  # carried over from the container variable
        self.assertEqual(self.app.config.interval_hours, 12)
        self.assertGreater(self.scheduler.next_run, before)
        self.assertAlmostEqual(self.scheduler.next_run, self.scheduler.scheduled_from + 12 * 3600, delta=2)

    def test_the_sync_reads_the_saved_settings(self):
        self.save({"MAX_DELETE_COUNT": "7"})
        self.assertEqual(folder_sync.load_settings(self.state)["MAX_DELETE_COUNT"], "7")

    def test_field_errors(self):
        status, body = self.save({"UPLOAD_WORKERS": "9", "BACKUP_LOCAL_DELETE": "sideways", "SYNC_MODE": "mirror"})
        self.assertEqual(status, 400)
        self.assertEqual(set(body["errors"]), {"UPLOAD_WORKERS", "BACKUP_LOCAL_DELETE", "SYNC_MODE"})
        self.assertFalse((self.state / "settings.json").exists())

    def test_sync_check_catches_combinations(self):
        status, body = self.save({"PRUNE_MODE": "max_count"})
        self.assertEqual(status, 400)  # needs PRUNE_MAX_COUNT
        self.assertIn("PRUNE_MAX_COUNT", body["errors"])
        status, body = self.save({"TRANSFER_WINDOW": "25:99-xx"})
        self.assertEqual(status, 400)
        self.assertIn("TRANSFER_WINDOW", body["errors"])
        status, body = self.save({"AP_TLD": "com"})  # signed in on amazon.de
        self.assertEqual(status, 400)
        self.assertIn("AP_TLD", body["errors"])

    def test_secrets(self):
        url = "https://hc-ping.com/abcdef-secret-token"
        status, body = self.save({"HEALTHCHECK_URL": url, "DRY_RUN": "true"})
        self.assertEqual(status, 200, body)
        # not sent back, kept when the form sends null, removed with ""
        self.assertNotIn(url, self.request("GET", "/api/settings", self.cookie)[2].decode())
        self.assertEqual(self.get_view()["values"]["HEALTHCHECK_URL"], {"set": True})
        self.save({"HEALTHCHECK_URL": None, "DRY_RUN": "false"})
        self.assertEqual(self.saved_file()["HEALTHCHECK_URL"], url)
        self.save({"HEALTHCHECK_URL": ""})
        self.assertEqual(self.saved_file()["HEALTHCHECK_URL"], "")

    def test_webhook_is_not_a_setting_any_more(self):
        status, body = self.save({"WEBHOOK_SECRET": WEBHOOK_32})
        self.assertEqual(status, 400)
        self.assertIn("WEBHOOK_SECRET", body["errors"])
        # the container variable still works (SettingsCase sets one)
        self.save({"DRY_RUN": "true"})
        self.assertTrue(self.app.config.webhook_secret)
        self.assertEqual(self.trigger(self.app.config.webhook_secret)[0], 202)

    def test_needs_csrf(self):
        status, _ = self.save({"DRY_RUN": "true"}, headers={**self.cookie, "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 403)

    def test_ignored_variables_are_listed(self):
        self.save({"DRY_RUN": "true"})
        self.assertEqual(self.get_view()["ignored_variables"], ["SYNC_MODE"])  # replaced by the rules in 0.9.1

    def test_prune_in_a_mode_that_deletes_is_not_an_error(self):
        # switching modes must never make saved settings invalid
        status, body = self.save({"PRUNE_MODE": "max_count", "PRUNE_MAX_COUNT": "100", "TWO_WAY_SYNC": "true"})
        self.assertEqual(status, 200, body)

    def test_version_check_switch(self):
        self.app.version.fetch = lambda: {"tag_name": "v99.0.0"}
        self.app.version.started = True
        status, body = self.save({"VERSION_CHECK": "true"})
        self.assertEqual(status, 200, body)
        self.assertTrue(wait_for(lambda: self.app.version.latest == "99.0.0"))


class TestOpenSettings(DashboardCase):
    password = None

    def test_editable_with_csrf(self):
        status, _, body = self.request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["editable"])
        self.assertFalse(json.loads(body)["password"]["set"])
        status, _, _ = self.request("POST", "/api/settings", {}, {"values": {"DRY_RUN": "true"}})
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/api/settings", {"X-CSRF-Token": self.csrf_for({})},
                                    {"values": {"DRY_RUN": "true"}})
        self.assertEqual(status, 200)


class TestLook(SettingsCase):
    def test_public_read_and_clean_save(self):
        status, _, body = self.request("GET", "/api/ui/look")
        self.assertEqual((status, json.loads(body)), (200, {}))
        status, _, body = self.request("POST", "/api/ui/look", self.headers,
                                       {"theme": "nord", "style": "cockpit", "radius": 10, "font": "papyrus",
                                        "evil": "<script>"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["look"], {"theme": "nord", "style": "cockpit", "radius": 10})
        status, _, body = self.request("GET", "/api/ui/look")
        self.assertEqual(json.loads(body)["style"], "cockpit")

    def test_saving_needs_login(self):
        status, _, _ = self.request("POST", "/api/ui/look", {}, {"theme": "nord"})
        self.assertEqual(status, 401)


class TestSyncUsesSettingsFile(FolderTestCase):
    def test_settings_file_wins_over_container_variables(self):
        for i in range(3):
            self.put(f"f{i}.jpg")
        write_settings(self.state_dir, SYNC_MODE="mirror", AP_TLD="de")
        self.run_sync(SYNC_MODE="accumulate")
        node = self.state()["synced"]["f0.jpg"]
        (self.src / "f0.jpg").unlink()
        self.assertEqual(self.run_sync(SYNC_MODE="accumulate"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, {node})  # mirror from the file, not the variable

    def test_new_rules_in_the_file_win(self):
        for i in range(3):
            self.put(f"f{i}.jpg")
        write_settings(self.state_dir, BACKUP_LOCAL_DELETE="delete", AP_TLD="de", MAX_DELETE_FRACTION="1")
        self.run_sync(BACKUP_LOCAL_DELETE="keep")
        node = self.state()["synced"]["f0.jpg"]
        (self.src / "f0.jpg").unlink()
        self.assertEqual(self.run_sync(BACKUP_LOCAL_DELETE="keep"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, {node})

    def test_missing_setting_takes_the_default(self):
        self.put("a.jpg")
        write_settings(self.state_dir, AP_TLD="de")
        self.assertEqual(self.run_sync(DRY_RUN="true"), folder_sync.EXIT_OK, self.output)
        self.assertNotIn("DRY RUN", self.output)  # DRY_RUN from the file (default false), not the variable

    def test_broken_settings_file_stops_the_run(self):
        (self.state_dir / "settings.json").write_text("{nope")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_ERROR)


if __name__ == "__main__":
    import unittest
    unittest.main()


class TestDryRunButton(DashboardCase):
    """'Dry run now' is a dry run even when the saved Dry run setting is off."""

    def run_real_sync(self, dry_run):
        photos = self.dir / "photos"
        photos.mkdir(exist_ok=True)
        write_settings(self.state, DRY_RUN="false", AP_TLD="de")
        env = {**self.env, "SOURCE_DIR": str(photos)}
        sched = dashboard.Scheduler([sys.executable, str(Path(dashboard.APP_DIR) / "folder_sync.py")],
                                    self.config, env=env)
        sched.next_run = time.time() + 3600  # only the requested run
        sched.request_now(dry_run, "dry run button" if dry_run else "sync button")
        threading.Thread(target=sched.loop, daemon=True).start()
        self.assertTrue(wait_for(lambda: sched.snapshot()["last"] is not None, timeout=30))
        sched.stop(grace=2)
        return "\n".join(sched.output)

    def test_button_forces_a_dry_run(self):
        self.assertIn("[DRY RUN]", self.run_real_sync(True))

    def test_sync_button_follows_the_setting(self):
        self.assertNotIn("[DRY RUN]", self.run_real_sync(False))


class TestForceDryRun(FolderTestCase):
    def test_force_wins_over_the_saved_setting(self):
        self.put("a.jpg")
        write_settings(self.state_dir, DRY_RUN="false", AP_TLD="de")
        self.assertEqual(self.run_sync(FORCE_DRY_RUN="true"), folder_sync.EXIT_OK, self.output)
        self.assertIn("DRY RUN", self.output)
        self.assertFalse(any(u.startswith("https://content") for _, u, _ in self.backend.calls))
