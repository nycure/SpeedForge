from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
from typing import Any

from .models import DownloadError, WINDOWS_RESERVED_NAMES
from .storage import save_meta_atomic
from .time_schedule import parse_time_window

DEFAULT_STATE_DIR = Path.home() / ".dual_dl"

DEFAULT_CATEGORY_FOLDERS: dict[str, tuple[str, ...]] = {
    "Archives": (".zip", ".7z", ".rar", ".tar", ".gz", ".xz", ".bz2"),
    "Videos": (".mp4", ".mkv", ".avi", ".mov", ".webm", ".ts"),
    "ISOs": (".iso", ".img", ".bin"),
    "Programs": (".exe", ".msi", ".apk", ".dmg"),
}


def _is_sensitive_save_dir(candidate: Path) -> bool:
    norm = str(candidate).replace("/", "\\").lower().rstrip("\\")
    blocked_suffixes = (
        "\\microsoft\\windows\\start menu\\programs\\startup",
        "\\.ssh",
    )
    if any(norm.endswith(s) or f"{s}\\" in norm for s in blocked_suffixes):
        return True
    return False


def validate_save_dir(raw_path: str | Path, *, allow_unc: bool = False) -> Path:
    """Validate and ensure a local destination folder exists and is writable."""
    text = str(raw_path or "").strip()
    if not text or "\x00" in text:
        raise DownloadError("Save folder path cannot be empty")
    if text.startswith(("\\\\.\\", "\\\\?\\")):
        raise DownloadError(f"Unsafe device path rejected: {text!r}")
    if not allow_unc and text.startswith(("\\\\", "//")):
        raise DownloadError(f"UNC/network path rejected for save folder: {text!r}")

    try:
        candidate = Path(text).expanduser().resolve()
    except OSError as exc:
        raise DownloadError(f"Invalid save folder {text!r}: {exc}") from exc

    if _is_sensitive_save_dir(candidate):
        raise DownloadError(f"Sensitive system/persistence folder cannot be used as save folder: {candidate}")

    if candidate.name and candidate.name.upper() in WINDOWS_RESERVED_NAMES:
        raise DownloadError(f"Reserved Windows name cannot be used as folder: {candidate}")

    if candidate.exists() and not candidate.is_dir():
        raise DownloadError(f"Save destination exists and is a file, not a folder: {candidate}")

    try:
        candidate.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DownloadError(f"Cannot create or access folder {candidate}: {exc}") from exc

    return candidate


_CHROMIUM_EXT_ID_RE = re.compile(r"^[a-p]{32}$")


def normalize_chromium_extension_ids(
    raw_ids: list[str] | str | None,
    *,
    strict: bool = False,
) -> list[str]:
    """Normalize and validate Chromium extension IDs (bare 32-char a-p or chrome-extension:// URL)."""
    if raw_ids is None:
        return []
    tokens: list[str]
    if isinstance(raw_ids, str):
        tokens = [t for t in re.split(r"[\s,;]+", raw_ids.strip()) if t]
    elif isinstance(raw_ids, list):
        tokens = []
        for item in raw_ids:
            tokens.extend(t for t in re.split(r"[\s,;]+", str(item).strip()) if t)
    else:
        if strict:
            raise DownloadError("custom_extension_ids must be a list or comma-separated string.")
        return []

    seen: set[str] = set()
    cleaned: list[str] = []
    for tok in tokens:
        candidate = tok.strip().lower()
        if candidate.startswith("chrome-extension://"):
            candidate = candidate[len("chrome-extension://"):]
        candidate = candidate.split("/", 1)[0].strip()
        if not candidate:
            continue
        if not _CHROMIUM_EXT_ID_RE.fullmatch(candidate):
            if strict:
                raise DownloadError(
                    f"Invalid Chromium extension ID {tok!r}. Expected a 32-character ID using letters a–p."
                )
            continue
        if candidate not in seen:
            seen.add(candidate)
            cleaned.append(candidate)
    return cleaned


