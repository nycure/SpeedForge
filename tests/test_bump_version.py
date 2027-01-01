from __future__ import annotations

import importlib.util
from pathlib import Path
import shutil

import pytest

ROOT = Path(__file__).resolve().parent.parent

_SPEC = importlib.util.spec_from_file_location("bump_version_mod", ROOT / "packaging" / "bump_version.py")
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
bump_version = _MOD.bump_version

VERSIONED_REL_PATHS = [
    "pyproject.toml",
    "speedforge_core/models.py",
    "extension/targets/chromium/manifest.json",
    "extension/targets/firefox/manifest.json",
    "packaging/installer.iss",
    "packaging/msix/AppxManifest.xml",
    "SECURITY.md",
]


def _copy_versioned_tree(dst: Path) -> None:
    for rel in VERSIONED_REL_PATHS:
        src = ROOT / rel
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)


def test_bump_version_rejects_invalid_semver(tmp_path: Path) -> None:
    _copy_versioned_tree(tmp_path)
    with pytest.raises(ValueError, match="Invalid semantic version"):
        bump_version("1.4", root=tmp_path)
    with pytest.raises(ValueError, match="Invalid semantic version"):
        bump_version("not-a-version", root=tmp_path)


def test_bump_version_dry_run_leaves_files_unchanged(tmp_path: Path) -> None:
    _copy_versioned_tree(tmp_path)
    before = {rel: (tmp_path / rel).read_text(encoding="utf-8") for rel in VERSIONED_REL_PATHS}
    changed = bump_version("v9.8.7", root=tmp_path, dry_run=True)
    assert len(changed) == len(VERSIONED_REL_PATHS)
    for rel in VERSIONED_REL_PATHS:
        assert (tmp_path / rel).read_text(encoding="utf-8") == before[rel]


def test_bump_version_updates_all_targets_cleanly(tmp_path: Path) -> None:
    _copy_versioned_tree(tmp_path)
    changed = bump_version("9.8.7", root=tmp_path, dry_run=False)
    assert len(changed) == len(VERSIONED_REL_PATHS)
    assert 'version = "9.8.7"' in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert 'APP_VERSION = "9.8.7"' in (tmp_path / "speedforge_core/models.py").read_text(encoding="utf-8")
    assert '"version": "9.8.7"' in (tmp_path / "extension/targets/chromium/manifest.json").read_text(encoding="utf-8")
    assert '"version": "9.8.7"' in (tmp_path / "extension/targets/firefox/manifest.json").read_text(encoding="utf-8")
    assert '#define MyAppVersion "9.8.7"' in (tmp_path / "packaging/installer.iss").read_text(encoding="utf-8")
    assert 'Version="9.8.7.0"' in (tmp_path / "packaging/msix/AppxManifest.xml").read_text(encoding="utf-8")
    assert "SpeedForge-Setup-9.8.7-win64.exe" in (tmp_path / "SECURITY.md").read_text(encoding="utf-8")
