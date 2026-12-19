"""Tests for the dashboard server and scheduler (src/dashboard.py)."""

import base64
import http.client
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

import dashboard  # noqa: E402

PASSWORD = "correct-horse-battery-staple"
WEBHOOK = "w" * 40
HC_URL = "https://hc-ping.com/SECRET-uuid-1234567890"
DEVICE_TOKEN = "Atnr|device-refresh-SECRET-abcdef"  # in amazon_device.json (the Amazon sign-in)
COOKIE_AT = "Atza|cookie-at-SECRET-abcdef"  # a cookie value seen in a log line

# Fake sync: writes a status file and a log line containing secrets, then exits.
FAKE_SYNC = textwrap.dedent("""
    import json, os, signal, sys, time
    d = os.environ["STATE_DIR"]
    marker = os.environ.get("FAKE_MARKER")
    def on_term(*_):
        if marker:
            open(marker + ".term", "w").close()
        sys.exit(143)
    signal.signal(signal.SIGTERM, on_term)
    if marker:
        with open(marker, "a") as f:
            f.write(f"start {os.getpid()} {os.environ.get('DRY_RUN', '')} "
                    f"{'DASHBOARD_PASSWORD' in os.environ} {'WEBHOOK_SECRET' in os.environ}\\n")
    st = {"version": 1, "state": "running", "phase": "uploading", "pid": os.getpid(),
          "started_at": "2026-01-01T00:00:00+00:00", "dry_run": os.environ.get("DRY_RUN") == "true",
          "progress": {"done": 3, "total": 10, "uploaded": 3, "skipped": 0, "errors": 0}}
    json.dump(st, open(os.path.join(d, "status.json"), "w"))
    try:
        token = json.load(open(os.path.join(d, "amazon_device.json")))["refresh_token"]
    except OSError:
        token = ""
    with open(os.path.join(d, "folder-sync.log"), "a") as log:
        log.write("2026-01-01 00:00:01,000 [ERROR] boom ping " + os.environ.get("HEALTHCHECK_URL", "") + " " + token + "\\n")
        log.write("2026-01-01 00:00:02,000 [INFO] cookie at-main=Atza|cookie-at-SECRET-abcdef\\n")
    print("secret in output " + os.environ.get("HEALTHCHECK_URL", "") + " " + token, flush=True)
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
    st.update(state="finished", phase="done", exit_code=int(os.environ.get("FAKE_EXIT", "0")),
              finished_at="2026-01-01T00:01:00+00:00",
              summary={"uploaded": 7, "deleted": 1, "skipped": 2, "deferred": 0, "errors": 0, "tracked": 99,
                       "delete_hints": ["2 of 3 tracked files (67%) would be deleted. To allow it, set MAX_DELETE_FRACTION to 0.67"]},
              storage={"photo": {"count": 99, "bytes": 2048}})
    json.dump(st, open(os.path.join(d, "status.json"), "w"))
    sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
""")