@dataclass
class AppSettings:
    default_download_dir: str = field(default_factory=lambda: str((Path.home() / "Downloads").resolve()))
    recent_folders: list[str] = field(default_factory=list)
    ask_where_to_save: bool = True
    minimize_to_tray_on_close: bool = True
    auto_category_folders: bool = False
    max_jobs: int = 2
    max_speed_bps: int = 0
    custom_extension_ids: list[str] = field(default_factory=list)
    schedule_enabled: bool = False
    schedule_window: str = "01:00-07:00"
    schedule_power_action: str = "none"
    start_with_windows: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "default_download_dir": self.default_download_dir,
            "recent_folders": list(self.recent_folders),
            "ask_where_to_save": bool(self.ask_where_to_save),
            "minimize_to_tray_on_close": bool(self.minimize_to_tray_on_close),
            "auto_category_folders": bool(self.auto_category_folders),
            "max_jobs": max(1, min(4, int(self.max_jobs))),
            "max_speed_bps": max(0, int(self.max_speed_bps)),
            "custom_extension_ids": list(self.custom_extension_ids),
            "schedule_enabled": bool(self.schedule_enabled),
            "schedule_window": self.schedule_window,
            "schedule_power_action": self.schedule_power_action,
            "start_with_windows": bool(self.start_with_windows),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AppSettings":
        fallback = str((Path.home() / "Downloads").resolve())
        default_dir = str(raw.get("default_download_dir") or fallback).strip() or fallback
        recents = [str(p).strip() for p in (raw.get("recent_folders") or []) if str(p).strip()]
        try:
            parsed_max_jobs = int(raw.get("max_jobs", 2))
        except (TypeError, ValueError):
            parsed_max_jobs = 2
        parsed_max_jobs = max(1, min(4, parsed_max_jobs))
        try:
            parsed_max_speed = max(0, int(raw.get("max_speed_bps", 0) or 0))
        except (TypeError, ValueError):
            parsed_max_speed = 0
        ext_ids = normalize_chromium_extension_ids(raw.get("custom_extension_ids"), strict=False)
        raw_win = str(raw.get("schedule_window") or "01:00-07:00").strip()
        try:
            clean_win = parse_time_window(raw_win).raw
        except DownloadError:
            clean_win = "01:00-07:00"
        raw_power = str(raw.get("schedule_power_action") or "none").strip().lower()
        if raw_power not in ("none", "sleep", "shutdown"):
            raw_power = "none"
        return cls(
            default_download_dir=default_dir,
            recent_folders=recents[:10],
            ask_where_to_save=bool(raw.get("ask_where_to_save", True)),
            minimize_to_tray_on_close=bool(raw.get("minimize_to_tray_on_close", True)),
            auto_category_folders=bool(raw.get("auto_category_folders", False)),
            max_jobs=parsed_max_jobs,
            max_speed_bps=parsed_max_speed,
            custom_extension_ids=ext_ids,
            schedule_enabled=bool(raw.get("schedule_enabled", False)),
            schedule_window=clean_win,
            schedule_power_action=raw_power,
            start_with_windows=bool(raw.get("start_with_windows", False)),
        )


def load_settings(
    state_dir: Path = DEFAULT_STATE_DIR,
    *,
    fallback_download_dir: Path | None = None,
) -> AppSettings:
    cfg_path = state_dir / "settings.json"
    default_dl = (fallback_download_dir or (Path.home() / "Downloads")).resolve()
    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                loaded = AppSettings.from_dict(raw)
                if fallback_download_dir is not None and "default_download_dir" not in raw:
                    loaded.default_download_dir = str(default_dl)
                else:
                    raw_dir = str(loaded.default_download_dir or "").strip()
                    unsafe = (
                        not raw_dir
                        or "\x00" in raw_dir
                        or raw_dir.startswith(("\\\\", "//"))
                        or _is_sensitive_save_dir(Path(raw_dir).expanduser())
                    )
                    if unsafe:
                        loaded.default_download_dir = str(default_dl)
                return loaded
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            pass
    return AppSettings(default_download_dir=str(default_dl))


def save_settings(settings: AppSettings, state_dir: Path = DEFAULT_STATE_DIR) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = state_dir / "settings.json"
    save_meta_atomic(cfg_path, settings.to_dict())
    return cfg_path


def record_recent_folder(settings: AppSettings, folder: str | Path, *, limit: int = 10) -> AppSettings:
    resolved = str(Path(folder).expanduser().resolve())
    norm_new = resolved.lower() if sys.platform == "win32" else resolved
    kept = [
        p
        for p in settings.recent_folders
        if (p.lower() if sys.platform == "win32" else p) != norm_new
    ]
    settings.recent_folders = [resolved, *kept][: max(1, limit)]
    return settings


def pick_category_subfolder(base_dir: Path, filename: str, settings: AppSettings) -> Path:
    if not settings.auto_category_folders:
        return base_dir
    ext = Path(filename).suffix.lower()
    if not ext:
        return base_dir
    for cat, exts in DEFAULT_CATEGORY_FOLDERS.items():
        if ext in exts:
            sub = (base_dir / cat).resolve()
            sub.mkdir(parents=True, exist_ok=True)
            return sub
    return base_dir
