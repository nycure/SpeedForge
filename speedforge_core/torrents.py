from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import hashlib
import importlib.util
from pathlib import Path
import time
from urllib.parse import urlparse

from .backends import create_backend_session
from .models import APP_VERSION, DownloadError, InterfaceInfo
from .progress import ProgressReporter, resolve_reporter
from .storage import safe_unlink


def _validate_torrent_url(url: str) -> None:
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise DownloadError(f"Unsafe .torrent URL scheme rejected: {url!r}")


def _resume_file_for(output_dir: Path, target: str) -> Path:
    key = hashlib.sha256(target.strip().encode("utf-8", errors="ignore")).hexdigest()[:16]
    return output_dir / f".speedforge_{key}.fastresume"


def _set_torrent_param(params, key: str, value) -> None:
    if isinstance(params, dict):
        params[key] = value
    else:
        setattr(params, key, value)


def _format_listen_addr(ip: str) -> str:
    return f"[{ip}]:0" if ":" in ip and not ip.startswith("[") else f"{ip}:0"


def _fetch_remote_torrent_file(url: str, output_dir: Path) -> Path:
    import urllib.request

    _validate_torrent_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": f"SpeedForge/{APP_VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            final_url = resp.geturl() if hasattr(resp, "geturl") else url
            _validate_torrent_url(final_url)
            data = resp.read(20 * 1024 * 1024 + 1)
    except DownloadError:
        raise
    except Exception as exc:
        raise DownloadError(f"Failed to download .torrent metadata: {exc}") from exc
    if len(data) > 20 * 1024 * 1024:
        raise DownloadError(".torrent metadata file exceeds 20 MB limit")
    digest = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()[:12]
    meta_file = output_dir / f".speedforge_{digest}.torrent"
    meta_file.write_bytes(data)
    return meta_file


async def _fetch_remote_torrent_async(
    url: str,
    output_dir: Path,
    candidates: list[InterfaceInfo],
    *,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
    timeout_sec: float = 20.0,
) -> Path:
    if not candidates:
        return await asyncio.to_thread(_fetch_remote_torrent_file, url, output_dir)
    _validate_torrent_url(url)
    max_bytes = 20 * 1024 * 1024
    headers = {"User-Agent": f"SpeedForge/{APP_VERSION}"}
    last_err: Exception | None = None
    for iface in candidates:
        sess = create_backend_session(
            "auto",
            iface=iface,
            limit=1,
            ssl_setting=True,
            timeout_sec=timeout_sec,
            headers=headers,
            proxy=proxy,
            per_iface_dns=per_iface_dns and not proxy,
            use_doh=use_doh,
        )
        try:
            async with sess.request("GET", url, allow_redirects=True) as resp:
                resp.raise_for_status()
                final_url = getattr(resp, "url", None) or url
                _validate_torrent_url(str(final_url))
                buf = bytearray()
                async for part in resp.iter_chunked(65536):
                    buf.extend(part)
                    if len(buf) > max_bytes:
                        raise DownloadError(".torrent metadata file exceeds 20 MB limit")
                digest = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()[:12]
                meta_file = output_dir / f".speedforge_{digest}.torrent"
                meta_file.write_bytes(bytes(buf))
                return meta_file
        except DownloadError:
            raise
        except Exception as exc:
            last_err = exc
        finally:
            await sess.close()
    raise DownloadError(f"Failed to download .torrent metadata: {last_err}") from last_err


def _load_torrent_params(lt, target: str, resume_path: Path, output_dir: Path):
    is_magnet = target.lower().startswith("magnet:?")
    if resume_path.exists():
        with contextlib.suppress(Exception):
            raw_resume = resume_path.read_bytes()
            if hasattr(lt, "read_resume_data"):
                params = lt.read_resume_data(raw_resume)
                if not is_magnet:
                    _set_torrent_param(params, "ti", lt.torrent_info(target))
                _set_torrent_param(params, "save_path", str(output_dir))
                return params
            params = lt.parse_magnet_uri(target) if is_magnet else {"ti": lt.torrent_info(target)}
            _set_torrent_param(params, "resume_data", raw_resume)
            _set_torrent_param(params, "save_path", str(output_dir))
            return params
    params = lt.parse_magnet_uri(target) if is_magnet else {"ti": lt.torrent_info(target)}
    _set_torrent_param(params, "save_path", str(output_dir))
    return params


def _save_fastresume(ses, handle, resume_path: Path) -> None:
    with contextlib.suppress(Exception):
        handle.save_resume_data()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            alerts = ses.pop_alerts()
            for alert in alerts:
                if hasattr(alert, "params"):
                    import libtorrent as lt

                    data = lt.write_resume_data_buf(alert.params)
                    resume_path.write_bytes(data)
                    return
                if hasattr(alert, "resume_data"):
                    import libtorrent as lt

                    data = lt.bencode(alert.resume_data)
                    resume_path.write_bytes(data)
                    return
            time.sleep(0.05)


def is_libtorrent_available() -> bool:
    return importlib.util.find_spec("libtorrent") is not None


def is_torrent_target(target: str) -> bool:
    low = target.strip().lower()
    return low.startswith("magnet:?") or low.endswith(".torrent")


async def download_torrent(
    target: str,
    output_dir: Path,
    candidates: list[InterfaceInfo],
    *,
    progress_callback: Callable[[dict], None] | None = None,
    stop_event: asyncio.Event | None = None,
    reporter: ProgressReporter | None = None,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
) -> Path:
    """Download a .torrent file or magnet link bound across all active interface IPs."""
    rep = resolve_reporter(reporter)
    if not is_libtorrent_available():
        raise DownloadError(
            "BitTorrent / Magnet downloads require 'libtorrent' (python-libtorrent), "
            "which is not installed in this environment. Install a Windows wheel for Python 3.11 "
            "or download HTTP/HTTPS / HLS / DASH URLs directly."
        )

    import libtorrent as lt

    output_dir.mkdir(parents=True, exist_ok=True)
    iface_list = ",".join(i.ip for i in candidates)
    settings = {
        "user_agent": f"SpeedForge/{APP_VERSION}",
        "listen_interfaces": ",".join(_format_listen_addr(i.ip) for i in candidates) if candidates else "0.0.0.0:0",
        "alert_mask": getattr(lt.alert.category_t, "storage_notification", 0),
    }
    if iface_list:
        settings["outgoing_interfaces"] = iface_list

    ses = lt.session(settings)
    resume_path = _resume_file_for(output_dir, target)
    local_target = target
    if target.strip().lower().startswith(("http://", "https://")):
        local_target = str(
            await _fetch_remote_torrent_async(
                target.strip(),
                output_dir,
                candidates,
                proxy=proxy,
                per_iface_dns=per_iface_dns,
                use_doh=use_doh,
            )
        )
    try:
        params = _load_torrent_params(lt, local_target, resume_path, output_dir)
    except Exception as exc:
        raise DownloadError(f"Invalid torrent target: {exc}") from exc
    handle = ses.add_torrent(params)

    completed = False
    rep.log(f"[cyan]Starting dual-interface torrent on:[/cyan] {iface_list or 'default'}")
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                raise KeyboardInterrupt()
            st = handle.status()
            if progress_callback is not None:
                iface_map = {
                    i.name: {
                        "ip": i.ip,
                        "bytes": 0,
                        "bps": 0.0,
                        "workers": 0,
                        "available": True,
                    }
                    for i in candidates
                }
                ip_to_name = {i.ip: i.name for i in candidates}
                with contextlib.suppress(Exception):
                    for peer in handle.get_peer_info():
                        local_ep = getattr(peer, "local_endpoint", None)
                        local_ip = local_ep[0] if isinstance(local_ep, tuple) and local_ep else None
                        if local_ip in ip_to_name:
                            entry = iface_map[ip_to_name[local_ip]]
                            entry["bytes"] += int(getattr(peer, "total_download", 0) or 0)
                            entry["bps"] += float(getattr(peer, "payload_down_rate", 0.0) or 0.0)
                            entry["workers"] += 1
                progress_callback(
                    {
                        "total_size": int(st.total_wanted or 0),
                        "completed_bytes": int(st.total_wanted_done or 0),
                        "speed_bps": float(st.download_rate or 0.0),
                        "interfaces": iface_map,
                    }
                )
            if st.is_seeding or (st.total_wanted > 0 and st.total_wanted_done >= st.total_wanted):
                completed = True
                safe_unlink(resume_path)
                name = (getattr(st, "name", "") or "").strip() or "torrent_download"
                result_path = output_dir / name
                rep.log(f"[bold green]Torrent complete:[/bold green] {result_path}")
                return result_path
            await asyncio.sleep(0.5)
    finally:
        if not completed:
            _save_fastresume(ses, handle, resume_path)
        with contextlib.suppress(Exception):
            ses.pause()
        time.sleep(0.05)
