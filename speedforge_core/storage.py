from __future__ import annotations

import asyncio
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
import contextlib
import ctypes
import ctypes.wintypes as wintypes
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import sys
import threading
import time
from urllib.parse import unquote, urlparse

from .models import META_VERSION, WINDOWS_RESERVED_NAMES, ProbeResult

_FILENAME_STAR_RE = re.compile(
    r"""filename\*\s*=\s*(?:([A-Za-z0-9_-]+)'[^']*')?("([^"]+)"|([^;\r\n]+))""",
    re.IGNORECASE,
)
_FILENAME_RE = re.compile(
    r"""filename\s*=\s*("([^"]+)"|([^;\r\n]+))""",
    re.IGNORECASE,
)
_VALID_EXT_RE = re.compile(r"^\.[a-zA-Z0-9]{1,12}$")

MIME_EXTENSION_MAP: dict[str, str] = {
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
    "application/x-7z-compressed": ".7z",
    "application/x-rar-compressed": ".rar",
    "application/vnd.rar": ".rar",
    "application/x-tar": ".tar",
    "application/gzip": ".gz",
    "application/x-gzip": ".gz",
    "application/x-xz": ".xz",
    "application/pdf": ".pdf",
    "application/x-msdownload": ".exe",
    "application/vnd.microsoft.portable-executable": ".exe",
    "application/x-msi": ".msi",
    "application/vnd.android.package-archive": ".apk",
    "application/x-iso9660-image": ".iso",
    "application/x-apple-diskimage": ".dmg",
    "video/mp4": ".mp4",
    "video/x-matroska": ".mkv",
    "video/webm": ".webm",
    "video/x-msvideo": ".avi",
    "video/quicktime": ".mov",
    "audio/mpeg": ".mp3",
    "audio/flac": ".flac",
    "audio/wav": ".wav",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "application/x-bittorrent": ".torrent",
}


def has_file_extension(name: str) -> bool:
    """Return True if filename ends in a plausible alphanumeric extension (e.g. .mp4)."""
    return bool(_VALID_EXT_RE.match(Path(name.strip()).suffix))


def infer_extension_from_mime(content_type: str | None) -> str:
    """Map concrete HTTP Content-Type values to a file extension."""
    if not content_type:
        return ""
    mime = content_type.split(";", 1)[0].strip().lower()
    if not mime or mime in (
        "application/octet-stream",
        "binary/octet-stream",
        "text/html",
        "application/xhtml+xml",
    ):
        return ""
    if mime in MIME_EXTENSION_MAP:
        return MIME_EXTENSION_MAP[mime]
    guessed = mimetypes.guess_extension(mime) or ""
    return guessed if _VALID_EXT_RE.match(guessed) else ""


class RangeTracker:
    """Tracks merged half-open byte intervals [start, end_excl) with O(log N) merges."""

    def __init__(self, initial: list[tuple[int, int]] | None = None) -> None:
        self.intervals: list[tuple[int, int]] = []
        self._starts: list[int] = []
        self._completed_bytes: int = 0
        if initial:
            for s, e in initial:
                self.add(s, e)

    def add(self, start: int, end_excl: int) -> None:
        if end_excl <= start:
            return
        intervals = self.intervals
        starts = self._starts
        if not intervals:
            intervals.append((start, end_excl))
            starts.append(start)
            self._completed_bytes = end_excl - start
            return

        idx = bisect_left(starts, start)
        lo = idx
        if lo > 0 and intervals[lo - 1][1] >= start:
            lo -= 1

        cur_s = start
        cur_e = end_excl
        removed_bytes = 0
        hi = lo
        n = len(intervals)
        while hi < n and intervals[hi][0] <= cur_e:
            s, e = intervals[hi]
            removed_bytes += e - s
            if s < cur_s:
                cur_s = s
            if e > cur_e:
                cur_e = e
            hi += 1

        # Fast-path common sequential append / merge with last interval
        intervals[lo:hi] = [(cur_s, cur_e)]
        starts[lo:hi] = [cur_s]
        self._completed_bytes += (cur_e - cur_s) - removed_bytes

    def completed_bytes(self) -> int:
        return self._completed_bytes

    def missing_intervals(self, total_size: int) -> list[tuple[int, int]]:
        if total_size <= 0:
            return []
        missing: list[tuple[int, int]] = []
        cursor = 0
        for s, e in self.intervals:
            if s >= total_size:
                break
            if s > cursor:
                missing.append((cursor, min(s, total_size)))
            cursor = max(cursor, min(e, total_size))
        if cursor < total_size:
            missing.append((cursor, total_size))
        return missing

    def is_complete(self, total_size: int) -> bool:
        if total_size == 0:
            return True
        if self._completed_bytes != total_size:
            return False
        return len(self.intervals) == 1 and self.intervals[0] == (0, total_size)

    def to_list(self) -> list[list[int]]:
        return [[s, e] for s, e in self.intervals]

    @classmethod
    def from_list(cls, raw: object, total_size: int) -> "RangeTracker":
        if not isinstance(raw, list):
            raise ValueError("completed_ranges must be a list")
        tracker = cls()
        for item in raw:
            if (
                not isinstance(item, (list, tuple))
                or len(item) != 2
                or not isinstance(item[0], int)
                or not isinstance(item[1], int)
            ):
                raise ValueError("invalid range entry in metadata")
            s, e = item
            if s < 0 or e <= s or e > total_size:
                raise ValueError(f"out-of-bounds range entry [{s}, {e}) for size {total_size}")
            tracker.add(s, e)
        return tracker


