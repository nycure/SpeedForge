"""Tests for core throughput optimizations (RangeTracker, BDP ramp, tail-split, buffers)."""

from __future__ import annotations

import asyncio
import random

from speedforge_core.models import (
    MIN_TAIL_SPLIT_BYTES,
    STREAM_READ_SIZE,
    WRITE_BUFFER_SIZE,
)
from speedforge_core.scheduler import (
    BDPScaler,
    ChunkTask,
    DownloadCoordinator,
    choose_adapter_chunk_bytes,
    choose_chunk_bytes,
)
from speedforge_core.storage import RangeTracker


def test_tuned_buffer_and_chunk_constants() -> None:
    assert STREAM_READ_SIZE == 262_144
    assert WRITE_BUFFER_SIZE == 1_048_576
    assert MIN_TAIL_SPLIT_BYTES == 1_048_576
    assert choose_chunk_bytes(1024 * 1024 * 1024, 4, 0) == 8 * 1024 * 1024
    assert choose_adapter_chunk_bytes(50_000_000.0, 4 * 1024 * 1024) == 32 * 1024 * 1024


def test_range_tracker_bisect_exactness_and_randomized_merges() -> None:
    rt = RangeTracker()
    rt.add(0, 100)
    rt.add(200, 300)
    assert rt.completed_bytes() == 200
    assert not rt.is_complete(300)
    # Duplicate inside existing interval
    rt.add(20, 80)
    assert rt.completed_bytes() == 200
    # Bridge adjacent intervals
    rt.add(100, 200)
    assert rt.intervals == [(0, 300)]
    assert rt.completed_bytes() == 300
    assert rt.is_complete(300)
    assert rt.missing_intervals(300) == []

    # Randomized fuzz comparing against brute-force byte set
    rng = random.Random(42)
    total = 2000
    covered: set[int] = set()
    rt2 = RangeTracker()
    for _ in range(300):
        s = rng.randint(0, total - 1)
        e = min(total, s + rng.randint(1, 50))
        rt2.add(s, e)
        covered.update(range(s, e))
        assert rt2.completed_bytes() == len(covered)
        assert rt2.is_complete(total) == (len(covered) == total)


def test_bdp_scaler_faster_step_on_high_gain() -> None:
    scaler = BDPScaler(initial_workers=4, max_workers=16, enabled=True, scale_interval_sec=1.0)
    t = scaler.last_eval_time
    # Initial probe step (+1 -> 5)
    assert scaler.evaluate(100_000, has_pending_work=True, now=t + 1.0) == 5
    # Big gain (+100% >= +30% -> +3 -> 8)
    assert scaler.evaluate(100_000 + 200_000, has_pending_work=True, now=t + 2.0) == 8
    # Moderate gain (+20% in [15%, 30%) -> +2 -> 10)
    assert scaler.evaluate(300_000 + 240_000, has_pending_work=True, now=t + 3.0) == 10


def test_rtt_aware_tail_split_skips_unprofitable_split() -> None:
    coord = DownloadCoordinator(
        total_size=10 * 1024 * 1024,
        tracker=RangeTracker(),
        chunks=[],
        allow_tail_split=True,
        max_net_retries=5,
    )
    chunk = ChunkTask(
        chunk_id=1,
        start=0,
        end_excl=2 * 1024 * 1024,
        written_end=0,
        reserved_end=0,
        retries=3,
        last_progress_time=10.0,
        last_split_time=0.0,
        iface_idx=0,
    )
    coord.in_flight[1] = chunk
    # Donor finishes 2 MB in 0.5s (4 MB/s); helper has 0.8s TTFB -> split would be SLOWER
    coord._iface_ttfb[1] = 0.8
    bps = {0: 4_000_000.0, 1: 4_000_000.0}
    assert coord._find_splittable_chunk(1, 10.0, bps) is None

    # Helper with low 0.05s TTFB & fast 8 MB/s DOES profit from splitting a 4 MB chunk
    chunk.end_excl = 4 * 1024 * 1024
    coord._iface_ttfb[1] = 0.05
    bps[1] = 8_000_000.0
    assert coord._find_splittable_chunk(1, 10.0, bps) is chunk


def test_range_tracker_init_with_unsorted_overlaps() -> None:
    rt = RangeTracker([(50, 100), (0, 60), (100, 150)])
    assert rt.intervals == [(0, 150)]
    assert rt.completed_bytes() == 150
    assert rt.is_complete(150)


