"""MIRROR_FOLDERS: photos go into Amazon folders that match their folders; photos uploaded
flat before (or moved locally) are moved there; nothing is uploaded twice."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402

ON = {"MIRROR_FOLDERS": "true"}


class MirrorCase(FolderTestCase):
    def folder_path(self, node_id):
        """The folder path of a node on the fake Amazon ("" for the top of Amazon Drive)."""
        parts, parent = [], (self.backend.nodes[node_id].get("parents") or ["root"])[0]
        while parent != "root":
            folder = self.backend.nodes[parent]
            parts.append(folder["name"])
            parent = (folder.get("parents") or ["root"])[0]
        return "/".join(reversed(parts))

    def folders(self):
        return sorted(n["name"] for n in self.backend.nodes.values() if n.get("kind") == "FOLDER" and n["id"] != "root")

    def report(self):
        return {c["key"]: c for c in json.loads((self.state_dir / "run_report.json").read_text())["categories"]}

    def where(self):
        synced = self.state()["synced"]
        return {rel: self.folder_path(node) for rel, node in synced.items()}


class TestUploadIntoFolders(MirrorCase):
    def test_photos_land_in_matching_folders(self):
        self.put("top.jpg")
        self.put("(CONCERT) 2016 - Pitbull/IMG_3853.JPG")
        self.put("2024/Beach/a.jpg")
        self.put("2024/Ski/b.jpg")
        self.put("2024/c.jpg")
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.where(), {
            "top.jpg": "", "(CONCERT) 2016 - Pitbull/IMG_3853.JPG": "(CONCERT) 2016 - Pitbull",
            "2024/Beach/a.jpg": "2024/Beach", "2024/Ski/b.jpg": "2024/Ski", "2024/c.jpg": "2024"})
        self.assertEqual(self.folders(), ["(CONCERT) 2016 - Pitbull", "2024", "Beach", "Ski"])
        self.assertEqual(self.backend.moves, [])  # uploaded straight into place
        self.assertEqual(len(self.report()["folders"]["items"]), 4)
        # a second run makes nothing and moves nothing
        self.backend.calls.clear()
        self.put("2024/Beach/d.jpg")
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.folders(), ["(CONCERT) 2016 - Pitbull", "2024", "Beach", "Ski"])
        self.assertEqual(self.where()["2024/Beach/d.jpg"], "2024/Beach")

    def test_same_names_in_different_folders_dont_clash(self):
        self.put("a/IMG_1.jpg", b"one")
        self.put("b/IMG_1.jpg", b"two")
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        names = {self.backend.nodes[n]["name"] for n in self.state()["synced"].values()}
        self.assertEqual(names, {"IMG_1.jpg"})  # no " (2)" renames needed

    def test_an_existing_folder_is_used_not_duplicated(self):
        self.backend.add_folder("Family")
        self.put("Family/x.jpg")
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.folders(), ["Family"])
        self.assertEqual(self.where()["Family/x.jpg"], "Family")

    def test_inside_the_amazon_folder_setting(self):
        self.put("2024/a.jpg")
        self.assertEqual(self.run_sync(AP_PARENT_FOLDER="NAS", **ON), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.where(), {"2024/a.jpg": "NAS/2024"})

    def test_a_folder_trashed_on_amazon_is_made_again(self):
        self.put("2024/a.jpg")
        self.run_sync(**ON)
        folder = self.state()["remote_folders"]["2024"]
        self.backend.nodes[folder]["status"] = "TRASH"
        self.put("2024/b.jpg")
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        new = self.state()["remote_folders"]["2024"]
        self.assertNotEqual(new, folder)
        self.assertIn(new, self.backend.nodes[self.state()["synced"]["2024/b.jpg"]]["parents"])

    def test_dry_run_makes_and_moves_nothing(self):
        self.put("2024/Beach/a.jpg")
        self.assertEqual(self.run_sync(DRY_RUN="true", **ON), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.folders(), [])
        self.assertEqual([i[0] for i in self.report()["folders"]["items"]], ["2024", "2024/Beach"])


class TestMoveExistingUploads(MirrorCase):
    def test_flat_uploads_are_moved_not_uploaded_again(self):
        self.put("top.jpg")
        self.put("2024/Beach/a.jpg")
        self.put("Family/b.jpg")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)  # the old, flat way
        self.assertEqual(set(self.where().values()), {""})
        nodes = dict(self.state()["synced"])
        uploads = len(self.backend.uploads())
        # the dry run lists the moves and changes nothing
        self.assertEqual(self.run_sync(DRY_RUN="true", **ON), folder_sync.EXIT_OK, self.output)
        self.assertEqual(sorted(i[0] for i in self.report()["placed"]["items"]), ["2024/Beach/a.jpg", "Family/b.jpg"])
        self.assertEqual(self.backend.moves, [])
        # the real run moves them
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.where(), {"top.jpg": "", "2024/Beach/a.jpg": "2024/Beach", "Family/b.jpg": "Family"})
        self.assertEqual(self.state()["synced"], nodes)  # the same photos on Amazon
        self.assertEqual(len(self.backend.uploads()), uploads)
        self.assertEqual(len(self.backend.moves), 2)
        # and only once
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        self.assertEqual(len(self.backend.moves), 2)

    def test_a_photo_in_the_amazon_trash_is_not_moved_and_does_not_end_the_sign_in(self):
        """Amazon answers 403 "Cannot move a node with status TRASH". That is about the photo,
        not the sign-in: the run goes on, the other photos are moved, and it isn't tried again."""
        self.put("2024/Beach/a.jpg", b"one")
        self.put("Family/b.jpg", b"two")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)  # flat, the old way
        trashed = self.state()["synced"]["2024/Beach/a.jpg"]
        self.backend.move_refused.add(trashed)  # trashed on Amazon after the library was last read
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        self.assertNotIn("Sign in again", self.output)
        self.assertIn("it is in the Amazon trash", self.output)
        self.assertEqual(self.where()["Family/b.jpg"], "Family")  # the rest was moved
        self.assertIn("2024/Beach/a.jpg", self.report()["warnings"]["items"][0][0])
        self.assertNotIn("errors", self.report())
        attempts = sum(1 for m, u, _ in self.backend.calls if m == "POST" and "/children" in u and trashed not in u)
        self.run_sync(**ON)
        self.assertNotIn("in the Amazon trash", self.output)  # not tried again
        self.assertEqual(sum(1 for m, u, _ in self.backend.calls if m == "POST" and "/children" in u and trashed not in u), attempts)

    def test_a_photo_moved_to_another_folder_here_moves_on_amazon(self):
        self.put("Inbox/a.jpg", b"photo")
        self.run_sync(**ON)
        node = self.state()["synced"]["Inbox/a.jpg"]
        (self.src / "Trips").mkdir()
        (self.src / "Inbox/a.jpg").rename(self.src / "Trips/a.jpg")
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.state()["synced"].get("Trips/a.jpg"), node)
        self.assertEqual(self.folder_path(node), "Trips")

    def test_an_identical_copy_in_someone_elses_folder_is_left_alone(self):
        other = self.backend.add_folder("P:")
        node = self.backend.add_remote("a.jpg", b"same photo", parent=other)
        self.put("2024/a.jpg", b"same photo")
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.state()["synced"]["2024/a.jpg"], node)  # adopted, not uploaded again
        self.assertEqual(self.folder_path(node), "P:")  # and left where it is
        self.assertEqual(self.backend.moves, [])


