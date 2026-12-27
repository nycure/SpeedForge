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
