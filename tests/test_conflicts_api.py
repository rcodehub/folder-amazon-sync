"""Conflicts API: GET merges decisions, POST validates and saves, resolve-only run, status, metrics."""
import json
import os
import stat
import sys
import textwrap
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dashboard import DashboardCase, wait_for  # noqa: E402

SYNC = textwrap.dedent("""
    import os, time
    with open(os.environ["FAKE_MARKER"], "a") as f:
        f.write(f"{os.environ.get('FORCE_RESOLVE_ONLY', '')}\\n")
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
""")

CONFLICTS = {"version": 1, "updated_at": "2026-12-09T10:00:00+00:00", "conflicts": [
    {"id": "a1", "kind": "deleted_locally", "rel": "2020/IMG_1.jpg", "node": "n1", "name": "IMG_1.jpg",
     "size": 1000, "taken": "2020-05-01T00:00:00+00:00", "detected_at": "2026-12-08T00:00:00+00:00",
     "amazon_status": "AVAILABLE", "last_error": None},
    {"id": "b2", "kind": "deleted_on_amazon", "rel": "IMG_2.jpg", "node": "n2", "name": "IMG_2.jpg",
     "size": 2000, "taken": None, "detected_at": "2026-12-08T00:00:00+00:00",
     "amazon_status": "TRASH", "last_error": "disk full"},
]}


class ConflictCase(DashboardCase):
    extra_env = {"METRICS": "true"}

    def setUp(self):
        super().setUp()
        (self.dir / "fake_sync.py").write_text(SYNC)
        (self.state / "conflicts.json").write_text(json.dumps(CONFLICTS))

    def hdr(self):
        return {**self.basic(), "X-CSRF-Token": self.app.csrf_token("basic")}

    def post(self, decisions, headers=None):
        status, _, body = self.request("POST", "/api/conflicts", headers or self.hdr(), {"decisions": decisions})
        return status, json.loads(body)

    def decisions_file(self):
        return json.loads((self.state / "conflict_decisions.json").read_text())["decisions"]


class TestConflictsApi(ConflictCase):
    def test_get_needs_login(self):
        self.assertEqual(self.request("GET", "/api/conflicts")[0], 401)

    def test_get_merges_decisions_and_ignores_bad_file(self):
        (self.state / "conflict_decisions.json").write_text(json.dumps(
            {"version": 1, "decisions": {"a1": "restore_locally", "b2": "restore_locally"}}))
        status, _, body = self.request("GET", "/api/conflicts", self.basic())
        data = json.loads(body)
        self.assertEqual(status, 200)
        by_id = {c["id"]: c for c in data["conflicts"]}
        self.assertEqual(by_id["a1"]["decision"], "restore_locally")
        self.assertIsNone(by_id["b2"]["decision"])  # wrong action for its kind: not shown as pending
        self.assertEqual(by_id["b2"]["last_error"], "disk full")
        self.assertEqual((data["folders"], data["folder_albums"]), ({}, "full"))
        self.assertEqual((data["two_way"], data["local_rule"], data["amazon_rule"], data["updated_at"]),
                         (False, "keep", "ask", CONFLICTS["updated_at"]))
        (self.state / "conflicts.json").write_text("not json")
        self.assertEqual(json.loads(self.request("GET", "/api/conflicts", self.basic())[2])["conflicts"], [])
        (self.state / "conflicts.json").unlink()
        self.assertEqual(json.loads(self.request("GET", "/api/conflicts", self.basic())[2])["conflicts"], [])

    def test_post_validation(self):
        self.assertEqual(self.request("POST", "/api/conflicts", {}, {"decisions": {}})[0], 401)
        self.assertEqual(self.request("POST", "/api/conflicts", self.basic(), {"decisions": {"a1": "restore_locally"}})[0], 403)
        evil = {**self.hdr(), "Origin": "http://evil.example"}
        self.assertEqual(self.post({"a1": "restore_locally"}, evil)[0], 403)
        status, body = self.post({"zzz": "restore_locally", "b2": "restore_locally", "a1": "restore_locally"})
        self.assertEqual(status, 400)
        self.assertEqual(set(body["errors"]), {"zzz", "b2"})
        self.assertFalse((self.state / "conflict_decisions.json").exists())  # nothing partial saved
        self.assertIsNone(self.scheduler.pending)
        self.assertEqual(self.post({})[0], 400)

    def test_save_clear_mode_and_run(self):
        self.start_loop()
        status, body = self.post({"a1": "delete_on_amazon", "b2": "upload_again"})
        self.assertEqual((status, body["status"], body["applied"]), (200, "saved", "now"))
        path = self.state / "conflict_decisions.json"
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(self.decisions_file(), {"a1": "delete_on_amazon", "b2": "upload_again"})
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["last"] is not None))
        self.assertEqual(self.runs(), ["true"])
        last = self.scheduler.snapshot()["last"]
        self.assertTrue(last["resolve_only"])
        self.assertEqual(last["reason"], "conflict decisions")
        # null clears one decision, the other stays
        self.assertEqual(self.post({"a1": None})[0], 200)
        self.assertEqual(self.decisions_file(), {"b2": "upload_again"})

    def test_resolve_run_keeps_schedule(self):
        self.start_loop()
        due = self.scheduler.next_run
        self.post({"a1": "restore_locally"})
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["last"] is not None))
        self.assertEqual(self.scheduler.next_run, due)

    def test_busy_says_next_run(self):
        self.start_loop()
        self.scheduler.env["FAKE_SLEEP"] = "1.5"
        self.scheduler.request_now(False, "sync button")
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["current"] is not None))
        status, body = self.post({"a1": "keep_on_amazon_only"})
        self.assertEqual((status, body["applied"]), (200, "next run"))
        self.assertEqual(self.decisions_file(), {"a1": "keep_on_amazon_only"})
        time.sleep(0.1)
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["current"] is None, timeout=10))
        self.assertEqual(self.runs(), [""])


