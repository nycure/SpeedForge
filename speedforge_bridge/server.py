from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field
from datetime import datetime
import hmac
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
import uuid

from aiohttp import web

from speedforge_core.batch import BatchEntry, parse_batch_file, run_batch_downloads
from speedforge_core.benchmark import DEFAULT_BENCHMARK_URL, run_bonding_benchmark
from speedforge_core.engine import download_file
from speedforge_core.extractors import resolve_media_url
from speedforge_core.history import (
    clear_history,
    load_history,
    record_history_entry,
    summarize_history,
)
from speedforge_core.interfaces import detect_interfaces
from speedforge_core.models import APP_VERSION, DownloadError, InterfaceInfo
from speedforge_core.post_actions import (
    execute_power_action,
    get_ffmpeg_install_command,
    is_ffmpeg_available,
    run_post_actions,
    set_windows_autostart,
)
from speedforge_core.rate_limit import AsyncTokenBucket, parse_rate_limit
from speedforge_core.settings import (
    AppSettings,
    load_settings,
    pick_category_subfolder,
    record_recent_folder,
    save_settings,
    validate_save_dir,
)
from speedforge_core.storage import (
    compute_sha256,
    has_file_extension,
    safe_unlink,
    sanitize_filename,
    save_meta_atomic,
)
from speedforge_core.streams import download_stream, is_stream_manifest
from speedforge_core.time_schedule import (
    is_within_schedule,
    parse_time_window,
    seconds_until_window_change,
)
from speedforge_core.torrents import download_torrent, is_libtorrent_available, is_torrent_target
from speedforge_core.updater import (
    check_for_updates,
    download_and_verify_update,
    get_private_update_dir,
    is_msix_package,
    launch_installer,
    resolve_update_sha256,
)

DEFAULT_SERVER_PORT = 9742
MAX_SSE_CLIENTS = 32
_SENSITIVE_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization"})
_DANGEROUS_STARTFILE_EXTS = frozenset(
    {
        ".exe", ".msi", ".msp", ".bat", ".cmd", ".ps1", ".psm1",
        ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta",
        ".lnk", ".scr", ".pif", ".com", ".reg", ".cpl",
    }
)


