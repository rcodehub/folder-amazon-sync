"""Two-way sync follows album moves made on Amazon (0.9.7)."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402

PHOTO = b"\xff\xd8\xff\xe0phone photo" * 20
TWO_WAY = {"TWO_WAY_SYNC": "true", "TWO_WAY_LOCAL_DELETE": "ask", "TWO_WAY_AMAZON_DELETE": "ask"}


class FollowCase(FolderTestCase):
    def sync(self, **env):
        code = self.run_sync(**{**TWO_WAY, **env})
        self.assertIn(code, (folder_sync.EXIT_OK,), self.output)
        return code

    def move(self, node, src_album, dst_album):
        if src_album:
            self.backend.album_children[src_album].discard(node)
            self.backend.touch(src_album)
        if dst_album:
            self.backend.album_children[dst_album].add(node)
            self.backend.touch(dst_album)

    def conflicts(self):
        path = self.state_dir / "conflicts.json"
        return json.loads(path.read_text())["conflicts"] if path.exists() else []

    def files(self):
        return sorted(str(p.relative_to(self.src)) for p in self.src.rglob("*") if p.is_file())


class TestPhoneUploads(FollowCase):
    def setUp(self):
        super().setUp()
        pixel = self.backend.add_folder("Pixel 8")
        self.node = self.backend.add_remote("PXL_0001.jpg", PHOTO, parent=pixel)
        self.sync()
        self.assertEqual(self.files(), ["Pixel 8/PXL_0001.jpg"])

    def test_sorted_into_an_album_later(self):
        hawaii = self.backend.add_album("Hawaii 2025")
        self.move(self.node, None, hawaii)
        uploads, redirections = len(self.backend.uploads()), len(self.backend.redirections)
        self.sync()
        self.assertEqual(self.files(), ["Hawaii 2025/PXL_0001.jpg"])
        self.assertEqual(self.state()["synced"], {"Hawaii 2025/PXL_0001.jpg": self.node})
        self.assertEqual((len(self.backend.uploads()), len(self.backend.redirections)), (uploads, redirections))
        self.assertEqual(self.status()["summary"]["album_moves"], 1)
        self.sync()  # stays put
        self.assertEqual(self.files(), ["Hawaii 2025/PXL_0001.jpg"])

    def test_ignored_albums_and_several_albums(self):
        fav, a, b = (self.backend.add_album(n) for n in ("Favorites", "Hawaii", "Beach"))
        self.move(self.node, None, fav)
        self.sync(TWO_WAY_IGNORE_ALBUMS="favorites")
        self.assertEqual(self.files(), ["Pixel 8/PXL_0001.jpg"])  # Favorites never decides
        self.move(self.node, None, a)
        self.move(self.node, None, b)
        self.sync(TWO_WAY_IGNORE_ALBUMS="Favorites")
        [c] = self.conflicts()
        self.assertEqual(c["kind"], "album_choice")
        self.assertEqual(sorted(o[2] for o in c["options"]), ["Beach", "Hawaii"])
        self.assertEqual(self.files(), ["Pixel 8/PXL_0001.jpg"])
        (self.state_dir / "conflict_decisions.json").write_text(json.dumps(
            {"version": 1, "decisions": {c["id"]: f"move:{a}"}}))
        self.sync(TWO_WAY_IGNORE_ALBUMS="Favorites")
        self.assertEqual(self.files(), ["Hawaii/PXL_0001.jpg"])
        self.assertEqual(self.conflicts(), [])

    def test_only_taken_out_of_albums_stays(self):
        hawaii = self.backend.add_album("Hawaii")
        self.move(self.node, None, hawaii)
        self.sync()
        self.move(self.node, hawaii, None)
        self.sync()
        self.assertEqual(self.files(), ["Hawaii/PXL_0001.jpg"])

    def test_off_and_one_way(self):
        hawaii = self.backend.add_album("Hawaii")
        self.move(self.node, None, hawaii)
        self.sync(TWO_WAY_FOLLOW_ALBUMS="false")
        self.assertEqual(self.files(), ["Pixel 8/PXL_0001.jpg"])
        self.assertEqual(self.run_sync(TWO_WAY_SYNC="false", BACKUP_AMAZON_DELETE="leave"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.files(), ["Pixel 8/PXL_0001.jpg"])

    def test_dry_run_moves_nothing(self):
        hawaii = self.backend.add_album("Hawaii")
        self.move(self.node, None, hawaii)
        self.sync(DRY_RUN="true")
        self.assertIn("Would move Pixel 8/PXL_0001.jpg → Hawaii/PXL_0001.jpg", self.output)
        self.assertEqual(self.files(), ["Pixel 8/PXL_0001.jpg"])

    def test_name_taken_in_the_target_folder(self):
        hawaii = self.backend.add_album("Hawaii")
        self.put("Hawaii/PXL_0001.jpg", b"another photo with that name")
        self.sync()
        self.move(self.node, None, hawaii)
        self.sync()
        self.assertIn(f"Hawaii/PXL_0001 (amazon {self.node[:8]}).jpg", self.files())
        self.assertEqual((self.src / "Hawaii/PXL_0001.jpg").read_bytes(), b"another photo with that name")


class TestFolderAlbums(FollowCase):
    def setUp(self):
        super().setUp()
        for rel in ("2026/a.jpg", "2026/b.jpg", "2025/c.jpg"):
            self.put(rel)
        self.sync(FOLDER_ALBUMS="top")
        mirrors = self.state()["mirror_albums"]
        self.y26, self.y25 = mirrors["2026"]["node_id"], mirrors["2025"]["node_id"]
        self.a = self.state()["synced"]["2026/a.jpg"]

    def test_moved_from_2026_to_2025(self):
        self.move(self.a, self.y26, self.y25)
        uploads = len(self.backend.uploads())
        self.sync(FOLDER_ALBUMS="top")
        self.assertEqual(self.files(), ["2025/a.jpg", "2025/c.jpg", "2026/b.jpg"])
        self.assertEqual(len(self.backend.uploads()), uploads)
        self.assertNotIn(self.a, self.backend.album_children[self.y26])
        self.assertIn(self.a, self.backend.album_children[self.y25])
        self.sync(FOLDER_ALBUMS="top")  # settled: albums and folder agree
        self.assertEqual(self.files(), ["2025/a.jpg", "2025/c.jpg", "2026/b.jpg"])
        self.assertIn(self.a, self.backend.album_children[self.y25])

    def test_added_to_another_album_only(self):
        extra = self.backend.add_album("Best of")
        self.move(self.a, None, extra)
        self.sync(FOLDER_ALBUMS="top")
        self.assertEqual(self.files(), ["2025/c.jpg", "2026/a.jpg", "2026/b.jpg"])
        self.assertEqual(self.conflicts(), [])

    def test_folder_wins_when_moved_here_too(self):
        (self.src / "2026/a.jpg").rename(self.src / "2026/a2.jpg")
        self.move(self.a, self.y26, self.y25)
        self.sync(FOLDER_ALBUMS="top")
        self.assertIn("2026/a2.jpg", self.files())

    def test_many_moves_are_held_back(self):
        b = self.state()["synced"]["2026/b.jpg"]
        self.move(self.a, self.y26, self.y25)
        self.move(b, self.y26, self.y25)
        code = self.run_sync(**TWO_WAY, FOLDER_ALBUMS="top", MAX_DELETE_COUNT="1")
        self.assertEqual(code, folder_sync.EXIT_DELETE_BLOCKED, self.output)
        self.assertIn("photos moved to another folder would follow their album", self.output)
        self.assertEqual(self.files(), ["2025/c.jpg", "2026/a.jpg", "2026/b.jpg"])


class TestFirstLook(FollowCase):
    def test_enabling_moves_nothing_already_in_albums(self):
        hawaii = self.backend.add_album("Hawaii")
        self.put("Trips/x.jpg")
        self.sync(TWO_WAY_FOLLOW_ALBUMS="false")
        node = self.state()["synced"]["Trips/x.jpg"]
        self.move(node, None, hawaii)  # already in an album before following was on
        self.sync()
        self.assertEqual(self.files(), ["Trips/x.jpg"])


class TestDownloadWait(FollowCase):
    def test_photos_in_no_album_wait(self):
        recent = self.backend.add_remote("new.jpg", PHOTO, created=folder_sync._now_iso())
        old = self.backend.add_remote("old.jpg", PHOTO + b"o")
        album = self.backend.add_album("Trip")
        sorted_ = self.backend.add_remote("sorted.jpg", PHOTO + b"s", created=folder_sync._now_iso(), albums=[album])
        self.sync(TWO_WAY_DOWNLOAD_WAIT_DAYS="3")
        self.assertEqual(self.files(), ["Trip/sorted.jpg", "old.jpg"])
        self.assertIn("wait up to 3 day(s)", self.output)
        self.assertNotIn(recent, self.state()["synced"].values())
        self.assertIn(old, self.state()["synced"].values())
        self.assertIn(sorted_, self.state()["synced"].values())


from test_dashboard import DashboardCase  # noqa: E402


class TestAlbumChoiceApi(DashboardCase):
    def test_move_choices_are_validated(self):
        items = [{"id": "abababababababab", "kind": "album_choice", "rel": "Pixel/x.jpg", "node": "n1",
                  "options": [["albA", "Hawaii", "Hawaii"], ["albB", "Beach", "Beach"]]}]
        (self.state / "conflicts.json").write_text(json.dumps({"version": 1, "conflicts": items}))
        cookie = self.login()
        headers = {**cookie, "X-CSRF-Token": self.csrf_for(cookie)}
        for action, expected in (("move:albA", 200), ("keep_here", 200), ("move:albZ", 400), ("upload_again", 400)):
            status, _, body = self.request("POST", "/api/conflicts", headers, {"decisions": {"abababababababab": action}})
            self.assertEqual(status, expected, (action, body))
        data = json.loads(self.request("GET", "/api/conflicts", cookie)[2])
        self.assertEqual(data["conflicts"][0]["decision"], "keep_here")


class TestOtherAppsAlbums(FollowCase):
    """An album made by another Amazon app (Alexa, Fire TV, ...) can't be opened by Amazon
    Photos' web app: Amazon answers 403 APP_ID_DOES_NOT_HAVE_ACCESS. Not a sign-in problem."""

    def test_album_skipped_not_a_sign_in_error(self):
        pixel = self.backend.add_folder("Pixel 8")
        node = self.backend.add_remote("PXL_0001.jpg", PHOTO, parent=pixel)
        echo = self.backend.add_album("Echo Show photos")
        self.backend.album_children[echo].add(node)
        self.backend.no_access.add(echo)
        self.sync()
        self.assertIn("Skipping album 'Echo Show photos': it belongs to another Amazon app", self.output)
        self.assertNotIn("Sign in again", self.output)
        self.assertEqual(self.files(), ["Pixel 8/PXL_0001.jpg"])  # placed by its Drive folder
        asked = lambda: sum(1 for m, u, _ in self.backend.calls if f"nodes/{echo}/children" in u)
        before = asked()
        self.sync()  # remembered while the album is unchanged
        self.assertEqual(asked(), before)
        self.assertNotIn("Skipping album", self.output)

    def test_other_403_is_still_a_sign_in_problem(self):
        self.backend.fail_next.append((lambda m, u: "/nodes" in u, 403, {}, b'{"message":"Unauthorized"}'))
        self.backend.add_remote("a.jpg", PHOTO)
        code = self.run_sync(**TWO_WAY)
        self.assertEqual(code, folder_sync.EXIT_AUTH, self.output)

    def test_no_access_error_text(self):
        e = folder_sync.AmazonNoAccess(403, '{"code":"APP_ID_DOES_NOT_HAVE_ACCESS"}')
        self.assertNotIsInstance(e, folder_sync.AmazonAuthError)
        self.assertIn("belongs to another Amazon app", str(e))


class TestOtherAppsFolders(FollowCase):
    def test_folder_of_another_app(self):
        alexa = self.backend.add_folder("Alexa")
        self.backend.add_remote("echo.jpg", PHOTO, parent=alexa)
        self.backend.no_access.add(alexa)
        self.sync()
        self.assertEqual(self.files(), ["echo.jpg"])  # the folder path ends at the folder it can't open
        self.assertNotIn("Sign in again", self.output)

    def test_photo_of_another_app(self):
        node = self.backend.add_remote("kindle.jpg", PHOTO)
        self.backend.no_access.add(node)
        self.backend.add_remote("mine.jpg", PHOTO + b"2")
        self.sync()
        self.assertEqual(self.files(), ["mine.jpg"])
        self.assertIn("Skipped kindle.jpg: it belongs to another Amazon app", self.output)
        self.assertEqual(self.status()["summary"]["errors"], 0)
