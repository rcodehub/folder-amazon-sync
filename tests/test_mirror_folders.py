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
