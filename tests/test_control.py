"""Pause, resume and stop (signals from the dashboard) and progress reporting."""

import json
import os
import signal
import sys
import threading
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402

PHONE = b"\xff\xd8phone-photo" * 50


class ControlCase(FolderTestCase):
    def after_uploads(self, n, action):
        """Run `action` (in the main thread, inside the run) after the n-th upload."""
        original = self.backend.upload
        count = {"n": 0}

        def upload(req, body):
            result = original(req, body)
            count["n"] += 1
            if count["n"] == n:
                action()
            return result
        self.backend.upload = upload


class TestStop(ControlCase):
    def test_stop_keeps_what_was_done_and_next_run_finishes(self):
        for i in range(5):
            self.put(f"p{i}.jpg")
        self.after_uploads(2, lambda: os.kill(os.getpid(), signal.SIGTERM))  # the dashboard's Stop
        self.assertEqual(self.run_sync(), folder_sync.EXIT_STOPPED, self.output)
        self.assertIn("Stopped on the dashboard", self.output)
        self.assertEqual(len(self.state()["synced"]), 2)
        status = json.loads((self.state_dir / "status.json").read_text())
        self.assertEqual((status["exit_code"], status["state"]), (folder_sync.EXIT_STOPPED, "finished"))
        # the handler is gone again after the run (the test process would have died otherwise)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        self.backend.upload = type(self.backend).upload.__get__(self.backend)
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual(len(self.state()["synced"]), 5)

    def test_stop_with_parallel_uploads(self):
        for i in range(8):
            self.put(f"p{i}.jpg")
        self.after_uploads(3, folder_sync._STOP.set)
        self.assertEqual(self.run_sync(UPLOAD_WORKERS="3"), folder_sync.EXIT_STOPPED, self.output)
        synced = self.state()["synced"]
        self.assertGreaterEqual(len(synced), 1)
        self.assertLess(len(synced), 8)

    def test_stop_mid_download_leaves_no_half_file(self):
        self.backend.add_remote("IMG_1.jpg", PHONE)
        original = self.backend.signed_download

        def signed(req, url):
            folder_sync._STOP.set()  # stop arrives while the file is coming in
            return original(req, url)
        self.backend.signed_download = signed
        code = self.run_sync(TWO_WAY_SYNC="true", TWO_WAY_CONFLICTS="folder")
        self.assertEqual(code, folder_sync.EXIT_STOPPED, self.output)
        self.assertFalse((self.src / "IMG_1.jpg").exists())
        self.assertEqual([p.name for p in self.src.iterdir() if p.name.startswith(".")], [])


class TestPause(ControlCase):
    def test_pause_waits_and_resume_carries_on(self):
        for i in range(3):
            self.put(f"p{i}.jpg")
        seen = []
        real_status = folder_sync.status_update

        def spy(force=False, **fields):
            if "paused" in fields:
                seen.append(fields["paused"])
            return real_status(force, **fields)

        def pause():
            os.kill(os.getpid(), signal.SIGUSR1)
            threading.Timer(1.0, lambda: os.kill(os.getpid(), signal.SIGUSR2)).start()
        self.after_uploads(1, pause)
        with patch.object(folder_sync, "status_update", spy):
            self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)
        self.assertIn("Paused", self.output)
        self.assertIn("Resumed", self.output)
        self.assertIn(True, seen)
        self.assertEqual(len(self.state()["synced"]), 3)

    def test_stop_while_paused(self):
        for i in range(3):
            self.put(f"p{i}.jpg")

        def pause_then_stop():
            folder_sync._PAUSE.set()
            threading.Timer(0.7, folder_sync._STOP.set).start()
        self.after_uploads(1, pause_then_stop)
        self.assertEqual(self.run_sync(), folder_sync.EXIT_STOPPED, self.output)
        self.assertEqual(len(self.state()["synced"]), 1)


class TestProgress(ControlCase):
    def test_scan_and_listing_progress(self):
        for i in range(3):
            self.put(f"A/p{i}.jpg")
        self.put("B/q.jpg")
        self.backend.add_remote("IMG_1.jpg", PHONE)
        seen = []
        real_status = folder_sync.status_update

        def spy(force=False, **fields):
            if "progress" in fields:
                seen.append(dict(fields["progress"], phase=fields.get("phase")))
            return real_status(force, **fields)
        with patch.object(folder_sync, "status_update", spy):
            self.run_sync(TWO_WAY_SYNC="true", TWO_WAY_CONFLICTS="folder")
        scans = [p for p in seen if p.get("kind") == "scan"]
        self.assertEqual(scans[-1]["folders"], 3)  # the top plus A and B
        self.assertEqual(scans[-1]["files"], 4)
        self.assertIn("A", {p.get("current") for p in scans})
        listing = [p for p in seen if p.get("kind") == "listing"]
        self.assertTrue(listing)
        self.assertEqual(listing[0]["done"], 0)
        self.assertEqual(listing[-1]["done"], listing[-1]["total"])
        self.assertGreaterEqual(listing[-1]["total"], 1)
