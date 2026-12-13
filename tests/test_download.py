"""Two-way sync: downloading photos that are on Amazon but were never in the folder."""

import errno
import json
import hashlib
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402

PHONE = b"phone photo bytes"
CONTENT_TS = datetime(2025, 5, 20, 8, 30, tzinfo=timezone.utc).timestamp()


class DownloadCase(FolderTestCase):
    def setUp(self):
        super().setUp()
        self.env["TWO_WAY_SYNC"] = "true"
        self.env["TWO_WAY_CONFLICTS"] = "folder"  # conflicts are tested in test_conflicts.py

    def sync(self, **env):
        return self.run_sync(**env)

    def mode(self, rel):
        return os.stat(self.src / rel).st_mode & 0o777


class TestDownloadPlacement(DownloadCase):
    def test_off_by_default(self):
        self.backend.add_remote("IMG_1.jpg", PHONE)
        del self.env["TWO_WAY_SYNC"]
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual(list(self.src.iterdir()), [])
        self.assertEqual(self.backend.redirections, [])
        self.assertEqual(self.status()["summary"]["downloaded"], 0)

    def test_root_download_content_mtime_mode_and_state(self):
        node = self.backend.add_remote("IMG_1.jpg", PHONE)
        old_umask = os.umask(0o077)
        try:
            self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        finally:
            os.umask(old_umask)
        path = self.src / "IMG_1.jpg"
        self.assertEqual(path.read_bytes(), PHONE)
        self.assertAlmostEqual(os.stat(path).st_mtime, CONTENT_TS, delta=1)
        self.assertEqual(self.mode("IMG_1.jpg"), 0o664)
        state = self.state()
        self.assertEqual(state["synced"], {"IMG_1.jpg": node})
        rec = state["files"]["IMG_1.jpg"]
        self.assertEqual((rec["size"], rec["md5"]), (len(PHONE), hashlib.md5(PHONE).hexdigest()))
        self.assertEqual(rec["mtime_ns"], os.stat(path).st_mtime_ns)
        self.assertIn("IMG_1.jpg", state["first_added"])
        self.assertIn("IMG_1.jpg", state["last_seen"])
        self.assertEqual(list(self.src.glob(".*")), [])  # no temp file left
        summary = self.status()["summary"]
        self.assertEqual((summary["downloaded"], summary["download_bytes"], summary["download_errors"]),
                         (1, len(PHONE), 0))
        self.assertIn("Downloaded: 1", self.output)

    def test_download_request_shape_and_cookieless_signed_url(self):
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.sync()
        node, query = self.backend.redirections[0]
        self.assertIn("querySuffix=%3Fdownload%3Dtrue", query)
        self.assertIn("ownerId=owner-1", query)
        self.assertEqual(len(self.backend.signed_requests), 1)
        url, headers = self.backend.signed_requests[0]
        self.assertTrue(url.startswith("https://download.fake/"))
        lowered = {k.lower() for k in headers}
        self.assertNotIn("cookie", lowered)
        self.assertNotIn("authorization", lowered)
        self.assertNotIn("x-amzn-sessionid", lowered)
        self.assertIn("user-agent", lowered)
        drive = [h for u, h in self.backend.headers if "contentRedirection" in u][0]
        self.assertIn("Cookie", drive)  # the Amazon request itself carries the session

    def test_inline_200_content(self):
        self.backend.serve_inline = True
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual((self.src / "IMG_1.jpg").read_bytes(), PHONE)

    def test_own_folder_album_name_wins(self):
        album = self.backend.add_album("Trips / Rome")
        other = self.backend.add_album("Aaa")
        self.state_dir.joinpath("state.json").write_text(__import__("json").dumps({
            "version": 1, "synced": {}, "files": {},
            "mirror_albums": {"Trips/Rome": {"node_id": album, "name": "Trips / Rome", "members": []}}}))
        self.backend.add_remote("A.jpg", PHONE, albums=[album, other])
        self.assertEqual(self.sync(FOLDER_ALBUMS="full"), folder_sync.EXIT_OK, self.output)
        self.assertEqual((self.src / "Trips" / "Rome" / "A.jpg").read_bytes(), PHONE)
        self.assertEqual(self.mode("Trips/Rome/A.jpg"), 0o664)
        self.assertEqual(self.mode("Trips"), 0o775)
        self.assertEqual(self.mode("Trips/Rome"), 0o775)

    def test_other_album_alphabetically_first(self):
        zed = self.backend.add_album("Zed")
        holiday = self.backend.add_album("Holiday: 2025?")
        self.backend.add_remote("A.jpg", PHONE, albums=[zed, holiday])
        self.sync()
        self.assertTrue((self.src / "Holiday_ 2025_" / "A.jpg").is_file())
        self.assertEqual(self.state()["album_sources"], {"Holiday_ 2025_": holiday})

    def test_drive_folder_path(self):
        trips = self.backend.add_folder("Trips")
        rome = self.backend.add_folder("Rome", parent=trips)
        self.backend.add_remote("A.jpg", PHONE, parent=rome)
        self.sync()
        self.assertEqual((self.src / "Trips" / "Rome" / "A.jpg").read_bytes(), PHONE)

    def test_upload_parent_folder_counts_as_root(self):
        self.put("mine.jpg")
        self.sync(AP_PARENT_FOLDER="Backup")
        backup = self.state()["parent_folder"]["id"]
        self.backend.add_remote("B.jpg", b"other", parent=backup)
        self.sync(AP_PARENT_FOLDER="Backup")
        self.assertTrue((self.src / "B.jpg").is_file())

    def test_names_are_sanitized(self):
        weird = self.backend.add_album(".. / CON*<>")
        hidden = self.backend.add_album("@eaDir")
        empty = self.backend.add_album("   ")
        self.backend.add_remote("a:b?.jpg", b"1", albums=[weird])
        self.backend.add_remote("c.jpg", b"2", albums=[hidden])
        self.backend.add_remote("d.jpg", b"3", albums=[empty])
        self.backend.add_remote(".hidden.jpg", b"4")
        self.backend.add_remote("x" * 300 + ".jpg", b"5")
        self.sync()
        rels = {str(p.relative_to(self.src)) for p in self.src.rglob("*") if p.is_file()}
        self.assertIn("__ _ CON___/a_b_.jpg", rels)
        self.assertIn("@eaDir_/c.jpg", rels)
        self.assertIn("Amazon/d.jpg", rels)
        self.assertIn("_hidden.jpg", rels)
        long_name = [r for r in rels if r.startswith("xxx")][0]
        self.assertEqual(len(long_name), 120)
        self.assertTrue(long_name.endswith(".jpg"))
        for rel in rels:
            self.assertFalse(any(part.startswith(".") for part in rel.split("/")), rel)

    def test_safe_component(self):
        f = folder_sync._safe_component
        self.assertEqual(f(".."), "__")
        self.assertEqual(f("."), "_")
        self.assertEqual(f(""), "Amazon")
        self.assertEqual(f(" a\tb\x01 "), "a_b_")
        self.assertEqual(f("#recycle"), "#recycle_")
        self.assertEqual(f("a/b\\c"), "a_b_c")


