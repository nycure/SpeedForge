"""Tests for Phase 3 features: rate limiter, CLI/bridge live speed limits, and sleep/wake guard."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from speedforge_bridge.server import DownloadQueueServer
from speedforge_cli.main import build_parser
from speedforge_core.engine import watchdog_loop
from speedforge_core.models import DownloadError, InterfaceInfo, ProbeResult
from speedforge_core.rate_limit import (
    AsyncTokenBucket,
    parse_iface_limits,
    parse_rate_limit,
    resolve_iface_rate_limit,
)
from speedforge_core.scheduler import BDPScaler, ChunkTask, DownloadCoordinator, InterfaceRuntime
from speedforge_core.storage import RangeTracker


def test_parse_rate_limit_and_iface_limits() -> None:
    assert parse_rate_limit("0") == 0
    assert parse_rate_limit("none") == 0
    assert parse_rate_limit("unlimited") == 0
    assert parse_rate_limit("") == 0
    assert parse_rate_limit(None) == 0
    assert parse_rate_limit("5MB/s") == 5_000_000
    assert parse_rate_limit("500KB") == 500_000
    assert parse_rate_limit("20Mbps") == 2_500_000
    assert parse_rate_limit("1MiB/s") == 1024 * 1024
    assert parse_rate_limit(123456) == 123456

    for bad in ("-5MB", "abc", True, -1):
        with pytest.raises(DownloadError):
            parse_rate_limit(bad)  # type: ignore[arg-type]

    limits = parse_iface_limits(["Ethernet 2=5MB/s", "Wi-Fi=10Mbps"])
    assert limits == {"Ethernet 2": 5_000_000, "Wi-Fi": 1_250_000}
    eth = InterfaceInfo("Ethernet 2", "192.168.42.10", 500)
    wifi = InterfaceInfo("Wi-Fi", "192.168.1.5", 100)
    assert resolve_iface_rate_limit(eth, limits) == 5_000_000
    assert resolve_iface_rate_limit(wifi, limits) == 1_250_000
    assert resolve_iface_rate_limit(InterfaceInfo("Ethernet 3", "10.0.0.2", 500), limits) is None


def test_async_token_bucket_throttles_and_respects_stop_event() -> None:
    async def _run() -> None:
        bucket = AsyncTokenBucket(200_000)  # 200 KB/s, cap = 50 KB
        t0 = time.monotonic()
        # Drain burst + acquire 40 KB more (~0.20s wait)
        await bucket.acquire(90_000)
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.14

        # Live set_rate(0) disables throttling instantly
        bucket.set_rate(0)
        t1 = time.monotonic()
        await bucket.acquire(5_000_000)
        assert (time.monotonic() - t1) < 0.05

        # Stop event cancels acquire immediately even at tiny rate
        bucket.set_rate(1_000)
        stop = asyncio.Event()
        stop.set()
        t2 = time.monotonic()
        await bucket.acquire(500_000, stop_event=stop)
        assert (time.monotonic() - t2) < 0.05

    asyncio.run(_run())


def test_cli_parses_max_speed_and_iface_limit() -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["https://example.com/a.iso", "--max-speed", "10MB/s", "--iface-limit", "Ethernet 2=5MB", "Wi-Fi=20Mbps"]
    )
    assert args.max_speed == "10MB/s"
    assert args.iface_limit == ["Ethernet 2=5MB", "Wi-Fi=20Mbps"]


def test_server_max_speed_bps_persists_and_updates_live_limiter(tmp_path: Path) -> None:
    dl = tmp_path / "dl"
    st = tmp_path / "st"
    srv = DownloadQueueServer(download_dir=dl, state_dir=st)
    assert srv._global_rate_limiter.rate_bps == 0

    srv.update_settings(max_speed_bps="5MB/s")
    assert srv.settings.max_speed_bps == 5_000_000
    assert srv._global_rate_limiter.rate_bps == 5_000_000

    srv2 = DownloadQueueServer(download_dir=dl, state_dir=st)
    assert srv2._global_rate_limiter.rate_bps == 5_000_000

    srv.update_settings(max_speed_bps="0")
    assert srv.settings.max_speed_bps == 0
    assert srv._global_rate_limiter.rate_bps == 0

    with pytest.raises(DownloadError):
        srv.update_settings(max_speed_bps="not_a_speed")


def test_watchdog_sleep_wake_resets_stall_and_quarantine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        chunk = ChunkTask(chunk_id=1, start=0, end_excl=1024 * 1024, written_end=0, reserved_end=0, retries=3)
        chunk.iface_idx = 0
        chunk.last_progress_time = 100.0
        chunk.rate_window_start = 100.0
        chunk.rate_window_bytes = 0
        fake_task = asyncio.create_task(asyncio.sleep(10.0))
        chunk.attempt_task = fake_task

        coord = DownloadCoordinator(
            total_size=1024 * 1024,
            tracker=RangeTracker(),
            chunks=[],
            allow_tail_split=False,
            max_net_retries=5,
        )
        coord.in_flight[1] = chunk

        rt = InterfaceRuntime(
            idx=0,
            info=InterfaceInfo("Wi-Fi", "127.0.0.1", 100),
            target_url="https://example.com/a.bin",
            session=MagicMock(),
            task_id=0,
            scaler=BDPScaler(initial_workers=1, max_workers=1, enabled=False),
            quarantined_until=150.0,
            consecutive_net_errors=4,
        )

        # Simulate a 300-second sleep/wake jump between loop init and first wake tick
        mono_vals = iter([100.0, 100.0, 100.0, 400.0, 400.0, 400.0])
        wall_vals = iter([1000.0, 1300.0, 1300.0])
        monkeypatch.setattr("speedforge_core.engine.time.monotonic", lambda: next(mono_vals, 400.5))
        monkeypatch.setattr("speedforge_core.engine.time.time", lambda: next(wall_vals, 1300.5))

        orig_sleep = asyncio.sleep
        ticks = 0

        async def _fast_sleep(_sec: float) -> None:
            nonlocal ticks
            ticks += 1
            if ticks >= 2:
                coord.mark_done()
            await orig_sleep(0)

        monkeypatch.setattr("speedforge_core.engine.asyncio.sleep", _fast_sleep)

        writer = MagicMock()
        progress = MagicMock()
        probe = ProbeResult(
            final_url="https://example.com/a.bin",
            status=206,
            total_size=1024 * 1024,
            supports_ranges=True,
            etag=None,
            last_modified=None,
            content_type="application/octet-stream",
            filename="a.bin",
        )
        await watchdog_loop(
            coordinator=coord,
            writer=writer,
            meta_path=tmp_path / "m.json",
            meta_base={},
            ifaces=[rt],
            progress=progress,
            total_task=0,
            original_url="https://example.com/a.bin",
            expected_probe=probe,
            headers={},
            ssl_setting=True,
            timeout_sec=10.0,
            manual_ips=True,
            verbose=False,
            offline_wait_sec=120.0,
            stall_timeout_sec=10.0,
            hot_plug=False,
        )

        # Sleep/wake must reset quarantine and progress timers WITHOUT cancelling the chunk
        assert rt.quarantined_until == 0.0
        assert rt.consecutive_net_errors == 0
        assert chunk.last_progress_time >= 400.0
        assert not fake_task.cancelled()
        fake_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await fake_task

    asyncio.run(_run())