def wait_for(predicate, timeout=10.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class DashboardCase(unittest.TestCase):
    """Starts a server on an ephemeral port with a fake sync command."""

    password = PASSWORD
    webhook = WEBHOOK
    extra_env = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.state = self.dir / "data"
        self.state.mkdir()
        self.marker = str(self.dir / "runs.txt")
        script = self.dir / "fake_sync.py"
        script.write_text(FAKE_SYNC)
        (self.state / "amazon_device.json").write_text(json.dumps(
            {"version": 1, "tld": "de", "device_serial": "S", "device_name": "Test device",
             "registered_at": "2026-12-01T00:00:00+00:00", "refresh_token": DEVICE_TOKEN,
             "base_cookies": {"session-id": "262-SECRET-sessionid"}}))
        env = {
            "STATE_DIR": str(self.state), "SYNC_INTERVAL_HOURS": "6", "VERSION_CHECK": "false",
            "HEALTHCHECK_URL": HC_URL,
            "WEBHOOK_DEBOUNCE_SECONDS": "1", "FAKE_MARKER": self.marker, "PATH": os.environ.get("PATH", ""),
        }
        if self.password:
            env["DASHBOARD_PASSWORD"] = self.password
        if self.webhook:
            env["WEBHOOK_SECRET"] = self.webhook
        env.update(self.extra_env)
        self.env = env
        self.config = dashboard.Config(env)
        self.server, self.app, self.scheduler = dashboard.make_server(
            self.config, [sys.executable, str(script)], env=env, host="127.0.0.1", port=0)
        self.scheduler.next_run = time.time() + 3600  # no automatic run unless a test wants one
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.loop_thread = None
        self.out = patch("sys.stdout", new_callable=lambda: open(os.devnull, "w"))
        self.out.start()

    def tearDown(self):
        self.scheduler.stop(grace=2)
        if self.loop_thread:
            self.loop_thread.join(timeout=5)
        self.server.shutdown()
        self.server.server_close()
        self.out.stop()
        self.tmp.cleanup()

    def start_loop(self):
        self.loop_thread = threading.Thread(target=self.scheduler.loop, daemon=True)
        self.loop_thread.start()

    def runs(self):
        try:
            return Path(self.marker).read_text().splitlines()
        except OSError:
            return []

    def request(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
            headers = {"Content-Type": "application/json", **(headers or {})}
        conn.request(method, path, body=body, headers=headers or {})
        res = conn.getresponse()
        data = res.read()
        conn.close()
        return res.status, {k.lower(): v for k, v in res.getheaders()}, data

    def basic(self, password=None):
        token = base64.b64encode(f"admin:{password or self.password}".encode()).decode()
        return {"Authorization": f"Basic {token}"}

    def login(self):
        status, headers, _ = self.request(
            "POST", "/login", {"Content-Type": "application/x-www-form-urlencoded",
                               "Origin": f"http://127.0.0.1:{self.port}"},
            f"password={self.password}")
        self.assertEqual(status, 303)
        cookie = headers["set-cookie"].split(";")[0]
        return {"Cookie": cookie}

    def csrf_for(self, cookie):
        status, _, body = self.request("GET", "/", cookie)
        self.assertEqual(status, 200)
        text = body.decode()
        start = text.index('name="csrf-token" content="') + len('name="csrf-token" content="')
        return text[start:text.index('"', start)]

    def trigger(self, token=None, body=b"", method="POST"):
        headers = {"Authorization": f"Bearer {token or self.webhook}", "Content-Type": "application/json"}
        return self.request(method, "/api/trigger", headers, body)


class TestAuth(DashboardCase):
    def test_healthz_needs_no_auth(self):
        status, headers, body = self.request("GET", "/healthz")
        self.assertEqual((status, body), (200, b"ok\n"))
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        self.assertEqual(headers["x-frame-options"], "DENY")

    def test_pages_require_login(self):
        status, headers, _ = self.request("GET", "/")
        self.assertEqual(status, 303)
        self.assertEqual(headers["location"], "/login")
        for path in ("/api/status", "/api/status?log=1"):
            status, headers, _ = self.request("GET", path)
            self.assertEqual(status, 401)
            self.assertIn("Basic", headers["www-authenticate"])
        self.assertEqual(self.request("GET", "/login")[0], 200)

    def test_basic_auth(self):
        self.assertEqual(self.request("GET", "/api/status", self.basic())[0], 200)
        self.assertEqual(self.request("GET", "/api/status", self.basic("wrong"))[0], 401)
        self.assertEqual(self.request("GET", "/api/status", {"Authorization": "Basic !!!"})[0], 401)

    def test_login_logout(self):
        bad = self.request("POST", "/login", {"Content-Type": "application/x-www-form-urlencoded"}, "password=nope")
        self.assertEqual(bad[0], 401)
        self.assertNotIn("set-cookie", bad[1])
        cookie = self.login()
        self.assertEqual(self.request("GET", "/api/status", cookie)[0], 200)
        csrf = self.csrf_for(cookie)
        # logout needs the CSRF token
        self.assertEqual(self.request("POST", "/logout", {**cookie, "Content-Type":
                         "application/x-www-form-urlencoded"}, "csrf=bad")[0], 403)
        status, _, _ = self.request("POST", "/logout", {**cookie, "Content-Type":
                                    "application/x-www-form-urlencoded"}, f"csrf={csrf}")
        self.assertEqual(status, 303)
        self.assertEqual(self.request("GET", "/api/status", cookie)[0], 401)

    def test_forged_cookie_rejected(self):
        self.assertEqual(self.request("GET", "/api/status", {"Cookie": "ias_session=forged"})[0], 401)

    def test_cross_site_login_refused(self):
        status, _, _ = self.request("POST", "/login", {"Content-Type": "application/x-www-form-urlencoded",
                                                      "Origin": "http://evil.example"}, f"password={self.password}")
        self.assertEqual(status, 403)

    def test_login_throttled(self):
        for _ in range(dashboard.LOGIN_MAX_FAILURES):
            self.app.note_failure("127.0.0.1")
        status, _, _ = self.request("POST", "/login", {"Content-Type": "application/x-www-form-urlencoded"},
                                    f"password={self.password}")
        self.assertEqual(status, 429)
        self.assertEqual(self.request("GET", "/api/status", self.basic())[0], 401)


class TestCsrfAndActions(DashboardCase):
    def test_sync_requires_csrf(self):
        cookie = self.login()
        csrf = self.csrf_for(cookie)
        self.assertEqual(self.request("POST", "/api/sync", cookie, {})[0], 403)
        self.assertEqual(self.request("POST", "/api/sync", {**cookie, "X-CSRF-Token": "0" * 64}, {})[0], 403)
        # right token but a cross-site request
        evil = {**cookie, "X-CSRF-Token": csrf, "Origin": "http://evil.example"}
        self.assertEqual(self.request("POST", "/api/sync", evil, {})[0], 403)
        cross = {**cookie, "X-CSRF-Token": csrf, "Sec-Fetch-Site": "cross-site"}
        self.assertEqual(self.request("POST", "/api/sync", cross, {})[0], 403)
        # a token of another session does not work
        other = self.app.csrf_token("session:someone-else")
        self.assertEqual(self.request("POST", "/api/sync", {**cookie, "X-CSRF-Token": other}, {})[0], 403)
        self.assertEqual(self.scheduler.pending, None)

        status, _, body = self.request("POST", "/api/sync", {**cookie, "X-CSRF-Token": csrf}, {"dry_run": True})
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body), {"status": "queued", "dry_run": True})
        # one at a time
        self.assertEqual(self.request("POST", "/api/sync", {**cookie, "X-CSRF-Token": csrf}, {})[0], 409)

    def test_basic_auth_needs_csrf_too(self):
        self.assertEqual(self.request("POST", "/api/sync", self.basic(), {})[0], 403)
        token = self.app.csrf_token("basic")
        self.assertEqual(self.request("POST", "/api/sync", {**self.basic(), "X-CSRF-Token": token}, {})[0], 202)

    def test_unauthenticated_sync_refused(self):
        self.assertEqual(self.request("POST", "/api/sync", {}, {})[0], 401)

    def test_dry_run_button_runs_with_dry_run(self):
        self.start_loop()
        token = self.app.csrf_token("basic")
        self.request("POST", "/api/sync", {**self.basic(), "X-CSRF-Token": token}, {"dry_run": True})
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["last"] is not None))
        start = self.runs()[0].split()
        self.assertEqual(start[2], "true")  # DRY_RUN
        self.assertEqual(start[3:], ["False", "False"])  # dashboard secrets not passed to the sync

    def test_body_size_capped(self):
        big = "x" * (dashboard.MAX_BODY + 1)
        status, _, _ = self.request("POST", "/api/sync", {**self.basic(), "Content-Type": "text/plain"}, big)
        self.assertEqual(status, 413)

    def test_other_methods(self):
        self.assertEqual(self.request("DELETE", "/api/sync", self.basic())[0], 405)
        self.assertEqual(self.request("GET", "/api/sync", self.basic())[0], 405)


