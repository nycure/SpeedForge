from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from pathlib import Path
import shutil
import signal
import threading
import time

from .adapter_stats import (
    compute_weighted_workers,
    load_adapter_stats,
    record_adapter_stats,
    resolve_iface_byte_cap,
)
from .backends import create_backend_session, is_ip_literal_url, strip_sensitive_headers, url_origin
from .hotplug import _try_hotplug_interfaces
from .interfaces import detect_interfaces
from .models import (
    META_VERSION,
    DownloadError,
    InterfaceInfo,
    MirrorTarget,
    ProbeResult,
)
from .probe import (
    preflight_probe_mirrors,
    probe_url_on_interface,
)
from .progress import ProgressBar, ProgressReporter, ProgressTask, resolve_reporter
from .rate_limit import AsyncTokenBucket, resolve_iface_rate_limit
from .resolver import InterfaceAwareResolver
from .scheduler import (
    BDPScaler,
    DownloadCoordinator,
    InterfaceRuntime,
    build_initial_chunks,
    choose_chunk_bytes,
)
from .single_stream import download_single_stream
from .storage import (
    DiskWriter,
    RangeTracker,
    compute_sha256,
    enable_windows_sparse,
    load_meta,
    resolve_output_paths,
    safe_replace,
    safe_unlink,
    save_meta_atomic,
    validate_resume,
)
from .streams import download_stream, is_stream_manifest
from .workers import (
    _execute_chunk_attempt,
    _flush_buffer,
    _refresh_presigned_mirror,
    drain_pending_commits,
    monitor_interface_recovery,
    reconcile_iface_workers,
    resolve_iface_initial_workers,
    worker_loop,
)

__all__ = [
    "_execute_chunk_attempt",
    "_flush_buffer",
    "_refresh_presigned_mirror",
    "_try_hotplug_interfaces",
    "download_file",
    "download_single_stream",
    "monitor_interface_recovery",
    "reconcile_iface_workers",
    "resolve_iface_initial_workers",
    "watchdog_loop",
    "worker_loop",
]