class TestApplySavedDecisions(ConflictCase):
    def apply(self, headers=None):
        status, _, body = self.request("POST", "/api/conflicts/apply", headers or self.hdr(), {})
        return status, json.loads(body)

    def test_needs_login_and_csrf(self):
        self.assertEqual(self.request("POST", "/api/conflicts/apply", {}, {})[0], 401)
        self.assertEqual(self.request("POST", "/api/conflicts/apply", self.basic(), {})[0], 403)

    def test_nothing_saved_starts_nothing(self):
        status, body = self.apply()
        self.assertEqual(status, 400)
        self.assertIsNone(self.scheduler.pending)

    def test_runs_only_the_saved_decisions_now(self):
        self.start_loop()
        self.scheduler.env["FAKE_SLEEP"] = "1.5"  # the save's own run is still going: carrying out is refused
        self.post_busy = self.post({"a1": "keep_on_amazon_only"})
        self.assertEqual(self.post_busy[1]["applied"], "now")
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["current"] is not None))
        status, body = self.apply()
        self.assertEqual((status, body["decisions"]), (409, 1))
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["current"] is None, timeout=10))
        self.scheduler.env["FAKE_SLEEP"] = "0"
        status, body = self.apply()  # later, with nothing running
        self.assertEqual((status, body["status"], body["decisions"]), (202, "queued", 1))
        self.assertTrue(wait_for(lambda: self.runs() == ["true", "true"], timeout=10))
        self.assertTrue(self.scheduler.snapshot()["last"]["resolve_only"])


class TestConflictsStatus(ConflictCase):
    def test_status_and_metrics(self):
        data = json.loads(self.request("GET", "/api/status", self.basic())[2])
        self.assertEqual(data["conflicts_open"], 2)
        text = self.request("GET", "/metrics", self.basic())[2].decode()
        self.assertIn("folder_sync_conflicts_open 2", text)
        (self.state / "conflicts.json").unlink()
        data = json.loads(self.request("GET", "/api/status", self.basic())[2])
        self.assertEqual(data["conflicts_open"], 0)

    def test_page_has_tab(self):
        status, _, body = self.request("GET", "/", self.login())
        self.assertEqual(status, 200)
        self.assertIn(b'value="conflicts"', body)
        self.assertIn(b'id="conflict-note"', body)


if __name__ == "__main__":
    unittest.main()
