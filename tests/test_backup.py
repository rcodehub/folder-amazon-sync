"""Backup and restore on the Settings tab, and the host-name check of an open dashboard."""
import io
import json
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dashboard import DashboardCase, dashboard  # noqa: E402

STATE = {"version": 1, "synced": {"a.jpg": "N1", "b/c.jpg": "N2"}, "files": {}}


def make_zip(files, manifest=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        if manifest is not False:
            z.writestr("manifest.json", json.dumps(manifest or {"app": "Folder-Amazon-Sync", "format": 1}))
        for name, data in files.items():
            z.writestr(name, data if isinstance(data, (str, bytes)) else json.dumps(data))
    return buf.getvalue()


class BackupCase(DashboardCase):
    def setUp(self):
        super().setUp()
        self.sd = self.scheduler.config.state_dir
        (self.sd / "state.json").write_text(json.dumps(STATE))
        (self.sd / "amazon_index.json").write_text(json.dumps({"items": {"N1": {}}}))
        (self.sd / "ui.json").write_text(json.dumps({"theme": "ocean"}))
        (self.sd / "auth.json").write_text(json.dumps({"hash": "x"}))
        (self.sd / "folder-sync.log").write_text("log line\n")
        self.app.store.save(self.app.config.values())  # as after the first start
        self.cookie = self.login()
        self.auth = {**self.cookie, "X-CSRF-Token": self.csrf_for(self.cookie)}

    def download(self, signin=False):
        code, headers, body = self.request("GET", f"/api/backup?signin={int(signin)}", self.cookie)
        self.assertEqual(code, 200, body)
        return headers, body

    def restore(self, data, signin=False, headers=None):
        code, _, body = self.request("POST", f"/api/restore?signin={int(signin)}",
                                     {**(headers if headers is not None else self.auth),
                                      "Content-Type": "application/zip"}, data)
        return code, json.loads(body or b"{}")


class TestBackup(BackupCase):
    def test_download_holds_what_the_sync_knows(self):
        headers, body = self.download()
        self.assertEqual(headers["content-type"], "application/zip")
        self.assertIn("attachment; filename=\"folder-amazon-sync-backup-", headers["content-disposition"])
        self.assertEqual(headers["cache-control"], "no-store")
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            names = set(z.namelist())
            manifest = json.loads(z.read("manifest.json"))
        self.assertTrue({"manifest.json", "state.json", "amazon_index.json", "ui.json", "settings.json"} <= names)
        # never: the password, the log, the sign-in unless asked for
        self.assertFalse({"auth.json", "folder-sync.log", "amazon_device.json"} & names)
        self.assertEqual((manifest["app"], manifest["photos"], manifest["signin"]), ("Folder-Amazon-Sync", 2, False))
        self.assertEqual(list(self.sd.glob(".backup-*")), [])  # temp file removed

    def test_signin_only_when_asked(self):
        _, body = self.download(signin=True)
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            self.assertIn("amazon_device.json", z.namelist())

    def test_needs_sign_in(self):
        self.assertEqual(self.request("GET", "/api/backup")[0], 401)


class TestRestore(BackupCase):
    def test_round_trip_replaces_files_and_keeps_a_copy(self):
        _, body = self.download()
        (self.sd / "state.json").write_text(json.dumps({"version": 1, "synced": {}}))
        (self.sd / "conflict_decisions.json").write_text("{}")  # not in the backup: removed
        (self.sd / "previews").mkdir()
        (self.sd / "previews" / "x.jpg").write_bytes(b"x")
        code, result = self.restore(body)
        self.assertEqual(code, 200, result)
        self.assertEqual((result["status"], result["photos"], result["signin"]), ("restored", 2, False))
        self.assertEqual(json.loads((self.sd / "state.json").read_text())["synced"], STATE["synced"])
        self.assertFalse((self.sd / "conflict_decisions.json").exists())
        self.assertFalse((self.sd / "previews").exists())
        self.assertEqual(oct((self.sd / "state.json").stat().st_mode & 0o777), "0o600")
        self.assertTrue((self.sd / "auth.json").exists())  # the password is untouched
        [kept] = (self.sd / "backups").glob("before-restore-*.zip")
        with zipfile.ZipFile(kept) as z:
            self.assertEqual(json.loads(z.read("state.json"))["synced"], {})
        self.assertEqual(list(self.sd.glob(".restore-*")), [])

    def test_settings_are_applied_at_once(self):
        _, body = self.download()
        self.assertEqual(self.app.config.interval_hours, 6)
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            files = {n: z.read(n) for n in z.namelist() if n != "manifest.json"}
        settings = json.loads(files["settings.json"])
        settings["values"]["SYNC_INTERVAL_HOURS"] = "12"
        files["settings.json"] = json.dumps(settings)
        code, result = self.restore(make_zip(files))
        self.assertEqual(code, 200, result)
        self.assertEqual(self.app.config.interval_hours, 12)

    def test_signin_restored_only_when_asked(self):
        _, body = self.download(signin=True)
        device = self.sd / "amazon_device.json"
        original = device.read_text()
        device.write_text(json.dumps({"tld": "de", "refresh_token": "other"}))
        self.assertFalse(self.restore(body)[1]["signin"])
        self.assertIn("other", device.read_text())
        code, result = self.restore(body, signin=True)
        self.assertTrue(result["signin"])
        self.assertEqual(device.read_text(), original)

    def test_refuses_bad_files(self):
        before = (self.sd / "state.json").read_text()
        cases = [
            (b"not a zip", "not a zip file"),
            (make_zip({"state.json": STATE}, manifest=False), "no manifest"),
            (make_zip({"state.json": STATE}, {"app": "Other", "format": 1}), "not a Folder-Amazon-Sync backup"),
            (make_zip({"state.json": STATE}, {"app": "Folder-Amazon-Sync", "format": 2}), "newer version"),
            (make_zip({"state.json": STATE, "../evil.json": {}}), "shouldn't"),
            (make_zip({"state.json": STATE, "auth.json": {}}), "shouldn't"),
            (make_zip({"state.json": "{broken"}), "damaged"),
            (make_zip({"ui.json": {}}), "no sync state"),
            (make_zip({"state.json": {"version": 99}}), "different version"),
            (make_zip({"state.json": STATE, "settings.json": {"values": {"SYNC_INTERVAL_HOURS": "0"}}}),
             "can't be used"),
        ]
        for data, message in cases:
            with self.subTest(message=message):
                code, result = self.restore(data)
                self.assertEqual(code, 400)
                self.assertIn(message, result["error"])
        self.assertEqual((self.sd / "state.json").read_text(), before)
        self.assertFalse((self.sd / "backups").exists())  # nothing was replaced

    def test_needs_csrf_and_a_file(self):
        data = make_zip({"state.json": STATE})
        self.assertEqual(self.restore(data, headers={})[0], 401)
        self.assertEqual(self.restore(data, headers=self.cookie)[0], 403)
        self.assertEqual(self.restore(b"")[0], 400)
        self.assertEqual(self.request("GET", "/api/restore", self.cookie)[0], 405)

    def test_refused_while_a_run_is_busy(self):
        self.scheduler.current = {"reason": "schedule"}
        code, result = self.restore(make_zip({"state.json": STATE}))
        self.assertEqual(code, 400)
        self.assertIn("run is busy", result["error"])
        self.scheduler.current = None

    def test_scheduler_waits_while_held(self):
        self.assertTrue(self.scheduler.hold())
        self.assertFalse(self.scheduler.hold())
        self.assertEqual(self.scheduler.request_now(False, "sync button"), "queued")
        job = self.scheduler.pending
        self.scheduler.pending = None
        self.scheduler._run(job)  # picked just before the hold: put back, not run
        self.assertEqual(self.runs(), [])
        self.assertIs(self.scheduler.pending, job)
        self.scheduler.release()

    def test_page_has_the_panel(self):
        page = self.request("GET", "/", self.cookie)[2]
        self.assertIn(b'id="backup-download"', page)
        self.assertIn(b'id="restore-file"', page)


class TestOpenDashboardHostCheck(DashboardCase):
    password = None

    def test_local_names_only(self):
        for host in ("192.168.1.20:8080", "127.0.0.1", "[::1]:8080", "tower:8080", "tower.local",
                     "photos.lan", "nas.home.arpa:8080", "tower.tail1234.ts.net", "tower.tail1234.ts.net:8080"):
            with self.subTest(host=host):
                self.assertEqual(self.request("GET", "/api/status", {"Host": host})[0], 200)
        for host in ("evil.example.com", "evil.example.com:8080", "1.2.3.4.nip.io"):
            with self.subTest(host=host):
                code, _, body = self.request("GET", "/api/status", {"Host": host})
                self.assertEqual(code, 403)
                self.assertIn(b"DASHBOARD_ALLOWED_HOSTS", body)
        self.assertEqual(self.request("GET", "/healthz", {"Host": "evil.example.com"})[0], 200)
        self.assertEqual(self.request("POST", "/api/sync", {"Host": "evil.example.com"}, {})[0], 403)

    def test_allowed_hosts(self):
        self.assertTrue(dashboard.local_host("photos.example.com", ("photos.example.com",)))
        self.assertTrue(dashboard.local_host("a.home.example.com:443", ("*.home.example.com",)))
        self.assertFalse(dashboard.local_host("home.example.com.evil.net", ("*.home.example.com",)))
        self.assertEqual(dashboard.parse_allowed_hosts(" A.example.com., *.b.org "), ("a.example.com", "*.b.org"))


class TestPasswordDashboardAnyName(DashboardCase):
    def test_any_name_with_a_password(self):
        # with a password, a reverse proxy name works without DASHBOARD_ALLOWED_HOSTS
        self.assertEqual(self.request("GET", "/api/status", {**self.basic(), "Host": "photos.example.com"})[0], 200)
