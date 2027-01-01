"""One-command version bumper for all SpeedForge release-synced files.

Usage:
    python packaging/bump_version.py 1.4.7
    python packaging/bump_version.py --dry-run 1.4.7
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
ROOT = Path(__file__).resolve().parent.parent


def _targets(root: Path) -> list[tuple[Path, str, str]]:
    """Return (path, regex_pattern, replacement_template) for every versioned file."""
    return [
        (
            root / "pyproject.toml",
            r'(?m)^version = "\d+\.\d+\.\d+"$',
            'version = "{ver}"',
        ),
        (
            root / "speedforge_core" / "models.py",
            r'(?m)^APP_VERSION = "\d+\.\d+\.\d+"$',
            'APP_VERSION = "{ver}"',
        ),
        (
            root / "extension" / "targets" / "chromium" / "manifest.json",
            r'("version"\s*:\s*")\d+\.\d+\.\d+(")',
            r'\g<1>{ver}\g<2>',
        ),
        (
            root / "extension" / "targets" / "firefox" / "manifest.json",
            r'("version"\s*:\s*")\d+\.\d+\.\d+(")',
            r'\g<1>{ver}\g<2>',
        ),
        (
            root / "packaging" / "installer.iss",
            r'(?m)^(\s*#define MyAppVersion ")\d+\.\d+\.\d+(")$',
            r'\g<1>{ver}\g<2>',
        ),
        (
            root / "packaging" / "msix" / "AppxManifest.xml",
            r'(\sVersion=")\d+\.\d+\.\d+\.\d+(")',
            r'\g<1>{ver}.0\g<2>',
        ),
        (
            root / "SECURITY.md",
            r'(SpeedForge-Setup-)\d+\.\d+\.\d+(-win64\.exe)',
            r'\g<1>{ver}\g<2>',
        ),
    ]


def bump_version(
    version: str,
    *,
    root: Path = ROOT,
    dry_run: bool = False,
) -> list[Path]:
    """Validate semver and update all versioned files under *root*."""
    ver = version.strip().lstrip("vV")
    if not SEMVER_RE.match(ver):
        raise ValueError(f"Invalid semantic version '{version}'. Expected X.Y.Z (e.g. 1.4.7).")

    planned: list[tuple[Path, str, str]] = []
    for path, pattern, tmpl in _targets(root):
        if not path.is_file():
            raise FileNotFoundError(f"Expected versioned file missing: {path}")
        raw = path.read_text(encoding="utf-8")
        repl = tmpl.replace("{ver}", ver)
        updated, count = re.subn(pattern, repl, raw, count=1)
        if count != 1:
            raise RuntimeError(f"Could not find version pattern in {path}")
        planned.append((path, raw, updated))

    changed: list[Path] = []
    for path, raw, updated in planned:
        if updated != raw:
            changed.append(path)
            if not dry_run:
                path.write_text(updated, encoding="utf-8", newline="")
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bump SpeedForge version across all synced files.")
    parser.add_argument("version", help="Target version in X.Y.Z format (optional leading 'v' allowed).")
    parser.add_argument("--dry-run", action="store_true", help="Preview files that would change without writing.")
    args = parser.parse_args(argv)

    ver = args.version.strip().lstrip("vV")
    try:
        changed = bump_version(ver, root=ROOT, dry_run=args.dry_run)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    action = "Would update" if args.dry_run else "Updated"
    if not changed:
        print(f"All files already at {ver}.")
    else:
        print(f"{action} {len(changed)} file(s) to {ver}:")
        for p in changed:
            print(f"  - {p.relative_to(ROOT)}")

    if not args.dry_run:
        res = subprocess.run(
            [sys.executable, str(ROOT / "packaging" / "check_release_sync.py"), "--expected-tag", f"v{ver}"],
            cwd=str(ROOT),
        )
        if res.returncode != 0:
            return res.returncode
        print("\nNext steps:")
        print(f'  git commit -am "chore(release): bump version to {ver}"')
        print(f"  git tag v{ver}")
        print(f"  git push origin main && git push origin v{ver}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