async def watchdog_loop(
    coordinator: DownloadCoordinator,
    writer: DiskWriter,
    meta_path: Path,
    meta_base: dict,
    ifaces: list[InterfaceRuntime],
    progress: ProgressBar,
    total_task: ProgressTask,
    original_url: str,
    expected_probe: ProbeResult,
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    manual_ips: bool,
    verbose: bool,
    offline_wait_sec: float,
    stall_timeout_sec: float = 20.0,
    hot_plug: bool = False,
    hot_plug_interval_sec: float = 3.0,
    workers_per_iface: int = 4,
    iface_workers: dict[str, int] | None = None,
    auto_scale: bool = False,
    max_workers_per_iface: int = 12,
    iface_filters: list[str] | None = None,
    include_virtual: bool = False,
    include_ipv6: bool = False,
    per_iface_dns: bool = True,
    custom_headers: dict[str, str] | None = None,
    extra_resolvers: list[InterfaceAwareResolver] | None = None,
    progress_callback: Callable[[dict], None] | None = None,
    reporter: ProgressReporter | None = None,
    proxy: str | None = None,
    use_doh: bool = False,
    iface_caps: dict[str, int] | None = None,
    auto_failover_backend: bool = False,
) -> None:
    """Checkpoints metadata, detects hot-plugged NICs, scales BDP workers, and evicts stalls."""
    all_offline_since: float | None = None
    last_checkpoint = time.monotonic()
    last_hotplug_scan = time.monotonic()
    last_loop_mono = last_checkpoint
    last_loop_wall = time.time()
    hotplug_cooldown: dict[str, float] = {}
    resolvers_list = extra_resolvers if extra_resolvers is not None else []

    while not coordinator.is_finished():
        await asyncio.sleep(0.5)
        if coordinator.is_finished():
            break

        now = time.monotonic()
        wall_now = time.time()
        # 0. Sleep/wake or prolonged OS pause recovery — reset transient stall & quarantine timers
        if (wall_now - last_loop_wall) > 10.0 or (now - last_loop_mono) > 10.0:
            all_offline_since = None
            hotplug_cooldown.clear()
            last_hotplug_scan = 0.0
            for iface in ifaces:
                if not iface.permanently_blocked and not iface.cap_reached:
                    iface.quarantined_until = 0.0
                    iface.consecutive_net_errors = 0
                iface._last_rate_time = now
            async with coordinator.cond:
                for chunk in coordinator.in_flight.values():
                    chunk.last_progress_time = now
                    chunk.rate_window_start = now
                    chunk.rate_window_bytes = 0
        last_loop_mono = now
        last_loop_wall = wall_now

        # 1. Periodic crash-safe checkpoint
        if coordinator.dirty_meta and (now - last_checkpoint >= 2.0):
            try:
                await writer.flush()
                state = dict(meta_base)
                state["completed_ranges"] = coordinator.tracker.to_list()
                save_meta_atomic(meta_path, state)
                coordinator.dirty_meta = False
                last_checkpoint = now
            except OSError as exc:
                async with coordinator.cond:
                    coordinator.mark_stopped(f"Failed saving checkpoint metadata: {exc}")
                    coordinator.cond.notify_all()
                return

        # 2. Check if all interfaces are offline/blocked/capped
        any_available = any(iface.is_available(now) for iface in ifaces)
        if not any_available:
            if all(iface.cap_reached for iface in ifaces):
                async with coordinator.cond:
                    coordinator.mark_stopped("All interfaces reached their configured --iface-cap")
                    coordinator.cond.notify_all()
                return
            if all(iface.permanently_blocked or iface.cap_reached for iface in ifaces):
                async with coordinator.cond:
                    coordinator.mark_stopped("All network interfaces were blocked (HTTP 401/403) or capped")
                    coordinator.cond.notify_all()
                return
            if all_offline_since is None:
                all_offline_since = now
            elif offline_wait_sec <= 0 or (now - all_offline_since) >= offline_wait_sec:
                async with coordinator.cond:
                    coordinator.mark_stopped(
                        f"All interfaces remained offline for {offline_wait_sec:.0f}s; "
                        "progress saved for resume"
                    )
                    coordinator.cond.notify_all()
                return
        else:
            all_offline_since = None

        # 3. Hot-plug new interface discovery (e.g. phone USB plugged in mid-download)
        if hot_plug and (now - last_hotplug_scan >= hot_plug_interval_sec):
            last_hotplug_scan = now
            await _try_hotplug_interfaces(
                coordinator=coordinator,
                ifaces=ifaces,
                progress=progress,
                total_task=total_task,
                writer=writer,
                original_url=original_url,
                expected_probe=expected_probe,
                headers=headers,
                custom_headers=custom_headers,
                ssl_setting=ssl_setting,
                timeout_sec=timeout_sec,
                workers_per_iface=workers_per_iface,
                iface_workers=iface_workers,
                auto_scale=auto_scale,
                max_workers_per_iface=max_workers_per_iface,
                iface_filters=iface_filters,
                include_virtual=include_virtual,
                include_ipv6=include_ipv6,
                per_iface_dns=per_iface_dns and not proxy,
                hotplug_cooldown=hotplug_cooldown,
                extra_resolvers=resolvers_list,
                verbose=verbose,
                reporter=reporter,
                detect_fn=detect_interfaces,
                proxy=proxy,
                use_doh=use_doh,
                iface_caps=iface_caps,
                auto_failover_backend=auto_failover_backend,
            )

        # 4. Update per-interface rates & evaluate BDP auto-scaling
        has_pending = len(coordinator.pending) > 0
        for iface in ifaces:
            iface.update_rate(now)
            coordinator._iface_bps[iface.idx] = iface.ema_bps
            coordinator._iface_ttfb[iface.idx] = iface.ttfb_ewma_sec
            if iface.is_available(now) and iface.scaler.enabled:
                prev_target = iface.target_workers
                new_target = iface.scaler.evaluate(
                    iface.bytes_downloaded, has_pending_work=has_pending, now=now
                )
                if new_target != prev_target:
                    if new_target > prev_target:
                        reconcile_iface_workers(
                            iface=iface,
                            coordinator=coordinator,
                            writer=writer,
                            progress=progress,
                            total_task=total_task,
                            all_ifaces=ifaces,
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
                            per_iface_dns=per_iface_dns and not proxy,
                            use_doh=use_doh,
                        )
                    progress.update(
                        iface.task_id,
                        description=f"[cyan]{iface.info.short_name} ({iface.info.ip}) [w={new_target}]",
                    )
                    async with coordinator.cond:
                        coordinator.cond.notify_all()

        total_bps = sum(iface.ema_bps for iface in ifaces)
        total_mbs = total_bps / (1024 * 1024)
        total_mbps = (total_bps * 8) / 1_000_000
        progress.update(
            total_task,
            description=(
                f"[bold green]TOTAL COMBINED[/bold green] "
                f"[white]{total_mbs:.1f} MB/s ({total_mbps:.0f} Mbps)[/white]"
            ),
        )
        for iface in ifaces:
            if_mbs = iface.ema_bps / (1024 * 1024)
            if_mbps = (iface.ema_bps * 8) / 1_000_000
            if iface.is_available(now):
                desc = (
                    f"[cyan]{iface.info.short_name} ({iface.info.ip}) "
                    f"[w={iface.target_workers}][/cyan] "
                    f"[bold]{if_mbs:.1f} MB/s ({if_mbps:.0f} Mbps)[/bold]"
                )
            else:
                desc = (
                    f"[yellow]{iface.info.short_name} ({iface.info.ip}) "
                    f"[retrying][/yellow] {if_mbs:.1f} MB/s"
                )
            progress.update(iface.task_id, description=desc)

        if progress_callback is not None:
            completed_b = coordinator.tracker.completed_bytes()
            iface_map = {
                iface.info.name: {
                    "ip": iface.info.ip,
                    "bytes": iface.bytes_downloaded,
                    "bps": round(iface.ema_bps, 1),
                    "workers": iface.target_workers,
                    "available": iface.is_available(now),
                }
                for iface in ifaces
            }
            with contextlib.suppress(Exception):
                progress_callback(
                    {
                        "total_size": coordinator.total_size,
                        "completed_bytes": completed_b,
                        "speed_bps": round(total_bps, 1),
                        "interfaces": iface_map,
                    }
                )

        # 4. RTT/TTFT-adaptive stall & trickle-stall detection (respect intentional rate limits)
        iface_by_idx = {iface.idx: iface for iface in ifaces}
        max_other_bps = max((iface.ema_bps for iface in ifaces), default=0.0)
        glob_lim = getattr(coordinator, "global_rate_limiter", None)
        glob_rate = getattr(glob_lim, "rate_bps", 0) if glob_lim is not None else 0
        async with coordinator.cond:
            for chunk in list(coordinator.in_flight.values()):
                if chunk.attempt_task is None or chunk.attempt_task.done():
                    continue
                owner = iface_by_idx.get(chunk.iface_idx)
                owner_lim = getattr(owner, "rate_limiter", None) if owner is not None else None
                owner_rate = getattr(owner_lim, "rate_bps", 0) if owner_lim is not None else 0
                throttled = (glob_rate > 0) or (owner_rate > 0)
                eff_stall = owner.adaptive_stall_timeout(stall_timeout_sec) if owner else stall_timeout_sec
                if throttled:
                    eff_stall = max(eff_stall, stall_timeout_sec * 1.5)
                eff_trickle = owner.adaptive_trickle_window(12.0) if owner else 12.0
                stalled_for = now - chunk.last_progress_time
                window_dt = now - chunk.rate_window_start
                trickle_stalled = (
                    (not throttled)
                    and window_dt >= eff_trickle
                    and (chunk.rate_window_bytes / window_dt) < 4096
                    and max_other_bps >= 100 * 1024
                )
                if stalled_for >= eff_stall or trickle_stalled:
                    chunk.attempt_task.cancel()


