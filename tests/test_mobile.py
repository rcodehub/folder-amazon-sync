"""The phone view: /m, the automatic switch for phones at "/", and the way back to the full dashboard."""

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_dashboard import DashboardCase  # noqa: E402

IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
ANDROID = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
IPAD = "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
ANDROID_TABLET = "Mozilla/5.0 (Linux; Android 14; SM-X710) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
DESKTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


class MobileCase(DashboardCase):
    def get(self, path, agent=DESKTOP, cookie=None):
        headers = {"User-Agent": agent}
        if cookie:
            headers["Cookie"] = cookie
        return self.request("GET", path, headers)

    def authed(self, agent, extra=""):
        session = self.login()["Cookie"]
        return self.get("/", agent, session + extra)


class TestPhoneSwitch(MobileCase):
    def test_phones_are_sent_to_the_phone_view(self):
        for agent in (IPHONE, ANDROID):
            status, headers, _ = self.authed(agent)
            self.assertEqual(status, 303, agent)
            self.assertEqual(headers["location"], "/m")

    def test_computers_and_tablets_keep_the_full_dashboard(self):
        for agent in (DESKTOP, IPAD, ANDROID_TABLET):
            status, _, body = self.authed(agent)
            self.assertEqual(status, 200, agent)
            self.assertIn(b"/static/app.js", body)

    def test_full_dashboard_choice_is_remembered_for_phones(self):
        status, headers, _ = self.get("/?view=desktop", IPHONE)
        self.assertEqual((status, headers["location"]), (303, "/"))
        cookie = headers["set-cookie"]
        self.assertIn("fas_view=desktop", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        status, _, body = self.authed(IPHONE, "; fas_view=desktop")
        self.assertEqual(status, 200)
        self.assertIn(b"/static/app.js", body)

    def test_opening_the_phone_view_clears_the_choice(self):
        session = self.login()["Cookie"]
        status, headers, body = self.get("/m", IPHONE, session + "; fas_view=desktop")
        self.assertEqual(status, 200)
        self.assertIn("fas_view=;", headers["set-cookie"])
        self.assertIn("Max-Age=0", headers["set-cookie"])

    def test_the_view_cookie_does_not_skip_the_sign_in(self):
        status, headers, _ = self.get("/", IPHONE, "fas_view=desktop")
        self.assertEqual(status, 303)
        self.assertEqual(headers["location"], "/login")


class TestPhonePage(MobileCase):
    def test_needs_a_sign_in(self):
        status, headers, _ = self.get("/m", IPHONE)
        self.assertEqual(status, 303)
        self.assertEqual(headers["location"], "/login")

    def test_page_is_served_with_a_csrf_token_and_no_inline_code(self):
        session = self.login()["Cookie"]
        status, headers, body = self.get("/m", IPHONE, session)
        self.assertEqual(status, 200)
        text = body.decode()
        self.assertRegex(text, r'name="csrf-token" content="[^"{]{10,}"')
        self.assertIn("/static/m.js", text)
        self.assertIn("/static/m.css", text)
        self.assertNotIn("{{", text)
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>\s*\S", text))  # no inline script
        self.assertNotRegex(text, r"\sstyle=|\sonclick=")
        self.assertIn("script-src 'self'", headers["content-security-policy"])

    def test_the_page_works_for_any_agent(self):
        session = self.login()["Cookie"]
        self.assertEqual(self.get("/m", DESKTOP, session)[0], 200)

    def test_page_script_and_style_are_served(self):
        for path in ("/static/m.js", "/static/m.css", "/static/m-conflicts.js"):
            self.assertEqual(self.request("GET", path)[0], 200, path)

    def test_every_element_the_script_uses_exists(self):
        root = Path(__file__).resolve().parent.parent / "src" / "static"
        html = (root / "m.html").read_text()
        js = (root / "m.js").read_text() + (root / "m-conflicts.js").read_text()
        ids = set(re.findall(r'\bid="([^"]+)"', html))
        used = set(re.findall(r'\$\("([^"]+)"\)', js))
        used |= set(re.findall(r'"(m-conflicts-[a-z-]+)"', js))  # ids listed in arrays
        self.assertEqual(sorted(used - ids), [])
        self.assertEqual(sorted(i for i in ids if len(re.findall(r'\bid="%s"' % re.escape(i), html)) > 1), [])


class TestDesktopLink(MobileCase):
    def test_full_dashboard_links_to_the_phone_view_which_clears_the_choice(self):
        session = self.login()["Cookie"]
        status, _, body = self.get("/", DESKTOP, session + "; fas_view=desktop")
        self.assertEqual(status, 200)
        self.assertIn(b'href="/m"', body)
        status, headers, _ = self.get("/m", DESKTOP, session + "; fas_view=desktop")  # what the link opens
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", headers["set-cookie"])
        status, headers, _ = self.get("/", IPHONE, session)  # after that, phones switch again
        self.assertEqual((status, headers["location"]), (303, "/m"))


if __name__ == "__main__":
    unittest.main()
