from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
from pathlib import Path
import sys
import urllib.error
from urllib.parse import urlparse
import urllib.request

from rich.table import Table

from speedforge_bridge.native_host import (
    install_native_host,
    read_server_state,
    run_native_host_loop,
    uninstall_native_host,
)
from speedforge_bridge.server import (
    DEFAULT_SERVER_PORT,
    DownloadQueueServer,
    load_or_create_server_token,
    run_queue_server,
)
from speedforge_core.adapter_stats import parse_iface_caps
from speedforge_core.rate_limit import parse_iface_limits, parse_rate_limit
from speedforge_core.batch import parse_batch_file, run_batch_downloads
from speedforge_core.benchmark import DEFAULT_BENCHMARK_URL, run_bonding_benchmark
from speedforge_core.engine import download_file
from speedforge_core.extractors import resolve_media_url
from speedforge_core.interfaces import detect_interfaces, resolve_requested_interfaces
from speedforge_core.models import APP_NAME, APP_VERSION, DownloadError
from speedforge_core.post_actions import run_post_actions
from speedforge_core.settings import DEFAULT_STATE_DIR
from speedforge_core.streams import download_stream, is_stream_manifest
from speedforge_core.time_schedule import (
    format_next_transition,
    is_within_schedule,
    parse_time_window,
    seconds_until_window_change,
)
from speedforge_core.torrents import download_torrent, is_torrent_target
from speedforge_core.updater import (
    check_for_updates,
    download_and_verify_update,
    launch_installer,
    resolve_update_sha256,
)

from .reporter import RichProgressReporter, console


def parse_headers(header_list: list[str] | None) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in header_list or []:
        if ":" not in item:
            raise DownloadError(f"Invalid --header {item!r}; expected 'Name: Value'")
        k, v = item.split(":", 1)
        parsed[k.strip()] = v.strip()
    return parsed


def parse_iface_workers(specs: list[str] | None) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for spec in specs or []:
        if "=" not in spec:
            raise DownloadError(
                f"Invalid --iface-workers {spec!r}; expected 'InterfaceName=Count'"
            )
        name, raw_count = spec.rsplit("=", 1)
        try:
            count = int(raw_count.strip())
        except ValueError as exc:
            raise DownloadError(f"Invalid worker count in --iface-workers {spec!r}") from exc
        if count <= 0:
            raise DownloadError(f"Worker count must be > 0 in --iface-workers {spec!r}")
        mapping[name.strip()] = count
    return mapping


def print_interfaces_table(include_virtual: bool, include_ipv6: bool = False) -> None:
    ifaces = (
        detect_interfaces(include_virtual=include_virtual, include_ipv6=True)
        if include_ipv6
        else detect_interfaces(include_virtual=include_virtual)
    )
    if not ifaces:
        label = "IPv4/IPv6" if include_ipv6 else "IPv4"
        console.print(f"[yellow]No active non-virtual {label} interfaces detected.[/yellow]")
        return
    table = Table(title="Active Network Interfaces")
    table.add_column("Adapter Name", style="cyan")
    table.add_column("IP Address" if include_ipv6 else "IPv4 Address", style="bold green")
    table.add_column("Link Speed", justify="right")
    table.add_column("Win IfIndex", justify="right")
    table.add_column("DNS Servers")
    for iface in ifaces:
        speed = f"{iface.speed_mbps} Mbps" if iface.speed_mbps > 0 else "unknown"
        idx_str = str(iface.if_index) if iface.if_index is not None else "-"
        dns_str = ", ".join(iface.dns_servers) if iface.dns_servers else "-"
        table.add_row(iface.name, iface.ip, speed, idx_str, dns_str)
    console.print(table)


def positive_int(value: str) -> int:
    ival = int(value)
    if ival <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return ival


def non_negative_int(value: str) -> int:
    ival = int(value)
    if ival < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return ival