class TestNeverRedownload(DownloadCase):
    def test_second_run_downloads_and_uploads_nothing(self):
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.sync()
        self.backend.calls.clear()
        self.backend.redirections.clear()
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.uploads(), [])
        self.assertEqual(self.backend.redirections, [])
        self.assertEqual(self.backend.amazon_writes(), [])

    def test_deleted_locally_is_not_downloaded_again(self):
        node = self.backend.add_remote("IMG_1.jpg", PHONE)
        self.put("other.jpg")
        self.sync()
        (self.src / "IMG_1.jpg").unlink()
        self.backend.redirections.clear()
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)  # accumulate: node is kept
        self.assertFalse((self.src / "IMG_1.jpg").exists())
        self.assertEqual(self.backend.redirections, [])
        self.assertEqual(self.state()["synced"]["IMG_1.jpg"], node)
        self.assertEqual(self.backend.trashed, set())

    def test_mirror_deletion_trashes_and_never_returns(self):
        node = self.backend.add_remote("IMG_1.jpg", PHONE)
        self.put("keep1.jpg")
        self.put("keep2.jpg")
        self.sync(SYNC_MODE="mirror")
        (self.src / "IMG_1.jpg").unlink()
        self.assertEqual(self.sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, {node})
        self.assertIn(node, self.state()["remote_known"])
        self.backend.nodes[node]["status"] = "AVAILABLE"  # restored from the Amazon trash
        self.backend.redirections.clear()
        self.sync(SYNC_MODE="mirror")
        self.assertFalse((self.src / "IMG_1.jpg").exists())
        self.assertEqual(self.backend.redirections, [])

    def test_album_only_deletion_is_remembered(self):
        node = self.backend.add_remote("IMG_1.jpg", PHONE)
        self.put("keep1.jpg")
        self.put("keep2.jpg")
        self.sync(SYNC_MODE="mirror", AP_DELETE_MODE="album_only")
        (self.src / "IMG_1.jpg").unlink()
        self.sync(SYNC_MODE="mirror", AP_DELETE_MODE="album_only")
        self.assertNotIn("IMG_1.jpg", self.state()["synced"])
        self.assertIn(node, self.state()["remote_known"])
        self.assertFalse((self.src / "IMG_1.jpg").exists())

    def test_uploaded_and_adopted_nodes_are_never_downloaded(self):
        self.put("mine.jpg", b"mine")
        self.sync()
        self.assertEqual(sorted(p.name for p in self.src.iterdir()), ["mine.jpg"])
        self.assertEqual(self.backend.redirections, [])

    def test_amazon_deletion_keeps_local_file(self):
        node = self.backend.add_remote("IMG_1.jpg", PHONE)
        self.sync()
        self.backend.nodes[node]["status"] = "TRASH"
        self.assertEqual(self.sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertEqual((self.src / "IMG_1.jpg").read_bytes(), PHONE)  # never deleted locally


class TestDuplicatesAndCollisions(DownloadCase):
    def test_duplicate_of_local_file_by_md5(self):
        self.put("elsewhere/mine.jpg", PHONE)
        node = self.backend.add_remote("IMG_1.jpg", PHONE)
        # same bytes under another name on Amazon: linked before uploading, not downloaded
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertFalse((self.src / "IMG_1.jpg").exists())
        self.assertEqual(self.state()["synced"], {"elsewhere/mine.jpg": node})
        self.assertIn(node, self.state()["adopted_nodes"])
        self.assertEqual(self.backend.uploads(), [])
        self.assertEqual(self.backend.redirections, [])

    def test_duplicate_of_tracked_file_after_local_delete(self):
        self.put("a.jpg", PHONE)
        self.sync()
        (self.src / "a.jpg").unlink()
        node = self.backend.add_remote("copy.jpg", PHONE)
        self.sync()
        self.assertFalse((self.src / "copy.jpg").exists())
        self.assertIn(node, self.state()["remote_known"])

    def test_only_same_size_files_are_hashed(self):
        self.put("same_size.jpg", b"x" * len(PHONE))
        self.put("other_size.jpg", b"short")
        self.sync()
        self.backend.add_remote("b.jpg", PHONE)
        hashed = []
        real = folder_sync.file_md5
        with patch("folder_sync.file_md5", lambda p: hashed.append(Path(p).name) or real(p)):
            self.sync()
        self.assertEqual(hashed, ["same_size.jpg"])
        self.assertTrue((self.src / "b.jpg").is_file())

    def test_name_collision_with_other_content_gets_suffix(self):
        self.put("IMG_1.jpg", b"local different")
        self.sync()
        node = self.backend.add_remote("IMG_1.jpg", PHONE, node_id="abcdef123456")
        self.assertEqual(self.sync(DOWNLOAD_SAME_NAME="copy"), folder_sync.EXIT_OK, self.output)
        self.assertEqual((self.src / "IMG_1.jpg").read_bytes(), b"local different")
        self.assertEqual((self.src / "IMG_1 (amazon abcdef12).jpg").read_bytes(), PHONE)
        self.assertEqual(self.state()["synced"]["IMG_1 (amazon abcdef12).jpg"], node)

    def test_existing_untracked_same_content_is_linked_not_duplicated(self):
        self.put("IMG_1.jpg", PHONE, mtime=time.time())  # still being written: not uploaded yet
        node = self.backend.add_remote("IMG_1.jpg", PHONE)
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.state()["synced"], {"IMG_1.jpg": node})
        self.assertEqual(self.backend.redirections, [])
        self.assertEqual([p.name for p in self.src.iterdir()], ["IMG_1.jpg"])

    def test_existing_tracked_same_content_goes_to_remote_known(self):
        self.put("IMG_1.jpg", PHONE)
        self.sync()
        other = self.backend.add_remote("IMG_1.jpg", PHONE)
        self.sync()
        self.assertIn(other, self.state()["remote_known"])
        self.assertNotEqual(self.state()["synced"]["IMG_1.jpg"], other)
        self.assertEqual(self.backend.redirections, [])

    def test_two_remote_copies_download_once(self):
        a = self.backend.add_remote("a.jpg", PHONE, created="2025-01-01T00:00:00.000Z")
        b = self.backend.add_remote("b.jpg", PHONE, created="2025-01-02T00:00:00.000Z")
        self.sync()
        self.assertEqual(sorted(p.name for p in self.src.iterdir()), ["a.jpg"])
        self.assertIn(b, self.state()["remote_known"])
        self.assertEqual(self.state()["synced"], {"a.jpg": a})

    def test_missing_remote_md5_is_checked_after_download(self):
        self.put("mine.jpg", PHONE)
        self.sync()
        node = self.backend.add_remote("x.jpg", PHONE)
        del self.backend.nodes[node]["contentProperties"]["md5"]
        self.sync()
        self.assertFalse((self.src / "x.jpg").exists())
        self.assertIn(node, self.state()["remote_known"])
        self.assertEqual(list(self.src.glob(".*")), [])