class TestFolderAlbumsAfterWipe(MirrorCase):
    """The user's case: Delete everything (albums go to the trash), then a fresh sync with
    One album per folder. Same-named albums in the trash must never be used."""

    ALBUMS = {"FOLDER_ALBUMS": "full", **ON}

    def album_of(self, rel):
        node = self.state()["synced"][rel]
        return [a for a, kids in self.backend.album_children.items() if node in kids]

    def check(self, stale):
        old = self.backend.add_album("(CONCERT) 2016 - Pitbull")
        self.backend.nodes[old]["status"] = "TRASH"
        self.backend.stale_album_search = stale
        self.put("(CONCERT) 2016 - Pitbull/IMG_3853.JPG")
        self.put("2024/Beach/a.jpg")
        self.assertEqual(self.run_sync(**self.ALBUMS), folder_sync.EXIT_OK, self.output)
        for rel, name in (("(CONCERT) 2016 - Pitbull/IMG_3853.JPG", "(CONCERT) 2016 - Pitbull"),
                          ("2024/Beach/a.jpg", "2024 › Beach")):
            albums = self.album_of(rel)
            self.assertEqual(len(albums), 1, (rel, albums, self.output))
            self.assertNotEqual(albums[0], old)
            self.assertEqual(self.backend.nodes[albums[0]]["status"], "AVAILABLE")
            self.assertEqual(self.backend.nodes[albums[0]]["name"], name)

    def test_trashed_album_listed_with_its_status(self):
        self.check(None)

    def test_trashed_album_still_listed_as_available(self):
        self.check("AVAILABLE")

    def test_trashed_album_listed_without_a_status(self):
        self.check("-")


