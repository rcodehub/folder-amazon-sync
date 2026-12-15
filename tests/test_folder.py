"""Folder-Amazon-Sync: scanning, uploads, changes, moves, deletions, albums, limits."""

import json
from unittest.mock import patch
import re
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import OLD, SECRETS, FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402


class TestScanAndUpload(FolderTestCase):
    def test_uploads_photos_and_is_idempotent(self):
        self.put("a.jpg")
        self.put("sub/b.HEIC")
        self.put("notes.txt")
        self.put("clip.mp4")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual(set(self.state()["synced"]), {"a.jpg", "sub/b.HEIC"})
        self.assertEqual(set(self.backend.files()), {"a.jpg", "b.HEIC"})
        self.assertEqual(self.backend.content[self.state()["synced"]["a.jpg"]], b"content of a.jpg")
        self.backend.calls.clear()
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK)
        self.assertEqual(self.backend.amazon_writes(), [])
        self.assertIn("Uploaded: 0, Deleted: 0", self.output)

    def test_videos_when_enabled(self):
        self.put("clip.MOV")
        self.run_sync(SYNC_TYPES="IMAGE,VIDEO")
        self.assertIn("clip.MOV", self.state()["synced"])

    def test_hidden_symlinks_and_nas_folders_are_ignored(self):
        self.put(".hidden.jpg")
        self.put(".thumbs/x.jpg")
        self.put("@eaDir/y.jpg")
        self.put("#recycle/z.jpg")
        target = self.put("real.jpg")
        os.symlink(target, self.src / "link.jpg")
        self.run_sync()
        self.assertEqual(set(self.state()["synced"]), {"real.jpg"})

    def test_filters(self):
        self.put("keep.jpg")
        self.put("raw.CR2")
        self.put("big.jpg", b"x" * 3 * 1024 * 1024)
        self.put("empty.jpg", b"")
        self.put("Screenshots/s.png")
        code = self.run_sync(SKIP_RAW="true", MAX_FILE_MB="2", EXCLUDE_PATTERNS="Screenshots/*")
        self.assertEqual(code, folder_sync.EXIT_OK, self.output)
        self.assertEqual(set(self.state()["synced"]), {"keep.jpg"})
        for text in ("raw 1", "size 1", "empty 1", "pattern 1"):
            self.assertIn(text, self.output)

    def test_exclude_pattern_on_file_name(self):
        self.put("a/IMG_1.jpg")
        self.put("a/thumb_1.jpg")
        self.run_sync(EXCLUDE_PATTERNS="thumb_*")
        self.assertEqual(set(self.state()["synced"]), {"a/IMG_1.jpg"})

    def test_files_still_being_written_wait(self):
        self.put("fresh.jpg", mtime=time.time())
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK)
        self.assertEqual(self.state()["synced"], {})
        self.assertIn("Deferred: 1", self.output)
        self.run_sync(MIN_FILE_AGE_SECONDS="0")
        self.assertIn("fresh.jpg", self.state()["synced"])

    def test_filters_never_delete(self):
        self.put("a.jpg")
        self.put("b.dng")
        self.run_sync(SYNC_MODE="mirror")
        self.run_sync(SYNC_MODE="mirror", SKIP_RAW="true")
        self.assertEqual(set(self.state()["synced"]), {"a.jpg", "b.dng"})
        self.assertEqual(self.backend.trashed, set())

    def test_name_conflict_with_other_content_is_renamed(self):
        self.put("x/IMG_1.jpg", b"one")
        self.put("y/IMG_1.jpg", b"two")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)
        names = set(self.backend.files())
        self.assertEqual(len(names), 2)
        self.assertIn("IMG_1.jpg", names)

    def test_existing_amazon_copy_is_adopted(self):
        self.put("a.jpg", b"same bytes")
        self.put("copy/a.jpg", b"same bytes")
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)
        state = self.state()
        self.assertEqual(state["synced"]["a.jpg"], state["synced"]["copy/a.jpg"])
        self.assertEqual(len(self.backend.uploads()), 2)  # second one hits 409 and is adopted
        self.assertEqual(state["adopted_nodes"], [state["synced"]["a.jpg"]])

    def test_upload_into_parent_folder(self):
        self.put("a.jpg")
        self.run_sync(AP_PARENT_FOLDER="Backup")
        node = self.backend.nodes[self.state()["synced"]["a.jpg"]]
        folder = self.backend.nodes[node["parents"][0]]
        self.assertEqual((folder["kind"], folder["name"]), ("FOLDER", "Backup"))