class TestReadOnly(DashboardCase):
    password = ""

    def test_open_without_password(self):
        status, _, body = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["actions_enabled"])
        self.assertEqual(data["auth"], "none")
        status, _, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"No dashboard password", page)
        # still needs the page's CSRF token and a same-site request
        self.assertEqual(self.request("POST", "/api/sync", {"X-CSRF-Token": "x"}, {})[0], 403)
        token = self.csrf_for({})
        self.assertEqual(self.request("POST", "/api/sync", {"X-CSRF-Token": token, "Origin": "http://evil.example"}, {})[0], 403)
        self.assertIsNone(self.scheduler.pending)
        self.assertEqual(self.request("POST", "/api/sync", {"X-CSRF-Token": token}, {})[0], 202)
        self.assertEqual(self.request("GET", "/login")[0], 303)


class TestTrigger(DashboardCase):
    def test_bad_token(self):
        self.assertEqual(self.trigger("w" * 39)[0], 401)
        self.assertEqual(self.request("POST", "/api/trigger", {})[0], 401)
        self.assertEqual(self.request("POST", "/api/trigger", {"Authorization": "Basic " + self.webhook})[0], 401)
        self.assertIsNone(self.scheduler.pending)

    def test_accepts_any_body_and_put(self):
        payload = {"type": "AssetV1", "trigger": "AssetCreate",  # what a photo app might send
                  "data": {"asset": {"id": "6d4a5c2e-1111-2222-3333-444455556666",
                                     "originalFileName": "/secret/path/IMG.jpg", "ocr": "x" * 100000}}}
        status, _, body = self.trigger(body=json.dumps(payload))
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["status"], "accepted")
        self.assertEqual(self.trigger(body=b"not json at all")[0], 202)
        self.assertEqual(self.trigger(body=b"")[0], 202)
        self.assertEqual(self.trigger(method="PUT", body=b"[1,2]")[0], 202)
        self.assertEqual(self.trigger(body=b"x" * (dashboard.MAX_TRIGGER_BODY + 1))[0], 413)

    def test_describe_trigger_logs_only_event_and_id(self):
        body = json.dumps({"trigger": "AssetCreate", "data": {"asset": {
            "id": "6d4a5c2e-1111-2222-3333-444455556666", "originalPath": "/photos/secret.jpg"}}}).encode()
        text = dashboard._describe_trigger(body)
        self.assertEqual(text, " (AssetCreate, asset 6d4a5c2e-1111-2222-3333-444455556666)")
        evil = json.dumps({"trigger": "x\nFAKE LOG LINE", "data": {"asset": {"id": "../../etc"}}}).encode()
        self.assertEqual(dashboard._describe_trigger(evil), "")
        self.assertEqual(dashboard._describe_trigger(b"\xff\xfe"), "")

    def test_burst_causes_one_run(self):
        self.start_loop()
        for _ in range(6):
            self.assertEqual(self.trigger()[0], 202)
            time.sleep(0.1)
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["last"] is not None, timeout=10))
        time.sleep(1.5)
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.scheduler.snapshot()["last"]["reason"], "webhook")

    def test_debounce_capped(self):
        now = [1000.0]
        self.scheduler.clock = lambda: now[0]
        self.config.debounce = 90
        _, first = self.scheduler.request_debounced()
        self.assertEqual(first, 1090)
        for step in range(1, 30):
            now[0] = 1000 + step * 60
            _, run_at = self.scheduler.request_debounced()
        self.assertEqual(run_at, 1000 + dashboard.WEBHOOK_MAX_DELAY)

    def test_trigger_during_run_queues_one_more(self):
        self.env["FAKE_SLEEP"] = "1.5"
        self.scheduler.env["FAKE_SLEEP"] = "1.5"
        self.start_loop()
        token = self.app.csrf_token("basic")
        self.request("POST", "/api/sync", {**self.basic(), "X-CSRF-Token": token}, {})
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["current"] is not None))
        for _ in range(4):
            self.trigger()
        self.assertTrue(wait_for(lambda: len(self.runs()) == 2, timeout=15))
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["current"] is None
                                 and self.scheduler.snapshot()["pending"] is None, timeout=10))
        time.sleep(1.2)
        self.assertEqual(len(self.runs()), 2)