class TestUsersUpgradePath(MirrorCase):
    """Flat uploads from an older version, old albums in the trash (Delete everything), then
    1.8 with One album per folder: one sync puts everything right, the next changes nothing."""

    def run_case(self, **mode):
        b = self.backend
        self.put("(CONCERT) 2016 - Pitbull/IMG_3853.JPG")
        self.put("(CONCERT) 2016 - Pitbull/IMG_3854.JPG")
        self.put("(BIRTHDAY) 2023 - Manny's 18th/a.jpg")
        self.put("2024/Beach/b.jpg")
        self.put("loose.jpg")
        self.assertEqual(self.run_sync(**mode), folder_sync.EXIT_OK, self.output)  # old: flat, no albums
        for name in ("(CONCERT) 2016 - Pitbull", "(BIRTHDAY) 2023 - Manny's 18th"):
            b.nodes[b.add_album(name)]["status"] = "TRASH"
        b.stale_album_search = "AVAILABLE"
        env = {"FOLDER_ALBUMS": "full", "MIRROR_FOLDERS": "true", **mode}
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        synced = self.state()["synced"]
        self.assertEqual(self.where(), {
            "(CONCERT) 2016 - Pitbull/IMG_3853.JPG": "(CONCERT) 2016 - Pitbull",
            "(CONCERT) 2016 - Pitbull/IMG_3854.JPG": "(CONCERT) 2016 - Pitbull",
            "(BIRTHDAY) 2023 - Manny's 18th/a.jpg": "(BIRTHDAY) 2023 - Manny's 18th",
            "2024/Beach/b.jpg": "2024/Beach", "loose.jpg": ""})
        live = {n["name"]: b.album_children[n["id"]] for n in b.nodes.values()
                if n["kind"] == "VISUAL_COLLECTION" and n["status"] == "AVAILABLE"}
        self.assertEqual(live, {
            "(CONCERT) 2016 - Pitbull": {synced["(CONCERT) 2016 - Pitbull/IMG_3853.JPG"],
                                         synced["(CONCERT) 2016 - Pitbull/IMG_3854.JPG"]},
            "(BIRTHDAY) 2023 - Manny's 18th": {synced["(BIRTHDAY) 2023 - Manny's 18th/a.jpg"]},
            "2024 › Beach": {synced["2024/Beach/b.jpg"]}})
        report = self.report()
        self.assertEqual(len({i[0] for i in report["albums"]["items"]}), 3)
        self.assertEqual(len(report["placed"]["items"]), 4)
        # the next sync has nothing to do on Amazon
        b.calls.clear()
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        self.assertEqual(b.amazon_writes(), [])

    def test_backup_mode(self):
        self.run_case()

    def test_two_way_mode(self):
        self.run_case(TWO_WAY_SYNC="true")


class TestRepairsAFailedRun(MirrorCase):
    def test_albums_recorded_as_trashed_ones_are_made_again(self):
        """What 1.8.0 saved when it used a trashed album: the next sync makes a new one."""
        b = self.backend
        self.put("Trip/a.jpg")
        env = {"FOLDER_ALBUMS": "full", **ON}
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        state = self.state()
        album = state["mirror_albums"]["Trip"]["node_id"]
        b.nodes[album]["status"] = "TRASH"  # as if the photos had gone into a trashed album
        state["mirror_albums"]["Trip"]["owned"] = False
        (self.state_dir / "state.json").write_text(json.dumps(state))
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        new = self.state()["mirror_albums"]["Trip"]["node_id"]
        self.assertNotEqual(new, album)
        self.assertEqual(b.nodes[new]["status"], "AVAILABLE")
        self.assertEqual(b.album_children[new], {self.state()["synced"]["Trip/a.jpg"]})