def parse_content_disposition(header_val: str | None) -> str | None:
    if not header_val:
        return None
    star_match = _FILENAME_STAR_RE.search(header_val)
    if star_match:
        charset = star_match.group(1) or "utf-8"
        raw_name = (star_match.group(3) or star_match.group(4) or "").strip()
        try:
            decoded = unquote(raw_name, encoding=charset, errors="replace")
            if decoded:
                return decoded
        except LookupError:
            decoded = unquote(raw_name, encoding="utf-8", errors="replace")
            if decoded:
                return decoded

    plain_match = _FILENAME_RE.search(header_val)
    if plain_match:
        raw_name = (plain_match.group(2) or plain_match.group(3) or "").strip()
        if raw_name:
            return unquote(raw_name)
    return None


def sanitize_filename(name: str, fallback: str = "downloaded_file") -> str:
    cleaned = unquote(name).strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", cleaned)
    cleaned = cleaned.rstrip(" .")
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback

    stem, ext = os.path.splitext(cleaned)
    if stem.upper() in WINDOWS_RESERVED_NAMES:
        cleaned = f"_{stem}{ext}"

    if len(cleaned) > 200:
        stem, ext = os.path.splitext(cleaned)
        ext = ext[:40]
        cleaned = stem[: 200 - len(ext)] + ext
        cleaned = cleaned.rstrip(" .") or fallback

    return cleaned


def extract_filename(
    url: str,
    content_disposition: str | None,
    content_type: str | None = None,
) -> str:
    cd_name = parse_content_disposition(content_disposition)
    if cd_name:
        leaf = cd_name.replace("\\", "/").split("/")[-1]
        base = sanitize_filename(leaf)
    else:
        url_path = urlparse(url).path
        leaf = url_path.rstrip("/").split("/")[-1] if url_path else ""
        base = sanitize_filename(leaf) if leaf else "downloaded_file"

    if not has_file_extension(base):
        ext = infer_extension_from_mime(content_type)
        if ext:
            base = sanitize_filename(base + ext)
    return base


def resolve_output_paths(
    output_arg: str | None,
    detected_name: str,
    overwrite: bool,
    restart: bool,
) -> tuple[Path, Path, Path]:
    """Return (final_path, part_path, meta_path), handling dirs and collisions safely."""
    if output_arg:
        raw = output_arg
        candidate = Path(raw)
        if raw.endswith(("/", "\\")) or candidate.is_dir():
            base_target = candidate / detected_name
        else:
            det_suffix = Path(detected_name).suffix
            if not candidate.suffix and det_suffix and not candidate.exists():
                candidate = candidate.with_name(candidate.name + det_suffix)
            base_target = candidate
    else:
        base_target = Path(detected_name)

    def make_sidecars(p: Path) -> tuple[Path, Path]:
        part = p.with_name(p.name + ".part")
        meta = p.with_name(p.name + ".part.meta.json")
        return part, meta

    base_part, base_meta = make_sidecars(base_target)
    if not restart and base_part.exists() and base_meta.exists() and not base_target.exists():
        return base_target, base_part, base_meta

    if overwrite or not base_target.exists():
        return base_target, base_part, base_meta

    stem = base_target.stem
    suffix = base_target.suffix
    parent = base_target.parent
    counter = 1
    while True:
        alt = parent / f"{stem} ({counter}){suffix}"
        alt_part, alt_meta = make_sidecars(alt)
        if not alt.exists() and (not alt_part.exists() or (not restart and alt_meta.exists())):
            return alt, alt_part, alt_meta
        counter += 1