class TestTriggerDisabled(DashboardCase):
    webhook = ""

    def test_disabled_without_secret(self):
        self.assertEqual(self.trigger("anything" * 8)[0], 503)
        self.assertEqual(self.request("POST", "/api/trigger", {})[0], 503)


class TestTriggerShortSecret(DashboardCase):
    webhook = "too-short-secret"

    def test_short_secret_disables(self):
        self.assertIn("shorter", self.config.webhook_problem)
        self.assertEqual(self.trigger("too-short-secret")[0], 503)


class TestStatusAndSecrets(DashboardCase):
    extra_env = {"METRICS": "true", "TRANSFER_WINDOW": "00:00-23:59", "TRANSFER_TIMEZONE": "UTC",
                 "SYNC_MODE": "accumulate", "FAKE_EXIT": "2"}

    def run_once(self):
        self.start_loop()
        self.assertEqual(self.scheduler.request_now(False, "sync button"), "queued")
        self.assertTrue(wait_for(lambda: self.scheduler.snapshot()["last"] is not None))

    def test_status_rendering(self):
        self.run_once()
        status, _, body = self.request("GET", "/api/status?log=1&lines=50", self.basic())
        self.assertEqual(status, 200)
        data = json.loads(body)
        last = data["last_run"]
        self.assertEqual(last["exit_code"], 2)
        self.assertEqual(last["result"], "blocked")
        self.assertEqual(last["trigger"], "sync button")
        self.assertEqual(last["summary"]["uploaded"], 7)
        self.assertEqual(last["summary"]["tracked"], 99)
        self.assertIn("MAX_DELETE_FRACTION to 0.67", last["summary"]["delete_hints"][0])
        self.assertEqual(data["version"]["current"], dashboard.read_version())
        self.assertFalse(data["version"]["check_enabled"])  # tests never call GitHub
        self.assertEqual(data["storage"]["photo"]["size"], "2.0 KB")
        self.assertFalse(data["running"])
        self.assertTrue(data["upload_window"]["configured"])
        self.assertEqual(data["recent_errors"][0]["level"], "error")
        self.assertNotIn("settings", data)
        # the next scheduled run moved to one interval after this run
        self.assertGreater(dashboard._ts(data["next_run_at"]), time.time() + 6 * 3600 - 60)

    def test_live_progress(self):
        self.scheduler.env["FAKE_SLEEP"] = "3"
        self.run_once_async()
        self.assertTrue(wait_for(lambda: (self.state / "status.json").exists()
                                 and self.scheduler.snapshot()["current"] is not None))
        self.assertTrue(wait_for(lambda: json.loads(self.request("GET", "/api/status", self.basic())[2])
                                 ["current_run"]["progress"] is not None))
        data = json.loads(self.request("GET", "/api/status", self.basic())[2])
        self.assertTrue(data["running"])
        self.assertEqual(data["current_run"]["progress"]["total"], 10)

    def run_once_async(self):
        self.start_loop()
        self.scheduler.request_now(False, "sync button")

    def test_status_from_before_restart(self):
        (self.state / "status.json").write_text(json.dumps({
            "state": "running", "pid": 1, "started_at": "2026-01-01T00:00:00+00:00"}))
        data = json.loads(self.request("GET", "/api/status", self.basic())[2])
        self.assertEqual(data["last_run"]["result"], "interrupted")
        (self.state / "status.json").write_text("{broken")
        self.assertIsNone(json.loads(self.request("GET", "/api/status", self.basic())[2])["last_run"])

    def test_no_secret_in_any_response(self):
        self.run_once()
        cookie = self.login()
        secrets = [HC_URL, "SECRET-uuid", DEVICE_TOKEN, "262-SECRET-sessionid", COOKIE_AT, "pw-SECRET",
                   PASSWORD, WEBHOOK]
        responses = [
            self.request("GET", "/", cookie),
            self.request("GET", "/api/status?log=1&lines=1000", cookie),
            self.request("GET", "/metrics", cookie),
            self.request("GET", "/login"),
            self.request("GET", "/healthz"),
            self.request("GET", "/api/status"),
            self.trigger(),
            self.trigger("wrong" * 10),
            self.request("POST", "/login", {"Content-Type": "application/x-www-form-urlencoded"}, "password=x"),
        ]
        self.assertTrue(any(b"***" in r[2] for r in responses))  # the log line was masked, not dropped
        for status, headers, body in responses:
            blob = body.decode("utf-8", "replace") + json.dumps(headers)
            for secret in secrets:
                self.assertNotIn(secret, blob)

    def test_metrics(self):
        self.run_once()
        self.assertEqual(self.request("GET", "/metrics")[0], 401)
        status, headers, body = self.request("GET", "/metrics", self.basic())
        self.assertEqual(status, 200)
        text = body.decode()
        self.assertIn("folder_sync_last_exit_code 2", text)
        self.assertIn("folder_sync_last_run_uploaded 7", text)
        self.assertIn("folder_sync_tracked_assets 99", text)
        self.assertIn('folder_sync_amazon_storage_bytes{category="photo"} 2048', text)
        self.assertIn("folder_sync_upload_window_open", text)