class TestNamesAndDuplicates(MirrorCase):
    def test_sub_folder_album_names_have_no_slash(self):
        self.backend.reject_slash_names = True
        self.put("2016 - Hawaii - (October 2016)/Maui-Haleakala Summit/a.jpg")
        self.assertEqual(self.run_sync(FOLDER_ALBUMS="full", **ON), folder_sync.EXIT_OK, self.output)
        names = [n["name"] for n in self.backend.nodes.values() if n["kind"] == "VISUAL_COLLECTION"]
        self.assertEqual(names, ["2016 - Hawaii - (October 2016) › Maui-Haleakala Summit"])

    def test_the_same_photo_in_two_folders_is_not_moved_back_and_forth(self):
        self.put("a.jpg", b"same")
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        self.put("Trip/a.jpg", b"same")  # copies added later are matched to that upload
        self.put("Trip/Day 1/a.jpg", b"same")
        for _ in range(3):
            self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        nodes = set(self.state()["synced"].values())
        self.assertEqual(len(nodes), 1, self.state()["synced"])  # one photo on Amazon
        self.assertEqual(self.backend.moves, [])  # stays with its first copy, never shuffled


class TestBusyAmazon(MirrorCase):
    def test_a_move_answered_busy_is_retried(self):
        self.put("Trip/a.jpg")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)  # flat
        self.backend.fail_next = [(lambda m, u: m == "POST" and u.split("?")[0].endswith("/children"), 503, {})]
        self.assertEqual(self.run_sync(**ON), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.where(), {"Trip/a.jpg": "Trip"})
        self.assertIn("Amazon is busy (HTTP 503)", self.output)


