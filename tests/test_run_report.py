"""Run summary: STATE_DIR/run_report.json written by every run, served by the dashboard."""
import json
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_fake import FolderTestCase  # noqa: E402
import folder_sync  # noqa: E402
from test_dashboard import DashboardCase, dashboard  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0"


class ReportCase(FolderTestCase):
    def report(self):
        return json.loads((self.state_dir / "run_report.json").read_text())

    def cats(self):
        return {c["key"]: c for c in self.report()["categories"]}

    def paths(self, key):
        return sorted(i[0] for i in self.cats()[key]["items"])


class TestReport(ReportCase):
    def test_dry_run_lists_what_would_happen(self):
        self.put("a.jpg", JPEG + b"a")
        self.put("trip/b.jpg", JPEG + b"b")
        self.assertEqual(self.run_sync(DRY_RUN="true"), folder_sync.EXIT_OK, self.output)
        report = self.report()
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["kind"], "sync")
        self.assertEqual(self.paths("upload"), ["a.jpg", "trip/b.jpg"])
        self.assertEqual(report["scan"]["files"], 2)
        self.assertEqual(self.backend.uploads(), [])

    def test_real_run_uploads_moves_deletes(self):
        self.put("a.jpg", JPEG + b"a")
        self.put("b.jpg", JPEG + b"b")
        self.run_sync()
        self.assertEqual(self.paths("upload"), ["a.jpg", "b.jpg"])
        self.assertFalse(self.report()["dry_run"])
        (self.src / "a.jpg").rename(self.src / "moved.jpg")
        self.put("b.jpg", JPEG + b"b changed")
        self.run_sync()
        self.assertEqual(self.paths("moved"), ["moved.jpg"])
        self.assertEqual(self.cats()["moved"]["items"][0][1], "from a.jpg")
        self.assertEqual(self.paths("update"), ["b.jpg"])
        self.assertNotIn("upload", self.cats())
        (self.src / "moved.jpg").unlink()
        self.run_sync(SYNC_MODE="mirror")
        self.assertEqual(self.paths("delete_amazon"), ["moved.jpg"])  # the retired old b.jpg is not listed

    def test_nothing_to_do(self):
        self.put("a.jpg", JPEG + b"a")
        self.run_sync()
        self.run_sync()
        self.assertEqual(self.report()["categories"], [])

    def test_errors_and_held_back(self):
        for i in range(30):
            self.put(f"p{i}.jpg", JPEG + bytes([i]))
        self.run_sync()
        for i in range(20):
            (self.src / f"p{i}.jpg").unlink()
        code = self.run_sync(SYNC_MODE="mirror")
        self.assertEqual(code, folder_sync.EXIT_DELETE_BLOCKED)
        cats = self.cats()
        self.assertIn("held_back", cats)
        self.assertNotIn("errors", cats)  # the held-back line is not listed twice

    def test_report_written_when_the_run_fails(self):
        self.put("a.jpg", JPEG + b"a")
        self.backend.amazon_status = 500
        self.run_sync()
        self.assertIn("errors", self.cats())

    def test_items_capped_counts_exact(self):
        r = folder_sync._RunReport()
        for i in range(folder_sync.REPORT_MAX_ITEMS + 5):
            r.add("upload", f"{i}.jpg")
        self.assertEqual(r.counts["upload"], folder_sync.REPORT_MAX_ITEMS + 5)
        self.assertEqual(len(r.items["upload"]), folder_sync.REPORT_MAX_ITEMS)


class TestReportApi(DashboardCase):
    def setUp(self):
        super().setUp()
        self.sd = self.scheduler.config.state_dir
        items = [[f"p{i}.jpg"] for i in range(250)]
        (self.sd / "run_report.json").write_text(json.dumps({
            "version": 1, "kind": "sync", "dry_run": True, "finished_at": "2026-12-12T13:40:00+00:00",
            "scan": {"files": 250, "eligible": 250, "settling": 0, "excluded": {}},
            "categories": [{"key": "upload", "count": 250, "items": items},
                           {"key": "errors", "count": 1, "items": [["=HYPERLINK(\"x\")"]]},
                           {"key": "bogus", "count": 1, "items": [["x"]]}]}))

    def test_json_trimmed_with_labels(self):
        code, _, body = self.request("GET", "/api/report", self.basic())
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertEqual([c["key"] for c in data["categories"]], ["upload", "errors"])
        up = data["categories"][0]
        self.assertEqual((up["label"], up["count"], len(up["items"]), up["more"]),
                         ("New photos to upload", 250, dashboard.REPORT_PAGE_ITEMS, 50))

    def test_csv_full_and_formula_safe(self):
        code, headers, body = self.request("GET", "/api/report.csv", self.basic())
        self.assertEqual(code, 200)
        self.assertIn('filename="folder-amazon-sync-run-2026-12-12.csv"', headers["content-disposition"])
        text = body.decode("utf-8-sig")
        self.assertEqual(text.count("New photos to upload"), 250)
        self.assertIn("'=HYPERLINK", text)

    def test_needs_login_and_none_yet(self):
        self.assertEqual(self.request("GET", "/api/report")[0], 401)
        (self.sd / "run_report.json").unlink()
        self.assertEqual(json.loads(self.request("GET", "/api/report", self.basic())[2]), {"none": True})
        self.assertEqual(self.request("GET", "/api/report.csv", self.basic())[0], 404)


class TestSameNameActions(ReportCase):
    def test_dashboard_accepts_the_choices(self):
        c = {"kind": "same_name"}
        self.assertTrue(dashboard.action_fits(c, "keep_folder"))
        self.assertTrue(dashboard.action_fits(c, "download_copy"))
        self.assertFalse(dashboard.action_fits(c, "use_amazon"))
        self.assertEqual(dashboard.CONFLICT_ACTIONS["same_name"], folder_sync.CONFLICT_KINDS["same_name"])


class TestDryRunStatus(DashboardCase):
    """The status says a run is a dry run whether the button or the Dry run setting made it one."""

    def running(self, forced, reported):
        sd = self.scheduler.config.state_dir
        (sd / "status.json").write_text(json.dumps({
            "version": 1, "pid": 4242, "state": "running", "phase": "scan",
            "started_at": "2026-12-12T15:00:00+00:00", **({"dry_run": reported} if reported is not None else {})}))
        self.scheduler.current = {"pid": 4242, "dry_run": forced, "started": time.time(), "reason": "schedule"}
        try:
            return self.app.status()
        finally:
            self.scheduler.current = None

    def test_button(self):
        self.assertTrue(self.running(True, False)["current_run"]["dry_run"])

    def test_setting_reported_by_the_sync(self):
        self.assertTrue(self.running(False, True)["current_run"]["dry_run"])
        self.assertFalse(self.running(False, False)["current_run"]["dry_run"])

    def test_setting_before_the_sync_reports(self):
        self.app.config.reload({**self.app.config.values(), "DRY_RUN": "true"})
        status = self.running(False, None)
        self.assertTrue(status["current_run"]["dry_run"])
        self.assertTrue(status["dry_run_setting"])