class TestChangesAndMoves(FolderTestCase):
    def test_touched_but_identical_file_is_not_reuploaded(self):
        self.put("a.jpg")
        self.run_sync()
        os.utime(self.src / "a.jpg", (OLD + 60, OLD + 60))
        self.backend.calls.clear()
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK)
        self.assertEqual(self.backend.uploads(), [])
        self.assertEqual(self.state()["files"]["a.jpg"]["mtime_ns"], os.stat(self.src / "a.jpg").st_mtime_ns)

    def test_changed_file_is_uploaded_again_and_old_version_kept(self):
        self.put("a.jpg", b"v1")
        self.run_sync()
        old_node = self.state()["synced"]["a.jpg"]
        self.put("a.jpg", b"version two", mtime=OLD + 60)
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)
        state = self.state()
        new_node = state["synced"]["a.jpg"]
        self.assertNotEqual(new_node, old_node)
        self.assertEqual(self.backend.content[new_node], b"version two")
        replaced = [k for k in state["synced"] if k.startswith("a.jpg#replaced-")]
        self.assertEqual(len(replaced), 1)
        self.assertEqual(state["synced"][replaced[0]], old_node)
        self.assertEqual(self.backend.trashed, set())  # accumulate keeps the old version

    def test_changed_file_old_version_trashed_in_mirror_mode(self):
        for i in range(10):
            self.put(f"f{i}.jpg")
        self.put("a.jpg", b"v1")
        self.run_sync(SYNC_MODE="mirror")
        old_node = self.state()["synced"]["a.jpg"]
        self.put("a.jpg", b"version two", mtime=OLD + 60)
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, {old_node})
        self.assertFalse([k for k in self.state()["synced"] if "#replaced-" in k])

    def test_moved_file_keeps_its_amazon_copy(self):
        self.put("old/IMG_1.jpg", b"unique photo")
        self.run_sync(SYNC_MODE="mirror")
        node = self.state()["synced"]["old/IMG_1.jpg"]
        (self.src / "new").mkdir()
        os.rename(self.src / "old/IMG_1.jpg", self.src / "new/IMG_1.jpg")
        self.backend.calls.clear()
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.uploads(), [])
        self.assertEqual(self.state()["synced"], {"new/IMG_1.jpg": node})
        self.assertEqual(self.backend.trashed, set())
        self.assertIn("Moved: old/IMG_1.jpg → new/IMG_1.jpg", self.output)

    def test_renamed_file_renames_amazon_copy(self):
        self.put("IMG_1.jpg", b"unique photo")
        self.run_sync()
        node = self.state()["synced"]["IMG_1.jpg"]
        os.rename(self.src / "IMG_1.jpg", self.src / "Beach.jpg")
        self.run_sync()
        self.assertEqual(self.state()["synced"], {"Beach.jpg": node})
        self.assertEqual(self.backend.nodes[node]["name"], "Beach.jpg")

    def test_dry_run_move_plans_no_upload(self):
        self.put("a/x.jpg", b"unique")
        self.run_sync()
        (self.src / "b").mkdir()
        os.rename(self.src / "a/x.jpg", self.src / "b/x.jpg")
        self.backend.calls.clear()
        self.run_sync(DRY_RUN="true")
        self.assertIn("Would treat b/x.jpg as moved", self.output)
        self.assertNotIn("Would upload b/x.jpg", self.output)
        self.assertEqual(self.backend.amazon_writes(), [])