class TestMoveOutThenDeleteFolder(MirrorCase):
    """The user's case: one photo moved from Old to New, the rest of Old deleted here (asked
    about on the Conflicts tab, decided "delete on Amazon"). Afterwards the moved photo must be
    only in New (folder and album), and Old's album and Amazon folder must be gone."""

    def run_case(self, **mode):
        b = self.backend
        env = {"FOLDER_ALBUMS": "full", "MIRROR_FOLDERS": "true", **mode}
        self.put("Old/keep.jpg", b"the moved one")
        self.put("Old/x.jpg", b"x")
        self.put("Old/y.jpg", b"y")
        self.put("Other/z.jpg", b"z")
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        moved = self.state()["synced"]["Old/keep.jpg"]
        old_album = self.state()["mirror_albums"]["Old"]["node_id"]
        old_folder = self.state()["remote_folders"]["Old"]
        (self.src / "New").mkdir()
        (self.src / "Old/keep.jpg").rename(self.src / "New/keep.jpg")
        (self.src / "Old/x.jpg").unlink()
        (self.src / "Old/y.jpg").unlink()
        (self.src / "Old").rmdir()
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        conflicts = json.loads((self.state_dir / "conflicts.json").read_text())["conflicts"]
        self.assertEqual(sorted(c["rel"] for c in conflicts), ["Old/x.jpg", "Old/y.jpg"])
        (self.state_dir / "conflict_decisions.json").write_text(json.dumps(
            {"version": 1, "decisions": {c["id"]: "delete_on_amazon" for c in conflicts}}))
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.state()["synced"]["New/keep.jpg"], moved)  # not uploaded again
        self.assertEqual(self.folder_path(moved), "New")
        live = {n["name"]: b.album_children[n["id"]] for n in b.nodes.values()
                if n["kind"] == "VISUAL_COLLECTION" and n["status"] == "AVAILABLE"}
        self.assertEqual(set(live), {"New", "Other"}, live)
        self.assertEqual(live["New"], {moved})
        self.assertNotEqual(b.nodes[old_album]["status"], "AVAILABLE")
        self.assertNotIn("Old", self.state()["mirror_albums"])
        self.assertNotEqual(b.nodes[old_folder]["status"], "AVAILABLE")  # the empty folder is gone
        self.assertNotIn("Old", self.state()["remote_folders"])
        live_folders = sorted(n["name"] for n in b.nodes.values() if n.get("kind") == "FOLDER"
                              and n["id"] != "root" and n.get("status", "AVAILABLE") == "AVAILABLE")
        self.assertEqual(live_folders, ["New", "Other"])
        # and a further sync changes nothing
        b.calls.clear()
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        self.assertEqual(b.amazon_writes(), [])

    def test_backup_mode_asking(self):
        self.run_case(BACKUP_LOCAL_DELETE="ask")

    def test_two_way_mode(self):
        self.run_case(TWO_WAY_SYNC="true")

    def setup_old(self, **env):
        self.put("Old/keep.jpg", b"the moved one")
        self.put("Old/x.jpg", b"x")
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        return (self.state()["synced"]["Old/keep.jpg"], self.state()["synced"]["Old/x.jpg"],
                self.state()["mirror_albums"]["Old"]["node_id"], self.state()["remote_folders"]["Old"])

    def empty_old(self):
        (self.src / "New").mkdir()
        (self.src / "Old/keep.jpg").rename(self.src / "New/keep.jpg")
        (self.src / "Old/x.jpg").unlink()
        (self.src / "Old").rmdir()

    def test_while_asking_the_album_keeps_only_the_photos_waiting_for_a_decision(self):
        env = {"FOLDER_ALBUMS": "full", "MIRROR_FOLDERS": "true", "BACKUP_LOCAL_DELETE": "ask"}
        moved, x, album, folder = self.setup_old(**env)
        self.empty_old()
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.album_children[album], {x})  # the moved photo left it
        self.assertEqual(self.backend.nodes[album]["status"], "AVAILABLE")
        self.assertEqual(self.backend.nodes[folder]["status"], "AVAILABLE")  # x is still in it

    def test_keep_rule_keeps_album_and_folder_of_kept_photos(self):
        env = {"FOLDER_ALBUMS": "full", "MIRROR_FOLDERS": "true", "BACKUP_LOCAL_DELETE": "keep"}
        moved, x, album, folder = self.setup_old(**env)
        self.empty_old()
        for _ in range(2):
            self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.album_children[album], {x})
        self.assertEqual(self.folder_path(x), "Old")
        self.assertEqual(self.backend.nodes[folder]["status"], "AVAILABLE")
        self.assertEqual(self.folder_path(moved), "New")

    def test_a_folder_holding_something_added_on_amazon_stays(self):
        env = {"MIRROR_FOLDERS": "true", "BACKUP_LOCAL_DELETE": "delete"}
        self.put("Old/a.jpg", b"a")
        self.put("other.jpg", b"o")
        self.run_sync(**env)
        folder = self.state()["remote_folders"]["Old"]
        self.backend.add_remote("mine.jpg", b"added on amazon", parent=folder)
        (self.src / "Old/a.jpg").unlink()
        (self.src / "Old").rmdir()
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.nodes[folder]["status"], "AVAILABLE")
        self.assertIn("it still holds files, so it stays", self.output)

    def test_emptied_folder_goes_in_the_same_run_but_not_in_a_dry_run(self):
        env = {"MIRROR_FOLDERS": "true", "BACKUP_LOCAL_DELETE": "delete"}
        self.put("Old/Sub/a.jpg", b"a")
        self.put("other.jpg", b"o")
        self.run_sync(**env)
        folders = dict(self.state()["remote_folders"])
        (self.src / "Old/Sub/a.jpg").unlink()
        (self.src / "Old/Sub").rmdir()
        (self.src / "Old").rmdir()
        self.assertEqual(self.run_sync(DRY_RUN="true", **env), folder_sync.EXIT_OK, self.output)
        self.assertTrue(all(self.backend.nodes[f]["status"] == "AVAILABLE" for f in folders.values()))
        self.assertEqual(self.run_sync(**env), folder_sync.EXIT_OK, self.output)
        self.assertTrue(all(self.backend.nodes[f]["status"] == "TRASH" for f in folders.values()))
        self.assertEqual([i[0] for i in self.report()["folders_removed"]["items"]], ["Old/Sub", "Old"])
        self.assertEqual(self.state()["remote_folders"], {})
