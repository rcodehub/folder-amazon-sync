"""The image removes parts of Python the app never uses (see the Dockerfile). These tests make
sure the app really doesn't use them: if it starts to, this fails before the image breaks."""

import ast
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")


def removed_modules() -> set[str]:
    """Top-level module names whose code the Dockerfile deletes (packages and C extensions)."""
    names = set(re.findall(r'"\$py"/([A-Za-z_]\w*)(?=[\s\\])', DOCKERFILE))
    names |= {m.rstrip("*").rstrip(".") for m in re.findall(r'"\$py"/lib-dynload/([A-Za-z_]\w*[.*]*)', DOCKERFILE)}
    return names


# C extension → the stdlib module that needs it
NEEDS = {"_sqlite3": "sqlite3", "readline": "readline", "_curses": "curses", "_curses_panel": "curses",
         "_dbm": "dbm", "_gdbm": "dbm", "_bz2": "bz2", "_lzma": "lzma", "_ctypes": "ctypes",
         "_decimal": "decimal", "pyexpat": "xml", "_elementtree": "xml"}


def app_imports() -> set[str]:
    found = set()
    for path in (ROOT / "src").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                found.add(node.module.split(".")[0])
    return found


class TestSlimImage(unittest.TestCase):
    def test_the_dockerfile_removes_what_we_expect(self):
        removed = removed_modules()
        self.assertTrue({"sqlite3", "_sqlite3", "_ctypes", "pyexpat", "_bz2", "_lzma"} <= removed, removed)

    def test_the_app_imports_nothing_that_is_removed(self):
        removed = removed_modules()
        unavailable = (removed - set(NEEDS)) | {NEEDS[m] for m in removed if m in NEEDS} | {"bz2", "lzma", "decimal"}
        used = app_imports() & unavailable
        self.assertEqual(used, set(), f"the app imports {sorted(used)}, which the image removes: "
                                      "keep it in the Dockerfile (and its Alpine library) or don't import it")

    def test_the_app_loads_without_the_removed_modules(self):
        blocked = sorted(removed_modules() | {NEEDS[m] for m in removed_modules() if m in NEEDS}
                         | {"bz2", "lzma", "decimal", "xml.parsers.expat"})
        code = ("import sys\n"
                f"for name in {blocked!r}: sys.modules[name] = None\n"
                f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
                "import folder_sync, dashboard\n"
                "import gzip, zipfile, json, csv, hashlib, uuid, ssl, http.server, urllib.request, zoneinfo\n"
                "print('ok')\n")
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                                env={"PATH": "/usr/bin:/bin", "STATE_DIR": "/tmp", "SOURCE_DIR": "/tmp"})
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertIn("ok", result.stdout)


if __name__ == "__main__":
    unittest.main()