def test_double_cancel_flush_preserves_offset_and_bytes(tmp_path) -> None:
    from speedforge_core import workers
    from speedforge_core.models import InterfaceInfo
    from speedforge_core.scheduler import InterfaceRuntime
    from speedforge_core.storage import DiskWriter

    async def run() -> None:
        p = tmp_path / "chunk.bin"
        with open(p, "w+b") as fh:
            fh.truncate(2 * WRITE_BUFFER_SIZE)
            writer = DiskWriter(fh)
            write_started = asyncio.Event()
            release_write = asyncio.Event()
            orig_write = writer.write_at
            calls: list[tuple[int, int, bytes]] = []

            async def slow_write(offset: int, data: bytes) -> None:
                calls.append((offset, len(data), bytes(data[:1])))
                if len(calls) == 1:
                    write_started.set()
                    await release_write.wait()
                await orig_write(offset, data)

            writer.write_at = slow_write  # type: ignore[method-assign]

            class DummyProg:
                def update(self, *args, **kwargs) -> None:
                    pass

            chunk = ChunkTask(1, 0, 2 * WRITE_BUFFER_SIZE, 0, 0, retries=3, iface_idx=0)
            coord = DownloadCoordinator(2 * WRITE_BUFFER_SIZE, RangeTracker(), [], False, 3)
            iface = InterfaceRuntime(
                0, InterfaceInfo("L", "127.0.0.1", 100), "u", None, 0, BDPScaler(1, 1)  # type: ignore[arg-type]
            )
            workers._spawn_flush_task(
                b"A" * WRITE_BUFFER_SIZE, 0, chunk, writer, coord, DummyProg(), 0, iface  # type: ignore[arg-type]
            )
            await write_started.wait()

            buf = bytearray(b"B" * 262_144)
            flush_waiter = asyncio.create_task(
                workers._flush_buffer(buf, chunk, writer, coord, DummyProg(), 0, iface)  # type: ignore[arg-type]
            )
            await asyncio.sleep(0)
            flush_waiter.cancel()
            await asyncio.sleep(0)
            release_write.set()
            try:
                await flush_waiter
            except asyncio.CancelledError:
                pass
            # Now run a normal follow-up flush with the remaining buffer (if waiter cancelled before starting it)
            if buf:
                await workers._flush_buffer(buf, chunk, writer, coord, DummyProg(), 0, iface)  # type: ignore[arg-type]
            await workers.drain_pending_commits()
            fh.seek(0)
            byte0 = fh.read(1)
            fh.seek(WRITE_BUFFER_SIZE)
            byte_1m = fh.read(1)
            writer.close()

            assert calls == [(0, WRITE_BUFFER_SIZE, b"A"), (WRITE_BUFFER_SIZE, 262_144, b"B")]
            assert chunk.pending_flush is None
            assert chunk.written_end == WRITE_BUFFER_SIZE + 262_144
            assert coord.tracker.intervals == [(0, WRITE_BUFFER_SIZE + 262_144)]
            assert byte0 == b"A"
            assert byte_1m == b"B"

    asyncio.run(run())


def test_await_pending_flush_clears_on_error() -> None:
    from speedforge_core import workers

    async def run() -> None:
        chunk = ChunkTask(1, 0, 1024, 0, 0, retries=3, iface_idx=0)

        async def boom() -> None:
            raise OSError("disk full")

        chunk.pending_flush = asyncio.create_task(boom())
        failed = False
        try:
            await workers._await_pending_flush(chunk)
        except OSError:
            failed = True
        assert failed
        assert chunk.pending_flush is None

    asyncio.run(run())


def test_record_written_is_monotonic() -> None:
    async def run() -> None:
        coord = DownloadCoordinator(2048, RangeTracker(), [], False, 3)
        chunk = ChunkTask(1, 0, 2048, 0, 0, retries=3, iface_idx=0)
        await coord.record_written(chunk, 1024, 512)
        assert chunk.written_end == 1536
        await coord.record_written(chunk, 0, 512)
        assert chunk.written_end == 1536

    asyncio.run(run())


def test_acquire_rate_tokens_slices_low_rates() -> None:
    from speedforge_core import workers
    from speedforge_core.models import InterfaceInfo
    from speedforge_core.scheduler import InterfaceRuntime

    class FakeLimiter:
        def __init__(self, rate_bps: int) -> None:
            self.rate_bps = rate_bps
            self.calls: list[int] = []

        async def acquire(self, n_bytes: int, stop_event=None, done_event=None) -> None:
            self.calls.append(n_bytes)

    async def run() -> None:
        lim = FakeLimiter(10_000)
        coord = DownloadCoordinator(1024, RangeTracker(), [], False, 3, global_rate_limiter=lim)
        chunk = ChunkTask(1, 0, 20_000, 0, 0, retries=3, iface_idx=0, last_progress_time=0.0)
        iface = InterfaceRuntime(
            0, InterfaceInfo("L", "127.0.0.1", 100), "u", None, 0, BDPScaler(1, 1)  # type: ignore[arg-type]
        )
        await workers._acquire_rate_tokens(12_000, chunk, iface, coord)
        assert lim.calls == [4096, 4096, 3808]
        assert chunk.last_progress_time > 0.0

    asyncio.run(run())


def test_save_meta_atomic_roundtrip(tmp_path) -> None:
    import json
    from speedforge_core.storage import save_meta_atomic

    target = tmp_path / "state.json"
    save_meta_atomic(target, {"version": 1, "ok": True})
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 1, "ok": True}
    assert not list(tmp_path.glob("*.tmp"))