class TestMetricsOff(DashboardCase):
    def test_metrics_off_by_default(self):
        self.assertEqual(self.request("GET", "/metrics", self.basic())[0], 404)


class TestStatic(DashboardCase):
    def test_static_files(self):
        status, headers, body = self.request("GET", "/static/app.js")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/javascript"))
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        status, headers, _ = self.request("GET", dashboard.UI_SDK_PATH + "/web.js")
        self.assertEqual(status, 200)
        self.assertIn("max-age", headers["cache-control"])
        self.assertEqual(self.request("GET", dashboard.UI_SDK_PATH + "/web.css")[0], 200)
        self.assertEqual(self.request("GET", dashboard.UI_SDK_PATH + "/LICENSE")[0], 200)

    def test_path_traversal_blocked(self):
        for path in ("/static/../dashboard.py", "/static/%2e%2e/dashboard.py", "/static/..%2fdashboard.py",
                     "/static//etc/passwd", "/static/%2fetc%2fpasswd", "/static/./app.js",
                     "/static/app.js%00.css", "/../src/dashboard.py", "/static/"):
            self.assertEqual(self.request("GET", path)[0], 404, path)

    def test_html_escaped_template_values(self):
        self.assertEqual(dashboard._html_escape('<a href="x">\'&'), "&lt;a href=&quot;x&quot;&gt;&#x27;&amp;")


class TestVersionCheck(unittest.TestCase):
    def check(self, current, reply):
        def fetch():
            if isinstance(reply, Exception):
                raise reply
            return reply
        vc = dashboard.VersionCheck(current, fetch=fetch, clock=lambda: 1765300000)
        vc.check()
        return vc.status()

    def test_newer_release(self):
        s = self.check("0.3.0", {"tag_name": "v0.4.0",
                                 "html_url": "https://github.com/rcodehub/folder-amazon-sync/releases/tag/v0.4.0"})
        self.assertTrue(s["update_available"])
        self.assertEqual(s["latest"], "0.4.0")
        self.assertTrue(s["url"].endswith("/tag/v0.4.0"))
        self.assertIsNotNone(s["checked_at"])

    def test_same_or_older_release(self):
        self.assertFalse(self.check("0.3.0", {"tag_name": "v0.3.0"})["update_available"])
        self.assertFalse(self.check("0.10.0", {"tag_name": "v0.9.9"})["update_available"])

    def test_offline_or_bad_reply(self):
        s = self.check("0.3.0", OSError("offline"))
        self.assertTrue(s["check_failed"])
        self.assertFalse(s["update_available"])
        s = self.check("0.3.0", {"tag_name": "nightly", "html_url": "https://evil.example/"})
        self.assertTrue(s["check_failed"])
        self.assertTrue(s["url"].startswith("https://github.com/rcodehub/"))

    def test_foreign_link_is_replaced(self):
        s = self.check("0.3.0", {"tag_name": "v1.0.0", "html_url": "https://evil.example/x"})
        self.assertEqual(s["url"], dashboard.RELEASES_PAGE)

    def test_version_file_matches_repo(self):
        repo_version = (Path(__file__).resolve().parent.parent / "VERSION").read_text().strip()
        self.assertEqual(dashboard.read_version(), repo_version)