class TestFilters(DownloadCase):
    def test_sync_types(self):
        self.backend.add_remote("a.jpg", b"img")
        self.backend.add_remote("v.mp4", b"vid", content_type="video/mp4")
        self.backend.add_remote("doc.pdf", b"pdf", content_type="application/pdf")
        self.sync()
        self.assertEqual(sorted(p.name for p in self.src.iterdir()), ["a.jpg"])
        self.sync(SYNC_TYPES="IMAGE,VIDEO")
        self.assertEqual(sorted(p.name for p in self.src.iterdir()), ["a.jpg", "v.mp4"])

    def test_video_only(self):
        self.backend.add_remote("a.jpg", b"img")
        self.backend.add_remote("v.mp4", b"vid", content_type="video/mp4")
        self.sync(SYNC_TYPES="VIDEO")
        self.assertEqual(sorted(p.name for p in self.src.iterdir()), ["v.mp4"])

    def test_raw_size_exclude_hidden_trashed_folders(self):
        self.backend.add_remote("ok.jpg", b"ok")
        self.backend.add_remote("raw.CR2", b"raw", content_type="image/x-canon-cr2")
        self.backend.add_remote("big.jpg", b"x" * (3 * 1024 * 1024))
        self.backend.add_remote("shot.png", b"shot", parent=self.backend.add_folder("Screenshots"))
        self.backend.add_remote("thumb_1.jpg", b"thumb")
        self.backend.add_remote("secret.jpg", b"secret", settings={"hidden": True})
        gone = self.backend.add_remote("gone.jpg", b"gone")
        self.backend.nodes[gone]["status"] = "TRASH"
        self.backend.add_remote("empty.jpg", b"")
        code = self.sync(SKIP_RAW="true", MAX_FILE_MB="2", EXCLUDE_PATTERNS="Screenshots/*,thumb_*")
        self.assertEqual(code, folder_sync.EXIT_OK, self.output)
        self.assertEqual(sorted(str(p.relative_to(self.src)) for p in self.src.rglob("*") if p.is_file()),
                         ["ok.jpg"])
        self.assertEqual(self.status()["summary"]["download_skipped"], 4)