def safe_replace(src: Path, dst: Path, retries: int = 12) -> None:
    """Replace dst with src, retrying transient Windows AV/indexer file locks."""
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == retries - 1:
                raise
            time.sleep(0.15 * min(attempt + 1, 5))


def safe_unlink(path: Path, retries: int = 8) -> None:
    for attempt in range(retries):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if attempt == retries - 1:
                return
            time.sleep(0.1 * min(attempt + 1, 5))


def load_meta(meta_path: Path) -> dict | None:
    if not meta_path.exists():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") != META_VERSION:
            return None
        return data
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return None


def save_meta_atomic(meta_path: Path, state: dict) -> None:
    payload = json.dumps(state, indent=2)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    fd = -1
    raw_tmp = ""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    for attempt in range(8):
        candidate = meta_path.parent / f".{meta_path.name}.{os.getpid()}.{time.monotonic_ns()}.{attempt}.tmp"
        try:
            fd = os.open(str(candidate), flags, 0o600)
            raw_tmp = str(candidate)
            break
        except FileExistsError:
            continue
    if fd < 0:
        raise OSError(f"Failed creating temporary metadata file near {meta_path}")
    tmp_path = Path(raw_tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            with contextlib.suppress(OSError):
                os.fsync(f.fileno())
        safe_replace(tmp_path, meta_path)
    except Exception:
        safe_unlink(tmp_path)
        raise


def validate_resume(
    meta: dict | None,
    part_path: Path,
    probe: ProbeResult,
    url: str,
) -> tuple[bool, str, RangeTracker]:
    if not meta:
        return False, "no valid metadata", RangeTracker()
    if not part_path.exists():
        return False, "partial file missing", RangeTracker()
    if meta.get("url") != url:
        return False, "existing .part metadata belongs to a different URL", RangeTracker()
    if probe.total_size is None or not probe.supports_ranges:
        return False, "server does not support range resume", RangeTracker()
    if meta.get("total_size") != probe.total_size:
        return (
            False,
            f"remote file size changed ({meta.get('total_size')} -> {probe.total_size})",
            RangeTracker(),
        )
    old_etag = meta.get("etag") or ""
    if old_etag and probe.etag and old_etag != probe.etag:
        return False, f"remote ETag changed ({old_etag} -> {probe.etag})", RangeTracker()
    if not (old_etag and probe.etag):
        old_lm = meta.get("last_modified") or ""
        if old_lm and probe.last_modified and old_lm != probe.last_modified:
            return (
                False,
                f"remote Last-Modified changed ({old_lm} -> {probe.last_modified})",
                RangeTracker(),
            )
    try:
        disk_size = part_path.stat().st_size
    except OSError as exc:
        return False, f"cannot stat partial file: {exc}", RangeTracker()
    if disk_size != probe.total_size:
        return (
            False,
            f"partial file size mismatch on disk ({disk_size} vs {probe.total_size})",
            RangeTracker(),
        )
    try:
        tracker = RangeTracker.from_list(meta.get("completed_ranges"), probe.total_size)
    except ValueError as exc:
        return False, f"corrupt range list in metadata ({exc})", RangeTracker()
    return True, "ok", tracker


class DiskWriter:
    """Thread-serialized non-blocking random-access writer for the .part file."""

    def __init__(self, file_handle) -> None:
        self._fh = file_handle
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dual_dl_disk")
        self.fatal_error: BaseException | None = None

    def _sync_write(self, offset: int, data: bytes) -> None:
        with self._lock:
            self._fh.seek(offset)
            self._fh.write(data)

    def _sync_flush(self) -> None:
        with self._lock:
            self._fh.flush()

    async def write_at(self, offset: int, data: bytes) -> None:
        if not data:
            return
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(self._executor, self._sync_write, offset, data)
        except BaseException as exc:
            self.fatal_error = exc
            raise

    async def flush(self) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._sync_flush)

    def close(self) -> None:
        self._executor.shutdown(wait=True)


def enable_windows_sparse(file_handle) -> bool:
    """Mark an open file as NTFS sparse on Windows to speed up large pre-allocations."""
    if sys.platform != "win32":
        return False
    try:
        import msvcrt

        FSCTL_SET_SPARSE = 0x000900C4
        handle = msvcrt.get_osfhandle(file_handle.fileno())
        bytes_returned = wintypes.DWORD(0)
        ok = ctypes.windll.kernel32.DeviceIoControl(
            wintypes.HANDLE(handle),
            FSCTL_SET_SPARSE,
            None,
            0,
            None,
            0,
            ctypes.byref(bytes_returned),
            None,
        )
        return bool(ok)
    except (OSError, ValueError, AttributeError):
        return False


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()