class TestScheduler(unittest.TestCase):
    def make(self, command, **env):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        environ = {"STATE_DIR": tmp, "PATH": os.environ.get("PATH", ""), **env}
        config = dashboard.Config(environ)
        scheduler = dashboard.Scheduler(command, config, env=environ)
        out = patch("sys.stdout", new_callable=lambda: open(os.devnull, "w"))
        out.start()
        self.addCleanup(out.stop)
        return scheduler

    def test_single_run_lock(self):
        s = self.make([sys.executable, "-c", "import time; time.sleep(1)"])
        s.next_run = time.time() + 3600
        t = threading.Thread(target=s.loop, daemon=True)
        t.start()
        self.assertEqual(s.request_now(False, "sync button"), "queued")
        self.assertEqual(s.request_now(True, "dry run button"), "busy")
        self.assertTrue(wait_for(lambda: s.snapshot()["current"] is not None))
        self.assertEqual(s.request_now(False, "sync button"), "busy")
        self.assertTrue(wait_for(lambda: s.snapshot()["last"] is not None))
        self.assertEqual(s.runs_started, 1)
        s.stop()
        t.join(5)
        self.assertFalse(t.is_alive())

    def test_nothing_runs_at_start_first_sync_one_interval_later(self):
        s = self.make([sys.executable, "-c", "pass"], SYNC_INTERVAL_HOURS="2")
        self.assertAlmostEqual(s.next_run, time.time() + 7200, delta=30)
        t = threading.Thread(target=s.loop, daemon=True)
        t.start()
        time.sleep(1.5)
        self.assertIsNone(s.snapshot()["last"])  # the container's start started nothing
        self.assertIsNone(s.snapshot()["current"])
        self.assertEqual(s.runs_started, 0)
        with s.cond:  # the interval has passed
            s.next_run = time.time()
            s.cond.notify_all()
        self.assertTrue(wait_for(lambda: s.snapshot()["last"] is not None))
        self.assertEqual(s.snapshot()["last"]["reason"], "schedule")
        self.assertAlmostEqual(s.next_run, time.time() + 7200, delta=30)
        s.stop()
        t.join(5)

    def test_dry_run_does_not_move_schedule(self):
        s = self.make([sys.executable, "-c", "pass"])
        s.next_run = due = time.time() + 3600
        t = threading.Thread(target=s.loop, daemon=True)
        t.start()
        s.request_now(True, "dry run button")
        self.assertTrue(wait_for(lambda: s.snapshot()["last"] is not None))
        self.assertEqual(s.next_run, due)
        s.stop()
        t.join(5)

    def test_stop_terminates_running_sync(self):
        code = "import signal, sys, time\nsignal.signal(signal.SIGTERM, lambda *a: sys.exit(143))\ntime.sleep(60)"
        s = self.make([sys.executable, "-c", code])
        t = threading.Thread(target=s.loop, daemon=True)
        t.start()
        s.request_now(False, "sync button")
        self.assertTrue(wait_for(lambda: s.snapshot()["current"] is not None))
        time.sleep(0.5)  # let the child install its handler
        started = time.time()
        s.stop(grace=5)
        t.join(5)
        self.assertLess(time.time() - started, 5)
        self.assertFalse(t.is_alive())
        self.assertEqual(s.snapshot()["last"]["exit_code"], 143)
        self.assertEqual(s.request_now(False, "x"), "stopping")

    def test_stop_kills_stubborn_sync(self):
        code = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)"
        s = self.make([sys.executable, "-c", code])
        t = threading.Thread(target=s.loop, daemon=True)
        t.start()
        s.request_now(False, "sync button")
        self.assertTrue(wait_for(lambda: s.snapshot()["current"] is not None))
        time.sleep(0.3)  # let the child install its handler
        s.stop(grace=0.5)
        t.join(5)
        self.assertEqual(s.snapshot()["last"]["exit_code"], -signal.SIGKILL)

    def test_missing_command(self):
        s = self.make(["/nonexistent/sync"])
        s._run({"dry_run": False, "reason": "schedule"})
        self.assertEqual(s.snapshot()["last"]["exit_code"], 127)


