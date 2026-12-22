"""Read-only release version consistency check across SpeedForge metadata files.

Checks:
    - pyproject.toml
    - speedforge_core/models.py
    - extension/targets/chromium/manifest.json
    - extension/targets/firefox/manifest.json
    - packaging/msix/AppxManifest.xml (X.Y.Z.0)
    - packaging/installer.iss
    - packaging/companion.iss

Deliberately skips packaging/winget* (updated after release assets are published)
and default -Version parameters in packaging/build_*.ps1 (overridden in CI).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import tomllib
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent


def _read_pyproject_version() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"]).strip()


def _read_models_version() -> str:
    text = (ROOT / "speedforge_core" / "models.py").read_text(encoding="utf-8")
    m = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', text, flags=re.MULTILINE)
    if not m:
        raise ValueError("Could not find APP_VERSION in speedforge_core/models.py")
    return m.group(1).strip()


def _read_json_version(rel_path: str) -> str:
    data = json.loads((ROOT / rel_path).read_text(encoding="utf-8"))
    ver = data.get("version")
    if not ver:
        raise ValueError(f"Could not find version in {rel_path}")
    return str(ver).strip()


def _read_iss_version(rel_path: str) -> str:
    text = (ROOT / rel_path).read_text(encoding="utf-8")
    m = re.search(r'#define\s+MyAppVersion\s+"([^"]+)"', text)
    if not m:
        raise ValueError(f"Could not find MyAppVersion in {rel_path}")
    return m.group(1).strip()


def _read_appx_version(rel_path: str) -> str:
    tree = ET.parse(ROOT / rel_path)
    root = tree.getroot()
    for elem in root.iter():
        if elem.tag.split("}", 1)[-1] == "Identity":
            ver = elem.attrib.get("Version", "").strip()
            if not ver:
                raise ValueError(f"Identity element missing Version in {rel_path}")
            return ver
    raise ValueError(f"Could not find Identity element in {rel_path}")


def check_sync(expected_tag: str | None = None) -> tuple[str, dict[str, str]]:
    versions = {
        "pyproject.toml": _read_pyproject_version(),
        "speedforge_core/models.py": _read_models_version(),
        "extension/targets/chromium/manifest.json": _read_json_version(
            "extension/targets/chromium/manifest.json"
        ),
        "extension/targets/firefox/manifest.json": _read_json_version(
            "extension/targets/firefox/manifest.json"
        ),
        "packaging/installer.iss": _read_iss_version("packaging/installer.iss"),
        "packaging/companion.iss": _read_iss_version("packaging/companion.iss"),
    }
    appx_ver = _read_appx_version("packaging/msix/AppxManifest.xml")

    if expected_tag:
        clean_tag = expected_tag.strip().lstrip("vV")
        versions[f"--expected-tag ({expected_tag})"] = clean_tag

    unique = set(versions.values())
    if len(unique) != 1:
        raise ValueError(f"Version mismatch detected: {versions} (AppxManifest={appx_ver})")

    base_ver = next(iter(unique))
    expected_appx = f"{base_ver}.0" if re.fullmatch(r"\d+\.\d+\.\d+", base_ver) else base_ver
    versions["packaging/msix/AppxManifest.xml"] = appx_ver
    if appx_ver != expected_appx:
        raise ValueError(
            f"AppxManifest version mismatch: expected {expected_appx}, got {appx_ver}"
        )
    return base_ver, versions


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify SpeedForge release version sync.")
    parser.add_argument(
        "--expected-tag",
        default="",
        help="Optional git tag (e.g. v1.4.1) that all version files must match",
    )
    args = parser.parse_args()
    tag = args.expected_tag.strip() or None
    base_ver, versions = check_sync(expected_tag=tag)
    print(f"Release version sync OK (v{base_ver}):")
    for k, v in versions.items():
        print(f"  - {k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
