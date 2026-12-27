from __future__ import annotations

import asyncio
import contextlib
import time

from .backends import (
    SENSITIVE_REQUEST_HEADERS,
    create_backend_session,
    is_backend_available,
    is_ip_literal_url,
    strip_sensitive_headers,
    url_origin,
)
from .interfaces import all_local_ips
from .models import STREAM_READ_SIZE, WRITE_BUFFER_SIZE, InterfaceInfo, MirrorTarget, ProbeResult
from .probe import parse_content_range, parse_int_header, parse_retry_after, probe_url_on_interface
from .progress import ProgressBar, ProgressReporter, ProgressTask, resolve_reporter
from .scheduler import ChunkTask, DownloadCoordinator, InterfaceRuntime, is_network_exception
from .storage import DiskWriter

_PENDING_COMMIT_TASKS: set[asyncio.Task] = set()


async def drain_pending_commits() -> None:
    """Wait for any shielded disk-write + metadata-record tasks still running."""
    while _PENDING_COMMIT_TASKS:
        pending = list(_PENDING_COMMIT_TASKS)
        await asyncio.gather(*pending, return_exceptions=True)


def resolve_iface_initial_workers(
    iface: InterfaceInfo,
    default_workers: int,
    iface_workers_map: dict[str, int] | None,
) -> int:
    if not iface_workers_map:
        return default_workers
    ip_low = iface.ip.lower()
    name_low = iface.name.lower()
    for key, val in iface_workers_map.items():
        kl = key.lower()
        if kl == ip_low or kl == name_low:
            return max(1, val)
    for key, val in iface_workers_map.items():
        if key.lower() in name_low:
            return max(1, val)
    return default_workers


async def monitor_interface_recovery(
    iface: InterfaceRuntime,
    coordinator: DownloadCoordinator,
    progress: ProgressBar,
    original_url: str,
    expected_probe: ProbeResult,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    manual_ips: bool,
    verbose: bool,
    backend: str = "auto",
    reporter: ProgressReporter | None = None,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
) -> None:
    """Periodically check if a quarantined interface has come back online."""
    rep = resolve_reporter(reporter)
    backoff = 2.0
    try:
        while not coordinator.is_finished() and not iface.permanently_blocked:
            if not manual_ips:
                local_map = all_local_ips()
                if iface.info.ip not in local_map:
                    progress.update(
                        iface.task_id,
                        description=f"[yellow]{iface.info.short_name} ({iface.info.ip}) [OFFLINE]",
                    )
                    try:
                        await asyncio.wait_for(coordinator.done_event.wait(), timeout=backoff)
                        return
                    except asyncio.TimeoutError:
                        if coordinator.stop_event.is_set():
                            return
                        backoff = min(backoff * 1.5, 15.0)
                        continue

            try:
                res = await probe_url_on_interface(
                    original_url,
                    iface.info,
                    headers,
                    ssl_setting,
                    timeout_sec=min(timeout_sec, 10.0),
                    backend=backend,
                    proxy=proxy,
                    per_iface_dns=per_iface_dns and not proxy,
                    use_doh=use_doh,
                )
                if (
                    res.total_size == expected_probe.total_size
                    and (res.supports_ranges or not expected_probe.supports_ranges)
                    and not (
                        expected_probe.content_type != "text/html"
                        and res.content_type == "text/html"
                    )
                ):
                    iface.target_url = res.final_url
                    if iface.mirrors:
                        iface.mirrors[0].final_url = res.final_url
                        iface.mirrors[0].cooldown_until = 0.0
                        iface.mirrors[0].permanently_blocked = False
                    iface.consecutive_net_errors = 0
                    iface.quarantined_until = 0.0
                    progress.update(
                        iface.task_id,
                        description=f"[cyan]{iface.info.short_name} ({iface.info.ip})",
                    )
                    if verbose:
                        rep.log(
                            f"[green]Interface recovered:[/green] {iface.info.name} ({iface.info.ip})"
                        )
                    async with coordinator.cond:
                        coordinator.cond.notify_all()
                    return
            except Exception:
                pass

            progress.update(
                iface.task_id,
                description=f"[yellow]{iface.info.short_name} ({iface.info.ip}) [RETRYING]",
            )
            try:
                await asyncio.wait_for(coordinator.done_event.wait(), timeout=backoff)
                return
            except asyncio.TimeoutError:
                if coordinator.stop_event.is_set():
                    return
                backoff = min(backoff * 1.5, 15.0)
    finally:
        iface.monitor_running = False
        iface.monitor_task = None


