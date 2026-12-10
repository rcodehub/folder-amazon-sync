"""The Re-upload missing button: scheduler flag, endpoint, status, setting and page."""
import json
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dashboard import DashboardCase, wait_for  # noqa: E402
from test_download_button import SchedulerCase  # noqa: E402
import folder_sync  # noqa: E402

REPAIR_SYNC = textwrap.dedent("""
    import json, os
    d = os.environ["STATE_DIR"]
    with open(os.environ["FAKE_MARKER"], "a") as f:
        f.write(f"{os.environ.get('FORCE_REPAIR', '')}\\n")
    summary = {"uploaded": 3, "deleted": 0, "skipped": 0, "deferred": 0, "errors": 0, "tracked": 50,
               "reuploaded_missing": 3, "trashed_on_amazon": 2}
    json.dump({"version": 1, "state": "finished", "phase": "done", "pid": os.getpid(), "exit_code": 0,
               "started_at": "2026-01-01T00:00:00+00:00", "finished_at": "2026-01-01T00:01:00+00:00",
               "summary": summary}, open(os.path.join(d, "status.json"), "w"))
""")


class TestRepairScheduler(SchedulerCase):
    def test_repair_job_sets_env_and_moves_schedule(self):
        s = self.make(REPAIR_SYNC)
        due = s.next_run
        self.run_job(s, False, "re-upload missing button", repair=True)
        self.assertEqual(self.markers(), ["true"])
        self.assertTrue(s.snapshot()["last"]["repair"])
        self.assertNotEqual(s.next_run, due)  # it is a full sync

    def test_normal_job_does_not(self):
        s = self.make(REPAIR_SYNC)
        self.run_job(s, False, "sync button")
        self.assertEqual(self.markers(), [""])


class TestRepairEndpoint(DashboardCase):
    def setUp(self):
        super().setUp()
        (self.dir / "fake_sync.py").write_text(REPAIR_SYNC.replace(
            'os.environ["FAKE_MARKER"]', 'os.path.join(d, "marker")'))

    def test_endpoint_status_and_page(self):
        self.assertEqual(self.request("POST", "/api/repair", {}, {})[0], 401)
        cookie = self.login()
        csrf = self.csrf_for(cookie)
        self.assertEqual(self.request("POST", "/api/repair", cookie, {})[0], 403)
        self.assertEqual(self.request("GET", "/api/repair", cookie)[0], 405)
        status, _, body = self.request("POST", "/api/repair", {**cookie, "X-CSRF-Token": csrf}, {})
        self.assertEqual((status, json.loads(body)), (202, {"status": "queued"}))
        pending = self.scheduler.snapshot()["pending"]
        self.assertEqual((pending["repair"], pending["reason"]), (True, "re-upload missing button"))
        self.assertEqual(self.request("POST", "/api/repair", {**cookie, "X-CSRF-Token": csrf}, {})[0], 409)
        self.start_loop()
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["last"] is not None))
        last = json.loads(self.request("GET", "/api/status", cookie)[2])["last_run"]
        self.assertTrue(last["repair"])
        self.assertEqual((last["summary"]["reuploaded_missing"], last["summary"]["trashed_on_amazon"]), (3, 2))
        page = self.request("GET", "/", cookie)[2]
        self.assertIn(b'id="btn-repair"', page)
        self.assertIn(b"Re-upload missing", page)

    def test_rule_is_on_the_settings_tab(self):
        cookie = self.login()
        data = json.loads(self.request("GET", "/api/settings", cookie)[2])
        fields = {f["key"]: f for sec in data["sections"] for f in sec["fields"]}
        self.assertEqual(fields["BACKUP_AMAZON_DELETE"]["default"], "ask")
        self.assertEqual([o[0] for o in fields["BACKUP_AMAZON_DELETE"]["options"]], ["ask", "reupload", "leave"])
        self.assertIn("BACKUP_AMAZON_DELETE", folder_sync.SETTING_KEYS)
