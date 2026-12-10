"""The Download from Amazon button: scheduler flag, endpoint, status, metrics and page."""
import json
import os
import shutil
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dashboard import DashboardCase, dashboard, wait_for  # noqa: E402

DL_SYNC = textwrap.dedent("""
    import json, os, sys
    d = os.environ["STATE_DIR"]
    with open(os.environ["FAKE_MARKER"], "a") as f:
        f.write(f"{os.environ.get('FORCE_DOWNLOAD_ONLY', '')}|{os.environ.get('DRY_RUN', '')}\\n")
    dl = os.environ.get("FORCE_DOWNLOAD_ONLY") == "true"
    summary = {"uploaded": 0 if dl else 4, "deleted": 0, "skipped": 1, "deferred": 0, "errors": 0, "tracked": 50,
               "downloaded": 12, "download_bytes": 3456, "download_skipped": 2, "download_errors": 1}
    st = {"version": 1, "state": "finished", "phase": "done", "pid": os.getpid(), "exit_code": 0,
          "started_at": "2026-01-01T00:00:00+00:00", "finished_at": "2026-01-01T00:01:00+00:00",
          "summary": summary}
    json.dump(st, open(os.path.join(d, "status.json"), "w"))
""")

RUNNING_SYNC = textwrap.dedent("""
    import json, os, time
    d = os.environ["STATE_DIR"]
    st = {"version": 1, "state": "running", "phase": "downloading", "pid": os.getpid(),
          "started_at": "2026-01-01T00:00:00+00:00",
          "progress": {"kind": "download", "done": 3, "total": 10, "downloaded": 2, "skipped": 1, "errors": 0}}
    json.dump(st, open(os.path.join(d, "status.json"), "w"))
    time.sleep(30)
""")


class SchedulerCase(unittest.TestCase):
    def make(self, code, **env):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.marker = os.path.join(tmp, "marker")
        environ = {"STATE_DIR": tmp, "FAKE_MARKER": self.marker, "PATH": os.environ.get("PATH", ""), **env}
        script = Path(tmp) / "fake.py"
        script.write_text(code)
        s = dashboard.Scheduler([sys.executable, str(script)], dashboard.Config(environ), env=environ)
        out = patch("sys.stdout", new_callable=lambda: open(os.devnull, "w"))
        out.start()
        self.addCleanup(out.stop)
        s.next_run = time.time() + 3600
        return s

    def run_job(self, s, *args, **kwargs):
        t = threading.Thread(target=s.loop, daemon=True)
        t.start()
        self.assertEqual(s.request_now(*args, **kwargs), "queued")
        self.assertTrue(wait_for(lambda: s.snapshot()["last"] is not None))
        s.stop()
        t.join(5)

    def markers(self):
        return Path(self.marker).read_text().splitlines()

    def test_download_job_sets_env_and_keeps_schedule(self):
        s = self.make(DL_SYNC)
        due = s.next_run
        self.run_job(s, False, "download button", download_only=True)
        self.assertEqual(self.markers(), ["true|"])
        self.assertTrue(s.snapshot()["last"]["download_only"])
        self.assertEqual(s.next_run, due)

    def test_normal_and_dry_jobs_do_not_set_env(self):
        s = self.make(DL_SYNC)
        due = s.next_run
        self.run_job(s, False, "sync button")
        self.assertEqual(self.markers(), ["|"])
        self.assertFalse(s.snapshot()["last"]["download_only"])
        self.assertNotEqual(s.next_run, due)
        s2 = self.make(DL_SYNC)
        self.run_job(s2, True, "dry run button")
        self.assertEqual(self.markers(), ["|true"])

    def test_pending_reports_download_only(self):
        s = self.make(DL_SYNC)
        s.request_now(False, "download button", download_only=True)
        self.assertTrue(s.snapshot()["pending"]["download_only"])
        self.assertEqual(s.request_now(False, "sync button"), "busy")