async def download_file(
    url: str,
    output: str | None,
    candidates: list[InterfaceInfo],
    *,
    workers_per_iface: int = 4,
    iface_workers: dict[str, int] | None = None,
    auto_scale: bool = False,
    max_workers_per_iface: int = 12,
    chunk_mb: int = 0,
    overwrite: bool = False,
    restart: bool = False,
    custom_headers: dict[str, str] | None = None,
    ssl_setting: bool = True,
    timeout_sec: float = 25.0,
    max_retries: int = 5,
    offline_wait_sec: float = 120.0,
    expected_sha256: str | None = None,
    allow_tail_split: bool = True,
    manual_ips: bool = False,
    hot_plug: bool | None = None,
    hot_plug_interval_sec: float = 3.0,
    per_iface_dns: bool = True,
    iface_filters: list[str] | None = None,
    include_virtual: bool = False,
    include_ipv6: bool = False,
    mirrors: list[str] | None = None,
    strict_mirrors: bool = False,
    backend: str = "auto",
    stream_quality: str = "best",
    iface_caps: dict[str, int] | None = None,
    max_speed_bps: int = 0,
    iface_limits: dict[str, int] | None = None,
    global_limiter: AsyncTokenBucket | None = None,
    proxy: str | None = None,
    use_doh: bool = False,
    external_stop_event: asyncio.Event | None = None,
    progress_callback: Callable[[dict], None] | None = None,
    quiet: bool = False,
    verbose: bool = False,
    reporter: ProgressReporter | None = None,
) -> Path:
    rep = resolve_reporter(reporter)
    headers = dict(custom_headers or {})
    headers.setdefault("Accept", "*/*")
    headers["Accept-Encoding"] = "identity"

    probe_resolver_map: dict[str, InterfaceAwareResolver] = {}
    if per_iface_dns and not proxy:
        for iface in candidates:
            probe_resolver_map[iface.ip] = InterfaceAwareResolver(iface, use_doh=use_doh)

    all_urls = [url, *(m for m in (mirrors or []) if m != url)]
    rep.log(f"[cyan]Probing URL:[/cyan] {url}")
    if len(all_urls) > 1:
        rep.log(f"[cyan]Additional mirrors:[/cyan] {len(all_urls) - 1}")
    try:
        canonical, per_iface_mirrors, probe_warnings = await preflight_probe_mirrors(
            all_urls,
            candidates,
            headers,
            ssl_setting,
            timeout_sec=min(timeout_sec, 15.0),
            resolvers=probe_resolver_map if probe_resolver_map else None,
            backend=backend,
            strict_mirrors=strict_mirrors,
            proxy=proxy,
            per_iface_dns=per_iface_dns and not proxy,
            use_doh=use_doh,
        )
    finally:
        for r in probe_resolver_map.values():
            with contextlib.suppress(Exception):
                await r.close()
    compatible = [mirror_list[0] for mirror_list in per_iface_mirrors.values()]
    resolvers: list[InterfaceAwareResolver] = []
    if not any(k.lower() == "user-agent" for k in headers):
        headers["User-Agent"] = canonical.effective_user_agent

    for bad_iface, reason in probe_warnings:
        rep.log(
            f"[yellow]Skipping interface {bad_iface.name} ({bad_iface.ip}): {reason}[/yellow]"
        )

    detected_stream = is_stream_manifest(canonical.final_url, canonical.content_type) or is_stream_manifest(url)
    if detected_stream and not mirrors:
        return await download_stream(
            url=url,
            output=output,
            candidates=[iface for iface, _ in compatible],
            stream_kind=detected_stream,
            quality=stream_quality,
            workers_per_iface=workers_per_iface,
            overwrite=overwrite,
            restart=restart,
            custom_headers=custom_headers,
            ssl_setting=ssl_setting,
            timeout_sec=timeout_sec,
            max_retries=max_retries,
            backend=backend,
            per_iface_dns=per_iface_dns,
            reporter=rep,
            external_stop_event=external_stop_event,
            progress_callback=progress_callback,
            proxy=proxy,
            use_doh=use_doh,
        )

    final_path, part_path, meta_path = resolve_output_paths(
        output, canonical.filename, overwrite=overwrite, restart=restart
    )
    if progress_callback is not None:
        progress_callback(
            {
                "total_size": canonical.total_size,
                "completed_bytes": 0,
                "speed_bps": 0.0,
                "final_path": str(final_path),
                "interfaces": {},
            }
        )
    if final_path.parent and str(final_path.parent) != ".":
        final_path.parent.mkdir(parents=True, exist_ok=True)

    if restart:
        safe_unlink(meta_path)
        safe_unlink(part_path)

    if canonical.total_size == 0:
        with open(part_path, "wb"):
            pass
        if expected_sha256:
            actual = await asyncio.to_thread(compute_sha256, part_path)
            if actual.lower() != expected_sha256.lower():
                safe_unlink(part_path)
                raise DownloadError(
                    f"SHA-256 mismatch: expected {expected_sha256}, got {actual}"
                )
        safe_replace(part_path, final_path)
        rep.log(f"[bold green]Download complete (0 bytes):[/bold green] {final_path}")
        return final_path

    stop_event = external_stop_event if external_stop_event is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    prev_sigint = signal.getsignal(signal.SIGINT)
    sigint_count = 0

    def _handle_sigint(signum, frame):
        nonlocal sigint_count
        sigint_count += 1
        if sigint_count == 1:
            loop.call_soon_threadsafe(stop_event.set)
        else:
            signal.signal(signal.SIGINT, prev_sigint)
            raise KeyboardInterrupt()

    manage_sigint = (external_stop_event is None) and (
        threading.current_thread() is threading.main_thread()
    )
    if manage_sigint:
        signal.signal(signal.SIGINT, _handle_sigint)

    start_time = time.monotonic()
    try:
        if not canonical.supports_ranges or canonical.total_size is None:
            size_label = (
                f"{canonical.total_size / (1024 * 1024):.2f} MB"
                if canonical.total_size is not None
                else "unknown size"
            )
            rep.log(f"[green]File:[/green] {final_path} ({size_label})")
            ss_limiter = (
                global_limiter
                if global_limiter is not None
                else (AsyncTokenBucket(max_speed_bps) if max_speed_bps > 0 else None)
            )
            per_iface_bytes = await download_single_stream(
                canonical,
                compatible,
                part_path,
                headers,
                ssl_setting,
                timeout_sec,
                max_retries,
                stop_event,
                reporter=rep,
                progress_callback=progress_callback,
                proxy=proxy,
                per_iface_dns=per_iface_dns and not proxy,
                use_doh=use_doh,
                rate_limiter=ss_limiter,
            )
            if expected_sha256:
                actual = await asyncio.to_thread(compute_sha256, part_path)
                if actual.lower() != expected_sha256.lower():
                    safe_unlink(part_path)
                    raise DownloadError(
                        f"SHA-256 mismatch: expected {expected_sha256}, got {actual}"
                    )
            safe_replace(part_path, final_path)
            elapsed = max(time.monotonic() - start_time, 0.001)
            total_b = sum(per_iface_bytes.values())
            rep.log(
                f"\n[bold green]Download complete:[/bold green] {final_path} "
                f"({total_b / (1024 * 1024):.2f} MB in {elapsed:.1f}s, "
                f"{(total_b * 8 / 1_000_000) / elapsed:.1f} Mbps)"
            )
            return final_path

        total_size = canonical.total_size
        existing_meta = load_meta(meta_path) if not restart else None
        can_resume = False
        tracker = RangeTracker()

        if existing_meta is not None or part_path.exists():
            can_resume, reason, loaded_tracker = validate_resume(
                existing_meta, part_path, canonical, url
            )
            if can_resume:
                tracker = loaded_tracker
                pct = (tracker.completed_bytes() / total_size) * 100.0
                rep.log(
                    f"[cyan]Resuming partial download:[/cyan] {final_path} "
                    f"({pct:.1f}% already on disk)"
                )
            else:
                if existing_meta is not None and existing_meta.get("url") != url:
                    raise DownloadError(
                        f"Cannot overwrite partial download {part_path}: {reason}. "
                        "Use --restart or a different -o filename."
                    )
                rep.log(f"[yellow]Starting fresh ({reason}).[/yellow]")
                safe_unlink(meta_path)
                safe_unlink(part_path)

        needed_bytes = total_size - tracker.completed_bytes()
        if not can_resume:
            free_bytes = shutil.disk_usage(final_path.resolve().parent).free
            if free_bytes < needed_bytes:
                raise DownloadError(
                    f"Insufficient disk space: need {needed_bytes / (1024**2):.1f} MB, "
                    f"only {free_bytes / (1024**2):.1f} MB free."
                )

            def _preallocate() -> None:
                with open(part_path, "wb") as f:
                    enable_windows_sparse(f)
                    f.truncate(total_size)

            await asyncio.to_thread(_preallocate)

        meta_base = {
            "version": META_VERSION,
            "url": url,
            "total_size": total_size,
            "etag": canonical.etag,
            "last_modified": canonical.last_modified,
            "supports_ranges": True,
        }

        if tracker.is_complete(total_size):
            if expected_sha256:
                actual = await asyncio.to_thread(compute_sha256, part_path)
                if actual.lower() != expected_sha256.lower():
                    raise DownloadError(
                        f"SHA-256 mismatch on resumed file: expected {expected_sha256}, got {actual}"
                    )
            safe_replace(part_path, final_path)
            safe_unlink(meta_path)
            rep.log(f"[bold green]Download complete:[/bold green] {final_path}")
            return final_path

        rep.log(
            f"[green]File:[/green] {final_path} ({total_size / (1024 * 1024):.2f} MB)"
        )
        rep.log("[green]Active Interfaces:[/green]")
        adapter_stats = load_adapter_stats()
        weighted_map = compute_weighted_workers(
            [iface for iface, _ in compatible],
            default_workers=workers_per_iface,
            max_workers=max_workers_per_iface,
            stats=adapter_stats,
            explicit_map=iface_workers,
        )
        init_workers_list: list[int] = []
        for iface, iface_probe in compatible:
            init_w = weighted_map.get(
                iface.ip, resolve_iface_initial_workers(iface, workers_per_iface, iface_workers)
            )
            init_workers_list.append(init_w)
            cap_b = resolve_iface_byte_cap(iface, iface_caps)
            cap_note = f" [cap {cap_b / 1_000_000:.0f} MB]" if cap_b else ""
            speed_note = f" [{iface.speed_mbps} Mbps link]" if iface.speed_mbps > 0 else ""
            scale_note = f" (workers: {init_w}{'->auto' if auto_scale else ''})"
            mirror_count = len(per_iface_mirrors.get(iface.ip, []))
            mirror_note = f" [{mirror_count} mirrors]" if mirror_count > 1 else ""
            rep.log(
                f"  * {iface.name}: [bold]{iface.ip}[/bold]{speed_note}{cap_note}{scale_note} "
                f"[{iface_probe.effective_backend}]{mirror_note}"
            )

        total_workers = sum(init_workers_list)
        chunk_bytes = choose_chunk_bytes(total_size, total_workers, chunk_mb)
        missing = tracker.missing_intervals(total_size)
        chunks = build_initial_chunks(missing, chunk_bytes, max_retries=max_retries)

        eff_global_limiter = (
            global_limiter
            if global_limiter is not None
            else (AsyncTokenBucket(max_speed_bps) if max_speed_bps > 0 else None)
        )
        coordinator = DownloadCoordinator(
            total_size=total_size,
            tracker=tracker,
            chunks=chunks,
            allow_tail_split=allow_tail_split,
            max_net_retries=max(max_retries * 4, 20),
            adaptive_chunk_bytes=(chunk_mb == 0),
            global_rate_limiter=eff_global_limiter,
        )

        async def _bridge_stop() -> None:
            await stop_event.wait()
            async with coordinator.cond:
                coordinator.mark_stopped()
                for ch in list(coordinator.in_flight.values()):
                    if ch.attempt_task is not None and not ch.attempt_task.done():
                        ch.attempt_task.cancel()
                coordinator.cond.notify_all()

        stop_bridge_task = asyncio.create_task(_bridge_stop())
        save_meta_atomic(meta_path, {**meta_base, "completed_ranges": tracker.to_list()})

        progress = rep.create_progress(disabled=quiet, spinner_name="line")

        file_handle = open(part_path, "r+b")
        writer = DiskWriter(file_handle)
        ifaces_rt: list[InterfaceRuntime] = []

        try:
            with progress:
                total_task = progress.add_task(
                    "[bold green]TOTAL COMBINED",
                    total=total_size,
                    completed=tracker.completed_bytes(),
                )

                for idx, ((iface, iface_probe), init_w) in enumerate(
                    zip(compatible, init_workers_list)
                ):
                    iface_task = progress.add_task(
                        f"[cyan]{iface.short_name} ({iface.ip})", total=None
                    )
                    effective_max = max(init_w, max_workers_per_iface) if auto_scale else init_w
                    iface_resolver = (
                        InterfaceAwareResolver(iface, use_doh=use_doh)
                        if (per_iface_dns and not proxy and iface_probe.effective_backend == "aiohttp")
                        else None
                    )
                    if iface_resolver is not None:
                        resolvers.append(iface_resolver)
                    iface_headers = dict(headers)
                    if not custom_headers or not any(
                        k.lower() == "user-agent" for k in custom_headers
                    ):
                        iface_headers["User-Agent"] = iface_probe.effective_user_agent
                    mirror_targets: list[MirrorTarget] = []
                    for _, m_probe in per_iface_mirrors.get(iface.ip, [(iface, iface_probe)]):
                        mirror_targets.append(
                            MirrorTarget(
                                source_url=m_probe.source_url or url,
                                final_url=m_probe.final_url,
                                cookies=dict(m_probe.cookies),
                            )
                        )
                    primary_origin = url_origin(iface_probe.final_url)
                    has_cross_origin_mirror = any(
                        url_origin(m.final_url) != primary_origin for m in mirror_targets
                    )
                    session_headers = (
                        strip_sensitive_headers(iface_headers)
                        if has_cross_origin_mirror
                        else iface_headers
                    )
                    allow_unsafe_cookies = any(
                        is_ip_literal_url(u)
                        for u in [url, iface_probe.final_url, *(m.final_url for m in mirror_targets)]
                    )
                    session = create_backend_session(
                        iface_probe.effective_backend,
                        iface=iface,
                        limit=effective_max,
                        ssl_setting=ssl_setting,
                        timeout_sec=timeout_sec,
                        headers=session_headers,
                        resolver=iface_resolver,
                        proxy=proxy,
                        per_iface_dns=per_iface_dns and not proxy,
                        use_doh=use_doh,
                        unsafe_cookies=allow_unsafe_cookies,
                    )
                    for m_target in mirror_targets:
                        if m_target.cookies and url_origin(m_target.final_url) == primary_origin:
                            session.update_cookies(m_target.cookies)
                    scaler = BDPScaler(
                        initial_workers=init_w,
                        max_workers=effective_max,
                        enabled=auto_scale,
                        scale_interval_sec=2.0,
                    )
                    ifaces_rt.append(
                        InterfaceRuntime(
                            idx=idx,
                            info=iface,
                            target_url=iface_probe.final_url,
                            session=session,
                            task_id=iface_task,
                            scaler=scaler,
                            mirrors=mirror_targets,
                            byte_cap=resolve_iface_byte_cap(iface, iface_caps),
                            rate_limiter=(
                                AsyncTokenBucket(lim)
                                if (lim := resolve_iface_rate_limit(iface, iface_limits))
                                else None
                            ),
                        )
                    )

                for rt in ifaces_rt:
                    reconcile_iface_workers(
                        iface=rt,
                        coordinator=coordinator,
                        writer=writer,
                        progress=progress,
                        total_task=total_task,
                        all_ifaces=ifaces_rt,
                        original_url=url,
                        expected_probe=canonical,
                        headers=headers,
                        ssl_setting=ssl_setting,
                        timeout_sec=timeout_sec,
                        manual_ips=manual_ips,
                        verbose=verbose,
                        reporter=rep,
                        auto_failover_backend=(backend == "auto"),
                        proxy=proxy,
                        per_iface_dns=per_iface_dns and not proxy,
                        use_doh=use_doh,
                    )

                enable_hot_plug = (not manual_ips) if hot_plug is None else hot_plug
                watchdog_task = asyncio.create_task(
                    watchdog_loop(
                        coordinator=coordinator,
                        writer=writer,
                        meta_path=meta_path,
                        meta_base=meta_base,
                        ifaces=ifaces_rt,
                        progress=progress,
                        total_task=total_task,
                        original_url=url,
                        expected_probe=canonical,
                        headers=headers,
                        ssl_setting=ssl_setting,
                        timeout_sec=timeout_sec,
                        manual_ips=manual_ips,
                        verbose=verbose,
                        offline_wait_sec=offline_wait_sec,
                        stall_timeout_sec=max(timeout_sec * 0.8, 10.0),
                        hot_plug=enable_hot_plug,
                        hot_plug_interval_sec=hot_plug_interval_sec,
                        workers_per_iface=workers_per_iface,
                        iface_workers=iface_workers,
                        auto_scale=auto_scale,
                        max_workers_per_iface=max_workers_per_iface,
                        iface_filters=iface_filters,
                        include_virtual=include_virtual,
                        include_ipv6=include_ipv6,
                        per_iface_dns=per_iface_dns and not proxy,
                        custom_headers=custom_headers,
                        extra_resolvers=resolvers,
                        progress_callback=progress_callback,
                        reporter=rep,
                        proxy=proxy,
                        use_doh=use_doh,
                        iface_caps=iface_caps,
                        auto_failover_backend=(backend == "auto"),
                    )
                )

                # Wait until coordinator completes, stops, or encounters a fatal error
                await coordinator.finished_event.wait()
                for rt in ifaces_rt:
                    if rt.monitor_task is not None and not rt.monitor_task.done():
                        rt.monitor_task.cancel()
                if watchdog_task is not None and not watchdog_task.done():
                    watchdog_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await watchdog_task

                # Cancel any sleeping/blocked worker slots once finished_event has fired
                for rt in ifaces_rt:
                    for t in list(rt.slot_tasks.values()):
                        if not t.done():
                            t.cancel()
                while True:
                    active_tasks = [
                        t
                        for rt in ifaces_rt
                        for t in list(rt.slot_tasks.values())
                        if not t.done()
                    ]
                    if not active_tasks:
                        break
                    await asyncio.gather(*active_tasks, return_exceptions=True)

                async with coordinator.cond:
                    coordinator.mark_done()
                    coordinator.cond.notify_all()
        finally:
            stop_bridge_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_bridge_task

            bg_tasks: list[asyncio.Task] = []
            if "watchdog_task" in locals() and watchdog_task is not None and not watchdog_task.done():
                watchdog_task.cancel()
                bg_tasks.append(watchdog_task)
            for rt in ifaces_rt:
                if rt.monitor_task is not None and not rt.monitor_task.done():
                    rt.monitor_task.cancel()
                    bg_tasks.append(rt.monitor_task)
                for t in list(rt.slot_tasks.values()):
                    if not t.done():
                        t.cancel()
                        bg_tasks.append(t)
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)

            with contextlib.suppress(BaseException):
                await drain_pending_commits()
            with contextlib.suppress(BaseException):
                await writer.flush()
            writer.close()
            file_handle.close()

            for rt in ifaces_rt:
                for old_sess in rt.retired_sessions:
                    with contextlib.suppress(Exception):
                        await old_sess.close()
                rt.retired_sessions.clear()
                await rt.session.close()
            for r in resolvers:
                with contextlib.suppress(Exception):
                    await r.close()

            if not tracker.is_complete(total_size):
                with contextlib.suppress(OSError):
                    save_meta_atomic(
                        meta_path, {**meta_base, "completed_ranges": tracker.to_list()}
                    )

        if stop_event.is_set() and coordinator.fatal_error is None and not tracker.is_complete(total_size):
            pct = (tracker.completed_bytes() / total_size) * 100.0
            rep.log(
                f"\n[yellow]Download paused at {pct:.1f}%.[/yellow] "
                f"Run the same command again to resume."
            )
            raise KeyboardInterrupt()

        if coordinator.fatal_error:
            raise DownloadError(coordinator.fatal_error)

        if not tracker.is_complete(total_size):
            missing_left = tracker.missing_intervals(total_size)
            raise DownloadError(
                f"Integrity check failed: {len(missing_left)} byte gap(s) remain in {part_path}"
            )

        if expected_sha256:
            rep.log("[cyan]Verifying SHA-256 checksum...[/cyan]")
            actual_hash = await asyncio.to_thread(compute_sha256, part_path)
            if actual_hash.lower() != expected_sha256.lower():
                raise DownloadError(
                    f"SHA-256 mismatch: expected {expected_sha256}, got {actual_hash}. "
                    f"Partial file kept at {part_path}"
                )

        safe_replace(part_path, final_path)
        safe_unlink(meta_path)

        if progress_callback is not None:
            with contextlib.suppress(Exception):
                progress_callback(
                    {
                        "total_size": total_size,
                        "completed_bytes": total_size,
                        "speed_bps": 0.0,
                        "interfaces": {
                            rt.info.name: {
                                "ip": rt.info.ip,
                                "bytes": rt.bytes_downloaded,
                                "bps": 0.0,
                                "workers": rt.target_workers,
                                "available": rt.is_available(),
                            }
                            for rt in ifaces_rt
                        },
                        "final_path": str(final_path),
                    }
                )

        elapsed = max(time.monotonic() - start_time, 0.001)
        session_bytes = sum(rt.bytes_downloaded for rt in ifaces_rt)
        avg_mbps = (session_bytes * 8 / 1_000_000) / elapsed
        if session_bytes > 0:
            obs = {
                rt.info.name: {
                    "avg_bps": rt.bytes_downloaded / elapsed,
                    "avg_ttfb_sec": rt.ttfb_ewma_sec,
                }
                for rt in ifaces_rt
                if rt.bytes_downloaded > 0
            }
            record_adapter_stats(obs)
        rep.log(
            f"\n[bold green]Download complete:[/bold green] {final_path} "
            f"({total_size / (1024 * 1024):.2f} MB | {elapsed:.1f}s | avg {avg_mbps:.1f} Mbps)"
        )
        if session_bytes > 0:
            rep.log("[green]Traffic split across interfaces:[/green]")
            for rt in ifaces_rt:
                share = (rt.bytes_downloaded / session_bytes) * 100.0
                mb = rt.bytes_downloaded / (1024 * 1024)
                avg_if_mbs = mb / elapsed
                avg_if_mbps = (rt.bytes_downloaded * 8 / 1_000_000) / elapsed
                rep.log(
                    f"  * {rt.info.name} ({rt.info.ip}): {mb:.2f} MB ({share:.1f}%) "
                    f"— avg {avg_if_mbs:.1f} MB/s ({avg_if_mbps:.0f} Mbps)"
                )
        return final_path

    finally:
        if manage_sigint:
            signal.signal(signal.SIGINT, prev_sigint)
