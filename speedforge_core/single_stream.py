from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from pathlib import Path
import time

from .backends import BackendNetworkError, create_backend_session
from .resolver import InterfaceAwareResolver
from .models import DEFAULT_USER_AGENT, STREAM_READ_SIZE, DownloadError, InterfaceInfo, ProbeResult
from .progress import ProgressReporter, resolve_reporter
from .storage import safe_unlink


async def download_single_stream(
    probe: ProbeResult,
    compatible: list[tuple[InterfaceInfo, ProbeResult]],
    part_path: Path,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    max_retries: int,
    stop_event: asyncio.Event,
    reporter: ProgressReporter | None = None,
    progress_callback: Callable[[dict], None] | None = None,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
    rate_limiter: object | None = None,
) -> dict[str, int]:
    """Fallback single-stream download with interface failover and EMA speed smoothing."""
    rep = resolve_reporter(reporter)
    rep.log(
        "[yellow]Server does not support byte-range downloads; "
        "using single-connection failover stream.[/yellow]"
    )
    req_headers = dict(headers)
    req_headers.setdefault("User-Agent", probe.effective_user_agent or DEFAULT_USER_AGENT)
    req_headers.setdefault("Accept", "*/*")
    req_headers["Accept-Encoding"] = "identity"

    progress = rep.create_progress(spinner_name="")
    per_iface_bytes: dict[str, int] = {iface.name: 0 for iface, _ in compatible}
    last_error = "unknown error"

    with progress:
        task_id = progress.add_task("[bold green]STREAM", total=probe.total_size)

        for attempt in range(max_retries + 1):
            if stop_event.is_set():
                raise KeyboardInterrupt()

            iface, iface_probe = compatible[attempt % len(compatible)]
            bytes_written = 0
            attempt_t0 = time.monotonic()
            last_cb = 0.0
            last_rate_t = attempt_t0
            last_rate_bytes = 0
            ema_bps = 0.0
            progress.update(
                task_id,
                completed=0,
                description=f"[cyan]{iface.short_name} ({iface.ip})",
            )

            resolver: InterfaceAwareResolver | None = None
            if per_iface_dns and not proxy and iface_probe.effective_backend == "aiohttp":
                resolver = InterfaceAwareResolver(iface, use_doh=use_doh)
            session = create_backend_session(
                iface_probe.effective_backend,
                iface=iface,
                limit=1,
                ssl_setting=ssl_setting,
                timeout_sec=timeout_sec,
                headers=req_headers,
                resolver=resolver,
                connect_timeout=15.0,
                proxy=proxy,
                per_iface_dns=per_iface_dns and not proxy,
                use_doh=use_doh,
            )
            if iface_probe.cookies:
                session.update_cookies(iface_probe.cookies)
            try:
                async with session.request(
                    "GET", iface_probe.final_url, allow_redirects=True
                ) as resp:
                    resp.raise_for_status()
                    with open(part_path, "wb") as f:
                        async for block in resp.iter_chunked(STREAM_READ_SIZE):
                            if stop_event.is_set():
                                raise KeyboardInterrupt()
                            if rate_limiter is not None:
                                await rate_limiter.acquire(len(block), stop_event=stop_event)
                                if stop_event.is_set():
                                    raise KeyboardInterrupt()
                            f.write(block)
                            n = len(block)
                            bytes_written += n
                            per_iface_bytes[iface.name] += n
                            progress.update(task_id, advance=n)
                            now_t = time.monotonic()
                            rate_dt = now_t - last_rate_t
                            if rate_dt >= 0.5:
                                inst_bps = (bytes_written - last_rate_bytes) / rate_dt
                                ema_bps = inst_bps if ema_bps == 0.0 else (0.6 * ema_bps + 0.4 * inst_bps)
                                last_rate_t = now_t
                                last_rate_bytes = bytes_written
                                mbs = ema_bps / 1_000_000
                                mbps = (ema_bps * 8) / 1_000_000
                                progress.update(
                                    task_id,
                                    description=f"[cyan]{iface.short_name} ({iface.ip})[/cyan] [bold]{mbs:.1f} MB/s ({mbps:.1f} Mbps)[/bold]",
                                )
                            if progress_callback is not None and (now_t - last_cb) >= 0.25:
                                last_cb = now_t
                                display_bps = (
                                    ema_bps
                                    if ema_bps > 0.0
                                    else (bytes_written / max(now_t - attempt_t0, 0.001))
                                )
                                with contextlib.suppress(Exception):
                                    progress_callback(
                                        {
                                            "total_size": probe.total_size,
                                            "completed_bytes": bytes_written,
                                            "speed_bps": round(display_bps, 1),
                                            "interfaces": {
                                                iface.name: {
                                                    "ip": iface.ip,
                                                    "bytes": per_iface_bytes[iface.name],
                                                    "bps": round(display_bps, 1),
                                                    "workers": 1,
                                                    "available": True,
                                                }
                                            },
                                        }
                                    )
                        f.flush()

                if probe.total_size is not None and bytes_written != probe.total_size:
                    raise BackendNetworkError(
                        f"Expected {probe.total_size} bytes, received {bytes_written}"
                    )
                if progress_callback is not None:
                    final_bps = (
                        ema_bps
                        if ema_bps > 0.0
                        else (bytes_written / max(time.monotonic() - attempt_t0, 0.001))
                    )
                    with contextlib.suppress(Exception):
                        progress_callback(
                            {
                                "total_size": probe.total_size or bytes_written,
                                "completed_bytes": bytes_written,
                                "speed_bps": round(final_bps, 1),
                                "interfaces": {
                                    iface.name: {
                                        "ip": iface.ip,
                                        "bytes": per_iface_bytes[iface.name],
                                        "bps": round(final_bps, 1),
                                        "workers": 1,
                                        "available": True,
                                    }
                                },
                            }
                        )
                return per_iface_bytes

            except KeyboardInterrupt:
                safe_unlink(part_path)
                raise
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                # Roll back failed attempt bytes so restart from 0 does not double-count
                per_iface_bytes[iface.name] = max(0, per_iface_bytes[iface.name] - bytes_written)
                safe_unlink(part_path)
                if attempt < max_retries:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=min(1.0 * (attempt + 1), 5.0))
                    if stop_event.is_set():
                        raise KeyboardInterrupt()
            finally:
                await session.close()
                if resolver is not None:
                    with contextlib.suppress(Exception):
                        await resolver.close()

    raise DownloadError(f"Single-stream download failed after retries: {last_error}")
