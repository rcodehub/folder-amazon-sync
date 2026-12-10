"""Pause, resume and stop from the dashboard (scheduler signals, API, status, page)."""

import json
import sys
import textwrap
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dashboard import DashboardCase, dashboard, wait_for  # noqa: E402

# a sync that reacts to the dashboard's signals like folder_sync does
CONTROLLED_SYNC = textwrap.dedent("""
    import json, os, signal, sys, time
    d = os.environ["STATE_DIR"]
    state = {"paused": False, "stop": False}
    def write(**extra):
        st = {"version": 1, "state": "running", "phase": "scanning", "pid": os.getpid(),
              "started_at": "2026-01-01T00:00:00+00:00", "paused": state["paused"],
              "progress": {"kind": "scan", "folders": 12, "files": 3400, "current": "2024/Trip"}}
        st.update(extra)
        json.dump(st, open(os.path.join(d, "status.json"), "w"))
    def pause(*a): state["paused"] = True; write()
    def resume(*a): state["paused"] = False; write()
    def stop(*a): state["stop"] = True
    signal.signal(signal.SIGUSR1, pause)
    signal.signal(signal.SIGUSR2, resume)
    signal.signal(signal.SIGTERM, stop)
    write()
    for _ in range(600):
        if state["stop"]:
            write(state="finished", phase="done", exit_code=4)
            sys.exit(4)
        time.sleep(0.05)
""")


class ControlCase(DashboardCase):
    def setUp(self):
        super().setUp()
        (self.dir / "fake_sync.py").write_text(CONTROLLED_SYNC)
        self.cookie = self.login()
        self.headers = {**self.cookie, "X-CSRF-Token": self.csrf_for(self.cookie),
                        "Origin": f"http://127.0.0.1:{self.port}"}

    def status(self):
        return json.loads(self.request("GET", "/api/status", self.cookie)[2])

    def post(self, action, headers=None):
        status, _, body = self.request("POST", f"/api/run/{action}", self.headers if headers is None else headers, {})
        return status, json.loads(body or b"{}")

    def start_run(self):
        self.scheduler.next_run = time.time() + 3600
        self.start_loop()
        self.assertEqual(self.scheduler.request_now(False, "sync button"), "queued")
        self.assertTrue(wait_for(lambda: ((self.status().get("current_run") or {}).get("progress") or {}).get("kind")
                                 == "scan"))


class TestRunControl(ControlCase):
    def test_pause_resume_stop(self):
        self.start_run()
        run = self.status()["current_run"]
        self.assertEqual((run["progress"]["folders"], run["progress"]["files"], run["progress"]["current"]),
                         (12, 3400, "2024/Trip"))
        self.assertEqual(self.post("pause")[0], 200)
        self.assertTrue(wait_for(lambda: self.status()["current_run"]["paused"]))
        self.assertTrue(self.status()["current_run"]["pause_requested"])
        self.assertEqual(self.post("resume")[0], 200)
        self.assertTrue(wait_for(lambda: not self.status()["current_run"]["paused"]))
        self.assertEqual(self.post("stop")[0], 200)
        self.assertTrue(wait_for(lambda: self.status()["current_run"] is None, timeout=10))
        last = self.status()["last_run"]
        self.assertEqual((last["exit_code"], last["result"]), (4, "stopped"))
        self.assertIn("Everything done so far is kept", last["result_text"])

    def test_needs_csrf_and_login(self):
        self.start_run()
        self.assertEqual(self.post("stop", headers={**self.cookie, "Origin": f"http://127.0.0.1:{self.port}"})[0], 403)
        self.assertEqual(self.post("stop", headers={})[0], 401)
        self.assertIsNotNone(self.status()["current_run"])
        self.post("stop")

    def test_idle_and_cancel_queued(self):
        self.assertEqual(self.post("pause")[0], 409)
        self.scheduler.pending = {"reason": "sync button", "dry_run": False, "not_before": time.time() + 999}
        status, body = self.post("stop")
        self.assertEqual((status, body["status"]), (200, "cancelled"))
        self.assertIsNone(self.scheduler.pending)

    def test_get_is_405_and_page_has_buttons(self):
        self.assertEqual(self.request("GET", "/api/run/stop", self.cookie)[0], 405)
        page = self.request("GET", "/", self.cookie)[2].decode()
        self.assertIn('id="btn-pause"', page)
        self.assertIn('id="btn-stop"', page)

    def test_stop_that_hangs_is_ended(self):
        (self.dir / "fake_sync.py").write_text(
            "import os, json, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "json.dump({'version': 1, 'state': 'running', 'phase': 'scanning', 'pid': os.getpid(),"
            " 'progress': {'kind': 'scan', 'folders': 1, 'files': 1}},"
            " open(os.path.join(os.environ['STATE_DIR'], 'status.json'), 'w'))\n"
            "time.sleep(60)\n")
        self.start_run()
        self.assertEqual(self.scheduler.control("stop", grace=0.5), "ok")
        self.assertTrue(wait_for(lambda: self.status()["current_run"] is None, timeout=10))
        self.assertEqual(self.status()["last_run"]["result"], "stopped")  # killed (-9)
        self.assertIn(4, dashboard.EXIT_MEANINGS)


class TestIndexPanel(ControlCase):
    def test_index_info_and_rescan_button(self):
        self.assertIsNone(self.status()["amazon_index"])
        (self.state / "amazon_index_info.json").write_text(json.dumps(
            {"version": 1, "items": 12345, "albums": 40, "full_at": "2026-12-09T10:00:00+00:00",
             "updated_at": "2026-12-10T08:00:00+00:00", "last_mode": "changes", "incremental": True,
             "nodes": {"secret": 1}}))
        info = self.status()["amazon_index"]
        self.assertEqual((info["items"], info["albums"], info["last_mode"]), (12345, 40, "changes"))
        self.assertNotIn("nodes", info)
        self.assertFalse(info["rescan_requested"])
        self.assertEqual(self.request("POST", "/api/amazon-rescan", self.cookie, {})[0], 403)  # no CSRF
        self.assertEqual(self.request("POST", "/api/amazon-rescan", self.headers, {})[0], 200)
        self.assertTrue((self.state / "amazon_rescan").exists())
        self.assertTrue(self.status()["amazon_index"]["rescan_requested"])
        self.assertEqual(self.request("GET", "/api/amazon-rescan", self.cookie)[0], 405)