class TestDeletionSafety(FolderTestCase):
    def setUp(self):
        super().setUp()
        for i in range(10):
            self.put(f"f{i}.jpg")

    def test_accumulate_keeps_deleted_files_by_default(self):
        self.run_sync()
        (self.src / "f0.jpg").unlink()
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK)
        self.assertIn("f0.jpg", self.state()["synced"])
        self.assertEqual(self.backend.trashed, set())

    def test_mirror_trashes_deleted_file(self):
        self.run_sync(SYNC_MODE="mirror")
        node = self.state()["synced"]["f0.jpg"]
        (self.src / "f0.jpg").unlink()
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, {node})
        self.assertNotIn("f0.jpg", self.state()["synced"])
        self.assertNotIn("f0.jpg", self.state()["files"])

    def test_album_only_mode_does_not_trash(self):
        self.run_sync(SYNC_MODE="mirror", AP_ALBUM_NAME="All")
        node = self.state()["synced"]["f0.jpg"]
        album = self.state()["album_node_id"]
        (self.src / "f0.jpg").unlink()
        self.run_sync(SYNC_MODE="mirror", AP_ALBUM_NAME="All", AP_DELETE_MODE="album_only")
        self.assertEqual(self.backend.trashed, set())
        self.assertNotIn(node, self.backend.album_children[album])

    def test_deletion_brake(self):
        for i in range(10, 40):
            self.put(f"f{i}.jpg")
        self.run_sync(SYNC_MODE="mirror")
        for i in range(12):  # 12 of 40 = 30% > 20%, and more than 10 files
            (self.src / f"f{i}.jpg").unlink()
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_DELETE_BLOCKED)
        self.assertEqual(self.backend.trashed, set())
        self.assertIn("Deletions held back", self.output)

    def test_few_deletions_ignore_the_fraction(self):
        self.run_sync(SYNC_MODE="mirror")
        for i in range(5):  # 5 of 10 = 50%, but only 5 files
            (self.src / f"f{i}.jpg").unlink()
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(len(self.backend.trashed), 5)

    def test_single_deletion_in_tiny_folder(self):
        for i in range(2, 10):
            (self.src / f"f{i}.jpg").unlink()
        self.run_sync(SYNC_MODE="mirror")
        (self.src / "f0.jpg").unlink()  # 1 of 2 = 50%
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(set(self.state()["synced"]), {"f1.jpg"})
        self.assertEqual(len(self.backend.trashed), 1)

    def test_removing_everything_tracked_is_still_braked(self):
        self.run_sync(SYNC_MODE="mirror")
        for i in range(10):
            (self.src / f"f{i}.jpg").unlink()
        self.put("other.jpg")  # folder not empty, but every tracked file is gone
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_DELETE_BLOCKED)
        self.assertEqual(self.backend.trashed, set())

    def test_missing_share_changes_nothing(self):
        self.run_sync(SYNC_MODE="mirror")
        self.backend.calls.clear()
        code = self.run_sync(SYNC_MODE="mirror", SOURCE_DIR=str(self.src / "not-mounted"))
        self.assertEqual(code, folder_sync.EXIT_ERROR)
        self.assertIn("is the share mounted", self.output)
        self.assertEqual(self.backend.calls, [])

    def test_empty_mount_point_blocks_deletions(self):
        self.run_sync(SYNC_MODE="mirror", MAX_DELETE_FRACTION="0.99", MAX_DELETE_COUNT="100")
        for p in list(self.src.iterdir()):
            p.unlink()
        code = self.run_sync(SYNC_MODE="mirror", MAX_DELETE_FRACTION="0.99", MAX_DELETE_COUNT="100")
        self.assertEqual(code, folder_sync.EXIT_DELETE_BLOCKED)
        self.assertEqual(self.backend.trashed, set())
        self.assertIn("is the right share mounted", self.output)

    def test_emptied_folder_syncs_with_fraction_one(self):
        for i in range(1, 10):
            (self.src / f"f{i}.jpg").unlink()
        self.run_sync(SYNC_MODE="mirror")
        node = self.state()["synced"]["f0.jpg"]
        (self.src / "f0.jpg").unlink()  # the only photo: the folder is now empty
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_DELETE_BLOCKED)
        code = self.run_sync(SYNC_MODE="mirror", MAX_DELETE_FRACTION="1")
        self.assertEqual(code, folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, {node})
        self.assertEqual(self.state()["synced"], {})
        self.assertIn("allowed (MAX_DELETE_FRACTION=1)", self.output)

    def test_emptied_folder_syncs_with_allow_empty_folder(self):
        for i in range(1, 10):
            (self.src / f"f{i}.jpg").unlink()
        self.run_sync(SYNC_MODE="mirror")
        node = self.state()["synced"]["f0.jpg"]
        (self.src / "f0.jpg").unlink()
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_DELETE_BLOCKED)
        self.assertIn("set ALLOW_EMPTY_FOLDER=true", self.output)
        self.assertIn("set ALLOW_EMPTY_FOLDER=true", " ".join(self.status()["summary"]["delete_hints"]))
        code = self.run_sync(SYNC_MODE="mirror", ALLOW_EMPTY_FOLDER="true")
        self.assertEqual(code, folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, {node})
        self.assertIn("allowed (ALLOW_EMPTY_FOLDER=true)", self.output)

    def test_last_photo_of_a_subfolder_is_deleted(self):
        # the folder still has other photos, so one deletion passes with the defaults,
        # and the subfolder's album goes too
        self.put("Trip/only.jpg")
        self.run_sync(SYNC_MODE="mirror", FOLDER_ALBUMS="top")
        node = self.state()["synced"]["Trip/only.jpg"]
        album = self.state()["mirror_albums"]["Trip"]["node_id"]
        (self.src / "Trip" / "only.jpg").unlink()
        (self.src / "Trip").rmdir()
        code = self.run_sync(SYNC_MODE="mirror", FOLDER_ALBUMS="top")
        self.assertEqual(code, folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, {node, album})

    def test_deleting_a_whole_subfolder_names_the_setting(self):
        for i in range(30):
            self.put(f"Trip/t{i}.jpg")
        self.run_sync(SYNC_MODE="mirror")
        for p in list((self.src / "Trip").iterdir()):
            p.unlink()
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_DELETE_BLOCKED)
        self.assertIn("set MAX_DELETE_FRACTION to 0.75 or more", self.output)
        self.assertEqual(self.backend.trashed, set())
        code = self.run_sync(SYNC_MODE="mirror", MAX_DELETE_FRACTION="0.75")
        self.assertEqual(code, folder_sync.EXIT_OK, self.output)
        self.assertEqual(len(self.backend.trashed), 30)

    def test_count_hint(self):
        for i in range(60):
            self.put(f"Big/b{i}.jpg")
        self.run_sync(SYNC_MODE="mirror")
        for p in list((self.src / "Big").iterdir()):
            p.unlink()
        self.run_sync(SYNC_MODE="mirror", MAX_DELETE_FRACTION="0.9")
        self.assertIn("set MAX_DELETE_COUNT to 60 or more", self.output)

    def test_unreadable_folder_blocks_deletions(self):
        if os.geteuid() == 0:
            self.skipTest("root can read every folder")
        self.put("locked/a.jpg")
        self.run_sync(SYNC_MODE="mirror")
        (self.src / "f0.jpg").unlink()
        (self.src / "locked").chmod(0)
        self.addCleanup((self.src / "locked").chmod, 0o755)
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_DELETE_BLOCKED)
        self.assertEqual(self.backend.trashed, set())

    def test_adopted_copies_are_never_trashed(self):
        # a file whose Amazon copy already existed (409 + same MD5) is adopted, never trashed
        self.backend.nodes["theirs"] = {"id": "theirs", "name": "dup.jpg", "kind": "FILE",
                                        "status": "AVAILABLE", "parents": ["root"],
                                        "contentProperties": {"md5": __import__("hashlib").md5(b"same").hexdigest()}}
        self.put("dup.jpg", b"same")
        self.run_sync(SYNC_MODE="mirror")
        self.assertEqual(self.state()["synced"]["dup.jpg"], "theirs")
        (self.src / "dup.jpg").unlink()
        self.assertEqual(self.run_sync(SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertNotIn("theirs", self.backend.trashed)
        self.assertNotIn("dup.jpg", self.state()["synced"])

    def test_pruning_in_accumulate_mode(self):
        self.run_sync()
        (self.src / "f0.jpg").unlink()
        self.run_sync(PRUNE_MODE="max_count", PRUNE_MAX_COUNT="9")
        self.assertNotIn("f0.jpg", self.state()["synced"])
        self.assertEqual(len(self.backend.trashed), 1)

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.run_sync(DRY_RUN="true", AP_ALBUM_NAME="All", FOLDER_ALBUMS="top"),
                         folder_sync.EXIT_OK, self.output)
        self.assertEqual([w for w in self.backend.amazon_writes()], [])
        self.assertFalse((self.state_dir / "state.json").exists())
        self.assertIn("Would upload f0.jpg", self.output)


class TestFolderAlbums(FolderTestCase):
    def setUp(self):
        super().setUp()
        self.put("root.jpg")
        self.put("2024/Beach/a.jpg")
        self.put("2024/Beach/b.jpg")
        self.put("2024/Ski/c.jpg")
        self.put("Family/d.jpg")

    def album_names(self):
        return {n["name"]: n["id"] for n in self.backend.nodes.values() if n["kind"] == "VISUAL_COLLECTION"}

    def members(self, name):
        synced = self.state()["synced"]
        node_to_rel = {v: k for k, v in synced.items()}
        return {node_to_rel[n] for n in self.backend.album_children[self.album_names()[name]]}

    def test_top_level_albums(self):
        self.assertEqual(self.run_sync(FOLDER_ALBUMS="top"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(set(self.album_names()), {"2024", "Family"})
        self.assertEqual(self.members("2024"), {"2024/Beach/a.jpg", "2024/Beach/b.jpg", "2024/Ski/c.jpg"})

    def test_full_path_albums_with_prefix(self):
        self.run_sync(FOLDER_ALBUMS="full", FOLDER_ALBUM_PREFIX="NAS: ")
        self.assertEqual(set(self.album_names()), {"NAS: 2024 › Beach", "NAS: 2024 › Ski", "NAS: Family"})
        self.assertEqual(self.members("NAS: 2024 › Beach"), {"2024/Beach/a.jpg", "2024/Beach/b.jpg"})

    def test_combined_album_and_folder_albums(self):
        self.run_sync(FOLDER_ALBUMS="top", AP_ALBUM_NAME="Everything")
        self.assertEqual(len(self.members("Everything")), 5)

    def test_existing_same_name_album_is_used_not_duplicated(self):
        # e.g. made on Amazon from the uploaded folder: photos are added, its own content stays
        self.backend.album_children["album99"] = {"foreign"}
        self.backend.nodes["album99"] = {"id": "album99", "name": "Family", "kind": "VISUAL_COLLECTION",
                                         "status": "AVAILABLE"}
        self.assertEqual(self.run_sync(FOLDER_ALBUMS="top"), folder_sync.EXIT_OK, self.output)
        families = [n for n in self.backend.nodes.values() if n["kind"] == "VISUAL_COLLECTION" and n["name"] == "Family"]
        self.assertEqual(len(families), 1)
        synced = self.state()["synced"]
        self.assertEqual(self.backend.album_children["album99"], {"foreign", synced["Family/d.jpg"]})
        self.assertIs(self.state()["mirror_albums"]["Family"]["owned"], False)
        self.assertIn("Using your Amazon album 'Family'", self.output)

    def test_existing_album_never_emptied_renamed_or_deleted(self):
        self.backend.album_children["album99"] = {"foreign"}
        self.backend.nodes["album99"] = {"id": "album99", "name": "Family", "kind": "VISUAL_COLLECTION",
                                         "status": "AVAILABLE"}
        self.run_sync(FOLDER_ALBUMS="top")
        self.run_sync(FOLDER_ALBUMS="top", FOLDER_ALBUM_PREFIX="NAS: ")  # would rename an album of ours
        self.assertEqual(self.backend.nodes["album99"]["name"], "Family")
        (self.src / "Family" / "d.jpg").unlink()
        (self.src / "Family").rmdir()
        self.run_sync(SYNC_MODE="mirror", FOLDER_ALBUMS="top", FOLDER_ALBUM_PREFIX="NAS: ")
        self.assertEqual(self.backend.nodes["album99"]["status"], "AVAILABLE")
        self.assertIn("foreign", self.backend.album_children["album99"])

    def test_dry_run_lists_the_existing_album(self):
        self.backend.album_children["album99"] = set()
        self.backend.nodes["album99"] = {"id": "album99", "name": "Family", "kind": "VISUAL_COLLECTION",
                                         "status": "AVAILABLE"}
        self.run_sync(DRY_RUN="true", FOLDER_ALBUMS="top")
        report = json.loads((self.state_dir / "run_report.json").read_text())
        albums = dict(next(c for c in report["categories"] if c["key"] == "albums")["items"])
        self.assertEqual(albums["Family"], "your existing album with this name")
        self.assertEqual(albums["2024"], "new album")

    def test_file_removed_from_folder_leaves_album_in_mirror_mode(self):
        for i in range(10):
            self.put(f"2024/Beach/x{i}.jpg")
        self.run_sync(FOLDER_ALBUMS="full", SYNC_MODE="mirror")
        node = self.state()["synced"]["2024/Beach/a.jpg"]
        (self.src / "2024/Beach/a.jpg").unlink()
        self.assertEqual(self.run_sync(FOLDER_ALBUMS="full", SYNC_MODE="mirror"), folder_sync.EXIT_OK, self.output)
        self.assertNotIn(node, self.backend.album_children[self.album_names()["2024 › Beach"]])
        self.assertIn(node, self.backend.trashed)


class TestGoneFolderAlbums(FolderTestCase):
    """Mirror mode: a folder album goes when its folder is gone (photos never by this step)."""

    def setUp(self):
        super().setUp()
        for name in ("Keep/k1.jpg", "Keep/k2.jpg", "Trip/t1.jpg", "Trip/t2.jpg"):
            self.put(name)

    def sync(self, **env):
        return self.run_sync(SYNC_MODE="mirror", FOLDER_ALBUMS="top", **env)

    def album(self, key):
        return self.state()["mirror_albums"][key]["node_id"]

    def delete_trip(self):
        for p in (self.src / "Trip").iterdir():
            p.unlink()
        (self.src / "Trip").rmdir()

    def test_album_of_a_deleted_folder_is_removed(self):
        self.sync()
        album, keep = self.album("Trip"), self.album("Keep")
        trip_nodes = {self.state()["synced"][f"Trip/t{i}.jpg"] for i in (1, 2)}
        self.delete_trip()
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.trashed, trip_nodes | {album})
        self.assertNotIn("Trip", self.state()["mirror_albums"])
        self.assertIn(keep, self.state()["mirror_albums"]["Keep"]["node_id"])
        self.assertIn("Removed folder album 'Trip'", self.output)
        album_trash = [b for b in self.backend.trash_bodies if album in b["value"]]
        self.assertEqual([b["recurse"] for b in album_trash], ["false"])

    def test_album_with_photos_added_on_amazon_is_kept(self):
        self.sync()
        album = self.album("Trip")
        self.backend.nodes["phone1"] = {"id": "phone1", "name": "IMG_1.jpg", "kind": "FILE", "status": "AVAILABLE",
                                        "parents": ["root"]}
        self.backend.album_children[album].add("phone1")
        self.delete_trip()
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        self.assertNotIn(album, self.backend.trashed)
        self.assertNotIn("phone1", self.backend.trashed)
        self.assertIn("holds 1 photo(s) added on Amazon", self.output)

    def test_renamed_folder_moves_photos_and_drops_the_old_album(self):
        self.sync()
        old = self.album("Trip")
        (self.src / "Trip").rename(self.src / "Holiday")
        self.assertEqual(self.sync(), folder_sync.EXIT_OK, self.output)
        new = self.album("Holiday")
        self.assertIn(old, self.backend.trashed)
        moved = {self.state()["synced"][f"Holiday/t{i}.jpg"] for i in (1, 2)}
        self.assertEqual(self.backend.album_children[new], moved)
        self.assertFalse(moved & self.backend.trashed)  # the photos themselves stay

    def test_keep_mode_and_dry_run_leave_albums(self):
        self.sync()
        album = self.album("Trip")
        self.delete_trip()
        self.run_sync(FOLDER_ALBUMS="top")  # accumulate
        self.assertNotIn(album, self.backend.trashed)
        self.assertEqual(self.sync(DRY_RUN="true"), folder_sync.EXIT_OK, self.output)
        self.assertNotIn(album, self.backend.trashed)
        self.assertIn("Would remove folder album 'Trip'", self.output)

    def test_many_albums_at_once_are_braked(self):
        for i in range(12):
            self.put(f"F{i}/p.jpg")
        self.sync()
        for i in range(12):
            (self.src / f"F{i}" / "p.jpg").unlink()
            (self.src / f"F{i}").rmdir()
        # files: 12 of 16 (75%) pass a 0.8 limit; albums: 12 of 14 (86%) do not
        self.assertEqual(self.sync(MAX_DELETE_FRACTION="0.8"), folder_sync.EXIT_DELETE_BLOCKED, self.output)
        self.assertIn("folder albums", self.output)
        self.assertIn("set MAX_DELETE_FRACTION to 0.86 or more", self.output)
        self.assertEqual(len(self.state()["mirror_albums"]), 14)
        self.assertEqual(self.sync(MAX_DELETE_FRACTION="0.86"), folder_sync.EXIT_OK, self.output)
        self.assertEqual(set(self.state()["mirror_albums"]), {"Keep", "Trip"})


class TestLimits(FolderTestCase):
    def test_parallel_uploads(self):
        for i in range(30):
            self.put(f"p/{i}.jpg")
        self.assertEqual(self.run_sync(UPLOAD_WORKERS="4", AP_ALBUM_NAME="All"), folder_sync.EXIT_OK, self.output)
        state = self.state()
        self.assertEqual(len(state["synced"]), 30)
        self.assertEqual(len(set(state["synced"].values())), 30)
        self.assertEqual(self.backend.album_children[state["album_node_id"]], set(state["synced"].values()))

    def test_upload_window_closed_defers(self):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        window = f"{now + timedelta(hours=2):%H}:00-{now + timedelta(hours=4):%H}:00"
        self.put("a.jpg")
        self.assertEqual(self.run_sync(TRANSFER_WINDOW=window, TRANSFER_TIMEZONE="UTC"), folder_sync.EXIT_OK)
        self.assertEqual(self.state()["synced"], {})
        self.assertIn("Deferred: 1", self.output)

    def test_video_budget_holds_videos(self):
        self.backend.usage["video"]["billable"]["bytes"] = 10 * 1024 ** 3
        self.put("a.jpg")
        self.put("b.mp4")
        self.run_sync(SYNC_TYPES="IMAGE,VIDEO", VIDEO_USAGE_LIMIT_GB="5")
        self.assertEqual(set(self.state()["synced"]), {"a.jpg"})

    def test_retry_on_busy_amazon(self):
        self.put("a.jpg")
        self.backend.fail_next = [(lambda m, u: m == "GET" and "isRoot" in u, 503, {"Retry-After": "3"})]
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)
        self.assertGreaterEqual(sum(self.sleeps), 3.0)  # Amazon's Retry-After, then requests spaced out
        self.assertIn("Amazon is busy (HTTP 503); waiting 3s, then retry 1/3", self.output)

    def test_busy_amazon_slows_the_whole_run_and_waits_longer_each_time(self):
        for i in range(6):
            self.put(f"p{i}.jpg", f"photo {i}".encode())
        busy = lambda m, u: m == "GET"  # noqa: E731
        self.backend.fail_next = [(busy, 503, {}), (busy, 503, {}), (busy, 503, {})]
        self.assertEqual(self.run_sync(), folder_sync.EXIT_OK, self.output)
        waits = [float(w) for w in re.findall(r"waiting (\d+)s, then retry", self.output)]
        self.assertEqual(len(waits), 3)
        self.assertTrue(waits[0] < waits[1] < waits[2], waits)  # about 5, 10, 20 s
        self.assertEqual(len(self.state()["synced"]), 6)

    def test_amazon_busy_for_too_long_stops_the_run_cleanly(self):
        self.put("a.jpg")
        self.put("b.jpg", b"other")
        self.backend.fail_next = [(lambda m, u: "isRoot" not in u, 503, {})] * 200  # every answer "busy"
        with patch.object(folder_sync, "BUSY_GIVE_UP_SECONDS", 120):
            code = self.run_sync()
        self.assertEqual(code, folder_sync.EXIT_ERROR, self.output)
        self.assertIn("kept answering \"busy\" for 2 minutes, so this run stopped", self.output)
        self.assertNotIn("Done.", self.output)  # it stopped instead of going through every photo

    def test_auth_error(self):
        self.put("a.jpg")
        self.backend.amazon_status = 401
        self.assertEqual(self.run_sync(), folder_sync.EXIT_AUTH)
        self.assertIn("the sign-in expired", self.output)


class TestConfig(FolderTestCase):
    def test_bad_values(self):
        for env in ({"SOURCE_DIR": "photos"}, {"FOLDER_ALBUMS": "yes"},
                    {"UPLOAD_WORKERS": "9"}, {"AP_PARENT_FOLDER": "a/b"},
                    {"BACKUP_LOCAL_DELETE": "maybe"}, {"TWO_WAY_AMAZON_DELETE": "delete"},
                    {"TRANSFER_WINDOW": "5-6"}):
            with self.subTest(env=env):
                self.assertEqual(self.run_sync(**env), folder_sync.EXIT_ERROR)

    def test_state_dir_inside_source_is_refused(self):
        self.assertEqual(self.run_sync(STATE_DIR=str(self.src / "data")), folder_sync.EXIT_ERROR)
        self.assertIn("must not be inside SOURCE_DIR", self.output)

    def test_secrets_never_logged(self):
        self.put("a.jpg")
        self.run_sync()
        log_text = (self.state_dir / "folder-sync.log").read_text()
        for secret in SECRETS + ("fresh-at-1", "fresh-sess-at"):
            self.assertNotIn(secret, self.output)
            self.assertNotIn(secret, log_text)

    def test_status_file(self):
        import json
        self.put("a.jpg")
        self.run_sync()
        status = json.loads((self.state_dir / "status.json").read_text())
        self.assertEqual((status["state"], status["exit_code"]), ("finished", 0))
        self.assertEqual(status["summary"]["uploaded"], 1)
        self.assertTrue(status["summary"]["source_complete"])

    def test_unsupported_state_version(self):
        (self.state_dir / "state.json").write_text('{"version": 4, "synced": {}}')
        self.assertEqual(self.run_sync(), folder_sync.EXIT_ERROR)
        self.assertIn("not supported", self.output)