@unittest.skipUnless(hasattr(signal, "SIGTERM") and os.name == "posix", "POSIX only")
class TestProcessSigterm(unittest.TestCase):
    """dashboard.py as PID-1-like process: SIGTERM stops the server and the running sync."""

    def test_sigterm(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        app = tmp / "app"
        app.mkdir()
        shutil.copy(SRC / "dashboard.py", app / "dashboard.py")
        shutil.copytree(SRC / "static", app / "static", ignore=shutil.ignore_patterns("ui-sdk-web-*"))
        (app / "folder_sync.py").write_text(FAKE_SYNC)
        data = tmp / "data"
        data.mkdir()
        import socket
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        secret = "s" * 40
        env = {"VERSION_CHECK": "false", "PATH": os.environ.get("PATH", ""), "STATE_DIR": str(data), "DASHBOARD_PORT": str(port),
               "DASHBOARD_BIND": "127.0.0.1", "FAKE_SLEEP": "60", "FAKE_MARKER": str(tmp / "runs.txt"),
               "WEBHOOK_SECRET": secret, "WEBHOOK_DEBOUNCE_SECONDS": "0"}
        proc = subprocess.Popen([sys.executable, str(app / "dashboard.py")], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            def trigger():  # nothing runs at start: a webhook starts one
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                    conn.request("POST", "/api/trigger", body=b"{}", headers={
                        "Authorization": f"Bearer {secret}", "Content-Type": "application/json"})
                    return conn.getresponse().status in (200, 202)
                except OSError:
                    return False
            self.assertTrue(wait_for(trigger, timeout=10))
            self.assertTrue(wait_for(lambda: (tmp / "runs.txt").exists(), timeout=10))

            def healthy():
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                    conn.request("GET", "/healthz")
                    return conn.getresponse().status == 200
                except OSError:
                    return False
            self.assertTrue(wait_for(healthy))
            started = time.time()
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=12), 0)
            self.assertLess(time.time() - started, 10)
            self.assertTrue((tmp / "runs.txt.term").exists(), "the running sync got SIGTERM")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()


class TestConfig(unittest.TestCase):
    def test_validation(self):
        for env in ({"SYNC_INTERVAL_HOURS": "0"}, {"SYNC_INTERVAL_HOURS": "1.5"}, {"DASHBOARD_PORT": "99999"},
                    {"WEBHOOK_DEBOUNCE_SECONDS": "-1"}, {"WEBHOOK_DEBOUNCE_SECONDS": "601"}, {"METRICS": "maybe"}):
            with self.assertRaises(dashboard.ConfigError, msg=env):
                dashboard.Config(env)
        config = dashboard.Config({"SYNC_INTERVAL_HOURS": "08"})
        self.assertEqual(config.interval_hours, 8)
        self.assertEqual(config.debounce, 90)
        self.assertEqual(config.port, 8080)

    def test_secret_files(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("p" * 40 + "\n")
        self.addCleanup(os.unlink, f.name)
        config = dashboard.Config({"WEBHOOK_SECRET_FILE": f.name, "DASHBOARD_PASSWORD_FILE": f.name})
        self.assertEqual(config.webhook_secret, "p" * 40)
        self.assertEqual(config.password, "p" * 40)
        self.assertIn("p" * 40, config.secrets)

    def test_upload_window(self):
        from datetime import datetime, timezone
        at = datetime(2026, 1, 1, 23, 30, tzinfo=timezone.utc)
        self.assertTrue(dashboard.upload_window_state("23:00-06:00", "UTC", at)["open"])
        self.assertFalse(dashboard.upload_window_state("01:00-06:00", "UTC", at)["open"])
        self.assertTrue(dashboard.upload_window_state("", "UTC")["open"])
        self.assertTrue(dashboard.upload_window_state("bad", "UTC")["invalid"])

    def test_redactor(self):
        r = dashboard.Redactor({"topsecretvalue"})
        line = ("a topsecretvalue b x-api-key: abc Authorization: Bearer tok123 "
                "Cookie: session-id=111; ubid-acbde=222; at-main=333 http://me:pw@host/")
        out = r(line)
        for leaked in ("topsecretvalue", "abc", "tok123", "111", "222", "333", "me:pw"):
            self.assertNotIn(leaked, out)

    def test_recent_errors(self):
        lines = ["2026-01-01 00:00:00,1 [INFO] fine", "2026-01-01 00:00:01,1 [WARNING] careful",
                 "2026-01-01 00:00:02,1 [ERROR] broken"]
        errors = dashboard.recent_errors(lines, ["Error: SOURCE_DIR must be an absolute path"])
        self.assertEqual([e["level"] for e in errors], ["error", "error", "warning"])
        self.assertEqual(errors[0]["message"], "Error: SOURCE_DIR must be an absolute path")


class TestSyncStatusFile(unittest.TestCase):
    """The status helper in folder_sync.py."""

    def test_status_update_writes_0600_and_throttles(self):
        import folder_sync
        with tempfile.TemporaryDirectory() as tmp, patch("folder_sync.STATE_DIR", Path(tmp)):
            folder_sync._STATUS.clear()
            folder_sync.status_update(force=True, state="running", pid=1)
            path = Path(tmp) / "status.json"
            self.assertEqual(json.loads(path.read_text())["state"], "running")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            folder_sync.status_update(progress={"done": 1})  # throttled: in memory only
            self.assertNotIn("progress", json.loads(path.read_text()))
            folder_sync.status_update(force=True, state="finished")
            data = json.loads(path.read_text())
            self.assertEqual((data["state"], data["progress"], data["version"]), ("finished", {"done": 1}, 1))
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["status.json"])

    def test_status_update_never_raises(self):
        import folder_sync
        with patch("folder_sync.STATE_DIR", Path("/nonexistent/dir")):
            folder_sync.status_update(force=True, state="running")

    def test_main_writes_final_status(self):
        import folder_sync
        with tempfile.TemporaryDirectory() as tmp:
            env = {"SOURCE_DIR": os.path.join(tmp, "photos"),
                   "AP_ALBUM_NAME": "Echo", "STATE_DIR": tmp, "DRY_RUN": "true"}
            with patch.dict(os.environ, env, clear=True), \
                    patch("folder_sync.run", return_value=folder_sync.EXIT_DELETE_BLOCKED), \
                    patch("sys.stdout", new=io.StringIO()):
                code = folder_sync.main([])
            self.assertEqual(code, folder_sync.EXIT_DELETE_BLOCKED)
            data = json.loads((Path(tmp) / "status.json").read_text())
            self.assertEqual((data["state"], data["exit_code"], data["dry_run"]), ("finished", 2, True))


