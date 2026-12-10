"""Clear log on the Log tab: endpoint, files, Recent errors and page."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dashboard import DashboardCase  # noqa: E402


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
