"""Dashboard password: set, change and remove it on the dashboard (hashed in auth.json)."""

import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_dashboard import PASSWORD, DashboardCase  # noqa: E402
import dashboard  # noqa: E402

NEW = "a-much-better-passphrase"


class PasswordCase(DashboardCase):
    def post_password(self, body, headers):
        status, h, data = self.request("POST", "/api/password", headers, body)
        return status, h, json.loads(data or b"{}")

    def basic_for(self, password):
        return {"Authorization": "Basic " + base64.b64encode(f"x:{password}".encode()).decode()}

    def session_headers(self):
        cookie = self.login()
        return cookie, {**cookie, "X-CSRF-Token": self.csrf_for(cookie), "Origin": f"http://127.0.0.1:{self.port}"}

    def auth_file(self):
        return json.loads((self.state / "auth.json").read_text())


class TestChangePassword(PasswordCase):
    def test_change(self):
        cookie, headers = self.session_headers()
        status, h, body = self.post_password({"current": PASSWORD, "new": NEW}, headers)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "set")
        # stored only as a hash
        saved = self.auth_file()
        self.assertTrue(saved["hash"].startswith("pbkdf2_sha256$"))
        self.assertNotIn(NEW, (self.state / "auth.json").read_text())
        self.assertEqual(oct((self.state / "auth.json").stat().st_mode & 0o777), "0o600")
        # the old session ended; the requester got a new one
        self.assertEqual(self.request("GET", "/api/status", cookie)[0], 401)
        new_cookie = {"Cookie": h["set-cookie"].split(";")[0]}
        self.assertEqual(self.request("GET", "/api/status", new_cookie)[0], 200)
        # old password no longer works, the new one does
        self.assertEqual(self.request("GET", "/api/status", self.basic_for(PASSWORD))[0], 401)
        self.assertEqual(self.request("GET", "/api/status", self.basic_for(NEW))[0], 200)
        self.password = NEW
        self.login()

    def test_needs_the_current_password(self):
        _, headers = self.session_headers()
        status, _, body = self.post_password({"current": "wrong-one", "new": NEW}, headers)
        self.assertEqual(status, 403)
        self.assertIn("current", body["errors"])
        status, _, body = self.post_password({"new": NEW}, headers)
        self.assertEqual(status, 403)
        self.assertFalse((self.state / "auth.json").exists())

    def test_wrong_current_password_is_throttled(self):
        _, headers = self.session_headers()
        for _ in range(dashboard.LOGIN_MAX_FAILURES):
            self.post_password({"current": "wrong-one", "new": NEW}, headers)
        status, _, _ = self.post_password({"current": PASSWORD, "new": NEW}, headers)
        self.assertEqual(status, 429)

    def test_too_short(self):
        _, headers = self.session_headers()
        status, _, body = self.post_password({"current": PASSWORD, "new": "short"}, headers)
        self.assertEqual(status, 400)
        self.assertIn("new", body["errors"])

    def test_needs_csrf_and_login(self):
        cookie, _ = self.session_headers()
        self.assertEqual(self.post_password({"current": PASSWORD, "new": NEW}, cookie)[0], 403)
        self.assertEqual(self.post_password({"current": PASSWORD, "new": NEW}, {})[0], 401)

    def test_remove(self):
        _, headers = self.session_headers()
        status, _, body = self.post_password({"current": PASSWORD, "new": ""}, headers)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.auth_file()["hash"], None)
        _, _, data = self.request("GET", "/api/status")
        self.assertEqual(json.loads(data)["auth"], "none")  # open now
        # the container variable does not come back after a restart
        self.assertEqual(dashboard.Dashboard(self.config, self.scheduler).auth_enabled, False)


class TestSetPasswordWhenOpen(PasswordCase):
    password = None

    def test_set_from_open_dashboard(self):
        token = self.csrf_for({})
        status, h, body = self.post_password({"new": NEW}, {"X-CSRF-Token": token})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.request("GET", "/api/status")[0], 401)
        self.assertEqual(self.request("GET", "/api/status", {"Cookie": h["set-cookie"].split(";")[0]})[0], 200)

    def test_nothing_to_remove(self):
        status, _, _ = self.post_password({"new": ""}, {"X-CSRF-Token": self.csrf_for({})})
        self.assertEqual(status, 400)


class TestStartingPassword(DashboardCase):
    def test_variable_is_copied_once(self):
        env = {"STATE_DIR": str(self.state), "DASHBOARD_PASSWORD": PASSWORD}
        dashboard.ensure_settings(env)
        stored = json.loads((self.state / "auth.json").read_text())["hash"]
        self.assertTrue(dashboard.verify_password(PASSWORD, stored))
        dashboard.ensure_settings({**env, "DASHBOARD_PASSWORD": "something-else-entirely"})
        self.assertEqual(json.loads((self.state / "auth.json").read_text())["hash"], stored)

    def test_no_variable_no_file(self):
        dashboard.ensure_settings({"STATE_DIR": str(self.state)})
        self.assertFalse((self.state / "auth.json").exists())

    def test_hash_roundtrip(self):
        stored = dashboard.hash_password("correct horse")
        self.assertTrue(dashboard.verify_password("correct horse", stored))
        self.assertFalse(dashboard.verify_password("correct horsE", stored))
        self.assertFalse(dashboard.verify_password("x", "garbage"))


if __name__ == "__main__":
    import unittest
    unittest.main()