class TestDryRunAndDownloadOnly(DownloadCase):
    def test_dry_run_writes_nothing(self):
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.assertEqual(self.sync(FORCE_DRY_RUN="true"), folder_sync.EXIT_OK, self.output)
        self.assertIn("[dry-run] Would download IMG_1.jpg → IMG_1.jpg", self.output)
        self.assertEqual(list(self.src.iterdir()), [])
        self.assertFalse((self.state_dir / "state.json").exists())
        self.assertEqual(self.backend.redirections, [])
        self.assertEqual(self.status()["summary"]["downloaded"], 1)

    def test_download_only_without_two_way(self):
        del self.env["TWO_WAY_SYNC"]
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.put("new_local.jpg")
        self.assertEqual(self.sync(FORCE_DOWNLOAD_ONLY="true"), folder_sync.EXIT_OK, self.output)
        self.assertEqual((self.src / "IMG_1.jpg").read_bytes(), PHONE)
        self.assertEqual(self.backend.uploads(), [])
        self.assertEqual(self.backend.amazon_writes(), [])
        summary = self.status()["summary"]
        self.assertEqual((summary["uploaded"], summary["deleted"], summary["downloaded"]), (0, 0, 1))
        self.assertEqual(self.status()["exit_code"], 0)

    def test_download_only_makes_no_deletions_or_album_changes(self):
        self.put("a.jpg")
        self.put("b/c.jpg")
        self.sync(SYNC_MODE="mirror", FOLDER_ALBUMS="top")
        (self.src / "a.jpg").unlink()
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.backend.calls.clear()
        self.assertEqual(self.sync(FORCE_DOWNLOAD_ONLY="true", SYNC_MODE="mirror", FOLDER_ALBUMS="top"),
                         folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.amazon_writes(), [])
        self.assertEqual(self.backend.trashed, set())
        self.assertTrue((self.src / "IMG_1.jpg").is_file())
        self.assertIn("a.jpg", self.state()["synced"])

    def test_download_only_dry_run(self):
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.sync(FORCE_DOWNLOAD_ONLY="true", FORCE_DRY_RUN="true")
        self.assertIn("[dry-run] Would download", self.output)
        self.assertEqual(list(self.src.iterdir()), [])

    def test_download_only_not_signed_in(self):
        self.device_file.unlink()
        self.assertEqual(self.sync(FORCE_DOWNLOAD_ONLY="true"), folder_sync.EXIT_AUTH)

    def test_download_only_ignores_settings_file(self):
        (self.state_dir / "settings.json").write_text('{"values": {"TWO_WAY_SYNC": "false", "AP_TLD": "de"}}')
        del self.env["TWO_WAY_SYNC"]
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.sync(FORCE_DOWNLOAD_ONLY="true")
        self.assertTrue((self.src / "IMG_1.jpg").is_file())

    def test_progress_status_is_written(self):
        self.backend.add_remote("IMG_1.jpg", PHONE)
        seen = []
        real = folder_sync.status_update

        def spy(force=False, **fields):
            if fields.get("phase") == "downloading":
                seen.append(fields["progress"])
            return real(force, **fields)

        with patch("folder_sync.status_update", spy):
            self.sync()
        self.assertEqual(seen[0], {"kind": "download", "done": 0, "total": 1, "downloaded": 0,
                                   "skipped": 0, "errors": 0, "current": "IMG_1.jpg"})
        self.assertEqual(seen[-1]["done"], 1)
        self.assertEqual(seen[-1]["downloaded"], 1)