def validate_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise DownloadError(f"Invalid URL {url!r}: expected http:// or https:// URL")
    return url.strip()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=f"{APP_NAME} — Multi-interface CLI & GUI Download Combiner (Wi-Fi + 5G USB Tethering)"
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{APP_NAME} {APP_VERSION}",
    )
    parser.add_argument("url", nargs="?", help="Direct download URL (http/https), magnet:?, or .torrent")
    parser.add_argument("-o", "--output", help="Output file path or directory")
    parser.add_argument(
        "-w",
        "--workers",
        type=positive_int,
        default=4,
        help="Initial concurrent workers per network interface (default: 4)",
    )
    parser.add_argument(
        "--iface-workers",
        nargs="+",
        help="Per-interface initial workers, e.g. --iface-workers 'Ethernet 2=8' 'Wi-Fi=4'",
    )
    parser.add_argument(
        "--iface-cap",
        nargs="+",
        help="Metered per-interface byte budget, e.g. --iface-cap 'Ethernet 2=2GB' 'Wi-Fi=500MB'",
    )
    parser.add_argument(
        "--max-speed",
        default="0",
        help="Global speed limit, e.g. '5MB/s', '20Mbps', or '0' for unlimited (default: 0)",
    )
    parser.add_argument(
        "--iface-limit",
        nargs="+",
        help="Per-interface speed limit, e.g. --iface-limit 'Ethernet 2=5MB/s' 'Wi-Fi=10Mbps'",
    )
    parser.add_argument(
        "--no-auto-scale",
        action="store_true",
        help="Disable BDP worker auto-scaling",
    )
    parser.add_argument(
        "--max-workers",
        type=positive_int,
        default=12,
        help="Max concurrent workers per interface when auto-scaling (default: 12)",
    )
    parser.add_argument(
        "-c",
        "--chunk-mb",
        type=non_negative_int,
        default=0,
        help="Chunk size in MB (default: 0 = auto)",
    )
    parser.add_argument(
        "--ips",
        nargs="+",
        help="Manually specify local IPv4/IPv6 addresses instead of auto-detecting",
    )
    parser.add_argument(
        "-i",
        "--interfaces",
        nargs="+",
        help="Filter detected interfaces by adapter name or IP",
    )
    parser.add_argument(
        "-l",
        "--list-interfaces",
        action="store_true",
        help="List active detected network interfaces and exit",
    )
    parser.add_argument(
        "--include-virtual",
        action="store_true",
        help="Include virtual/VPN adapters during auto-detection",
    )
    parser.add_argument(
        "--ipv6",
        action="store_true",
        help="Include IPv6-only cellular/tethering adapters alongside IPv4",
    )
    parser.add_argument(
        "-f",
        "--overwrite",
        action="store_true",
        help="Overwrite target file if it already exists",
    )
    parser.add_argument(
        "--restart",
        action="store_true",
        help="Discard any existing .part/.meta.json and start fresh",
    )
    parser.add_argument(
        "-H",
        "--header",
        action="append",
        help="Custom HTTP header (repeatable), e.g. -H 'Cookie: a=b'",
    )
    parser.add_argument("-A", "--user-agent", help="Custom User-Agent header")
    parser.add_argument(
        "--timeout",
        type=float,
        default=25.0,
        help="Socket read timeout in seconds (default: 25)",
    )
    parser.add_argument(
        "--max-retries",
        type=non_negative_int,
        default=5,
        help="Max retries per chunk on server/HTTP errors (default: 5)",
    )
    parser.add_argument(
        "--offline-wait",
        type=float,
        default=120.0,
        help="Seconds to wait if all interfaces drop offline before saving & exiting (default: 120)",
    )
    parser.add_argument("--sha256", help="Verify downloaded file against expected SHA-256 hex digest")
    parser.add_argument(
        "-k",
        "--insecure",
        action="store_true",
        help="Disable TLS certificate verification",
    )
    parser.add_argument(
        "--no-tail-split",
        action="store_true",
        help="Disable dynamic tail-chunk splitting",
    )
    parser.add_argument(
        "--no-hot-plug",
        action="store_true",
        help="Disable polling for newly connected adapters mid-download",
    )
    parser.add_argument(
        "--no-per-iface-dns",
        action="store_true",
        help="Use default OS DNS instead of per-adapter DNS queries",
    )
    parser.add_argument(
        "--doh",
        action="store_true",
        help="Enable opt-in DNS-over-HTTPS (1.1.1.1) fallback when adapter UDP DNS fails",
    )
    parser.add_argument(
        "--proxy",
        help="Optional HTTP/HTTPS/SOCKS5 proxy URL (disables direct interface pinning)",
    )
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help="Measure each adapter solo vs combined bonding throughput and exit",
    )
    parser.add_argument(
        "--benchmark-url",
        default=DEFAULT_BENCHMARK_URL,
        help=f"Custom range-capable URL for --benchmark (default: {DEFAULT_BENCHMARK_URL})",
    )
    parser.add_argument(
        "--mirror",
        nargs="+",
        help="Additional mirror URL(s) for the same file to bond across servers",
    )
    parser.add_argument(
        "--strict-mirrors",
        action="store_true",
        help="Require mirrors to also match strong ETag (default checks total size)",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "aiohttp", "h2", "curl_cffi"),
        default="auto",
        help="HTTP transport backend: auto, aiohttp (H1), h2 (HTTP/2), or curl_cffi (Chrome TLS)",
    )
    parser.add_argument(
        "--input-file",
        help="Batch download file with one URL per line (optional '| output_name')",
    )
    parser.add_argument(
        "--max-jobs",
        type=positive_int,
        default=1,
        help="Max concurrent jobs when using --input-file (default: 1)",
    )
    parser.add_argument(
        "--stream",
        choices=("auto", "hls", "dash"),
        default="auto",
        help="Stream manifest mode for .m3u8 / .mpd playlists (default: auto)",
    )
    parser.add_argument(
        "--quality",
        default="best",
        help="Preferred video quality for HLS/DASH streams (e.g. best, worst, 1080p, 720p)",
    )
    parser.add_argument(
        "--extract",
        action="store_true",
        help="Safely extract .zip/.tar.* archives after download",
    )
    parser.add_argument(
        "--extract-dir",
        help="Destination folder for --extract (default: alongside archive)",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="Show a Windows desktop notification when finished",
    )
    parser.add_argument(
        "--power-action",
        choices=("none", "sleep", "shutdown"),
        default="none",
        help="System power action after successful completion (default: none)",
    )
    parser.add_argument(
        "--server",
        "--daemon",
        action="store_true",
        dest="server",
        help="Start local authenticated HTTP/SSE queue daemon for browser extensions",
    )
    parser.add_argument(
        "--port",
        type=positive_int,
        default=DEFAULT_SERVER_PORT,
        help=f"Port for --server daemon (default: {DEFAULT_SERVER_PORT})",
    )
    parser.add_argument(
        "--download-dir",
        help="Default output directory for --server / --tray jobs (default: ~/Downloads)",
    )
    parser.add_argument(
        "--tray",
        "--gui",
        action="store_true",
        dest="tray",
        help="Launch Windows System Tray app, floating drop widget & Web Dashboard GUI",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="Open local Web Dashboard automatically when launching --tray",
    )
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Start Desktop GUI / Tray minimized in the Windows system tray",
    )
    parser.add_argument(
        "--schedule",
        help="Only download during daily 24h window 'HH:MM-HH:MM' (e.g. '01:00-07:00')",
    )
    parser.add_argument(
        "--native-host",
        action="store_true",
        help="Run Chrome/Edge Native Messaging stdio host",
    )
    parser.add_argument(
        "--install-native-host",
        action="store_true",
        help="Install Native Messaging host manifests & HKCU registry entries for Chrome/Edge",
    )
    parser.add_argument(
        "--uninstall-native-host",
        action="store_true",
        help="Remove Native Messaging host manifests & HKCU registry entries",
    )
    parser.add_argument(
        "--extension-id",
        nargs="+",
        help="Allowed browser extension ID(s) when using --install-native-host",
    )
    parser.add_argument(
        "--owner",
        choices=("full", "companion"),
        help="Ownership tag for Native Messaging registration coexistence",
    )
    parser.add_argument(
        "--extract-media",
        action="store_true",
        help="Resolve media page URLs (YouTube, Vimeo, etc.) via yt-dlp before downloading",
    )
    parser.add_argument(
        "--torrent",
        action="store_true",
        help="Treat target as a .torrent file or magnet:? URI (requires libtorrent)",
    )
    parser.add_argument(
        "--check-update",
        action="store_true",
        help="Check GitHub Releases for a newer SpeedForge release",
    )
    parser.add_argument(
        "--self-update",
        action="store_true",
        help="Download latest verified installer via SpeedForge and launch setup",
    )
    parser.add_argument(
        "--no-launch",
        action="store_true",
        help="Used with --self-update: download and verify installer without launching it",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose diagnostics")
    return parser


def _ensure_stdio_handles() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def try_focus_running_instance(
    *,
    port: int = DEFAULT_SERVER_PORT,
    state_dir: Path = DEFAULT_STATE_DIR,
) -> bool:
    """Signal an already-running SpeedForge daemon/GUI to bring its window to foreground."""
    state = read_server_state(state_dir) or {}
    target_port = int(state.get("port") or port)
    token = load_or_create_server_token(state_dir)
    req = urllib.request.Request(
        f"http://127.0.0.1:{target_port}/api/show-window",
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=0.8) as resp:
            if resp.status != 200:
                return False
            raw = resp.read().decode("utf-8", errors="replace")
            if raw.strip():
                with contextlib.suppress(json.JSONDecodeError, ValueError):
                    data = json.loads(raw)
                    if isinstance(data, dict) and data.get("shown") is False:
                        return False
            return True
    except (OSError, urllib.error.URLError, ValueError):
        return False


def _strip_protocol_args(argv: list[str]) -> tuple[list[str], bool]:
    """Strip any `speedforge://...` URI arguments so Windows protocol activation
    never breaks argparse or passes untrusted query parameters into downloads."""
    cleaned: list[str] = []
    protocol_invoked = False
    for arg in argv:
        if isinstance(arg, str) and arg.strip().lower().startswith("speedforge:"):
            protocol_invoked = True
            continue
        cleaned.append(arg)
    return cleaned, protocol_invoked


def gui_main() -> int:
    """Entry point for SpeedForgeGUI.exe (noconsole GUI launcher)."""
    _ensure_stdio_handles()
    extra, _ = _strip_protocol_args(sys.argv[1:])
    if "--tray" not in extra and "--help" not in extra and "--version" not in extra:
        sys.argv = [sys.argv[0], "--tray", *extra]
    else:
        sys.argv = [sys.argv[0], *extra]
    return main()


async def _wait_for_schedule_window(spec: str) -> None:
    win = parse_time_window(spec)
    if win.contains():
        return
    nxt = format_next_transition(win.raw)
    console.print(
        f"[yellow]Outside schedule window ({win.raw}). Waiting until {nxt} to start...[/yellow]"
    )
    while not win.contains():
        wait_sec = min(max(1.0, win.seconds_until_change()), 30.0)
        await asyncio.sleep(wait_sec)


def main() -> int:
    # Chrome/Edge pass extension origin and --parent-window=... to native messaging hosts
    if "--native-host" in sys.argv[1:]:
        return run_native_host_loop()

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    parser = build_parser()
    if len(sys.argv) <= 1:
        args = parser.parse_args(["--tray"])
    else:
        args = parser.parse_args()

    if args.native_host:
        return run_native_host_loop()

    if args.install_native_host:
        written = install_native_host(extension_ids=args.extension_id, owner=args.owner)
        console.print("[bold green]Native Messaging host installed for Chrome & Edge:[/bold green]")
        for key, path in written.items():
            console.print(f"  • {key}: {path}")
        return 0

    if args.uninstall_native_host:
        uninstall_native_host(owner=args.owner)
        console.print("[yellow]Native Messaging host registration removed.[/yellow]")
        return 0

    if args.check_update or args.self_update:
        try:
            info = asyncio.run(check_for_updates(current_version=APP_VERSION))
            console.print(f"[cyan]Installed:[/cyan] v{info.current_version}")
            console.print(f"[cyan]Latest:[/cyan]    v{info.latest_version}")
            if not info.update_available:
                console.print("[green]SpeedForge is up to date.[/green]")
                return 0
            console.print(f"[bold green]Update available![/bold green] {info.release_url}")
            if info.asset_url:
                console.print(f"Installer: {info.asset_url}")
            if args.self_update:
                dl_dir = Path(args.download_dir).resolve() if args.download_dir else (Path.home() / "Downloads").resolve()
                ifaces = resolve_requested_interfaces(
                    args.ips,
                    args.interfaces,
                    include_virtual=args.include_virtual,
                    include_ipv6=args.ipv6,
                )
                if not ifaces:
                    raise DownloadError("No active network interfaces found for update download.")
                reporter = RichProgressReporter(console)
                from speedforge_core.updater import get_private_update_dir

                expected_sha = asyncio.run(resolve_update_sha256(info))
                dl_path = asyncio.run(
                    download_and_verify_update(
                        info,
                        get_private_update_dir(),
                        ifaces,
                        expected_sha256=expected_sha,
                        reporter=reporter,
                    )
                )
                console.print(f"[bold green]Verified update saved:[/bold green] {dl_path}")
                if not args.no_launch:
                    launch_installer(dl_path, expected_sha256=expected_sha)
            return 0
        except DownloadError as exc:
            console.print(f"[red]Update check failed:[/red] {exc}")
            return 1

    if args.schedule:
        try:
            args.schedule = parse_time_window(args.schedule).raw
        except DownloadError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            return 1

    if args.list_interfaces:
        print_interfaces_table(
            include_virtual=args.include_virtual, include_ipv6=args.ipv6
        )
        return 0

    if args.benchmark:
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        try:
            interfaces = resolve_requested_interfaces(
                args.ips,
                args.interfaces,
                include_virtual=args.include_virtual,
                include_ipv6=args.ipv6,
            )
            if not interfaces:
                console.print("[red]Error:[/red] No active network interfaces found for benchmark.")
                return 1
            console.print(f"[cyan]Running bonding benchmark against:[/cyan] {args.benchmark_url}")
            result = asyncio.run(
                run_bonding_benchmark(
                    interfaces,
                    url=args.benchmark_url,
                    backend=args.backend,
                    ssl_setting=not args.insecure,
                    proxy=args.proxy,
                    per_iface_dns=not args.no_per_iface_dns,
                    use_doh=args.doh,
                )
            )
        except DownloadError as exc:
            console.print(f"[red]Benchmark failed:[/red] {exc}")
            return 1
        tbl = Table(title="SpeedForge Bonding Benchmark")
        tbl.add_column("Link", style="cyan")
        tbl.add_column("Speed (MB/s)", justify="right")
        tbl.add_column("Speed (Mbps)", justify="right")
        tbl.add_column("Transferred", justify="right")
        tbl.add_column("Status")
        for a in result["adapters"]:
            bps = float(a["bps"] or 0.0)
            tbl.add_row(
                f"{a['name']} ({a['ip']})",
                f"{bps / 1_000_000:.1f}",
                f"{(bps * 8) / 1_000_000:.1f}",
                f"{int(a['bytes']) / 1_000_000:.1f} MB",
                "[red]" + a["error"][:40] + "[/red]" if a["error"] else "[green]OK[/green]",
            )
        cbps = float(result["combined_bps"] or 0.0)
        tbl.add_row(
            "[bold]COMBINED[/bold]",
            f"[bold green]{cbps / 1_000_000:.1f}[/bold green]",
            f"[bold green]{(cbps * 8) / 1_000_000:.1f}[/bold green]",
            f"{int(result['combined_bytes']) / 1_000_000:.1f} MB",
            f"[bold]{result['speedup_ratio']:.2f}x[/bold]",
        )
        console.print(tbl)
        console.print(f"[dim]{result['note']}[/dim]")
        return 0

    if args.tray:
        from speedforge_desktop.tray import SpeedForgeTrayApp

        _ensure_stdio_handles()
        if not args.minimized and try_focus_running_instance(port=args.port):
            return 0
        try:
            dl_dir = Path(args.download_dir) if args.download_dir else None
            app = SpeedForgeTrayApp(
                port=args.port,
                download_dir=dl_dir,
                max_jobs=args.max_jobs,
                default_workers=args.workers,
                auto_scale=not args.no_auto_scale,
                backend=args.backend,
                open_browser=args.open_browser,
                start_minimized=args.minimized,
                schedule_window_override=args.schedule,
            )
            app.run()
        except DownloadError as exc:
            console.print(f"[red]Desktop GUI error:[/red] {exc}")
            return 1
        return 0

    if not args.url and not args.input_file and not args.server:
        parser.error("url or --input-file is required unless --list-interfaces, --server, or --tray is specified")

    try:
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

        if args.server:
            candidates_override = (
                resolve_requested_interfaces(
                    args.ips,
                    args.interfaces,
                    include_virtual=args.include_virtual,
                    include_ipv6=args.ipv6,
                )
                if (args.ips or args.interfaces)
                else None
            )
            dl_dir = Path(args.download_dir) if args.download_dir else None

            def _desktop_browse(initial: str | None) -> str | None:
                from speedforge_desktop.dialogs import browse_folder_dialog

                return browse_folder_dialog(initial)

            srv = DownloadQueueServer(
                host="127.0.0.1",
                port=args.port,
                download_dir=dl_dir,
                max_jobs=args.max_jobs,
                default_workers=args.workers,
                auto_scale=not args.no_auto_scale,
                max_workers_per_iface=args.max_workers,
                backend=args.backend,
                notify=args.notify,
                candidates_override=candidates_override,
                manual_ips=bool(args.ips),
                browse_handler=_desktop_browse,
                schedule_window_override=args.schedule,
            )
            asyncio.run(run_queue_server(srv, log=console.print))
            return 0

        if args.schedule and not is_within_schedule(args.schedule):
            asyncio.run(_wait_for_schedule_window(args.schedule))

        headers = parse_headers(args.header)
        iface_workers_map = parse_iface_workers(args.iface_workers)
        iface_caps_map = parse_iface_caps(args.iface_cap)
        max_speed_bps = parse_rate_limit(args.max_speed)
        iface_limits_map = parse_iface_limits(args.iface_limit)
        if args.user_agent:
            headers["User-Agent"] = args.user_agent

        interfaces = resolve_requested_interfaces(
            args.ips,
            args.interfaces,
            include_virtual=args.include_virtual,
            include_ipv6=args.ipv6,
        )
        if not interfaces:
            raise DownloadError("No active network interfaces found.")

        extract_dir = Path(args.extract_dir) if args.extract_dir else None

        if args.input_file:
            reporter = RichProgressReporter(console)
            entries = parse_batch_file(Path(args.input_file))
            succeeded, failed = asyncio.run(
                run_batch_downloads(
                    entries,
                    interfaces,
                    output_dir=args.output,
                    max_jobs=args.max_jobs,
                    extract=args.extract,
                    extract_dir=extract_dir,
                    notify=args.notify,
                    power_action=args.power_action,
                    stream_quality=args.quality,
                    force_stream=(args.stream != "auto"),
                    stream_mode=args.stream,
                    workers_per_iface=args.workers,
                    iface_workers=iface_workers_map,
                    auto_scale=not args.no_auto_scale,
                    max_workers_per_iface=args.max_workers,
                    chunk_mb=args.chunk_mb,
                    overwrite=args.overwrite,
                    restart=args.restart,
                    custom_headers=headers,
                    ssl_setting=not args.insecure,
                    timeout_sec=args.timeout,
                    max_retries=args.max_retries,
                    offline_wait_sec=args.offline_wait,
                    allow_tail_split=not args.no_tail_split,
                    manual_ips=bool(args.ips),
                    hot_plug=False if (args.ips or args.no_hot_plug) else True,
                    per_iface_dns=not args.no_per_iface_dns,
                    iface_filters=args.interfaces,
                    include_virtual=args.include_virtual,
                    include_ipv6=args.ipv6,
                    backend=args.backend,
                    iface_caps=iface_caps_map,
                    max_speed_bps=max_speed_bps,
                    iface_limits=iface_limits_map,
                    proxy=args.proxy,
                    use_doh=args.doh,
                    verbose=args.verbose,
                    reporter=reporter,
                )
            )
            console.print(
                f"\n[bold]Batch summary:[/bold] {len(succeeded)} succeeded, {len(failed)} failed."
            )
            return 1 if failed else 0

        reporter = RichProgressReporter(console)
        if args.torrent or is_torrent_target(args.url):
            out_dir = Path(args.output).resolve() if args.output else Path.cwd()
            final_path = asyncio.run(
                download_torrent(
                    args.url.strip(),
                    out_dir,
                    interfaces,
                    reporter=reporter,
                    proxy=args.proxy,
                    per_iface_dns=not args.no_per_iface_dns,
                    use_doh=args.doh,
                )
            )
            run_post_actions(
                final_path,
                extract=args.extract,
                extract_dir=extract_dir,
                notify=args.notify,
                power_action=args.power_action,
            )
            return 0

        url = validate_url(args.url)
        mirrors = [validate_url(m) for m in (args.mirror or [])]
        explicit_stream = None if args.stream == "auto" else args.stream
        resolved_output = args.output
        if args.extract_media:
            media = asyncio.run(resolve_media_url(url, quality=args.quality, headers=headers))
            console.print(f"[cyan]Extracted media:[/cyan] {media.filename}")
            headers = {**media.headers, **headers}
            url = media.url
            if not resolved_output:
                resolved_output = media.filename
            if media.is_manifest and explicit_stream is None:
                explicit_stream = is_stream_manifest(url) or "hls"

        detected_stream = explicit_stream or (is_stream_manifest(url) if not mirrors else None)

        if detected_stream:
            final_path = asyncio.run(
                download_stream(
                    url=url,
                    output=resolved_output,
                    candidates=interfaces,
                    stream_kind=detected_stream,
                    quality=args.quality,
                    workers_per_iface=args.workers,
                    overwrite=args.overwrite,
                    restart=args.restart,
                    custom_headers=headers,
                    ssl_setting=not args.insecure,
                    timeout_sec=args.timeout,
                    max_retries=args.max_retries,
                    backend=args.backend,
                    per_iface_dns=not args.no_per_iface_dns,
                    reporter=reporter,
                    proxy=args.proxy,
                    use_doh=args.doh,
                )
            )
        else:
            final_path = asyncio.run(
                download_file(
                    url=url,
                    output=resolved_output,
                    candidates=interfaces,
                    workers_per_iface=args.workers,
                    iface_workers=iface_workers_map,
                    auto_scale=not args.no_auto_scale,
                    max_workers_per_iface=args.max_workers,
                    chunk_mb=args.chunk_mb,
                    overwrite=args.overwrite,
                    restart=args.restart,
                    custom_headers=headers,
                    ssl_setting=not args.insecure,
                    timeout_sec=args.timeout,
                    max_retries=args.max_retries,
                    offline_wait_sec=args.offline_wait,
                    expected_sha256=args.sha256,
                    allow_tail_split=not args.no_tail_split,
                    manual_ips=bool(args.ips),
                    hot_plug=False if (args.ips or args.no_hot_plug) else True,
                    per_iface_dns=not args.no_per_iface_dns,
                    iface_filters=args.interfaces,
                    include_virtual=args.include_virtual,
                    include_ipv6=args.ipv6,
                    mirrors=mirrors,
                    strict_mirrors=args.strict_mirrors,
                    backend=args.backend,
                    stream_quality=args.quality,
                    iface_caps=iface_caps_map,
                    max_speed_bps=max_speed_bps,
                    iface_limits=iface_limits_map,
                    proxy=args.proxy,
                    use_doh=args.doh,
                    verbose=args.verbose,
                    reporter=reporter,
                )
            )

        run_post_actions(
            final_path,
            extract=args.extract,
            extract_dir=extract_dir,
            notify=args.notify,
            power_action=args.power_action,
        )
        return 0
    except KeyboardInterrupt:
        return 130
    except DownloadError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        return 1
