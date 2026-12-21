"""scripts/release_check.py: every publish raises the version and documents it."""

import importlib.util
import io
import re
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("release_check", REPO / "scripts" / "release_check.py")
release_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_check)


class ReleaseCheckTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("VERSION", "CHANGELOG.md"):
            shutil.copy(REPO / name, self.root / name)
        shutil.copytree(REPO / "unraid", self.root / "unraid")
        self.template = self.root / "unraid" / "my-Folder-Amazon-Sync.xml"
        for p in (patch.object(release_check, "ROOT", self.root),
                  patch.object(release_check, "TEMPLATE", self.template)):
            p.start()
            self.addCleanup(p.stop)
        self.version = (REPO / "VERSION").read_text().strip()

    def test_repository_passes(self):
        self.assertEqual(release_check.check("0.0.1"), [])

    def test_version_must_increase(self):
        problems = release_check.check(self.version)
        self.assertTrue(any("must be greater" in p for p in problems), problems)

    def test_changelog_entry_required(self):
        (self.root / "CHANGELOG.md").write_text("# Changelog\n")
        self.assertTrue(any("CHANGELOG.md" in p for p in release_check.check(None)))
        (self.root / "CHANGELOG.md").unlink()
        self.assertTrue(any("CHANGELOG.md" in p for p in release_check.check(None)))

    def test_template_file_name(self):
        self.template.rename(self.root / "unraid" / "folder-amazon-sync.xml")
        self.assertTrue(any("must contain exactly my-Folder-Amazon-Sync.xml" in p
                            for p in release_check.check(None)))

    def test_template_summary_and_cookies(self):
        text = self.template.read_text()
        self.template.write_text(text.replace(f"### {self.version}", "### 9.9.9").replace(
            "</Container>",
            '  <Config Name="x" Target="AP_AT_VALUE" Type="Variable"/>\n</Container>'))
        problems = release_check.check(None)
        self.assertTrue(any("<Changes> has no summary" in p for p in problems), problems)
        self.assertTrue(any("AP_AT_VALUE" in p for p in problems), problems)

    def test_notes_print_this_version(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(release_check.main(["notes"]), 0)
        notes = out.getvalue().strip()
        self.assertTrue(notes)
        self.assertEqual(notes, release_check.changelog_section(self.version))
        self.assertNotIn("## [", notes)  # only this version's section


class RepositoryNamingTest(unittest.TestCase):
    """The official name is Folder-Amazon-Sync; lowercase only where it is a path or id."""

    def test_no_old_names_in_user_facing_text(self):
        files = [REPO / "README.md", REPO / "CHANGELOG.md", REPO / "docs" / "dashboard.md",
                 REPO / "src" / "static" / "index.html", REPO / "src" / "static" / "login.html",
                 REPO / "entrypoint.sh", REPO / ".env.example"]
        for f in files:
            text = f.read_text()
            self.assertNotIn("Folder → Amazon Photos", text, f)
            self.assertNotIn("Folder -> Amazon Photos", text, f)
            for cookie in ("AP_SESSION_ID", "AP_UBID_VALUE", "AP_AT_VALUE"):
                if f.name not in ("CHANGELOG.md", "README.md"):  # these say they are ignored
                    self.assertNotIn(cookie, text, f)


if __name__ == "__main__":
    unittest.main()



class ReadmeTest(unittest.TestCase):
    def test_current_readme_is_an_overview(self):
        self.assertEqual(release_check.readme_problems(release_check.README.read_text(encoding="utf-8")), [])

    def test_too_long(self):
        text = "word " * (release_check.README_MAX_WORDS + 1)
        [problem] = release_check.readme_problems(text)
        self.assertIn("too long", problem)
        self.assertIn("too long", release_check.readme_problems("x\n" * (release_check.README_MAX_LINES + 1))[0])

    def test_no_release_history(self):
        for heading in ("## What's new in 1.3", "### 1.2.0", "## Changelog", "## Release notes", "## History"):
            with self.subTest(heading=heading):
                self.assertTrue(release_check.readme_problems(f"# App\n\n{heading}\n- thing\n"))
        # ordinary headings and version numbers in text are fine
        self.assertEqual(release_check.readme_problems("# App\n\n## Versions and updates\nTags like 1.0.0.\n"), [])


class TestWorkflowPins(unittest.TestCase):
    """aquasecurity/trivy-action's tags were rewritten to malware in March 2026: it may only be
    referenced by a full 40-character commit SHA, in every workflow."""

    def test_trivy_action_is_pinned_to_a_commit_sha(self):
        workflows = Path(__file__).resolve().parent.parent / ".github" / "workflows"
        refs = []
        for path in sorted(workflows.glob("*.y*ml")):
            for line in path.read_text(encoding="utf-8").splitlines():
                m = re.search(r"aquasecurity/trivy-action@(\S+)", line)
                if m:
                    refs.append((path.name, m.group(1)))
        self.assertTrue(refs, "the publish workflow should scan the image with trivy-action")
        for name, ref in refs:
            self.assertRegex(ref, r"^[0-9a-f]{40}$", f"{name}: trivy-action@{ref} must be a full commit SHA")