if __name__ == "__main__":
    unittest.main()


class TestLiveStatus(unittest.TestCase):
    def test_wipe_progress_and_steps_pass_through(self):
        clean = dashboard._clean_progress({"kind": "wipe", "what": "items", "done": 3, "total": 9, "photos": 120,
                                           "current": "P:/", "steps": ["A", "B"], "step": 2, "round": 1,
                                           "junk": [1]})
        self.assertEqual(clean, {"kind": "wipe", "what": "items", "done": 3, "total": 9, "photos": 120,
                                 "current": "P:/", "steps": ["A", "B"], "step": 2, "round": 1})
        self.assertNotIn("steps", dashboard._clean_progress({"steps": [1, 2]}))

    def test_activity_is_this_runs_latest_lines(self):
        lines = ["2026-12-13 10:00:00 [INFO] old run line",
                 "2026-12-13 10:00:01 [INFO] Folder-Amazon-Sync 1.6.0: moving EVERYTHING",
                 *[f"2026-12-13 10:00:{i:02d} [INFO] step {i}" for i in range(2, 9)],
                 "2026-12-13 10:00:09 [WARNING] careful", "not a log line"]
        out = dashboard.run_activity(lines)
        self.assertEqual(len(out), 5)
        self.assertEqual(out[-1], {"time": "10:00:09", "level": "warning", "text": "careful"})
        self.assertNotIn("old run line", [x["text"] for x in dashboard.run_activity(lines, limit=50)])


class TestChangelog(unittest.TestCase):
    def test_parse(self):
        text = """# Changelog

Intro text.

## [1.2.0] - 2026-12-15

### Added
- **Bold** feature with `code`,
  continued on the next line.
- Second.

### Fixed
- A fix.

## [1.1.0] - 2026-12-01
- No group.

## Links
- not a version
"""
        self.assertEqual(dashboard.parse_changelog(text), [
            {"version": "1.2.0", "date": "2026-12-15", "groups": [
                {"title": "Added", "items": ["**Bold** feature with `code`, continued on the next line.", "Second."]},
                {"title": "Fixed", "items": ["A fix."]}]},
            {"version": "1.1.0", "date": "2026-12-01", "groups": [{"title": "", "items": ["No group."]}]}])

    def test_the_real_changelog_parses_and_ships_in_the_image(self):
        root = Path(__file__).resolve().parent.parent
        versions = dashboard.parse_changelog((root / "CHANGELOG.md").read_text(encoding="utf-8"))
        self.assertEqual(versions[0]["version"], (root / "VERSION").read_text().strip())
        self.assertTrue(all(v["groups"] and all(g["items"] for g in v["groups"]) for v in versions), versions[:3])
        self.assertIn("CHANGELOG.md", (root / "Dockerfile").read_text())


class TestChangelogApi(DashboardCase):
    def test_needs_login_and_lists_versions(self):
        code, _, _ = self.request("GET", "/api/changelog")
        self.assertIn(code, (302, 401))
        code, _, body = self.request("GET", "/api/changelog", self.login())
        data = json.loads(body)
        self.assertEqual(code, 200)
        self.assertEqual(data["current"], dashboard.read_version())
        self.assertEqual(data["versions"][0]["version"], data["current"])