async def _await_pending_flush(chunk: ChunkTask) -> None:
    """Wait until any in-flight flush for chunk completes, even across repeated cancels."""
    task = chunk.pending_flush
    if task is None:
        return
    cancelled = False
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
                continue
    finally:
        if chunk.pending_flush is task:
            chunk.pending_flush = None
    if cancelled and not task.cancelled():
        raise asyncio.CancelledError()


async def _acquire_rate_tokens(
    piece_len: int,
    chunk: ChunkTask,
    iface: InterfaceRuntime,
    coordinator: DownloadCoordinator,
) -> None:
    """Acquire rate tokens in small slices when throttled so watchdog stays fresh."""
    iface_lim = iface.rate_limiter
    glob_lim = coordinator.global_rate_limiter
    if iface_lim is None and glob_lim is None:
        return
    rates = [
        r
        for r in (
            getattr(iface_lim, "rate_bps", 0) if iface_lim is not None else 0,
            getattr(glob_lim, "rate_bps", 0) if glob_lim is not None else 0,
        )
        if r > 0
    ]
    step = max(4096, min(rates) // 4) if rates else piece_len
    remaining = piece_len
    while remaining > 0:
        if coordinator.stop_event.is_set() or coordinator.done_event.is_set():
            return
        take = min(remaining, step)
        if iface_lim is not None:
            await iface_lim.acquire(
                take,
                stop_event=coordinator.stop_event,
                done_event=coordinator.done_event,
            )
        if glob_lim is not None:
            await glob_lim.acquire(
                take,
                stop_event=coordinator.stop_event,
                done_event=coordinator.done_event,
            )
        remaining -= take
        if rates:
            chunk.last_progress_time = time.monotonic()


def _spawn_flush_task(
    data: bytearray | bytes,
    write_offset: int,
    chunk: ChunkTask,
    writer: DiskWriter,
    coordinator: DownloadCoordinator,
    progress: ProgressBar,
    total_task: ProgressTask,
    iface: InterfaceRuntime,
) -> asyncio.Task:
    n = len(data)

    async def _commit_write() -> None:
        await writer.write_at(write_offset, data)
        await coordinator.record_written(chunk, write_offset, n)
        if chunk.cap_reserved > 0:
            consumed = min(n, chunk.cap_reserved)
            chunk.cap_reserved -= consumed
            iface.release_cap_bytes(consumed)
        iface.bytes_downloaded += n
        iface.update_rate(time.monotonic())
        progress.update(total_task, advance=n)
        progress.update(iface.task_id, advance=n)

    commit_task = asyncio.create_task(_commit_write())
    chunk.pending_flush = commit_task
    _PENDING_COMMIT_TASKS.add(commit_task)
    commit_task.add_done_callback(_PENDING_COMMIT_TASKS.discard)
    return commit_task


async def _flush_buffer(
    buf: bytearray,
    chunk: ChunkTask,
    writer: DiskWriter,
    coordinator: DownloadCoordinator,
    progress: ProgressBar,
    total_task: ProgressTask,
    iface: InterfaceRuntime,
) -> None:
    await _await_pending_flush(chunk)
    if not buf or getattr(writer, "fatal_error", None) is not None:
        return
    data = bytes(buf)
    buf.clear()
    write_offset = chunk.written_end
    commit_task = _spawn_flush_task(
        data,
        write_offset,
        chunk,
        writer,
        coordinator,
        progress,
        total_task,
        iface,
    )
    try:
        await asyncio.shield(commit_task)
    finally:
        if commit_task.done() and chunk.pending_flush is commit_task:
            chunk.pending_flush = None


async def _refresh_presigned_mirror(
    iface: InterfaceRuntime,
    mirror: MirrorTarget | None,
    source_url: str,
    coordinator: DownloadCoordinator,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    backend: str,
    stale_url: str | None = None,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
) -> bool:
    """Re-probe original source_url when a redirected/presigned final_url returns 401/403/410."""
    lock = iface.refresh_locks.setdefault(source_url, asyncio.Lock())
    async with lock:
        # If another concurrent worker already refreshed the URL while we waited, reuse it immediately
        current_url = mirror.final_url if mirror is not None else iface.target_url
        if stale_url is not None and current_url != stale_url:
            return True
        try:
            res = await probe_url_on_interface(
                source_url,
                iface.info,
                headers,
                ssl_setting,
                timeout_sec=min(timeout_sec, 10.0),
                backend=backend,
                proxy=proxy,
                per_iface_dns=per_iface_dns and not proxy,
                use_doh=use_doh,
            )
            if res.total_size != coordinator.total_size or not res.supports_ranges:
                return False
            if res.cookies:
                iface.session.update_cookies(res.cookies)
            if mirror is not None:
                if res.final_url == current_url:
                    return False
                mirror.final_url = res.final_url
                mirror.cookies = dict(res.cookies)
                mirror.consecutive_errors = 0
                mirror.cooldown_until = 0.0
                mirror.permanently_blocked = False
            else:
                if res.final_url == current_url:
                    return False
                iface.target_url = res.final_url
            return True
        except Exception:
            return False


async def _try_failover_backend(
    iface: InterfaceRuntime,
    *,
    headers: dict[str, str] | None,
    ssl_setting: bool,
    timeout_sec: float,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
) -> str | None:
    """Switch an interface session to the next available fallback backend (curl_cffi / h2)."""
    current = getattr(iface.session, "name", "aiohttp")
    iface.fallback_backends_tried.add(current)
    for cand in ("curl_cffi", "h2"):
        if cand in iface.fallback_backends_tried or not is_backend_available(cand):
            continue
        iface.fallback_backends_tried.add(cand)
        old_session = iface.session
        try:
            primary_origin = url_origin(iface.target_url)
            has_cross_origin_mirror = any(
                url_origin(m.final_url) != primary_origin for m in iface.mirrors
            )
            failover_headers = (
                strip_sensitive_headers(headers) if has_cross_origin_mirror else dict(headers or {})
            )
            new_session = create_backend_session(
                cand,
                iface=iface.info,
                limit=max(1, iface.scaler.max_workers),
                ssl_setting=ssl_setting,
                timeout_sec=timeout_sec,
                headers=failover_headers,
                proxy=proxy,
                per_iface_dns=per_iface_dns,
                use_doh=use_doh,
                unsafe_cookies=is_ip_literal_url(iface.target_url),
            )
            saved_cookies: dict[str, str] = {}
            for m in iface.mirrors:
                if url_origin(m.final_url) == primary_origin:
                    saved_cookies.update(m.cookies)
            if saved_cookies:
                new_session.update_cookies(saved_cookies)
            # Defer closing old_session until download shutdown so sibling workers aren't aborted mid-stream
            iface.retired_sessions.append(old_session)
            iface.session = new_session
            return cand
        except Exception:
            continue
    return None


def _record_mirror_speed(mirror: MirrorTarget | None, bytes_read: int, start_t: float) -> None:
    if mirror is None or bytes_read <= 0:
        return
    dt = max(time.monotonic() - start_t, 0.001)
    inst = bytes_read / dt
    mirror.ema_bps = inst if mirror.ema_bps <= 0.0 else (0.6 * mirror.ema_bps + 0.4 * inst)


async def _execute_chunk_attempt(
    chunk: ChunkTask,
    iface: InterfaceRuntime,
    coordinator: DownloadCoordinator,
    writer: DiskWriter,
    progress: ProgressBar,
    total_task: ProgressTask,
    all_ifaces: list[InterfaceRuntime],
    original_url: str,
    buf: bytearray,
    headers: dict[str, str] | None = None,
    ssl_setting: bool = True,
    timeout_sec: float = 25.0,
    backend: str = "auto",
    auto_failover_backend: bool = False,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
) -> tuple[bool, bool, bool, bool, str | None, float]:
    requeue = False
    front = False
    decrement_retry = False
    net_error = False
    fatal_reason: str | None = None
    backoff_sleep = 0.0

    req_start = chunk.written_end
    req_end_inclusive = chunk.end_excl - 1
    if req_start > req_end_inclusive:
        return False, False, False, False, None, 0.0

    # Enforce metered per-adapter byte cap without dropping remaining bytes
    if iface.byte_cap is not None:
        if chunk.cap_reserved <= 0:
            return True, True, False, False, None, 0.0
        if (req_end_inclusive - req_start + 1) > chunk.cap_reserved:
            req_end_inclusive = req_start + chunk.cap_reserved - 1
    elif iface.cap_reached:
        return True, True, False, False, None, 0.0

    req_headers = {"Range": f"bytes={req_start}-{req_end_inclusive}"}
    mirror = iface.pick_mirror()
    target_url = mirror.final_url if mirror is not None else iface.target_url
    if headers and url_origin(target_url) == url_origin(iface.target_url):
        for k, v in headers.items():
            if k.lower() in SENSITIVE_REQUEST_HEADERS:
                req_headers[k] = v
    has_alt_mirror = (
        mirror is not None
        and any(m is not mirror and m.is_available(time.monotonic()) for m in iface.mirrors)
    )

    req_t0 = time.monotonic()
    async with iface.session.request(
        "GET", target_url, headers=req_headers, allow_redirects=True
    ) as resp:
        if resp.status in (429, 503):
            iface.scaler.on_congestion()
            retry_after = parse_retry_after(resp.headers.get("Retry-After"))
            backoff_sleep = (
                retry_after
                if retry_after is not None
                else min(2.0 * (2 ** max(0, 3 - chunk.retries)), 20.0)
            )
            if mirror is not None:
                mirror.consecutive_errors += 1
            if mirror is not None and has_alt_mirror:
                mirror.cooldown_until = time.monotonic() + backoff_sleep
                return True, False, True, False, None, 0.0
            if auto_failover_backend and getattr(iface.session, "name", "aiohttp") in ("aiohttp", "curl_cffi"):
                switched = await _try_failover_backend(
                    iface,
                    headers=headers,
                    ssl_setting=ssl_setting,
                    timeout_sec=timeout_sec,
                    proxy=proxy,
                    per_iface_dns=per_iface_dns,
                    use_doh=use_doh,
                )
                if switched:
                    return True, True, False, False, None, 0.0
            return True, False, True, False, None, backoff_sleep

        if resp.status in (500, 502, 504):
            backoff_sleep = min(1.0 * (2 ** max(0, 3 - chunk.retries)), 15.0)
            if mirror is not None:
                mirror.consecutive_errors += 1
            if mirror is not None and has_alt_mirror:
                mirror.cooldown_until = time.monotonic() + backoff_sleep
                return True, False, True, False, None, 0.0
            return True, False, True, False, None, backoff_sleep

        if resp.status in (401, 403, 410):
            src_url = mirror.source_url if mirror is not None else original_url
            if target_url != src_url and chunk.retries > 0:
                refreshed = await _refresh_presigned_mirror(
                    iface=iface,
                    mirror=mirror,
                    source_url=src_url,
                    coordinator=coordinator,
                    headers=headers or {},
                    ssl_setting=ssl_setting,
                    timeout_sec=timeout_sec,
                    backend=backend,
                    stale_url=target_url,
                    proxy=proxy,
                    per_iface_dns=per_iface_dns,
                    use_doh=use_doh,
                )
                if refreshed:
                    return True, True, True, False, None, 0.0
            if resp.status == 410:
                return False, False, False, False, f"Server returned HTTP {resp.status} ({resp.reason})", 0.0
            if auto_failover_backend and getattr(iface.session, "name", "aiohttp") in ("aiohttp", "curl_cffi"):
                switched = await _try_failover_backend(
                    iface,
                    headers=headers,
                    ssl_setting=ssl_setting,
                    timeout_sec=timeout_sec,
                    proxy=proxy,
                    per_iface_dns=per_iface_dns,
                    use_doh=use_doh,
                )
                if switched:
                    return True, True, False, False, None, 0.0
            if mirror is not None and has_alt_mirror:
                mirror.consecutive_errors += 1
                mirror.permanently_blocked = True
                return True, True, False, False, None, 0.0
            other_healthy = any(
                other.idx != iface.idx and other.is_available() for other in all_ifaces
            )
            if other_healthy:
                iface.permanently_blocked = True
                progress.update(
                    iface.task_id,
                    description=f"[red]{iface.info.short_name} ({iface.info.ip}) [BLOCKED {resp.status}]",
                )
                return True, True, False, False, None, 0.0
            if target_url != original_url:
                if mirror is not None:
                    mirror.final_url = original_url
                iface.target_url = original_url
                return True, False, True, False, None, 0.0
            return False, False, False, False, f"Server returned HTTP {resp.status} ({resp.reason})", 0.0

        if resp.status in (404, 416):
            return False, False, False, False, f"Server returned HTTP {resp.status} ({resp.reason})", 0.0

        if resp.status == 200:
            resp.close()
            if mirror is not None:
                mirror.consecutive_errors += 1
            if mirror is not None and has_alt_mirror:
                mirror.cooldown_until = time.monotonic() + 5.0
            return True, False, True, False, None, 0.5

        if resp.status != 206:
            resp.raise_for_status()

        raw_cr = resp.headers.get("Content-Range")
        if raw_cr is not None:
            cr = parse_content_range(raw_cr)
            if (
                cr is None
                or cr.start != req_start
                or (cr.total is not None and cr.total != coordinator.total_size)
            ):
                resp.close()
                if mirror is not None:
                    mirror.consecutive_errors += 1
                return True, False, True, False, None, 0.5
        else:
            cl = parse_int_header(resp.headers.get("Content-Length"))
            if cl is not None and cl > (req_end_inclusive - req_start + 1):
                resp.close()
                if mirror is not None:
                    mirror.consecutive_errors += 1
                return True, False, True, False, None, 0.5

        iface.consecutive_net_errors = 0
        if mirror is not None:
            mirror.consecutive_errors = 0
        attempt_t0 = time.monotonic()
        iface.record_ttfb(attempt_t0 - req_t0)
        chunk.rate_window_start = attempt_t0
        chunk.rate_window_bytes = 0

        next_write_offset = req_start
        try:
            async for block in resp.iter_chunked(STREAM_READ_SIZE):
                if coordinator.stop_event.is_set() or coordinator.done_event.is_set():
                    break
                allowed = min(chunk.end_excl - chunk.reserved_end, req_end_inclusive + 1 - chunk.reserved_end)
                if allowed <= 0:
                    resp.close()
                    break
                piece = block if len(block) <= allowed else block[:allowed]
                await _acquire_rate_tokens(len(piece), chunk, iface, coordinator)
                if coordinator.stop_event.is_set() or coordinator.done_event.is_set():
                    break
                buf.extend(piece)
                chunk.reserved_end += len(piece)
                chunk.last_progress_time = time.monotonic()
                chunk.rate_window_bytes += len(piece)

                if len(buf) >= WRITE_BUFFER_SIZE:
                    await _await_pending_flush(chunk)
                    if writer.fatal_error is not None:
                        break
                    swap_buf = bytes(buf)
                    buf.clear()
                    flush_off = next_write_offset
                    next_write_offset += len(swap_buf)
                    _spawn_flush_task(
                        swap_buf,
                        flush_off,
                        chunk,
                        writer,
                        coordinator,
                        progress,
                        total_task,
                        iface,
                    )

                if chunk.reserved_end >= chunk.end_excl:
                    if len(block) > allowed:
                        resp.close()
                    break
        finally:
            await _await_pending_flush(chunk)

        _record_mirror_speed(mirror, chunk.rate_window_bytes, attempt_t0)

    if buf and writer.fatal_error is None:
        tail_buf = bytes(buf)
        buf.clear()
        _spawn_flush_task(
            tail_buf,
            next_write_offset,
            chunk,
            writer,
            coordinator,
            progress,
            total_task,
            iface,
        )
        await _await_pending_flush(chunk)

    if chunk.written_end < chunk.end_excl and not coordinator.stop_event.is_set():
        made_progress = chunk.written_end > req_start
        requeue = True
        if iface.cap_reached:
            decrement_retry = False
            backoff_sleep = 0.0
        else:
            decrement_retry = not made_progress
            if not made_progress:
                backoff_sleep = 0.5

    return requeue, front, decrement_retry, net_error, fatal_reason, backoff_sleep


async def worker_loop(
    iface: InterfaceRuntime,
    slot_id: int,
    coordinator: DownloadCoordinator,
    writer: DiskWriter,
    progress: ProgressBar,
    total_task: ProgressTask,
    all_ifaces: list[InterfaceRuntime],
    original_url: str,
    expected_probe: ProbeResult,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    manual_ips: bool,
    verbose: bool,
    reporter: ProgressReporter | None = None,
    auto_failover_backend: bool = False,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
) -> None:
    """Pull byte ranges from coordinator and stream verified bytes to disk."""
    rep = resolve_reporter(reporter)
    try:
        while not coordinator.is_finished():
            if slot_id >= iface.target_workers:
                return
            chunk = await coordinator.acquire_chunk(iface, slot_id=slot_id)
            if chunk is None:
                return

            buf = bytearray()
            requeue = False
            front = False
            decrement_retry = False
            net_error = False
            fatal_reason: str | None = None
            backoff_sleep = 0.0
            attempt_task = asyncio.create_task(
                _execute_chunk_attempt(
                    chunk=chunk,
                    iface=iface,
                    coordinator=coordinator,
                    writer=writer,
                    progress=progress,
                    total_task=total_task,
                    all_ifaces=all_ifaces,
                    original_url=original_url,
                    buf=buf,
                    headers=headers,
                    ssl_setting=ssl_setting,
                    timeout_sec=timeout_sec,
                    backend=expected_probe.effective_backend,
                    auto_failover_backend=auto_failover_backend,
                    proxy=proxy,
                    per_iface_dns=per_iface_dns,
                    use_doh=use_doh,
                )
            )
            chunk.attempt_task = attempt_task

            try:
                (
                    requeue,
                    front,
                    decrement_retry,
                    net_error,
                    fatal_reason,
                    backoff_sleep,
                ) = await attempt_task

            except asyncio.CancelledError:
                if not attempt_task.done():
                    attempt_task.cancel()
                    with contextlib.suppress(BaseException):
                        await attempt_task
                if chunk.pending_flush is not None:
                    with contextlib.suppress(BaseException):
                        await _await_pending_flush(chunk)
                if buf and writer.fatal_error is None:
                    with contextlib.suppress(BaseException):
                        await asyncio.shield(
                            _flush_buffer(
                                buf, chunk, writer, coordinator, progress, total_task, iface
                            )
                        )
                if coordinator.stop_event.is_set():
                    raise
                if chunk.written_end < chunk.end_excl:
                    requeue = True
                    front = True
                    net_error = True
                    iface.consecutive_net_errors += 1

            except OSError as exc:
                if writer.fatal_error is not None:
                    fatal_reason = f"Disk write error: {writer.fatal_error}"
                else:
                    requeue = True
                    net_error = True
                    iface.consecutive_net_errors += 1
                    backoff_sleep = min(0.5 * iface.consecutive_net_errors, 3.0)
                    if verbose:
                        rep.log(
                            f"[yellow]{iface.info.short_name} network error ({type(exc).__name__}): {exc}[/yellow]"
                        )

            except Exception as exc:
                if writer.fatal_error is not None:
                    fatal_reason = f"Disk write error: {writer.fatal_error}"
                elif is_network_exception(exc):
                    requeue = True
                    net_error = True
                    iface.consecutive_net_errors += 1
                    backoff_sleep = min(0.5 * iface.consecutive_net_errors, 3.0)
                    if verbose:
                        rep.log(
                            f"[yellow]{iface.info.short_name} transient error ({type(exc).__name__}): {exc}[/yellow]"
                        )
                else:
                    requeue = True
                    decrement_retry = True
                    backoff_sleep = 1.0
                    if verbose:
                        rep.log(
                            f"[yellow]{iface.info.short_name} HTTP error ({type(exc).__name__}): {exc}[/yellow]"
                        )

            finally:
                if chunk.pending_flush is not None:
                    with contextlib.suppress(BaseException):
                        await _await_pending_flush(chunk)
                if buf and writer.fatal_error is None:
                    with contextlib.suppress(BaseException):
                        await asyncio.shield(
                            _flush_buffer(
                                buf, chunk, writer, coordinator, progress, total_task, iface
                            )
                        )

                if net_error and iface.consecutive_net_errors >= 3:
                    if auto_failover_backend and getattr(iface.session, "name", "aiohttp") in ("aiohttp", "curl_cffi"):
                        await _try_failover_backend(
                            iface,
                            headers=headers,
                            ssl_setting=ssl_setting,
                            timeout_sec=timeout_sec,
                            proxy=proxy,
                            per_iface_dns=per_iface_dns,
                            use_doh=use_doh,
                        )
                    iface.quarantined_until = time.monotonic() + 2.0
                    if not iface.monitor_running:
                        iface.monitor_running = True
                        iface.monitor_task = asyncio.create_task(
                            monitor_interface_recovery(
                                iface=iface,
                                coordinator=coordinator,
                                progress=progress,
                                original_url=original_url,
                                expected_probe=expected_probe,
                                headers=headers,
                                ssl_setting=ssl_setting,
                                timeout_sec=timeout_sec,
                                manual_ips=manual_ips,
                                verbose=verbose,
                                backend=expected_probe.effective_backend,
                                reporter=rep,
                                proxy=proxy,
                                per_iface_dns=per_iface_dns,
                                use_doh=use_doh,
                            )
                        )

                if chunk.cap_reserved > 0:
                    iface.release_cap_bytes(chunk.cap_reserved)
                    chunk.cap_reserved = 0
                await coordinator.complete_or_requeue(
                    chunk,
                    requeue=requeue,
                    front=front,
                    decrement_retry=decrement_retry,
                    net_error=net_error,
                    fatal_reason=fatal_reason,
                )

            if backoff_sleep > 0 and not coordinator.is_finished():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(coordinator.finished_event.wait(), timeout=backoff_sleep)
    finally:
        iface.slot_tasks.pop(slot_id, None)


def reconcile_iface_workers(
    iface: InterfaceRuntime,
    coordinator: DownloadCoordinator,
    writer: DiskWriter,
    progress: ProgressBar,
    total_task: ProgressTask,
    all_ifaces: list[InterfaceRuntime],
    original_url: str,
    expected_probe: ProbeResult,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    manual_ips: bool,
    verbose: bool,
    reporter: ProgressReporter | None = None,
    auto_failover_backend: bool = False,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
) -> list[asyncio.Task]:
    """Spawn worker tasks for any active slot_id < iface.target_workers."""
    spawned: list[asyncio.Task] = []
    for slot_id in range(iface.target_workers):
        existing = iface.slot_tasks.get(slot_id)
        if existing is None or existing.done():
            t = asyncio.create_task(
                worker_loop(
                    iface=iface,
                    slot_id=slot_id,
                    coordinator=coordinator,
                    writer=writer,
                    progress=progress,
                    total_task=total_task,
                    all_ifaces=all_ifaces,
                    original_url=original_url,
                    expected_probe=expected_probe,
                    headers=headers,
                    ssl_setting=ssl_setting,
                    timeout_sec=timeout_sec,
                    manual_ips=manual_ips,
                    verbose=verbose,
                    reporter=reporter,
                    auto_failover_backend=auto_failover_backend,
                    proxy=proxy,
                    per_iface_dns=per_iface_dns,
                    use_doh=use_doh,
                )
            )
            iface.slot_tasks[slot_id] = t
            spawned.append(t)
    return spawned