class TestFailures(DownloadCase):
    def test_read_only_folder(self):
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.put("up.jpg")
        real = os.access
        with patch("folder_sync.os.access",
                   lambda p, mode, **kw: False if Path(p) == self.src and mode == os.W_OK else real(p, mode, **kw)):
            code = self.sync()
        self.assertEqual(code, folder_sync.EXIT_ERROR)
        self.assertEqual(self.output.count(folder_sync.READ_ONLY_MESSAGE), 1)
        self.assertIn("Access Mode to Read/Write", self.output)
        self.assertIn("up.jpg", self.state()["synced"])  # the upload part still ran
        self.assertEqual(self.status()["summary"]["download_errors"], 1)

    def test_read_only_detected_on_first_write(self):
        self.backend.add_remote("IMG_1.jpg", PHONE, albums=[])
        album = self.backend.add_album("Trip")
        self.backend.add_remote("IMG_2.jpg", b"2", albums=[album])
        self.backend.add_remote("IMG_3.jpg", b"3", albums=[album])
        real = os.mkdir

        def fail(path, *a, **kw):
            if str(path).startswith(str(self.src)):
                raise OSError(errno.EROFS, "Read-only file system")
            return real(path, *a, **kw)

        with patch("folder_sync.os.mkdir", fail):
            code = self.sync()
        self.assertEqual(code, folder_sync.EXIT_ERROR)
        self.assertEqual(self.output.count(folder_sync.READ_ONLY_MESSAGE), 1)  # one error, not one per file
        self.assertEqual(self.status()["summary"]["download_errors"], 1)

    def test_md5_mismatch_removes_temp_and_counts_error(self):
        bad = self.backend.add_remote("bad.jpg", b"bad bytes here")
        self.backend.corrupt.add(bad)
        self.backend.add_remote("good.jpg", b"good")
        self.assertEqual(self.sync(), folder_sync.EXIT_ERROR, self.output)
        self.assertIn("MD5 mismatch", self.output)
        self.assertEqual(sorted(p.name for p in self.src.iterdir()), ["good.jpg"])  # no temp file either
        self.assertNotIn(bad, self.state()["synced"].values())
        self.assertEqual(self.status()["summary"]["download_errors"], 1)
        self.backend.corrupt.clear()
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)  # retried next run
        self.assertEqual((self.src / "bad.jpg").read_bytes(), b"bad bytes here")

    def test_size_mismatch(self):
        node = self.backend.add_remote("a.jpg", b"12345")
        self.backend.nodes[node]["contentProperties"]["size"] = 99
        self.assertEqual(self.sync(), folder_sync.EXIT_ERROR, self.output)
        self.assertIn("size mismatch", self.output)
        self.assertEqual(list(self.src.iterdir()), [])

    def test_redirect_to_http_is_refused(self):
        self.backend.redirect_to = "http://download.fake/x?sig=1"
        self.backend.add_remote("a.jpg", PHONE)
        self.assertEqual(self.sync(), folder_sync.EXIT_ERROR, self.output)
        self.assertIn("non-https", self.output)
        self.assertEqual(list(self.src.iterdir()), [])
        self.assertEqual(self.backend.signed_requests, [])

    def test_redirect_to_signin_page_is_an_auth_error(self):
        self.backend.redirect_to = "https://www.amazon.de/ap/signin?x=1"
        self.backend.add_remote("a.jpg", PHONE)
        self.assertEqual(self.sync(), folder_sync.EXIT_AUTH, self.output)
        self.assertEqual(self.backend.signed_requests, [])

    def test_low_disk_space_stops(self):
        self.backend.add_remote("a.jpg", b"1")
        self.backend.add_remote("b.jpg", b"2")
        usage = shutil_usage(free=500 * 1024 * 1024)
        with patch("folder_sync.shutil.disk_usage", lambda p: usage):
            code = self.sync()
        self.assertEqual(code, folder_sync.EXIT_ERROR)
        self.assertIn("Not enough free space", self.output)
        self.assertEqual(self.output.count("Not enough free space"), 1)
        self.assertEqual(list(self.src.iterdir()), [])
        self.assertEqual(self.backend.redirections, [])

    def test_enough_disk_space_for_file_plus_reserve(self):
        self.backend.add_remote("a.jpg", b"1")
        usage = shutil_usage(free=2 * 1024 ** 3)
        with patch("folder_sync.shutil.disk_usage", lambda p: usage):
            self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)

    def test_transfer_window_closed_defers(self):
        self.backend.add_remote("a.jpg", PHONE)
        with patch("folder_sync.transfer_window_open", lambda now=None: False):
            self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertIn("deferred to a later run", self.output)
        self.assertEqual(list(self.src.iterdir()), [])

    def test_download_errors_do_not_hide_held_back_deletions(self):
        for i in range(5):
            self.put(f"f{i}.jpg")
        self.sync(SYNC_MODE="mirror")
        for i in range(5):
            (self.src / f"f{i}.jpg").unlink()
        bad = self.backend.add_remote("bad.jpg", b"bad")
        self.backend.corrupt.add(bad)
        self.assertEqual(self.sync(SYNC_MODE="mirror"), folder_sync.EXIT_DELETE_BLOCKED, self.output)

    def test_downloads_come_after_deletions(self):
        self.put("a.jpg")
        self.put("b.jpg")
        self.sync(SYNC_MODE="mirror")
        (self.src / "a.jpg").unlink()
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.assertEqual(self.sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertLess(self.output.index("Trashed: a.jpg"), self.output.index("Downloaded: IMG_1.jpg"))
        self.assertEqual(len(self.backend.trashed), 1)  # only a.jpg's node, never the new download


def shutil_usage(free):
    import shutil
    return shutil._ntuple_diskusage(10 * 1024 ** 4, 10 * 1024 ** 4 - free, free)


class TestAlbumAdoption(DownloadCase):
    def test_own_album_is_adopted_not_duplicated_and_never_trashed(self):
        holiday = self.backend.add_album("Holiday")
        node = self.backend.add_remote("A.jpg", PHONE, albums=[holiday])
        self.put("other1.jpg")
        self.put("other2.jpg")
        env = {"FOLDER_ALBUMS": "top", "SYNC_MODE": "mirror"}
        self.sync(**env)  # downloads Holiday/A.jpg
        self.assertEqual(self.state()["album_sources"], {"Holiday": holiday})
        self.put("Holiday/local.jpg", b"local")
        self.assertEqual(self.sync(**env), folder_sync.EXIT_OK, self.output)
        state = self.state()
        entry = state["mirror_albums"]["Holiday"]
        self.assertEqual((entry["node_id"], entry.get("owned")), (holiday, False))
        albums = [n for n in self.backend.nodes.values() if n["kind"] == "VISUAL_COLLECTION"]
        self.assertEqual(len(albums), 1)  # no duplicate "Holiday" album
        self.assertEqual(self.backend.album_children[holiday], {node, state["synced"]["Holiday/local.jpg"]})
        self.assertEqual(self.backend.amazon_writes().count(("POST", "https://www.amazon.de/drive/v1/nodes")), 0)
        # the folder disappears: the photos are trashed, the user's album is only forgotten
        for p in (self.src / "Holiday").iterdir():
            p.unlink()
        (self.src / "Holiday").rmdir()
        self.assertEqual(self.sync(**env), folder_sync.EXIT_OK, self.output)
        self.assertNotIn(holiday, self.backend.trashed)
        self.assertEqual(self.backend.nodes[holiday]["status"], "AVAILABLE")
        self.assertNotIn("Holiday", self.state()["mirror_albums"])

    def test_remove_gone_albums_skips_unowned_entry_directly(self):
        album = self.backend.add_album("Mine")
        state = folder_sync._empty_state()
        state["mirror_albums"]["Gone"] = {"node_id": album, "name": "Mine", "members": [], "owned": False}
        state["mirror_albums"]["Old"] = {"node_id": self.backend.add_album("Ours"), "name": "Ours", "members": []}
        with patch.dict(os.environ, {**self.env}, clear=True), patch("folder_sync.urlopen", self.backend):
            folder_sync._configure()
            folder_sync.SYNC_MODE = "mirror"
            folder_sync.refresh_device_session()
            removed, errors, held = folder_sync.remove_gone_albums(state, set())
        self.assertEqual((removed, errors, held), (1, 0, False))
        self.assertEqual(state["mirror_albums"], {})
        self.assertEqual(self.backend.trashed, {"album2"})
        self.assertNotIn(album, self.backend.trashed)

    def test_entries_without_owned_field_count_as_owned(self):
        self.put("Trip/a.jpg")
        self.sync(FOLDER_ALBUMS="top")
        entry = self.state()["mirror_albums"]["Trip"]
        self.assertNotIn("owned", entry)

    def test_owned_false_survives_state_reload(self):
        holiday = self.backend.add_album("Holiday")
        self.backend.add_remote("A.jpg", PHONE, albums=[holiday])
        self.sync(FOLDER_ALBUMS="top")
        self.sync(FOLDER_ALBUMS="top")
        self.sync(FOLDER_ALBUMS="top")
        self.assertIs(self.state()["mirror_albums"]["Holiday"]["owned"], False)


class TestWindowing(DownloadCase):
    def configure(self):
        with patch.dict(os.environ, {**self.env}, clear=True):
            folder_sync._configure()
            folder_sync.AMAZON_DRIVE_URL = "https://www.amazon.de/drive/v1"

    def test_more_than_9999_nodes_are_all_seen(self):
        total = 12500
        for i in range(total):
            day = i // 100 + 1  # 125 distinct days
            created = f"{2020 + day // 366}-{(day % 366) // 31 + 1:02d}-{(day % 31) + 1:02d}T10:00:00.000Z"
            self.backend._n += 1
            node_id = f"n{i}"
            self.backend.nodes[node_id] = {
                "id": node_id, "name": f"{i}.jpg", "kind": "FILE", "status": "AVAILABLE", "parents": ["root"],
                "createdDate": created,
                "contentProperties": {"md5": f"{i:032x}", "size": 1, "contentType": "image/jpeg"}}
        self.configure()
        flt = "kind:(FILE*) AND contentProperties.contentType:(image*) AND status:(AVAILABLE*)"
        with patch("folder_sync.urlopen", self.backend):
            with self.assertRaises(folder_sync.AmazonError):  # Amazon's cap: plain listing cannot go past it
                folder_sync.ap_get("nodes", f"filters={flt}&limit=200&offset=9900")
            plain = folder_sync.list_nodes(flt)
            self.assertEqual(len(plain), 9999)
            found = folder_sync.list_nodes_windowed(flt)
        self.assertEqual(len(found), total)
        self.assertEqual(len({n["id"] for n in found}), total)
        windows = [u for _, u, _ in self.backend.calls if "createdDate" in __import__("urllib.parse").parse.unquote(u)]
        self.assertTrue(windows)

    def test_small_library_does_not_use_windows(self):
        for i in range(3):
            self.backend.add_remote(f"{i}.jpg", bytes([i]) * 4)
        self.configure()
        flt = "kind:(FILE*) AND contentProperties.contentType:(image*) AND status:(AVAILABLE*)"
        with patch("folder_sync.urlopen", self.backend):
            self.assertEqual(len(folder_sync.list_nodes_windowed(flt)), 3)
        self.assertFalse(any("createdDate" in __import__("urllib.parse").parse.unquote(u)
                             for _, u, _ in self.backend.calls))

    def test_nodes_created_in_the_same_instant_are_not_lost_or_duplicated(self):
        for i in range(9500):
            self.backend.nodes[f"s{i}"] = {
                "id": f"s{i}", "name": f"{i}.jpg", "kind": "FILE", "status": "AVAILABLE", "parents": ["root"],
                "createdDate": "2024-02-29T23:59:59.999Z",
                "contentProperties": {"md5": f"{i:032x}", "size": 1, "contentType": "image/jpeg"}}
        self.configure()
        flt = "kind:(FILE*) AND contentProperties.contentType:(image*) AND status:(AVAILABLE*)"
        with patch("folder_sync.urlopen", self.backend):
            found = folder_sync.list_nodes_windowed(flt)
        self.assertEqual(len({n["id"] for n in found}), 9500)


if __name__ == "__main__":
    import unittest
    unittest.main()


class TestDownloadRedirectChain(DownloadCase):
    """Amazon's download link redirects again (to the host that has the file)."""

    def headers_for(self, prefix):
        return [{k.lower() for k in h} for u, h in self.backend.signed_requests if u.startswith(prefix)]

    def test_second_redirect_is_followed_without_cookies(self):
        self.backend.extra_hops = ["https://cdn.fake{path}"]
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual((self.src / "IMG_1.jpg").read_bytes(), PHONE)
        for headers in self.headers_for("https://download.fake/") + self.headers_for("https://cdn.fake/"):
            self.assertNotIn("cookie", headers)
            self.assertNotIn("x-amzn-sessionid", headers)
        self.assertEqual(len(self.headers_for("https://cdn.fake/")), 1)

    def test_hop_back_to_the_amazon_site_gets_the_session(self):
        self.backend.extra_hops = ["https://www.amazon.de/hop{path}"]
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertIn("cookie", self.headers_for("https://www.amazon.de/hop/")[0])
        self.assertNotIn("cookie", self.headers_for("https://download.fake/")[0])

    def test_non_https_hop_is_refused(self):
        self.backend.extra_hops = ["http://cdn.fake{path}"]
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.assertEqual(self.sync(), folder_sync.EXIT_ERROR)
        self.assertIn("non-https", self.output)
        self.assertFalse((self.src / "IMG_1.jpg").exists())

    def test_endless_redirects_give_up(self):
        self.backend.extra_hops = ["https://download.fake{path}"] * 10
        self.backend.add_remote("IMG_1.jpg", PHONE)
        self.assertEqual(self.sync(), folder_sync.EXIT_ERROR)
        self.assertIn("redirected more than 5 times", self.output)
        self.assertEqual(list(self.src.glob(".*")), [])


class TestSameNameDifferentPhoto(DownloadCase):
    """Amazon has a different photo (other content) under a name the folder already uses."""

    def setUp(self):
        super().setUp()
        self.put("IMG_3853.JPG", b"edited copy")
        self.sync()
        self.mine = self.state()["synced"]["IMG_3853.JPG"]
        self.node = self.backend.add_remote("IMG_3853.JPG", PHONE, node_id="9yhZi0Ibxyz")

    def conflicts(self):
        return json.loads((self.state_dir / "conflicts.json").read_text())["conflicts"]

    def decide(self, **decisions):
        (self.state_dir / "conflict_decisions.json").write_text(json.dumps({"version": 1, "decisions": decisions}))

    def test_ask_is_the_default(self):
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual(sorted(p.name for p in self.src.iterdir()), ["IMG_3853.JPG"])
        [c] = self.conflicts()
        self.assertEqual((c["kind"], c["rel"], c["node"]), ("same_name", "IMG_3853.JPG", self.node))
        self.assertEqual(self.state()["synced"], {"IMG_3853.JPG": self.mine})  # the folder's file is untouched
        self.sync()
        self.assertEqual(len(self.conflicts()), 1)  # asked once
        self.assertEqual(self.backend.redirections, [])

    def test_dry_run_reports_the_question(self):
        self.assertEqual(self.sync(DRY_RUN="true"), folder_sync.EXIT_OK, self.output)
        report = json.loads((self.state_dir / "run_report.json").read_text())
        cats = {c["key"]: c for c in report["categories"]}
        self.assertNotIn("download", cats)
        self.assertEqual(cats["conflicts"]["items"][0][0], "IMG_3853.JPG")

    def test_folder_file_still_syncs(self):
        self.sync()
        self.put("IMG_3853.JPG", b"edited again")
        self.sync()
        self.assertNotEqual(self.state()["synced"]["IMG_3853.JPG"], self.mine)  # uploaded as usual

    def test_keep_folder(self):
        self.sync()
        [c] = self.conflicts()
        self.decide(**{c["id"]: "keep_folder"})
        self.sync()
        self.assertEqual(self.conflicts(), [])
        self.assertIn(self.node, self.state()["remote_known"])
        self.assertEqual(sorted(p.name for p in self.src.iterdir() if not p.name.startswith(".")), ["IMG_3853.JPG"])

    def test_download_copy(self):
        self.sync()
        [c] = self.conflicts()
        self.decide(**{c["id"]: "download_copy"})
        self.sync()
        self.assertEqual(self.conflicts(), [])
        self.assertEqual((self.src / "IMG_3853 (amazon 9yhZi0Ib).JPG").read_bytes(), PHONE)
        self.assertEqual(self.state()["synced"]["IMG_3853 (amazon 9yhZi0Ib).JPG"], self.node)
        self.assertEqual((self.src / "IMG_3853.JPG").read_bytes(), b"edited copy")

    def test_skip(self):
        self.assertEqual(self.sync(DOWNLOAD_SAME_NAME="skip"), folder_sync.EXIT_OK, self.output)
        self.assertFalse((self.state_dir / "conflicts.json").exists() and self.conflicts())
        self.assertIn(self.node, self.state()["remote_known"])
        self.assertEqual(self.backend.redirections, [])

    def test_question_dropped_when_the_folder_file_goes(self):
        self.put("other.jpg", b"keeps the folder from looking unmounted")
        self.sync()
        (self.src / "IMG_3853.JPG").unlink()
        self.sync(TWO_WAY_LOCAL_DELETE="keep", TWO_WAY_AMAZON_DELETE="ask")
        self.assertEqual([c["kind"] for c in self.conflicts()], [])

    def test_bad_setting(self):
        self.assertEqual(self.sync(DOWNLOAD_SAME_NAME="maybe"), folder_sync.EXIT_ERROR)


class TestAdoptBeforeUpload(DownloadCase):
    """New photos Amazon already has byte for byte are linked, not uploaded, even in a dry run."""

    def test_dry_run_lists_them_as_linked(self):
        node = self.backend.add_remote("IMG_1.jpg", PHONE)
        self.put("trip/IMG_1.jpg", PHONE)
        self.put("trip/new.jpg", b"really new")
        self.assertEqual(self.sync(DRY_RUN="true"), folder_sync.EXIT_OK, self.output)
        cats = {c["key"]: c for c in json.loads((self.state_dir / "run_report.json").read_text())["categories"]}
        self.assertEqual(cats["adopted"]["items"][0][0], "trip/IMG_1.jpg")
        self.assertEqual([i[0] for i in cats["upload"]["items"]], ["trip/new.jpg"])
        self.assertEqual(self.backend.uploads(), [])
        self.assertIn(node, self.output)

    def test_real_run_links_without_uploading(self):
        node = self.backend.add_remote("IMG_1.jpg", PHONE)
        self.put("trip/IMG_1.jpg", PHONE)
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.state()["synced"], {"trip/IMG_1.jpg": node})
        self.assertEqual(self.backend.uploads(), [])
        self.assertEqual(sorted(p.name for p in (self.src / "trip").iterdir()), ["IMG_1.jpg"])
