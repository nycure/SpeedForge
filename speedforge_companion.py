from __future__ import annotations

import argparse
import asyncio
import contextlib
from pathlib import Path
import sys
import traceback

from speedforge_bridge.native_host import (
    install_native_host,
    run_native_host_loop,
    uninstall_native_host,
)
from speedforge_bridge.server import (
    DEFAULT_SERVER_PORT,
    DownloadQueueServer,
    run_queue_server,
)
from speedforge_core.models import APP_NAME, APP_VERSION


def build_companion_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=f"{APP_NAME} Companion — Headless Browser Extension Helper"
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{APP_NAME} Companion {APP_VERSION}",
    )
    parser.add_argument(
        "--native-host",
        action="store_true",
        help="Run Chrome/Edge Native Messaging stdio host",
    )
    parser.add_argument(
        "--server",
        "--daemon",
        action="store_true",
        dest="server",
        help="Run local authenticated HTTP/SSE queue daemon",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_SERVER_PORT,
        help=f"Port for local HTTP/SSE daemon (default: {DEFAULT_SERVER_PORT})",
    )
    parser.add_argument(
        "--download-dir",
        help="Default output directory for queued downloads (default: ~/Downloads)",
    )
    parser.add_argument(
        "--install-native-host",
        action="store_true",
        help="Register Native Messaging manifests for Chrome & Edge",
    )
    parser.add_argument(
        "--uninstall-native-host",
        action="store_true",
        help="Unregister Native Messaging manifests when removing Companion",
    )
    parser.add_argument(
        "--extension-id",
        nargs="+",
        help="Allowed browser extension ID(s) when registering Native Messaging",
    )
    parser.add_argument(
        "--owner",
        choices=("companion", "full"),
        default="companion",
        help="Ownership tag for safe Companion/Desktop coexistence",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_args = sys.argv[1:] if argv is None else argv
    if "--native-host" in raw_args:
        return run_native_host_loop()

    parser = build_companion_parser()
    args = parser.parse_args(raw_args if raw_args else ["--server"])

    if args.install_native_host:
        install_native_host(extension_ids=args.extension_id, owner=args.owner)
        return 0

    if args.uninstall_native_host:
        uninstall_native_host(owner=args.owner)
        return 0

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    dl_dir = Path(args.download_dir) if args.download_dir else None
    srv = DownloadQueueServer(
        host="127.0.0.1",
        port=args.port,
        download_dir=dl_dir,
        notify=True,
    )
    try:
        asyncio.run(run_queue_server(srv))
    except KeyboardInterrupt:
        return 0
    except Exception:
        with contextlib.suppress(OSError):
            err_dir = Path.home() / ".dual_dl"
            err_dir.mkdir(parents=True, exist_ok=True)
            (err_dir / "companion_error.log").write_text(
                traceback.format_exc(), encoding="utf-8"
            )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
