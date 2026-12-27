from __future__ import annotations

import contextlib
import time

from .adapter_stats import resolve_iface_byte_cap
from .backends import create_backend_session
from .interfaces import detect_interfaces
from .models import MirrorTarget, ProbeResult
from .probe import probe_url_on_interface
from .progress import ProgressBar, ProgressReporter, ProgressTask, resolve_reporter
from .resolver import InterfaceAwareResolver
from .scheduler import BDPScaler, DownloadCoordinator, InterfaceRuntime
from .storage import DiskWriter
from .workers import reconcile_iface_workers, resolve_iface_initial_workers


async def _try_hotplug_interfaces(
    coordinator: DownloadCoordinator,
    ifaces: list[InterfaceRuntime],
    progress: ProgressBar,
    total_task: ProgressTask,
    writer: DiskWriter,
    original_url: str,
    expected_probe: ProbeResult,
    headers: dict[str, str],
    custom_headers: dict[str, str] | None,
    ssl_setting: bool,
    timeout_sec: float,
    workers_per_iface: int,
    iface_workers: dict[str, int] | None,
    auto_scale: bool,
    max_workers_per_iface: int,
    iface_filters: list[str] | None,
    include_virtual: bool,
    include_ipv6: bool,
    per_iface_dns: bool,
    hotplug_cooldown: dict[str, float],
    extra_resolvers: list[InterfaceAwareResolver],
    verbose: bool,
    reporter: ProgressReporter | None = None,
    detect_fn=None,
    proxy: str | None = None,
    use_doh: bool = False,
    iface_caps: dict[str, int] | None = None,
    auto_failover_backend: bool = False,
) -> None:
    rep = resolve_reporter(reporter)
    now = time.monotonic()
    existing_ips = {rt.info.ip for rt in ifaces}
    _detect = detect_fn or detect_interfaces
    effective_dns = per_iface_dns and not proxy
    detected = (
        _detect(include_virtual=include_virtual, include_ipv6=True)
        if include_ipv6
        else _detect(include_virtual=include_virtual)
    )
    if iface_filters:
        fl = [f.lower() for f in iface_filters]
        detected = [
            i for i in detected
            if any(f in i.name.lower() or f == i.ip.lower() for f in fl)
        ]

    for cand in detected:
        if coordinator.is_finished():
            return
        if cand.ip in existing_ips:
            continue
        if now < hotplug_cooldown.get(cand.ip, 0.0):
            continue
        resolver: InterfaceAwareResolver | None = None
        try:
            resolver = InterfaceAwareResolver(cand, use_doh=use_doh) if effective_dns else None
            probe_res = await probe_url_on_interface(
                original_url,
                cand,
                headers,
                ssl_setting,
                timeout_sec=min(timeout_sec, 10.0),
                resolver=resolver,
                backend=expected_probe.effective_backend,
                proxy=proxy,
                per_iface_dns=effective_dns,
                use_doh=use_doh,
            )
            if (
                probe_res.total_size != expected_probe.total_size
                or not probe_res.supports_ranges
                or (
                    expected_probe.content_type != "text/html"
                    and probe_res.content_type == "text/html"
                )
                or (
                    expected_probe.etag
                    and probe_res.etag
                    and not expected_probe.etag.startswith("W/")
                    and not probe_res.etag.startswith("W/")
                    and expected_probe.etag != probe_res.etag
                )
            ):
                if resolver is not None:
                    await resolver.close()
                hotplug_cooldown[cand.ip] = now + 30.0
                continue

            if resolver is not None:
                extra_resolvers.append(resolver)
            init_w = resolve_iface_initial_workers(cand, workers_per_iface, iface_workers)
            effective_max = max(init_w, max_workers_per_iface) if auto_scale else init_w
            iface_headers = dict(headers)
            if not custom_headers or not any(k.lower() == "user-agent" for k in custom_headers):
                iface_headers["User-Agent"] = probe_res.effective_user_agent
            session = create_backend_session(
                probe_res.effective_backend,
                iface=cand,
                limit=effective_max,
                ssl_setting=ssl_setting,
                timeout_sec=timeout_sec,
                headers=iface_headers,
                resolver=resolver if probe_res.effective_backend == "aiohttp" else None,
                proxy=proxy,
                per_iface_dns=effective_dns,
                use_doh=use_doh,
            )
            if probe_res.cookies:
                session.update_cookies(probe_res.cookies)
            iface_task = progress.add_task(
                f"[green]+ {cand.short_name} ({cand.ip})", total=None
            )
            byte_cap = resolve_iface_byte_cap(cand, iface_caps) if iface_caps else None
            new_rt = InterfaceRuntime(
                idx=len(ifaces),
                info=cand,
                target_url=probe_res.final_url,
                session=session,
                task_id=iface_task,
                scaler=BDPScaler(
                    initial_workers=init_w,
                    max_workers=effective_max,
                    enabled=auto_scale,
                    scale_interval_sec=2.0,
                ),
                mirrors=[
                    MirrorTarget(
                        source_url=original_url,
                        final_url=probe_res.final_url,
                        cookies=dict(probe_res.cookies),
                    )
                ],
                byte_cap=byte_cap,
            )
            ifaces.append(new_rt)
            existing_ips.add(cand.ip)
            reconcile_iface_workers(
                iface=new_rt,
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
                manual_ips=False,
                verbose=verbose,
                reporter=rep,
                auto_failover_backend=auto_failover_backend,
                proxy=proxy,
                per_iface_dns=effective_dns,
                use_doh=use_doh,
            )
            async with coordinator.cond:
                coordinator.cond.notify_all()
            if verbose:
                rep.log(
                    f"[green]Hot-plugged new interface:[/green] {cand.name} ({cand.ip})"
                )
        except Exception:
            if resolver is not None:
                with contextlib.suppress(Exception):
                    await resolver.close()
            hotplug_cooldown[cand.ip] = now + 30.0
