"""Check that a release tag matches the package, then write its release notes.

Usage:  python .github/scripts/release_notes.py v0.1.0 release_notes.md

Fails (non-zero exit) when the tag does not match the version in
pyproject.toml and in the package, or when CHANGELOG.md has no notes for
that version. Needs Python 3.11 or newer (tomllib); the release workflow
runs it on 3.13.
"""
import re
import sys
import tomllib
from pathlib import Path


def main(tag: str, out_path: str) -> None:
    root = Path(__file__).resolve().parents[2]

    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    if tag != f"v{version}":
        sys.exit(f"tag {tag!r} does not match the pyproject version {version!r} (expected v{version})")

    init_text = (root / "src" / "stoploss_reconciler" / "__init__.py").read_text(encoding="utf-8")
    found = re.search(r'__version__\s*=\s*"([^"]+)"', init_text)
    if not found or found.group(1) != version:
        sys.exit(f"__version__ in the package is {found.group(1) if found else None!r}, expected {version!r}")

    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    section = re.search(
        rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)", changelog, re.S | re.M
    )
    if not section or not section.group(1).strip():
        sys.exit(f"CHANGELOG.md has no notes for version {version}")

    Path(out_path).write_text(section.group(1).strip() + "\n", encoding="utf-8")
    print(f"release notes for {tag} written to {out_path}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
