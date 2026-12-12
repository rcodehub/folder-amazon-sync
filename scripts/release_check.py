#!/usr/bin/env python3
"""Release checks for Folder-Amazon-Sync (stdlib only; used by CI and the tests).

  release_check.py check [--base-version X.Y.Z]
      VERSION is a valid X.Y.Z (and greater than --base-version, the version on
      the branch a pull request merges into), CHANGELOG.md has a "## [X.Y.Z]"
      entry, and the Unraid template is unraid/my-Folder-Amazon-Sync.xml, named
      Folder-Amazon-Sync, with this version in its <Changes> summary. README.md must
      stay an overview: at most README_MAX_LINES lines and README_MAX_WORDS words, and
      no "what's new" or version headings (details: docs/guide.md, history: CHANGELOG.md).
  release_check.py notes
      Prints the CHANGELOG.md section of the current version (release notes).
  release_check.py version
      Prints the current version.
"""

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "Folder-Amazon-Sync"
TEMPLATE = ROOT / "unraid" / f"my-{NAME}.xml"
REMOVED_SETTINGS = frozenset({"AP_SESSION_ID", "AP_UBID_VALUE", "AP_AT_VALUE", "AP_UBID_KEY", "AP_AT_KEY"})
VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
# The README stays an overview: details go to docs/guide.md, history to CHANGELOG.md.
README = ROOT / "README.md"
README_MAX_LINES = 130
README_MAX_WORDS = 1500
README_HISTORY_RE = re.compile(r"^#{1,6}\s.*(what'?s new|release notes|changelog|history|\bv?\d+\.\d+(\.\d+)?\b)",
                               re.I | re.M)


def parse_version(text: str) -> tuple[int, int, int]:
    m = VERSION_RE.fullmatch(text.strip().lstrip("v"))
    if not m:
        raise ValueError(f"not a version number (X.Y.Z): {text.strip()!r}")
    return tuple(int(g) for g in m.groups())


def current_version() -> str:
    return (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def changelog_section(version: str) -> str | None:
    try:
        text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else None


def check(base_version: str | None) -> list[str]:
    problems = []
    try:
        version = current_version()
        parsed = parse_version(version)
    except (OSError, ValueError) as e:
        return [f"VERSION: {e}"]
    if base_version:
        try:
            if parsed <= parse_version(base_version):
                problems.append(f"VERSION {version} must be greater than {base_version.strip()} "
                                "(the version on the target branch): every publish needs a new version")
        except ValueError:
            pass  # the target branch has no valid version yet
    if not changelog_section(version):
        problems.append(f"CHANGELOG.md has no '## [{version}] - <date>' entry with a summary")
    templates = sorted(p.name for p in (ROOT / "unraid").glob("*.xml"))
    if templates != [TEMPLATE.name]:
        problems.append(f"unraid/ must contain exactly {TEMPLATE.name} (found: {', '.join(templates) or 'none'})")
    if TEMPLATE.exists():
        root = ET.parse(TEMPLATE).getroot()
        if (root.findtext("Name") or "").strip() != NAME:
            problems.append(f"{TEMPLATE.name}: <Name> must be {NAME}")
        if version not in (root.findtext("Changes") or ""):
            problems.append(f"{TEMPLATE.name}: <Changes> has no summary for {version}")
        if (root.findtext("Repository") or "") != "ghcr.io/rcodehub/folder-amazon-sync:latest":
            problems.append(f"{TEMPLATE.name}: <Repository> must be ghcr.io/rcodehub/folder-amazon-sync:latest")
        removed = sorted(c.get("Target", "") for c in root.iter("Config")
                         if c.get("Target", "") in REMOVED_SETTINGS)
        if removed:
            problems.append(f"{TEMPLATE.name}: remove the cookie settings {', '.join(removed)} "
                            "(Amazon sign-in is device login only)")
    problems += readme_problems(README.read_text(encoding="utf-8"))
    return problems


def readme_problems(text: str) -> list[str]:
    """The README must stay short: limits on lines and words, and no release history."""
    problems = []
    lines, words = len(text.splitlines()), len(text.split())
    if lines > README_MAX_LINES or words > README_MAX_WORDS:
        problems.append(f"README.md is too long ({lines} lines, {words} words; at most {README_MAX_LINES} "
                        f"lines and {README_MAX_WORDS} words): move details to docs/guide.md")
    for m in README_HISTORY_RE.finditer(text):
        problems.append(f"README.md has a release-history heading ({m.group(0).strip()!r}): "
                        "what changed goes in CHANGELOG.md")
    return problems


def main(argv: list[str]) -> int:
    if argv[:1] == ["version"]:
        print(current_version())
        return 0
    if argv[:1] == ["notes"]:
        section = changelog_section(current_version())
        if not section:
            print(f"No CHANGELOG.md entry for {current_version()}", file=sys.stderr)
            return 1
        print(section)
        return 0
    if argv[:1] == ["check"]:
        base = argv[2] if argv[1:2] == ["--base-version"] and len(argv) > 2 else None
        problems = check(base)
        for p in problems:
            print(f"::error::{p}")
        if not problems:
            print(f"{NAME} {current_version()}: version, changelog and Unraid template are in order")
        return 1 if problems else 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
