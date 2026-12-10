"""Device login (folder sync): registration, cookie exchange before each run, deregistration (HTTP mocked)."""

import base64
import hashlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import ACCESS, CODE, REFRESH, AmazonBackend, FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402

# The simulated Amazon (amazon_fake.AmazonBackend) includes the identity endpoints.
IdentityBackend = AmazonBackend


class TestLoginUrl(unittest.TestCase):
    def test_pkce_and_client_id(self):
        url = folder_sync.device_login_url("de", "SERIAL1", "verifier-123")
        parts = urlsplit(url)
        self.assertEqual((parts.scheme, parts.netloc, parts.path), ("https", "www.amazon.de", "/ap/signin"))
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        expected = base64.urlsafe_b64encode(hashlib.sha256(b"verifier-123").digest()).rstrip(b"=").decode()
        self.assertEqual(q["openid.oa2.code_challenge"], expected)
        self.assertEqual(q["openid.oa2.code_challenge_method"], "S256")
        self.assertEqual(q["openid.oa2.client_id"], "device:" + b"SERIAL1#A2CZJZGLK2JJVM".hex())
        self.assertEqual(q["openid.return_to"], "https://www.amazon.de/ap/maplanding")
        self.assertEqual(q["openid.assoc_handle"], "amzn_audible_ios_de")
        self.assertEqual(q["marketPlaceId"], "AN7V1F1VY261K")

    def test_unknown_marketplace(self):
        with self.assertRaises(folder_sync.ConfigError):
            folder_sync.device_login_url("co.jp", "S", "v")


class TestParseCode(unittest.TestCase):
    def test_full_address(self):
        url = ("https://www.amazon.de/ap/maplanding?openid.assoc_handle=amzn_audible_ios_de"
               f"&openid.oa2.authorization_code={CODE}&openid.mode=id_res")
        self.assertEqual(folder_sync.parse_authorization_code(f"  {url}\n", "de"), CODE)

    def test_bare_code(self):
        self.assertEqual(folder_sync.parse_authorization_code(CODE, "de"), CODE)

    def test_rejects_other_hosts_and_garbage(self):
        for bad in (f"https://evil.example/ap/maplanding?openid.oa2.authorization_code={CODE}",
                    f"http://www.amazon.de/ap/maplanding?openid.oa2.authorization_code={CODE}",
                    "https://www.amazon.de/ap/maplanding?openid.mode=cancel",
                    "abc", "code with spaces in it"):
            with self.assertRaises(ValueError, msg=bad):
                folder_sync.parse_authorization_code(bad, "de")


class DeviceTestCase(FolderTestCase):
    def setUp(self):
        super().setUp()
        self.backend = IdentityBackend()
        self.device_file.unlink()  # each test signs in (or not) itself

    def run_cli(self, command, pasted=""):
        with patch.dict(os.environ, self.env, clear=True), \
                patch("folder_sync.urlopen", self.backend), \
                patch("folder_sync.getpass.getpass", return_value=pasted), \
                patch("sys.stdout", new_callable=io.StringIO) as out, \
                patch("sys.stderr", new_callable=io.StringIO) as err:
            code = folder_sync.main([command])
        self.output = out.getvalue() + err.getvalue()
        return code

    def assert_no_secrets_in_output(self):
        for secret in (REFRESH, ACCESS, CODE, "fresh-x-secret", "fresh-session-token", "fresh-at-"):
            self.assertNotIn(secret, self.output)
        log_file = self.state_dir / "folder-sync.log"
        if log_file.exists():
            text = log_file.read_text()
            for secret in (REFRESH, "fresh-x-secret", "fresh-session-token"):
                self.assertNotIn(secret, text)


