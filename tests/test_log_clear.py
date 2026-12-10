"""Clear log on the Log tab: endpoint, files, Recent errors and page."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dashboard import DashboardCase, dashboard  # noqa: E402


class TestClearLog(DashboardCase):
    def test_clear_log(self):
        sd = self.scheduler.config.state_dir
        log = sd / "folder-sync.log"
        log.write_text("2026-12-10 03:00:00,000 [ERROR] Upload of a.jpg failed: boom\n"
                       "2026-12-10 03:00:01,000 [INFO] Done\n")
        (sd / "folder-sync.log.1").write_text("old\n")
        self.scheduler.output.append("Error: something")
        cookie = self.login()
        status = json.loads(self.request("GET", "/api/status?log=1&lines=50", cookie)[2])
        self.assertEqual(len(status["log"]), 2)
        self.assertTrue(status["recent_errors"])

        self.assertEqual(self.request("POST", "/api/log/clear", {}, {})[0], 401)
        self.assertEqual(self.request("POST", "/api/log/clear", cookie, {})[0], 403)
        self.assertEqual(self.request("GET", "/api/log/clear", cookie)[0], 405)
        self.assertTrue(log.read_text())
        code, _, body = self.request("POST", "/api/log/clear", {**cookie, "X-CSRF-Token": self.csrf_for(cookie)}, {})
        self.assertEqual((code, json.loads(body)), (200, {"status": "cleared"}))
        self.assertEqual(log.read_text(), "")
        self.assertFalse((sd / "folder-sync.log.1").exists())
        status = json.loads(self.request("GET", "/api/status?log=1&lines=50", cookie)[2])
        self.assertEqual((status["log"], status["recent_errors"]), ([], []))

    def test_clear_without_a_log_file(self):
        cookie = self.login()
        code = self.request("POST", "/api/log/clear", {**cookie, "X-CSRF-Token": self.csrf_for(cookie)}, {})[0]
        self.assertEqual(code, 200)

    def test_page_has_the_button(self):
        page = self.request("GET", "/", self.login())[2]
        self.assertIn(b'id="clear-log-confirm"', page)
        self.assertIn(b'class="log-jump"', page)


class TestClearErrors(DashboardCase):
    def test_clear_hides_old_errors_only(self):
        sd = self.scheduler.config.state_dir
        log = sd / "folder-sync.log"
        log.write_text("2026-12-10 03:00:00,000 [ERROR] old one\n2026-12-10 03:00:05,000 [WARNING] old two\n")
        self.scheduler.output.append("Error: config problem")
        cookie = self.login()
        status = lambda: json.loads(self.request("GET", "/api/status", cookie)[2])  # noqa: E731
        self.assertEqual(len(status()["recent_errors"]), 3)
        self.assertEqual(self.request("POST", "/api/errors/clear", cookie, {})[0], 403)
        code = self.request("POST", "/api/errors/clear", {**cookie, "X-CSRF-Token": self.csrf_for(cookie)}, {})[0]
        self.assertEqual(code, 200)
        self.assertEqual(status()["recent_errors"], [])
        self.assertIn("old one", log.read_text())  # the log itself is kept
        with open(log, "a") as f:
            f.write("2026-12-10 03:01:00,000 [ERROR] new one\n")
        self.assertEqual([e["message"] for e in status()["recent_errors"]], ["new one"])
        # Clear log resets it
        self.request("POST", "/api/log/clear", {**cookie, "X-CSRF-Token": self.csrf_for(cookie)}, {})
        self.assertFalse((sd / "errors_cleared.json").exists())

    def test_status_reports_the_mode(self):
        cookie = self.login()
        self.assertEqual(json.loads(self.request("GET", "/api/status", cookie)[2])["mode"], "backup")
        page = self.request("GET", "/", cookie)[2]
        for marker in (b'id="btn-clear-errors"', b'id="mode-badge"', b'class="action-grid"', b'id="sync-desc"'):
            self.assertIn(marker, page)
        self.assertNotIn(b'id="webhook"', page)


class TestThemes(DashboardCase):
    def test_server_accepts_every_theme_in_theme_js(self):
        import re
        block = (Path(dashboard.__file__).parent / "static" / "theme.js").read_text()
        block = block[block.index("const THEMES"):block.index("const FONTS")]
        ids = re.findall(r'\{ id: "([a-z]+)", name', block)
        self.assertEqual(len(ids), 21)
        self.assertEqual(set(ids), set(dashboard.LOOK_CHOICES["theme"]))
        for color in re.findall(r'"(#[^"]*)"', block):
            self.assertRegex(color, r"^#[0-9a-f]{6}$")


class TestFonts(DashboardCase):
    def test_server_accepts_every_font_in_theme_js(self):
        import re
        js = (Path(dashboard.__file__).parent / "static" / "theme.js").read_text()
        block = js[js.index("const FONTS = {"):js.index("const FONT_NAMES")]
        keys = re.findall(r"^\s+(\w+): ", block, re.M)
        self.assertGreaterEqual(len(keys), 20)
        self.assertEqual(set(keys) | {""}, set(dashboard.LOOK_CHOICES["font"]))
        self.assertIn("verdana", keys)
        self.assertIn("arial", keys)