class TestDownloadEndpoint(DashboardCase):
    def test_needs_login_and_csrf(self):
        self.assertEqual(self.request("POST", "/api/download", {}, {})[0], 401)
        cookie = self.login()
        csrf = self.csrf_for(cookie)
        self.assertEqual(self.request("POST", "/api/download", cookie, {})[0], 403)
        evil = {**cookie, "X-CSRF-Token": csrf, "Origin": "http://evil.example"}
        self.assertEqual(self.request("POST", "/api/download", evil, {})[0], 403)
        self.assertIsNone(self.scheduler.pending)
        status, _, body = self.request("POST", "/api/download", {**cookie, "X-CSRF-Token": csrf}, {})
        self.assertEqual((status, json.loads(body)), (202, {"status": "queued"}))
        pending = self.scheduler.snapshot()["pending"]
        self.assertTrue(pending["download_only"])
        self.assertEqual(pending["reason"], "download button")
        self.assertEqual(self.request("POST", "/api/download", {**cookie, "X-CSRF-Token": csrf}, {})[0], 409)

    def test_get_is_405(self):
        self.assertEqual(self.request("GET", "/api/download", self.basic())[0], 405)

    def test_page_has_button(self):
        cookie = self.login()
        status, _, body = self.request("GET", "/", cookie)
        self.assertEqual(status, 200)
        self.assertIn(b'id="btn-download"', body)
        self.assertIn(b"Download from Amazon", body)
        self.assertIn(b'data-count="downloaded"', body)


class TestDownloadOpenDashboard(DashboardCase):
    password = ""

    def test_open_dashboard_still_needs_csrf(self):
        self.assertEqual(self.request("POST", "/api/download", {"X-CSRF-Token": "x"}, {})[0], 403)
        token = self.csrf_for({})
        self.assertEqual(self.request("POST", "/api/download", {"X-CSRF-Token": token}, {})[0], 202)


class TestDownloadStatus(DashboardCase):
    extra_env = {"METRICS": "true"}

    def setUp(self):
        super().setUp()
        (self.dir / "fake_sync.py").write_text(DL_SYNC)

    def test_status_summary_and_metrics(self):
        self.start_loop()
        self.assertEqual(self.scheduler.request_now(False, "download button", download_only=True), "queued")
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["last"] is not None))
        self.assertEqual(self.runs(), ["true|"])
        data = json.loads(self.request("GET", "/api/status", self.basic())[2])
        last = data["last_run"]
        self.assertTrue(last["download_only"])
        self.assertEqual(last["trigger"], "download button")
        self.assertEqual({k: last["summary"][k] for k in ("downloaded", "download_bytes", "download_skipped",
                                                          "download_errors")},
                         {"downloaded": 12, "download_bytes": 3456, "download_skipped": 2, "download_errors": 1})
        text = self.request("GET", "/metrics", self.basic())[2].decode()
        self.assertIn("folder_sync_last_run_downloaded 12", text)
        self.assertIn("folder_sync_last_run_download_bytes 3456", text)


class TestDownloadProgress(DashboardCase):
    def setUp(self):
        super().setUp()
        (self.dir / "fake_sync.py").write_text(RUNNING_SYNC)

    def test_running_download_status(self):
        self.start_loop()
        self.scheduler.request_now(False, "download button", download_only=True)
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["current"] is not None))
        run = None

        def seen():
            nonlocal run
            run = json.loads(self.request("GET", "/api/status", self.basic())[2])["current_run"]
            return run and run["progress"]
        self.assertTrue(wait_for(seen))
        self.assertTrue(run["download_only"])
        self.assertEqual(run["phase"], "downloading")
        self.assertEqual(run["progress"], {"kind": "download", "done": 3, "total": 10, "downloaded": 2,
                                           "skipped": 1, "errors": 0})


if __name__ == "__main__":
    unittest.main()