class TestDeviceSync(DeviceTestCase):
    def test_run_uses_fresh_cookies(self):
        self.write_device()
        self.put("a.jpg")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.exchanges, 1)
        headers = self.backend.drive_headers()
        self.assertTrue(headers)
        cookie = headers[0]["Cookie"]
        self.assertIn("at-acbde=Atza|fresh-at-1", cookie)
        self.assertIn('x-acbde="fresh-x-secret"', cookie)
        self.assertIn("session-token=fresh-session-token", cookie)
        self.assertIn("ubid-acbde=ubid-fresh", cookie)
        # session-id is not part of the exchange reply: taken over from the registration
        self.assertIn("session-id=262-5555555-6666666", cookie)
        self.assertEqual(headers[0]["X-amzn-sessionid"], "262-5555555-6666666")
        self.assertIn("fresh cookies from the device login", self.output)
        self.assert_no_secrets_in_output()

    def test_revoked_device_is_auth_error(self):
        self.write_device()
        self.put("a.jpg")
        self.backend.exchange_status = 400
        self.assertEqual(self.run_sync(), folder_sync.EXIT_AUTH)
        self.assertIn("the sign-in expired or the device was removed", self.output)
        self.assertIn("Sign in to Amazon", self.output)
        self.assertIn("token revoked", self.output)
        self.assertEqual(self.backend.amazon_writes(), [])
        self.assert_no_secrets_in_output()

    def test_throttling_is_not_auth_error(self):
        self.write_device()
        self.put("a.jpg")
        self.backend.exchange_status = 429
        self.assertEqual(self.run_sync(), folder_sync.EXIT_ERROR)

    def test_wrong_tld_or_corrupt_file(self):
        self.write_device(tld="fr")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_ERROR)
        self.assertIn("AP_TLD", self.output)
        self.device_file.write_text("{broken")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_ERROR)
        self.assertIn("amazon-login", self.output)

    def test_not_signed_in(self):
        self.put("a.jpg")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_AUTH)
        self.assertIn("Not signed in to Amazon yet", self.output)
        self.assertIn("Sign in to Amazon", self.output)
        self.assertEqual(self.backend.calls, [])  # no Amazon request at all
        status = json.loads((self.state_dir / "status.json").read_text())
        self.assertEqual(status["exit_code"], folder_sync.EXIT_AUTH)
        self.assertTrue(status["summary"]["not_signed_in"])

    def test_cookie_settings_are_ignored(self):
        self.env.update({"AP_SESSION_ID": "262-1", "AP_UBID_VALUE": "u", "AP_AT_VALUE": "Atza|x"})
        self.put("a.jpg")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_AUTH)
        self.assertIn("Not signed in", self.output)

    def test_unsupported_marketplace(self):
        self.assertEqual(self.run_sync(AP_TLD="com.mx"), folder_sync.EXIT_ERROR)
        self.assertIn("AP_TLD must be one of", self.output)


class TestLoginCommand(DeviceTestCase):
    MAPLANDING = f"https://www.amazon.de/ap/maplanding?openid.oa2.authorization_code={CODE}&openid.mode=id_res"

    def test_login_registers_and_saves(self):
        self.assertEqual(self.run_cli("amazon-login", self.MAPLANDING), folder_sync.EXIT_OK, self.output)
        data = json.loads(self.device_file.read_text())
        self.assertEqual(data["refresh_token"], REFRESH)
        self.assertEqual(data["tld"], "de")
        self.assertEqual(data["base_cookies"], {"session-id": "262-5555555-6666666",
                                                "ubid-acbde": "ubid-from-registration"})
        self.assertEqual(self.device_file.stat().st_mode & 0o777, 0o600)
        auth = self.backend.register_body["auth_data"]
        self.assertEqual(auth["authorization_code"], CODE)
        self.assertEqual(auth["client_id"], folder_sync.device_client_id(data["device_serial"]))
        # the verifier sent at registration matches the challenge in the printed sign-in address
        url = next(line for line in self.output.splitlines() if line.startswith("https://www.amazon.de/ap/signin"))
        challenge = parse_qs(urlsplit(url).query)["openid.oa2.code_challenge"][0]
        self.assertEqual(folder_sync._b64url(hashlib.sha256(auth["code_verifier"].encode()).digest()), challenge)
        self.assertIn("Tobias' Audible for iPhone", self.output)
        self.assertEqual(self.backend.deregistered, [])
        self.assert_no_secrets_in_output()

    def test_login_rejected_by_drive_removes_device(self):
        self.backend.drive_rejects = True
        self.assertEqual(self.run_cli("amazon-login", self.MAPLANDING), folder_sync.EXIT_AUTH)
        self.assertFalse(self.device_file.exists())
        self.assertEqual(self.backend.deregistered, [f"Bearer {ACCESS}"])
        self.assertIn("Nothing was saved", self.output)
        self.assert_no_secrets_in_output()

    def test_login_with_expired_code(self):
        self.backend.register_status = 400
        self.assertEqual(self.run_cli("amazon-login", self.MAPLANDING), folder_sync.EXIT_AUTH)
        self.assertIn("code expired", self.output)
        self.assertFalse(self.device_file.exists())

    def test_login_with_wrong_paste(self):
        self.assertEqual(self.run_cli("amazon-login", "https://www.amazon.de/"), folder_sync.EXIT_ERROR)
        self.assertFalse(self.device_file.exists())

    def test_login_again_replaces_previous_device(self):
        self.write_device(refresh_token="Atnr|old-refresh-token")
        self.assertEqual(self.run_cli("amazon-login", self.MAPLANDING), folder_sync.EXIT_OK, self.output)
        self.assertEqual(json.loads(self.device_file.read_text())["refresh_token"], REFRESH)
        self.assertEqual(len(self.backend.deregistered), 1)
        self.assertIn("Removed the previous device", self.output)

    def test_logout(self):
        self.write_device()
        self.assertEqual(self.run_cli("amazon-logout"), folder_sync.EXIT_OK, self.output)
        self.assertFalse(self.device_file.exists())
        self.assertEqual(self.backend.deregistered, [f"Bearer {ACCESS}"])
        self.assert_no_secrets_in_output()

    def test_unknown_command(self):
        self.assertEqual(self.run_cli("amazon-dance"), folder_sync.EXIT_ERROR)
        self.assertIn("Usage", self.output)


if __name__ == "__main__":
    unittest.main()