def _redact_headers(headers: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if str(k).lower() in _SENSITIVE_HEADERS:
            out[k] = "[REDACTED]"
        else:
            out[k] = v
    return out


def _strip_sensitive_headers(headers: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in (headers or {}).items() if str(k).lower() not in _SENSITIVE_HEADERS}


# ---------------------------------------------------------------------------
# Local Persistent Queue Daemon (--server)
# ---------------------------------------------------------------------------

def load_or_create_server_token(state_dir: Path) -> str:
    state_dir.mkdir(parents=True, exist_ok=True)
    token_file = state_dir / "server_token.json"
    if token_file.exists():
        try:
            data = json.loads(token_file.read_text(encoding="utf-8"))
            tok = data.get("token")
            if isinstance(tok, str) and len(tok) >= 32:
                return tok
        except (OSError, json.JSONDecodeError, TypeError):
            pass
    tok = secrets.token_hex(32)
    save_meta_atomic(token_file, {"token": tok, "created_at": time.time()})
    with contextlib.suppress(OSError):
        os.chmod(token_file, 0o600)
    return tok


def _is_allowed_origin(origin: str | None, *, expected_port: int | None = None) -> bool:
    if not origin:
        return True
    low = origin.strip().lower()
    if low.startswith(("chrome-extension://", "edge-extension://", "extension://", "moz-extension://")):
        return True
    try:
        parsed = urlparse(origin.strip())
    except ValueError:
        return False
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return False
    if expected_port and expected_port > 0:
        origin_port = parsed.port or (443 if scheme == "https" else 80)
        if origin_port != expected_port:
            return False
    return True


def _is_allowed_host(host_header: str | None, *, bound_host: str = "127.0.0.1", expected_port: int | None = None) -> bool:
    if not host_header:
        return True
    raw = host_header.strip()
    if not raw or any(ch in raw for ch in ("/", "\\", "@", " ")):
        return False
    try:
        parsed = urlparse(f"http://{raw}")
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    allowed_hosts = {"127.0.0.1", "localhost", "::1", (bound_host or "").lower()}
    if host not in allowed_hosts:
        return False
    if expected_port and expected_port > 0 and parsed.port is not None and parsed.port != expected_port:
        return False
    return True


def _is_private_or_loopback_url(url: str) -> bool:
    import ipaddress

    host = (urlparse((url or "").strip()).hostname or "").strip().lower()
    if not host or host in ("localhost", "ip6-localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_unspecified
            or addr.is_multicast
            or addr.is_reserved
        )
    except ValueError:
        return False


@dataclass
class DownloadJob:
    id: str
    url: str
    filename: str
    output_path: str
    status: str = "queued"  # awaiting_save | waiting_schedule | queued | downloading | paused | completed | failed | cancelled
    total_size: int | None = None
    completed_bytes: int = 0
    speed_bps: float = 0.0
    interfaces: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    headers: dict[str, str] = field(default_factory=dict)
    mirrors: list[str] = field(default_factory=list)
    workers: int | None = None
    extract: bool = False
    extract_media: bool = False
    stream_quality: str = "best"
    save_dir: str | None = None
    source: str = "api"
    allowed_interfaces: list[str] = field(default_factory=list)
    ignore_schedule: bool = False
    elapsed_sec: float = 0.0
    stop_event: asyncio.Event | None = field(default=None, repr=False)
    task: asyncio.Task | None = field(default=None, repr=False)
    cancel_requested: bool = field(default=False, repr=False)
    pause_for_schedule: bool = field(default=False, repr=False)

    def to_dict(self, *, include_secrets: bool = False) -> dict[str, Any]:
        pct = (
            round((self.completed_bytes / self.total_size) * 100.0, 2)
            if self.total_size and self.total_size > 0
            else (100.0 if self.status == "completed" else 0.0)
        )
        if include_secrets and self.status not in ("completed", "cancelled"):
            serialized_headers = dict(self.headers)
        elif include_secrets:
            serialized_headers = _strip_sensitive_headers(self.headers)
        else:
            serialized_headers = _redact_headers(self.headers)
        return {
            "id": self.id,
            "url": self.url,
            "filename": self.filename,
            "output_path": self.output_path,
            "save_dir": self.save_dir or (str(Path(self.output_path).parent) if self.output_path else ""),
            "source": self.source,
            "status": self.status,
            "total_size": self.total_size,
            "completed_bytes": self.completed_bytes,
            "progress_pct": pct,
            "speed_bps": self.speed_bps,
            "interfaces": self.interfaces,
            "error": self.error,
            "created_at": self.created_at,
            "headers": serialized_headers,
            "mirrors": self.mirrors,
            "workers": self.workers,
            "extract": self.extract,
            "extract_media": self.extract_media,
            "stream_quality": self.stream_quality,
            "allowed_interfaces": list(self.allowed_interfaces),
            "ignore_schedule": bool(self.ignore_schedule),
            "elapsed_sec": round(self.elapsed_sec, 2),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DownloadJob":
        status = str(raw.get("status") or "paused")
        if status in ("downloading", "awaiting_save"):
            status = "paused"
        return cls(
            id=str(raw["id"]),
            url=str(raw["url"]),
            filename=str(raw.get("filename") or "downloaded_file"),
            output_path=str(raw.get("output_path") or ""),
            status=status,
            total_size=raw.get("total_size"),
            completed_bytes=int(raw.get("completed_bytes") or 0),
            speed_bps=0.0,
            interfaces=dict(raw.get("interfaces") or {}),
            error=raw.get("error"),
            created_at=float(raw.get("created_at") or time.time()),
            headers=dict(raw.get("headers") or {}),
            mirrors=list(raw.get("mirrors") or []),
            workers=raw.get("workers"),
            extract=bool(raw.get("extract") or False),
            extract_media=bool(raw.get("extract_media") or False),
            stream_quality=str(raw.get("stream_quality") or "best"),
            save_dir=str(raw["save_dir"]) if raw.get("save_dir") else None,
            source=str(raw.get("source") or "api"),
            allowed_interfaces=[str(x) for x in (raw.get("allowed_interfaces") or []) if str(x).strip()],
            ignore_schedule=bool(raw.get("ignore_schedule") or False),
            elapsed_sec=max(0.0, float(raw.get("elapsed_sec") or 0.0)),
        )


def filter_job_candidates(
    candidates: list[InterfaceInfo],
    allowed_interfaces: list[str] | None,
) -> list[InterfaceInfo]:
    """Filter active candidates by selected interface names or IP addresses."""
    if not allowed_interfaces:
        return list(candidates)
    wanted = {str(x).strip().lower() for x in allowed_interfaces if str(x).strip()}
    if not wanted:
        return list(candidates)
    return [c for c in candidates if c.ip.lower() in wanted or c.name.lower() in wanted]


def _resolve_dashboard_html() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        for rel in (
            ("speedforge_bridge", "web_ui", "index.html"),
            ("dual_dl_core", "web_ui", "index.html"),
        ):
            bundled = Path(meipass).joinpath(*rel)
            if bundled.exists():
                return bundled
    return Path(__file__).resolve().parent / "web_ui" / "index.html"


class DownloadQueueServer:
    """Authenticated 127.0.0.1 HTTP/SSE queue daemon for browser extensions & CLI control."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = DEFAULT_SERVER_PORT,
        download_dir: Path | None = None,
        state_dir: Path | None = None,
        max_jobs: int | None = None,
        default_workers: int = 4,
        auto_scale: bool = True,
        max_workers_per_iface: int = 12,
        backend: str = "auto",
        notify: bool = True,
        candidates_override: list[InterfaceInfo] | None = None,
        manual_ips: bool = False,
        confirm_save_handler: Callable[[DownloadJob], None] | None = None,
        show_window_handler: Callable[[], None] | None = None,
        browse_handler: Callable[[str | None], str | None] | None = None,
        clipboard_get_handler: Callable[[], bool] | None = None,
        clipboard_set_handler: Callable[[bool], None] | None = None,
        schedule_window_override: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
        allow_private_benchmark: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.allow_private_benchmark = bool(allow_private_benchmark)
        self.state_dir = (state_dir or (Path.home() / ".dual_dl")).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.settings: AppSettings = load_settings(
            self.state_dir,
            fallback_download_dir=download_dir,
        )
        if download_dir is not None:
            self.download_dir = validate_save_dir(download_dir)
            self.settings.default_download_dir = str(self.download_dir)
        else:
            try:
                self.download_dir = validate_save_dir(self.settings.default_download_dir)
            except DownloadError:
                self.download_dir = (Path.home() / "Downloads").resolve()
                self.download_dir.mkdir(parents=True, exist_ok=True)
                self.settings.default_download_dir = str(self.download_dir)

        self.queue_path = self.state_dir / "queue.json"
        self.token = load_or_create_server_token(self.state_dir)
        self.max_jobs = (
            max(1, min(4, int(self.settings.max_jobs)))
            if max_jobs is None
            else max(1, int(max_jobs))
        )
        self._global_rate_limiter = AsyncTokenBucket(self.settings.max_speed_bps)
        self.default_workers = default_workers
        self.auto_scale = auto_scale
        self.max_workers_per_iface = max_workers_per_iface
        self.backend = backend
        self.notify = notify
        self.candidates_override = candidates_override
        self.manual_ips = manual_ips
        self.confirm_save_handler = confirm_save_handler
        self.show_window_handler = show_window_handler
        self.browse_handler = browse_handler
        self.clipboard_get_handler = clipboard_get_handler
        self.clipboard_set_handler = clipboard_set_handler

        self.jobs: dict[str, DownloadJob] = {}
        self._load_queue()
        self._runner: web.AppRunner | None = None
        self._sse_clients: set[asyncio.Queue] = set()
        self._exchange_codes: dict[str, float] = {}
        self._session_cookies: dict[str, float] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._scheduler_task: asyncio.Task | None = None
        self._now_fn = now_fn or datetime.now
        self._scheduled_jobs_ran = False
        self._shutting_down = False
        if schedule_window_override:
            self.settings.schedule_window = parse_time_window(schedule_window_override).raw
            self.settings.schedule_enabled = True
        self.app = self._build_app()

    def _is_schedule_blocking(self) -> bool:
        if not self.settings.schedule_enabled:
            return False
        try:
            return not is_within_schedule(self.settings.schedule_window, now=self._now_fn())
        except DownloadError:
            return False

    def update_settings(
        self,
        *,
        default_download_dir: str | None = None,
        ask_where_to_save: bool | None = None,
        minimize_to_tray_on_close: bool | None = None,
        auto_category_folders: bool | None = None,
        max_jobs: int | None = None,
        max_speed_bps: int | str | None = None,
        custom_extension_ids: list[str] | str | None = None,
        recent_folder: str | None = None,
        schedule_enabled: bool | None = None,
        schedule_window: str | None = None,
        schedule_power_action: str | None = None,
        start_with_windows: bool | None = None,
        apply_autostart_registry: bool = True,
    ) -> AppSettings:
        if default_download_dir is not None:
            validated = validate_save_dir(default_download_dir)
            self.download_dir = validated
            self.settings.default_download_dir = str(validated)
            record_recent_folder(self.settings, validated)
        if recent_folder is not None:
            validated = validate_save_dir(recent_folder)
            record_recent_folder(self.settings, validated)
        if ask_where_to_save is not None:
            self.settings.ask_where_to_save = bool(ask_where_to_save)
        if minimize_to_tray_on_close is not None:
            self.settings.minimize_to_tray_on_close = bool(minimize_to_tray_on_close)
        prev_max_jobs = self.max_jobs
        if auto_category_folders is not None:
            self.settings.auto_category_folders = bool(auto_category_folders)
        if max_jobs is not None:
            if isinstance(max_jobs, bool):
                raise DownloadError("max_jobs must be an integer between 1 and 4.")
            try:
                parsed_mj = int(max_jobs)
            except (TypeError, ValueError) as exc:
                raise DownloadError("max_jobs must be an integer between 1 and 4.") from exc
            if parsed_mj < 1 or parsed_mj > 4:
                raise DownloadError("max_jobs must be between 1 and 4.")
            self.settings.max_jobs = parsed_mj
            self.max_jobs = parsed_mj
        if max_speed_bps is not None:
            parsed_spd = parse_rate_limit(max_speed_bps)
            self.settings.max_speed_bps = parsed_spd
            self._global_rate_limiter.set_rate(parsed_spd)
        if custom_extension_ids is not None:
            from speedforge_core.settings import normalize_chromium_extension_ids

            self.settings.custom_extension_ids = normalize_chromium_extension_ids(
                custom_extension_ids, strict=True
            )
        if schedule_window is not None:
            self.settings.schedule_window = parse_time_window(str(schedule_window)).raw
        if schedule_enabled is not None:
            self.settings.schedule_enabled = bool(schedule_enabled)
        if schedule_power_action is not None:
            act = str(schedule_power_action).strip().lower()
            if act not in ("none", "sleep", "shutdown"):
                raise DownloadError(f"Unsupported schedule power action: {schedule_power_action!r}")
            self.settings.schedule_power_action = act
        if start_with_windows is not None:
            want_auto = bool(start_with_windows)
            if apply_autostart_registry and sys.platform == "win32":
                set_windows_autostart(want_auto)
            self.settings.start_with_windows = want_auto
        save_settings(self.settings, self.state_dir)
        self._apply_schedule_policy()
        if self.max_jobs > prev_max_jobs:
            self._schedule_pending()
        self._broadcast_snapshot()
        return self.settings

    def _load_queue(self) -> None:
        if not self.queue_path.exists():
            return
        try:
            raw = json.loads(self.queue_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and "id" in item and "url" in item:
                        job = DownloadJob.from_dict(item)
                        self.jobs[job.id] = job
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            pass

    def _save_queue(self) -> None:
        payload = [job.to_dict(include_secrets=True) for job in self.jobs.values()]
        with contextlib.suppress(OSError):
            save_meta_atomic(self.queue_path, payload)

    def _broadcast_snapshot(self) -> None:
        if not self._sse_clients:
            return
        data = json.dumps({"jobs": [j.to_dict() for j in self.jobs.values()]})
        for q in list(self._sse_clients):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(data)

    def _safe_target_path(
        self,
        raw_filename: str | None,
        url: str,
        *,
        save_dir: str | Path | None = None,
    ) -> tuple[str, str]:
        base_dir = validate_save_dir(save_dir) if save_dir else self.download_dir
        parsed = urlparse(url)
        url_leaf = unquote(parsed.path.rstrip("/").split("/")[-1]) if parsed.path else ""
        if not url_leaf or not has_file_extension(url_leaf):
            qs = parse_qs(parsed.query)
            for key in ("filename", "file", "name", "download"):
                cand = (qs.get(key) or [""])[0].strip()
                if cand:
                    url_leaf = cand.replace("\\", "/").split("/")[-1]
                    break
        url_ext = Path(sanitize_filename(url_leaf)).suffix if url_leaf else ""

        if raw_filename:
            leaf = raw_filename.replace("\\", "/").split("/")[-1]
            name = sanitize_filename(leaf)
            if not has_file_extension(name) and url_ext and has_file_extension("x" + url_ext):
                name = sanitize_filename(name + url_ext)
            target_dir = base_dir if save_dir else pick_category_subfolder(base_dir, name, self.settings)
            out_path = (target_dir / name).resolve()
            if out_path.parent != target_dir:
                out_path = target_dir / "downloaded_file"
            return name, str(out_path)
        if url.strip().lower().startswith("magnet:?"):
            dn = parse_qs(parsed.query).get("dn", [""])[0]
            name = sanitize_filename(dn) if dn else "torrent_download"
            return name, str((base_dir / name).resolve())
        if url_leaf and has_file_extension(url_leaf):
            # Leave HLS/DASH manifests without a forced extension so download_stream picks .mp4 or .ts
            if is_stream_manifest(url):
                stem = Path(sanitize_filename(url_leaf)).stem or "stream"
                name = sanitize_filename(stem)
                category_hint = f"{name}.mp4"
            else:
                name = sanitize_filename(url_leaf)
                category_hint = name
            target_dir = base_dir if save_dir else pick_category_subfolder(base_dir, category_hint, self.settings)
            return name, str((target_dir / name).resolve())
        # Leave filename unresolved (directory path ending with os.sep) so probe resolves Content-Disposition/Content-Type
        return "", str(base_dir).rstrip("\\/") + os.sep

    def _get_candidates(self) -> list[InterfaceInfo]:
        if self.candidates_override is not None:
            return list(self.candidates_override)
        return detect_interfaces()

    def _prune_auth_maps(self, now_t: float | None = None) -> None:
        now = time.monotonic() if now_t is None else now_t
        self._exchange_codes = {k: exp for k, exp in self._exchange_codes.items() if exp > now}
        self._session_cookies = {k: exp for k, exp in self._session_cookies.items() if exp > now}

    def issue_exchange_code(self, ttl_sec: float = 60.0) -> str:
        """Issue a short-lived single-use code exchanged for an HttpOnly session cookie."""
        now = time.monotonic()
        self._prune_auth_maps(now)
        if len(self._exchange_codes) >= 64:
            oldest = min(self._exchange_codes.items(), key=lambda kv: kv[1])[0]
            self._exchange_codes.pop(oldest, None)
        code = secrets.token_urlsafe(24)
        self._exchange_codes[code] = now + max(5.0, float(ttl_sec))
        return code

    def consume_exchange_code(self, code: str) -> str | None:
        """Consume a valid single-use code and mint a 24-hour HttpOnly session cookie ID."""
        if not code:
            return None
        now = time.monotonic()
        self._prune_auth_maps(now)
        matched_key = None
        for existing in list(self._exchange_codes.keys()):
            if hmac.compare_digest(existing, code):
                matched_key = existing
                break
        if matched_key is None:
            return None
        self._exchange_codes.pop(matched_key, None)
        return self._issue_session_cookie(now)

    def _issue_session_cookie(self, now_t: float | None = None) -> str:
        now = time.monotonic() if now_t is None else now_t
        self._prune_auth_maps(now)
        if len(self._session_cookies) >= 64:
            oldest = min(self._session_cookies.items(), key=lambda kv: kv[1])[0]
            self._session_cookies.pop(oldest, None)
        sid = secrets.token_urlsafe(32)
        self._session_cookies[sid] = now + 24 * 3600.0
        return sid

    def _is_valid_session_cookie(self, cookie_val: str | None) -> bool:
        if not cookie_val:
            return False
        now = time.monotonic()
        self._prune_auth_maps(now)
        for existing in self._session_cookies:
            if hmac.compare_digest(existing, cookie_val):
                return True
        return False

    def _check_auth(self, request: web.Request, allow_query_token: bool = False) -> bool:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            candidate = auth[7:].strip()
            if hmac.compare_digest(candidate, self.token):
                return True
        if self._is_valid_session_cookie(request.cookies.get("sf_session")):
            return True
        if allow_query_token:
            q_tok = request.query.get("token", "")
            if q_tok and hmac.compare_digest(q_tok, self.token):
                return True
        return False

    @web.middleware
    async def _cors_and_auth_middleware(self, request: web.Request, handler):
        if not _is_allowed_host(request.headers.get("Host"), bound_host=self.host, expected_port=self.port):
            return web.json_response({"error": "Host not allowed"}, status=403)
        origin = request.headers.get("Origin")
        if not _is_allowed_origin(origin, expected_port=self.port):
            return web.json_response({"error": "Origin not allowed"}, status=403)

        cors_headers = {}
        if origin:
            cors_headers = {
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Headers": "Authorization, Content-Type",
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Vary": "Origin",
            }

        if request.method == "OPTIONS":
            return web.Response(status=204, headers=cors_headers)

        if request.path not in ("/", "/api/health"):
            if not self._check_auth(request, allow_query_token=False):
                return web.json_response(
                    {"error": "Unauthorized"}, status=401, headers=cors_headers
                )

        resp = await handler(request)
        if not getattr(resp, "prepared", False):
            resp.headers.update(cors_headers)
        return resp

    def push_ui_event(self, event: str, **data: Any) -> None:
        """Push a transient UI directive (e.g. open_add_modal, confirm_save) to connected SSE clients."""
        if not self._sse_clients:
            return
        payload = json.dumps({"event": event, **data})

        def _enqueue() -> None:
            for q in list(self._sse_clients):
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(payload)

        loop = self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is not None and running is not loop and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_enqueue)
        else:
            _enqueue()

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[self._cors_and_auth_middleware])
        app.router.add_get("/", self._handle_dashboard)
        app.router.add_get("/api/health", self._handle_health)
        app.router.add_post("/api/auth/exchange", self._handle_auth_exchange)
        app.router.add_post("/api/auth/session", self._handle_auth_session)
        app.router.add_get("/api/interfaces", self._handle_interfaces)
        app.router.add_get("/api/downloads", self._handle_list_downloads)
        app.router.add_post("/api/downloads", self._handle_add_download)
        app.router.add_post("/api/downloads/batch", self._handle_add_batch_downloads)
        app.router.add_post("/api/downloads/pause-all", self._handle_pause_all)
        app.router.add_post("/api/downloads/resume-all", self._handle_resume_all)
        app.router.add_post("/api/downloads/clear-completed", self._handle_clear_completed)
        app.router.add_post("/api/downloads/{id}/confirm", self._handle_confirm)
        app.router.add_post("/api/downloads/{id}/folder", self._handle_change_job_folder)
        app.router.add_post("/api/downloads/{id}/pause", self._handle_pause)
        app.router.add_post("/api/downloads/{id}/resume", self._handle_resume)
        app.router.add_post("/api/downloads/{id}/cancel", self._handle_cancel)
        app.router.add_post("/api/downloads/{id}/open-file", self._handle_open_file)
        app.router.add_post("/api/downloads/{id}/open-folder", self._handle_open_folder)
        app.router.add_post("/api/downloads/{id}/sha256", self._handle_compute_sha256)
        app.router.add_delete("/api/downloads/{id}", self._handle_delete)
        app.router.add_get("/api/events", self._handle_events)
        app.router.add_get("/api/updates", self._handle_updates)
        app.router.add_post("/api/updates/install", self._handle_install_update)
        app.router.add_get("/api/settings", self._handle_get_settings)
        app.router.add_post("/api/settings", self._handle_update_settings)
        app.router.add_post("/api/browse-folder", self._handle_browse_folder)
        app.router.add_post("/api/show-window", self._handle_show_window)
        app.router.add_post("/api/tools/install-native-host", self._handle_install_native_host)
        app.router.add_post("/api/tools/install-ffmpeg", self._handle_install_ffmpeg)
        app.router.add_get("/api/history", self._handle_get_history)
        app.router.add_delete("/api/history", self._handle_clear_history)
        app.router.add_post("/api/benchmark", self._handle_benchmark)
        return app

    async def _handle_auth_exchange(self, request: web.Request) -> web.Response:
        code = self.issue_exchange_code()
        return web.json_response({"code": code, "expires_in": 60})

    async def _handle_auth_session(self, request: web.Request) -> web.Response:
        sid = self._issue_session_cookie()
        resp = web.json_response({"ok": True})
        resp.set_cookie(
            "sf_session",
            sid,
            httponly=True,
            samesite="Strict",
            path="/",
            max_age=24 * 3600,
        )
        return resp

    async def _handle_dashboard(self, request: web.Request) -> web.Response:
        code = request.query.get("code", "").strip()
        if code:
            sid = self.consume_exchange_code(code)
            if sid:
                dest = "/?desktop=1" if request.query.get("desktop") == "1" else "/"
                resp = web.HTTPFound(
                    location=dest,
                    headers={
                        "X-Frame-Options": "DENY",
                        "X-Content-Type-Options": "nosniff",
                        "Referrer-Policy": "no-referrer",
                    },
                )
                resp.set_cookie(
                    "sf_session",
                    sid,
                    httponly=True,
                    samesite="Strict",
                    path="/",
                    max_age=24 * 3600,
                )
                return resp
        html_path = _resolve_dashboard_html()
        if not html_path.exists():
            return web.Response(text="Dashboard assets missing", status=404)
        return web.Response(
            text=html_path.read_text(encoding="utf-8"),
            content_type="text/html",
            headers={
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'self'; "
                    "script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline'; "
                    "connect-src 'self'; "
                    "img-src 'self' data:; "
                    "frame-ancestors 'none'"
                ),
            },
        )

    async def _handle_updates(self, request: web.Request) -> web.Response:
        if is_msix_package():
            return web.json_response(
                {
                    "current_version": APP_VERSION,
                    "latest_version": APP_VERSION,
                    "update_available": False,
                    "store_managed": True,
                    "release_url": os.environ.get(
                        "SPEEDFORGE_STORE_URL",
                        "ms-windows-store://pdp/?ProductId=9NGJZV3SFHX2",
                    ).strip()
                    or "ms-windows-store://pdp/?ProductId=9NGJZV3SFHX2",
                    "asset_url": None,
                    "asset_name": None,
                    "expected_sha256": None,
                    "sha_asset_url": None,
                    "notes": "Updates for this build are managed by the Microsoft Store.",
                }
            )
        try:
            info = await check_for_updates(current_version=APP_VERSION)
            resolved_sha = await resolve_update_sha256(info)
            return web.json_response(
                {
                    "current_version": info.current_version,
                    "latest_version": info.latest_version,
                    "update_available": info.update_available,
                    "store_managed": False,
                    "release_url": info.release_url,
                    "asset_url": info.asset_url,
                    "asset_name": info.asset_name,
                    "expected_sha256": resolved_sha,
                    "sha_asset_url": info.sha_asset_url,
                    "notes": info.notes,
                }
            )
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=502)

    async def _handle_install_update(self, request: web.Request) -> web.Response:
        if is_msix_package():
            return web.json_response(
                {"error": "Updates are managed by the Microsoft Store."},
                status=403,
            )
        auto_launch = True
        with contextlib.suppress(Exception):
            body = await request.json()
            if isinstance(body, dict) and "auto_launch" in body:
                auto_launch = bool(body["auto_launch"])
        try:
            info = await check_for_updates(current_version=APP_VERSION)
            if not info.update_available:
                return web.json_response(
                    {"ok": True, "update_available": False, "current_version": APP_VERSION}
                )
            candidates = self._get_candidates()
            if not candidates:
                return web.json_response({"error": "No active network interfaces"}, status=503)
            expected_sha = await resolve_update_sha256(info)
            dl_path = await download_and_verify_update(
                info,
                get_private_update_dir(),
                candidates,
                expected_sha256=expected_sha,
            )
            if auto_launch:
                launch_installer(dl_path, expected_sha256=expected_sha)
            return web.json_response(
                {
                    "ok": True,
                    "update_available": True,
                    "latest_version": info.latest_version,
                    "installer_path": str(dl_path),
                    "launched": auto_launch,
                }
            )
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=502)

    async def _handle_get_history(self, request: web.Request) -> web.Response:
        entries = load_history(self.state_dir)
        return web.json_response(
            {
                "entries": entries,
                "summary": summarize_history(entries),
            }
        )

    async def _handle_clear_history(self, request: web.Request) -> web.Response:
        clear_history(self.state_dir)
        return web.json_response({"ok": True})

    async def _handle_benchmark(self, request: web.Request) -> web.Response:
        body: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            parsed_body = await request.json()
            if isinstance(parsed_body, dict):
                body = parsed_body
        url = str(body.get("url") or DEFAULT_BENCHMARK_URL).strip()
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            return web.json_response({"error": "Benchmark URL must be http:// or https://"}, status=400)
        if not self.allow_private_benchmark and _is_private_or_loopback_url(url):
            return web.json_response(
                {"error": "Benchmark URL cannot target loopback or private network addresses"},
                status=400,
            )
        duration_sec = float(body.get("duration_sec", 4.0) or 4.0)
        candidates = self._get_candidates()
        if not candidates:
            return web.json_response({"error": "No active network interfaces available"}, status=503)
        try:
            result = await run_bonding_benchmark(
                candidates,
                url=url,
                duration_sec=duration_sec,
                backend=self.backend,
            )
            return web.json_response(result)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=502)

    async def _handle_health(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "version": 1,
                "app_version": APP_VERSION,
                "port": self.port,
                "torrents_ready": is_libtorrent_available(),
                "ffmpeg_ready": is_ffmpeg_available(),
                "ffmpeg_command": get_ffmpeg_install_command(),
                "has_folder_picker": self.browse_handler is not None,
                "has_clipboard_watch": self.clipboard_set_handler is not None,
                "desktop_mode": self.show_window_handler is not None,
                "schedule_enabled": self.settings.schedule_enabled,
                "schedule_window": self.settings.schedule_window,
                "schedule_active": not self._is_schedule_blocking(),
            }
        )

    async def _handle_interfaces(self, request: web.Request) -> web.Response:
        ifaces = self._get_candidates()
        return web.json_response(
            {
                "interfaces": [
                    {
                        "name": i.name,
                        "ip": i.ip,
                        "speed_mbps": i.speed_mbps,
                        "if_index": i.if_index,
                        "dns_servers": list(i.dns_servers),
                    }
                    for i in ifaces
                ]
            }
        )

    async def _handle_list_downloads(self, request: web.Request) -> web.Response:
        ordered = sorted(self.jobs.values(), key=lambda j: j.created_at, reverse=True)
        return web.json_response({"jobs": [j.to_dict() for j in ordered]})

    def _build_job_from_dict(self, body: dict[str, Any]) -> tuple[DownloadJob, bool]:
        raw_url = str(body.get("url") or "").strip()
        if not raw_url:
            raise DownloadError("Field 'url' is required")
        parsed = urlparse(raw_url)
        scheme = parsed.scheme.lower()
        is_magnet = raw_url.lower().startswith("magnet:?")
        if not is_magnet and (scheme not in ("http", "https") or not parsed.netloc):
            raise DownloadError("Only http://, https://, or magnet:? URLs are allowed")

        headers: dict[str, str] = {}
        if isinstance(body.get("headers"), dict):
            headers.update({str(k): str(v) for k, v in body["headers"].items()})
        if body.get("cookies"):
            headers["Cookie"] = str(body["cookies"])
        if body.get("referer"):
            headers["Referer"] = str(body["referer"])
        if body.get("user_agent"):
            headers["User-Agent"] = str(body["user_agent"])

        mirrors = [
            str(m).strip()
            for m in (body.get("mirrors") or [])
            if isinstance(m, str) and urlparse(m.strip()).scheme.lower() in ("http", "https")
        ]
        extract_media = bool(body.get("extract_media", False))
        raw_save_dir = body.get("save_dir")
        resolved_save_dir: str | None = None
        if raw_save_dir is not None and str(raw_save_dir).strip():
            validated_dir = validate_save_dir(str(raw_save_dir))
            resolved_save_dir = str(validated_dir)
            self.update_settings(recent_folder=resolved_save_dir)

        target_base = resolved_save_dir or str(self.download_dir)
        if extract_media and not body.get("filename"):
            filename, out_path = "pending", target_base.rstrip("\\/") + os.sep
        else:
            filename, out_path = self._safe_target_path(
                body.get("filename"), raw_url, save_dir=resolved_save_dir
            )

        auto_start = bool(body.get("auto_start", True))
        skip_prompt = bool(body.get("skip_prompt", False))
        ask_user = (
            auto_start
            and resolved_save_dir is None
            and not skip_prompt
            and self.confirm_save_handler is not None
            and self.settings.ask_where_to_save
        )
        workers = body.get("workers")
        if workers is not None:
            try:
                workers = max(1, int(workers))
            except (TypeError, ValueError):
                workers = None

        raw_allowed = body.get("allowed_interfaces")
        allowed_interfaces: list[str] = []
        if isinstance(raw_allowed, list):
            allowed_interfaces = [str(x).strip() for x in raw_allowed if str(x).strip()]

        ignore_schedule = bool(body.get("ignore_schedule", False))
        if ask_user:
            init_status = "awaiting_save"
        elif auto_start:
            init_status = (
                "waiting_schedule"
                if self._is_schedule_blocking() and not ignore_schedule
                else "queued"
            )
        else:
            init_status = "paused"

        job = DownloadJob(
            id=uuid.uuid4().hex[:12],
            url=raw_url,
            filename=filename or "pending",
            output_path=out_path,
            save_dir=resolved_save_dir or str(self.download_dir),
            source=str(body.get("source") or ("extension" if headers else "api")),
            status=init_status,
            headers=headers,
            mirrors=mirrors,
            workers=workers,
            extract=bool(body.get("extract", False)),
            extract_media=extract_media,
            stream_quality=str(body.get("stream_quality") or body.get("quality") or "best"),
            allowed_interfaces=allowed_interfaces,
            ignore_schedule=ignore_schedule,
        )
        return job, ask_user

    async def _handle_add_download(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "Field 'url' is required"}, status=400)
        try:
            job, ask_user = self._build_job_from_dict(body)
        except DownloadError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        self.jobs[job.id] = job
        self._save_queue()
        self._broadcast_snapshot()
        if ask_user and self.confirm_save_handler is not None:
            self.confirm_save_handler(job)
        elif job.status == "queued":
            self._schedule_pending()
        return web.json_response({"job": job.to_dict()}, status=201)

    async def _handle_add_batch_downloads(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict) or not isinstance(body.get("urls"), list) or not body["urls"]:
            return web.json_response({"error": "Field 'urls' (non-empty list) is required"}, status=400)

        created: list[DownloadJob] = []
        base_opts = {
            k: v
            for k, v in body.items()
            if k in ("save_dir", "headers", "cookies", "referer", "user_agent", "workers", "allowed_interfaces", "source", "stream_quality", "ignore_schedule")
        }
        base_opts["auto_start"] = bool(body.get("auto_start", True))
        base_opts["skip_prompt"] = True

        pending_jobs: list[DownloadJob] = []
        for raw_u in body["urls"][:200]:
            item = dict(base_opts)
            if isinstance(raw_u, dict):
                item["url"] = str(raw_u.get("url") or "").strip()
                if raw_u.get("filename"):
                    item["filename"] = str(raw_u["filename"]).strip()
            else:
                text = str(raw_u).strip()
                if "|" in text:
                    u_part, fn_part = text.split("|", 1)
                    item["url"] = u_part.strip()
                    if fn_part.strip():
                        item["filename"] = fn_part.strip()
                else:
                    item["url"] = text
            try:
                job, _ = self._build_job_from_dict(item)
            except DownloadError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            pending_jobs.append(job)

        for job in pending_jobs:
            self.jobs[job.id] = job
            created.append(job)

        self._save_queue()
        self._broadcast_snapshot()
        self._schedule_pending()
        return web.json_response({"jobs": [j.to_dict() for j in created]}, status=201)

    def confirm_job_destination(
        self,
        job_id: str,
        *,
        save_dir: str | Path | None = None,
        filename: str | None = None,
        start_now: bool = True,
        remember_default: bool = False,
        ask_where_to_save: bool | None = None,
        mirrors: list[str] | None = None,
        extract: bool | None = None,
        extract_media: bool | None = None,
        allowed_interfaces: list[str] | None = None,
    ) -> DownloadJob:
        job = self.jobs.get(job_id)
        if not job:
            raise DownloadError("Job not found")

        if mirrors is not None:
            valid_mirrors: list[str] = []
            for m in mirrors:
                ms = str(m).strip()
                if not ms:
                    continue
                mp = urlparse(ms)
                if mp.scheme.lower() not in ("http", "https") or not mp.netloc:
                    raise DownloadError(f"Invalid mirror URL: {ms}")
                valid_mirrors.append(ms)
            job.mirrors = valid_mirrors
        if extract is not None:
            job.extract = bool(extract)
        if extract_media is not None:
            job.extract_media = bool(extract_media)
        if allowed_interfaces is not None:
            job.allowed_interfaces = [str(a).strip() for a in allowed_interfaces if str(a).strip()]

        chosen_dir = validate_save_dir(save_dir or job.save_dir or self.download_dir)
        if job.extract_media and not filename and (not job.filename or job.filename == "pending"):
            new_name = "pending"
            new_out = str(chosen_dir).rstrip("\\/") + os.sep
        else:
            new_name, new_out = self._safe_target_path(
                filename if filename else (job.filename if job.filename != "pending" else None),
                job.url,
                save_dir=chosen_dir,
            )
        job.save_dir = str(chosen_dir)
        job.filename = new_name or job.filename
        job.output_path = new_out
        if job.status in ("awaiting_save", "paused", "failed"):
            job.status = "queued" if start_now else "paused"
            job.error = None
            job.cancel_requested = False

        self.update_settings(
            default_download_dir=str(chosen_dir) if remember_default else None,
            recent_folder=str(chosen_dir),
            ask_where_to_save=ask_where_to_save,
        )
        self._save_queue()
        self._broadcast_snapshot()
        if start_now:
            self._schedule_pending()
        return job

    def cancel_and_remove_job(self, job_id: str) -> bool:
        """Atomically cancel and remove a pending/awaiting_save job (used when native Save-As is cancelled)."""
        job = self.jobs.get(job_id)
        if not job:
            return False
        if job.status not in ("awaiting_save", "queued", "waiting_schedule", "paused"):
            return False
        job.cancel_requested = True
        if job.stop_event is not None:
            job.stop_event.set()
        if job.task is not None and not job.task.done():
            return False
        self._cleanup_job_sidecars(job)
        self.jobs.pop(job.id, None)
        self._save_queue()
        self._broadcast_snapshot()
        return True

    async def _handle_confirm(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "Invalid JSON object"}, status=400)
        try:
            job = self.confirm_job_destination(
                request.match_info["id"],
                save_dir=body.get("save_dir"),
                filename=body.get("filename"),
                start_now=bool(body.get("start_now", True)),
                remember_default=bool(body.get("remember_default", False)),
                ask_where_to_save=body.get("ask_where_to_save"),
                mirrors=body.get("mirrors") if isinstance(body.get("mirrors"), list) else None,
                extract=body.get("extract") if "extract" in body else None,
                extract_media=body.get("extract_media") if "extract_media" in body else None,
                allowed_interfaces=(
                    body.get("allowed_interfaces")
                    if "allowed_interfaces" in body and isinstance(body.get("allowed_interfaces"), list)
                    else ([] if "allowed_interfaces" in body and body.get("allowed_interfaces") is None else None)
                ),
            )
            return web.json_response({"job": job.to_dict()})
        except DownloadError as exc:
            status = 404 if str(exc) == "Job not found" else 400
            return web.json_response({"error": str(exc)}, status=status)

    async def _handle_open_file(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        if job.status != "completed":
            return web.json_response({"error": "Only completed downloads can be opened"}, status=409)
        target = Path(job.output_path) if job.output_path else None
        if target is None or not target.exists() or not target.is_file():
            return web.json_response({"error": "File is not available on disk yet"}, status=400)
        resolved_target = target.resolve()
        allowed_roots = [self.download_dir.resolve()]
        if job.save_dir:
            with contextlib.suppress(OSError):
                allowed_roots.append(Path(job.save_dir).expanduser().resolve())
        if not any(
            resolved_target == root or root in resolved_target.parents
            for root in allowed_roots
        ):
            return web.json_response({"error": "Refusing to open file outside download folder"}, status=403)
        open_target = resolved_target
        opened_folder = False
        if resolved_target.suffix.lower() in _DANGEROUS_STARTFILE_EXTS:
            open_target = resolved_target.parent
            opened_folder = True
        try:
            if sys.platform == "win32":
                os.startfile(str(open_target))  # type: ignore[attr-defined]
            return web.json_response(
                {"ok": True, "path": str(open_target), "opened_folder": opened_folder}
            )
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)

    async def _handle_change_job_folder(self, request: web.Request) -> web.Response:
        job_id = request.match_info["id"]
        job = self.jobs.get(job_id)
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        if job.status in ("downloading", "completed") or (job.task is not None and not job.task.done()):
            return web.json_response(
                {"error": f"Cannot change folder while job is '{job.status}'"},
                status=409,
            )
        body: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        chosen = body.get("save_dir")
        if not chosen and body.get("browse"):
            if self.browse_handler is None:
                return web.json_response(
                    {"error": "Native folder picker is unavailable without desktop UI support"},
                    status=501,
                )
            chosen = await asyncio.to_thread(
                self.browse_handler, job.save_dir or str(self.download_dir)
            )
            if not chosen:
                return web.json_response({"cancelled": True, "job": job.to_dict()})
            if job.status in ("downloading", "completed") or (job.task is not None and not job.task.done()):
                return web.json_response(
                    {"error": f"Cannot change folder while job is '{job.status}'"},
                    status=409,
                )
        if not chosen:
            return web.json_response({"error": "Field 'save_dir' is required"}, status=400)
        try:
            updated = self.confirm_job_destination(
                job_id,
                save_dir=str(chosen),
                filename=body.get("filename"),
                start_now=bool(body.get("start_now", job.status not in ("completed", "paused"))),
            )
            return web.json_response({"ok": True, "job": updated.to_dict()})
        except DownloadError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _handle_pause_all(self, request: web.Request) -> web.Response:
        count = 0
        for job in self.jobs.values():
            if job.status in ("queued", "waiting_schedule", "downloading"):
                job.pause_for_schedule = False
                if job.stop_event is not None:
                    job.stop_event.set()
                if job.status in ("queued", "waiting_schedule"):
                    job.status = "paused"
                count += 1
        self._save_queue()
        self._broadcast_snapshot()
        return web.json_response({"ok": True, "affected": count})

    async def _handle_resume_all(self, request: web.Request) -> web.Response:
        count = 0
        for job in self.jobs.values():
            if job.status in ("paused", "failed"):
                job.status = "queued"
                job.error = None
                job.cancel_requested = False
                job.pause_for_schedule = False
                count += 1
        self._save_queue()
        self._broadcast_snapshot()
        if count:
            self._schedule_pending()
        return web.json_response({"ok": True, "affected": count})

    async def _handle_clear_completed(self, request: web.Request) -> web.Response:
        remove_ids = [
            jid
            for jid, job in self.jobs.items()
            if job.status in ("completed", "cancelled")
            and (job.task is None or job.task.done())
        ]
        for jid in remove_ids:
            job = self.jobs.pop(jid, None)
            if job is not None and job.status == "cancelled":
                self._cleanup_job_sidecars(job)
        self._save_queue()
        self._broadcast_snapshot()
        return web.json_response({"ok": True, "removed": len(remove_ids)})

    async def _handle_install_native_host(self, request: web.Request) -> web.Response:
        try:
            from .native_host import install_native_host
            from speedforge_core.settings import normalize_chromium_extension_ids

            raw_body: dict[str, Any] = {}
            with contextlib.suppress(Exception):
                parsed = await request.json()
                if isinstance(parsed, dict):
                    raw_body = parsed

            if "extension_ids" in raw_body:
                clean_ids = normalize_chromium_extension_ids(raw_body.get("extension_ids"), strict=True)
                self.update_settings(custom_extension_ids=clean_ids)
            else:
                clean_ids = list(self.settings.custom_extension_ids)

            await asyncio.to_thread(
                install_native_host,
                state_dir=self.state_dir,
                extension_ids=clean_ids or None,
                owner="full",
            )
            extra = (
                f" (including {len(clean_ids)} custom ID{'s' if len(clean_ids) != 1 else ''})"
                if clean_ids
                else ""
            )
            return web.json_response(
                {
                    "ok": True,
                    "extension_ids": clean_ids,
                    "message": f"Native Messaging host registered for Edge, Chrome/Brave & Firefox{extra}. Reload your unpacked extension to connect.",
                }
            )
        except DownloadError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)

    async def _handle_install_ffmpeg(self, request: web.Request) -> web.Response:
        cmd = get_ffmpeg_install_command()
        launch = True
        with contextlib.suppress(Exception):
            body = await request.json()
            if isinstance(body, dict) and "launch" in body:
                launch = bool(body["launch"])
        if launch and sys.platform == "win32":
            try:
                subprocess.Popen(["cmd", "/k", cmd])
                return web.json_response(
                    {"ok": True, "launched": True, "command": cmd, "message": f"Opened installer terminal: {cmd}"}
                )
            except OSError:
                pass
        return web.json_response(
            {"ok": True, "launched": False, "command": cmd, "message": f"Run in terminal: {cmd}"}
        )

    async def _handle_open_folder(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        target = Path(job.output_path) if job.output_path else self.download_dir
        try:
            if sys.platform == "win32":
                if target.exists() and target.is_file():
                    subprocess.Popen(["explorer.exe", f"/select,{target}"])
                else:
                    folder = target if target.is_dir() else (Path(job.save_dir) if job.save_dir else self.download_dir)
                    if folder.exists():
                        os.startfile(str(folder))  # type: ignore[attr-defined]
            return web.json_response({"ok": True, "path": str(target)})
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)

    async def _handle_compute_sha256(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        fp = Path(job.output_path) if job.output_path else None
        if fp is None or not fp.exists() or not fp.is_file():
            return web.json_response({"error": "Downloaded file does not exist on disk yet"}, status=400)
        digest = await asyncio.to_thread(compute_sha256, fp)
        return web.json_response({"id": job.id, "filename": fp.name, "sha256": digest})

    async def _handle_get_settings(self, request: web.Request) -> web.Response:
        data = self.settings.to_dict()
        if self.clipboard_get_handler is not None:
            data["clipboard_watch"] = bool(self.clipboard_get_handler())
        else:
            data["clipboard_watch"] = False
        data["is_msix"] = bool(is_msix_package())
        return web.json_response({"settings": data})

    async def _handle_update_settings(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "Invalid JSON object"}, status=400)
        try:
            updated = self.update_settings(
                default_download_dir=body.get("default_download_dir"),
                ask_where_to_save=body.get("ask_where_to_save"),
                minimize_to_tray_on_close=body.get("minimize_to_tray_on_close"),
                auto_category_folders=body.get("auto_category_folders"),
                max_jobs=body.get("max_jobs"),
                max_speed_bps=body.get("max_speed_bps") if "max_speed_bps" in body else None,
                custom_extension_ids=(
                    body.get("custom_extension_ids") if "custom_extension_ids" in body else None
                ),
                schedule_enabled=body.get("schedule_enabled"),
                schedule_window=body.get("schedule_window"),
                schedule_power_action=body.get("schedule_power_action"),
                start_with_windows=body.get("start_with_windows"),
            )
            if "clipboard_watch" in body and self.clipboard_set_handler is not None:
                self.clipboard_set_handler(bool(body["clipboard_watch"]))
            data = updated.to_dict()
            data["clipboard_watch"] = (
                bool(self.clipboard_get_handler()) if self.clipboard_get_handler is not None else False
            )
            return web.json_response({"settings": data})
        except DownloadError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _handle_browse_folder(self, request: web.Request) -> web.Response:
        initial = str(self.download_dir)
        with contextlib.suppress(Exception):
            body = await request.json()
            if isinstance(body, dict) and body.get("initial_dir"):
                initial = str(body["initial_dir"])
        try:
            if self.browse_handler is None:
                return web.json_response(
                    {"error": "Native folder picker is unavailable without desktop UI support"},
                    status=501,
                )
            chosen = await asyncio.to_thread(self.browse_handler, initial)
            if chosen:
                self.update_settings(recent_folder=chosen)
            return web.json_response({"folder": chosen, "cancelled": chosen is None})
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)

    async def _handle_show_window(self, request: web.Request) -> web.Response:
        if self.show_window_handler is not None:
            self.show_window_handler()
        return web.json_response({"ok": True, "shown": self.show_window_handler is not None})

    async def _handle_pause(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        if job.status in ("queued", "waiting_schedule", "downloading"):
            job.pause_for_schedule = False
            if job.stop_event is not None:
                job.stop_event.set()
            if job.status in ("queued", "waiting_schedule"):
                job.status = "paused"
            self._save_queue()
            self._broadcast_snapshot()
        return web.json_response({"job": job.to_dict()})

    async def _handle_resume(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        if job.status in ("paused", "failed", "awaiting_save", "waiting_schedule"):
            if job.status == "waiting_schedule":
                job.ignore_schedule = True
            job.status = "queued"
            job.error = None
            job.cancel_requested = False
            job.pause_for_schedule = False
            self._save_queue()
            self._broadcast_snapshot()
            self._schedule_pending()
        return web.json_response({"job": job.to_dict()})

    async def _handle_cancel(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        job.cancel_requested = True
        if job.stop_event is not None:
            job.stop_event.set()
        job.status = "cancelled"
        job.speed_bps = 0.0
        if job.task is None or job.task.done():
            self._cleanup_job_sidecars(job)
        self._save_queue()
        self._broadcast_snapshot()
        return web.json_response({"job": job.to_dict()})

    async def _handle_delete(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        if job.status == "downloading" or (job.task is not None and not job.task.done()):
            return web.json_response({"error": "Wait for active job to stop before deleting"}, status=409)
        if job.status != "completed":
            self._cleanup_job_sidecars(job)
        self.jobs.pop(job.id, None)
        self._save_queue()
        self._broadcast_snapshot()
        return web.json_response({"deleted": job.id})

    async def _handle_events(self, request: web.Request) -> web.StreamResponse:
        if len(self._sse_clients) >= MAX_SSE_CLIENTS:
            return web.json_response({"error": "Too many SSE subscribers"}, status=429)
        headers = {
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        }
        origin = request.headers.get("Origin")
        if origin and _is_allowed_origin(origin, expected_port=self.port):
            headers["Access-Control-Allow-Origin"] = origin
            headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
            headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
            headers["Vary"] = "Origin"
        resp = web.StreamResponse(status=200, headers=headers)
        await resp.prepare(request)
        q: asyncio.Queue = asyncio.Queue(maxsize=16)
        self._sse_clients.add(q)
        try:
            initial = json.dumps({"jobs": [j.to_dict() for j in self.jobs.values()]})
            await resp.write(f"data: {initial}\n\n".encode("utf-8"))
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=10.0)
                    if msg is None:
                        break
                    await resp.write(f"data: {msg}\n\n".encode("utf-8"))
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self._sse_clients.discard(q)
        return resp

    def _cleanup_job_sidecars(self, job: DownloadJob) -> None:
        if not job.output_path or job.output_path.endswith(("\\", "/")):
            return
        p = Path(job.output_path)
        safe_unlink(p.with_name(p.name + ".part"))
        safe_unlink(p.with_name(p.name + ".part.meta.json"))

    def _active_count(self) -> int:
        return sum(1 for j in self.jobs.values() if j.status == "downloading")

    def _apply_schedule_policy(self) -> None:
        blocking = self._is_schedule_blocking()
        changed = False
        if blocking:
            for job in self.jobs.values():
                if job.ignore_schedule:
                    continue
                if job.status == "queued":
                    job.status = "waiting_schedule"
                    changed = True
                elif job.status == "downloading":
                    job.pause_for_schedule = True
                    if job.stop_event is not None:
                        job.stop_event.set()
            if changed:
                self._save_queue()
                self._broadcast_snapshot()
            return

        for job in self.jobs.values():
            if job.status == "waiting_schedule":
                job.status = "queued"
                changed = True
        if changed:
            self._schedule_pending()

    async def _scheduler_loop(self) -> None:
        try:
            while True:
                delay = 5.0
                if self.settings.schedule_enabled:
                    with contextlib.suppress(DownloadError):
                        delay = min(
                            max(1.0, seconds_until_window_change(self.settings.schedule_window, now=self._now_fn())),
                            30.0,
                        )
                await asyncio.sleep(delay)
                self._apply_schedule_policy()
        except asyncio.CancelledError:
            return

    def _schedule_pending(self) -> None:
        if self._shutting_down:
            return
        blocking = self._is_schedule_blocking()
        if blocking:
            for job in self.jobs.values():
                if job.status == "queued" and not job.ignore_schedule:
                    job.status = "waiting_schedule"
        else:
            for job in self.jobs.values():
                if job.status == "waiting_schedule":
                    job.status = "queued"

        while self._active_count() < self.max_jobs:
            next_job = next(
                (
                    j
                    for j in sorted(self.jobs.values(), key=lambda x: x.created_at)
                    if j.status == "queued" and (not blocking or j.ignore_schedule)
                ),
                None,
            )
            if next_job is None:
                break
            next_job.status = "downloading"
            next_job.pause_for_schedule = False
            next_job.stop_event = asyncio.Event()
            next_job.error = None
            next_job.task = asyncio.create_task(self._execute_job(next_job))
            if self.settings.schedule_enabled and not blocking:
                self._scheduled_jobs_ran = True
        self._save_queue()
        self._broadcast_snapshot()

    async def _execute_job(self, job: DownloadJob) -> None:
        job_t0 = time.monotonic()
        completed_ok = False

        def on_progress(info: dict) -> None:
            job.total_size = info.get("total_size", job.total_size)
            job.completed_bytes = int(info.get("completed_bytes") or 0)
            job.speed_bps = float(info.get("speed_bps") or 0.0)
            job.interfaces = dict(info.get("interfaces") or {})
            if info.get("final_path"):
                fp = Path(str(info["final_path"]))
                job.output_path = str(fp)
                job.filename = fp.name
            self._broadcast_snapshot()

        try:
            candidates = filter_job_candidates(self._get_candidates(), job.allowed_interfaces)
            if not candidates:
                raise DownloadError(
                    "No active network interfaces match the selected adapter filter"
                    if job.allowed_interfaces
                    else "No active network interfaces available"
                )

            job_dir = Path(job.save_dir) if job.save_dir else self.download_dir
            if is_torrent_target(job.url):
                final_path = await download_torrent(
                    job.url,
                    job_dir,
                    candidates,
                    progress_callback=on_progress,
                    stop_event=job.stop_event,
                )
            else:
                target_url = job.url
                dl_headers = dict(job.headers)
                out_arg = job.output_path or (str(job_dir).rstrip("\\/") + os.sep)
                detected_stream = None

                if job.extract_media:
                    media = await resolve_media_url(
                        job.url,
                        quality=job.stream_quality,
                        headers=dl_headers,
                    )
                    target_url = media.url
                    dl_headers = {**media.headers, **dl_headers}
                    media_ext = Path(media.filename).suffix
                    if job.filename and job.filename != "pending" and job.output_path and not job.output_path.endswith(("\\", "/")):
                        chosen_name = sanitize_filename(job.filename)
                        if not has_file_extension(chosen_name) and media_ext:
                            chosen_name = sanitize_filename(chosen_name + media_ext)
                        job.filename = chosen_name
                        out_arg = str((job_dir / chosen_name).resolve())
                    else:
                        job.filename = media.filename
                        out_arg = str((job_dir / sanitize_filename(media.filename)).resolve())
                    if media.filesize:
                        job.total_size = media.filesize
                    if media.is_manifest:
                        detected_stream = is_stream_manifest(target_url) or "hls"
                elif not job.mirrors:
                    detected_stream = is_stream_manifest(target_url)

                if detected_stream:
                    final_path = await download_stream(
                        url=target_url,
                        output=out_arg,
                        candidates=candidates,
                        stream_kind=detected_stream,
                        quality=job.stream_quality,
                        workers_per_iface=job.workers or self.default_workers,
                        custom_headers=dl_headers,
                        backend=self.backend,
                        external_stop_event=job.stop_event,
                        progress_callback=on_progress,
                    )
                else:
                    final_path = await download_file(
                        url=target_url,
                        output=out_arg,
                        candidates=candidates,
                        workers_per_iface=job.workers or self.default_workers,
                        auto_scale=self.auto_scale,
                        max_workers_per_iface=self.max_workers_per_iface,
                        custom_headers=dl_headers,
                        mirrors=job.mirrors or None,
                        backend=self.backend,
                        manual_ips=self.manual_ips,
                        hot_plug=(not self.manual_ips),
                        global_limiter=self._global_rate_limiter,
                        external_stop_event=job.stop_event,
                        progress_callback=on_progress,
                        quiet=True,
                    )
            if job.cancel_requested:
                job.elapsed_sec += max(time.monotonic() - job_t0, 0.0)
                job.status = "cancelled"
                job.speed_bps = 0.0
                self._cleanup_job_sidecars(job)
                return
            job.output_path = str(final_path)
            job.filename = final_path.name
            job.status = "completed"
            job.speed_bps = 0.0
            completed_ok = True
            if final_path.exists():
                sz = final_path.stat().st_size
                job.total_size = sz
                job.completed_bytes = sz
            total_elapsed = max(job.elapsed_sec + max(time.monotonic() - job_t0, 0.0), 0.001)
            job.elapsed_sec = total_elapsed
            record_history_entry(
                filename=job.filename,
                url=job.url,
                total_bytes=int(job.completed_bytes or job.total_size or 0),
                elapsed_sec=total_elapsed,
                interfaces=job.interfaces,
                state_dir=self.state_dir,
            )
            run_post_actions(final_path, extract=job.extract, notify=self.notify)
        except KeyboardInterrupt:
            job.elapsed_sec += max(time.monotonic() - job_t0, 0.0)
            job.speed_bps = 0.0
            if job.cancel_requested:
                job.status = "cancelled"
                self._cleanup_job_sidecars(job)
            elif job.pause_for_schedule:
                job.pause_for_schedule = False
                job.status = "waiting_schedule"
            else:
                job.status = "paused"
        except Exception as exc:
            job.elapsed_sec += max(time.monotonic() - job_t0, 0.0)
            job.speed_bps = 0.0
            job.status = "cancelled" if job.cancel_requested else "failed"
            job.error = str(exc)
        finally:
            job.stop_event = None
            job.task = None
            self._save_queue()
            self._broadcast_snapshot()
            if not self._shutting_down:
                self._schedule_pending()
                if (
                    completed_ok
                    and self.settings.schedule_enabled
                    and self._scheduled_jobs_ran
                    and self.settings.schedule_power_action != "none"
                    and self._active_count() == 0
                    and not any(
                        j.status in ("queued", "waiting_schedule", "downloading", "awaiting_save")
                        for j in self.jobs.values()
                    )
                ):
                    self._scheduled_jobs_ran = False
                    with contextlib.suppress(Exception):
                        execute_power_action(self.settings.schedule_power_action)

    async def start(self) -> int:
        self._loop = asyncio.get_running_loop()
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        # Update actual bound port if port=0 was passed in tests
        for s in site._server.sockets:  # type: ignore[union-attr]
            self.port = s.getsockname()[1]
            break
        with contextlib.suppress(OSError):
            save_meta_atomic(
                self.state_dir / "server_state.json",
                {"port": self.port, "host": self.host, "pid": os.getpid()},
            )
        self._apply_schedule_policy()
        self._schedule_pending()
        self._scheduler_task = asyncio.create_task(self._scheduler_loop())
        return self.port

    async def stop(self) -> None:
        self._shutting_down = True
        if self._scheduler_task is not None and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._scheduler_task
        self._scheduler_task = None
        for job in self.jobs.values():
            if job.stop_event is not None:
                job.stop_event.set()
        for q in list(self._sse_clients):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(None)
        active_tasks = [j.task for j in self.jobs.values() if j.task is not None and not j.task.done()]
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        self._save_queue()
        safe_unlink(self.state_dir / "server_state.json")
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None


async def run_queue_server(
    server: DownloadQueueServer,
    log: Callable[[str], None] | None = None,
) -> None:
    emit = log or print
    bound_port = await server.start()
    emit(f"SpeedForge Queue Daemon listening: http://{server.host}:{bound_port}")
    emit(f"Web Dashboard: http://{server.host}:{bound_port}/#token={server.token}")
    emit(f"Download folder: {server.download_dir}")
    emit(f"Extension Auth Token: {server.token}")
    emit("Press Ctrl+C to pause active jobs and shut down cleanly.")

    stop_ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    try:
        import signal
        import threading

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, lambda *_: loop.call_soon_threadsafe(stop_ev.set))
    except Exception:
        pass

    try:
        await stop_ev.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await server.stop()
