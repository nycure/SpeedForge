from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import time

import aiohttp
from .progress import ProgressTask

from .backends import (
    BackendDisconnectedError,
    BackendNetworkError,
    BackendSession,
    BackendTimeoutError,
)
from .models import MIN_TAIL_SPLIT_BYTES, InterfaceInfo, MirrorTarget
from .storage import RangeTracker


@dataclass
class ChunkTask:
    chunk_id: int
    start: int
    end_excl: int
    written_end: int
    reserved_end: int
    retries: int
    net_retries: int = 0
    last_progress_time: float = field(default_factory=time.monotonic)
    rate_window_start: float = field(default_factory=time.monotonic)
    rate_window_bytes: int = 0
    last_split_time: float = 0.0
    attempt_task: asyncio.Task | None = None
    pending_flush: asyncio.Task | None = None
    iface_idx: int = -1
    cap_reserved: int = 0


class BDPScaler:
    """Per-interface concurrency controller that probes higher worker counts for higher BDP."""

    def __init__(
        self,
        initial_workers: int,
        max_workers: int,
        enabled: bool = False,
        scale_interval_sec: float = 3.0,
    ) -> None:
        self.target_workers = max(1, initial_workers)
        self.min_workers = 1
        self.max_workers = max(self.target_workers, max_workers)
        self.enabled = enabled
        self.scale_interval_sec = scale_interval_sec
        self.last_eval_time = time.monotonic()
        self.last_bytes = 0
        self.baseline_bps = 0.0
        self.last_action: str | None = None
        self.plateaus = 0
        self.cooldown_until = 0.0

    def on_congestion(self, now: float | None = None) -> int:
        t = now if now is not None else time.monotonic()
        if self.enabled and self.target_workers > self.min_workers:
            self.target_workers -= 1
        self.last_action = "down"
        self.plateaus = 0
        self.cooldown_until = t + 10.0
        return self.target_workers

    def evaluate(
        self,
        total_bytes: int,
        has_pending_work: bool,
        now: float | None = None,
    ) -> int:
        if not self.enabled:
            return self.target_workers
        t = now if now is not None else time.monotonic()
        dt = t - self.last_eval_time
        if dt < self.scale_interval_sec:
            return self.target_workers

        delta = max(0, total_bytes - self.last_bytes)
        window_bps = delta / dt
        self.last_bytes = total_bytes
        self.last_eval_time = t

        if t < self.cooldown_until or not has_pending_work:
            return self.target_workers

        if self.last_action == "up" and self.baseline_bps > 0:
            if window_bps >= self.baseline_bps * 1.08:
                if window_bps >= self.baseline_bps * 1.30 and self.target_workers + 3 <= self.max_workers:
                    step = 3
                elif window_bps >= self.baseline_bps * 1.15 and self.target_workers + 2 <= self.max_workers:
                    step = 2
                else:
                    step = 1
                self.baseline_bps = window_bps
                self.plateaus = 0
                if self.target_workers < self.max_workers:
                    self.target_workers = min(self.max_workers, self.target_workers + step)
                else:
                    self.last_action = "steady"
                    self.cooldown_until = t + 15.0
            elif window_bps < self.baseline_bps * 0.90:
                if self.target_workers > self.min_workers:
                    self.target_workers -= 1
                self.last_action = "steady"
                self.cooldown_until = t + 20.0
            else:
                self.plateaus += 1
                if self.plateaus >= 2:
                    self.last_action = "steady"
                    self.cooldown_until = t + 20.0
        else:
            if window_bps > 0 and self.target_workers < self.max_workers:
                self.baseline_bps = window_bps
                self.last_action = "up"
                self.plateaus = 0
                self.target_workers += 1

        return self.target_workers


@dataclass
class InterfaceRuntime:
    idx: int
    info: InterfaceInfo
    target_url: str
    session: BackendSession
    task_id: ProgressTask
    scaler: BDPScaler
    mirrors: list[MirrorTarget] = field(default_factory=list)
    bytes_downloaded: int = 0
    consecutive_net_errors: int = 0
    quarantined_until: float = 0.0
    permanently_blocked: bool = False
    monitor_running: bool = False
    monitor_task: asyncio.Task | None = None
    refresh_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    ema_bps: float = 0.0
    ttfb_ewma_sec: float = 0.0
    byte_cap: int | None = None
    reserved_cap_bytes: int = 0
    rate_limiter: object | None = None
    fallback_backends_tried: set[str] = field(default_factory=set)
    retired_sessions: list[BackendSession] = field(default_factory=list)
    _last_bytes: int = 0
    _last_rate_time: float = field(default_factory=time.monotonic)
    _mirror_rr: int = 0
    slot_tasks: dict[int, asyncio.Task] = field(default_factory=dict)

    @property
    def target_workers(self) -> int:
        return self.scaler.target_workers

    @property
    def cap_reached(self) -> bool:
        return self.byte_cap is not None and self.bytes_downloaded >= self.byte_cap

    @property
    def remaining_cap_bytes(self) -> int | None:
        if self.byte_cap is None:
            return None
        return max(0, self.byte_cap - self.bytes_downloaded - self.reserved_cap_bytes)

    def reserve_cap_bytes(self, requested: int) -> int:
        if self.byte_cap is None:
            return requested
        avail = max(0, self.byte_cap - self.bytes_downloaded - self.reserved_cap_bytes)
        grant = min(max(0, requested), avail)
        self.reserved_cap_bytes += grant
        return grant

    def release_cap_bytes(self, amount: int) -> None:
        if amount > 0:
            self.reserved_cap_bytes = max(0, self.reserved_cap_bytes - amount)

    def record_ttfb(self, ttfb_sec: float) -> None:
        if ttfb_sec <= 0.0 or ttfb_sec > 60.0:
            return
        self.ttfb_ewma_sec = (
            ttfb_sec if self.ttfb_ewma_sec <= 0.0 else (0.7 * self.ttfb_ewma_sec + 0.3 * ttfb_sec)
        )

    def adaptive_stall_timeout(self, default_timeout_sec: float) -> float:
        if self.ttfb_ewma_sec <= 0.0:
            return default_timeout_sec
        return max(4.0, min(default_timeout_sec, self.ttfb_ewma_sec * 8.0))

    def adaptive_trickle_window(self, default_window_sec: float = 12.0) -> float:
        if self.ttfb_ewma_sec <= 0.0:
            return default_window_sec
        return max(6.0, min(default_window_sec, self.ttfb_ewma_sec * 10.0))

    def is_available(self, now: float | None = None) -> bool:
        t = now if now is not None else time.monotonic()
        if self.permanently_blocked or self.cap_reached or t < self.quarantined_until:
            return False
        return True

    def pick_mirror(self) -> MirrorTarget | None:
        now = time.monotonic()
        avail = [m for m in self.mirrors if m.is_available(now)]
        if not avail:
            return self.mirrors[0] if self.mirrors else None
        if len(avail) == 1:
            return avail[0]
        # 1. Prefer mirrors with the fewest consecutive errors
        min_errors = min(m.consecutive_errors for m in avail)
        best_health = [m for m in avail if m.consecutive_errors == min_errors]
        if len(best_health) == 1:
            return best_health[0]
        # 2. Explore unmeasured mirrors round-robin so every mirror gets a throughput baseline
        unmeasured = [m for m in best_health if m.ema_bps <= 0.0]
        if unmeasured:
            idx = self._mirror_rr % len(unmeasured)
            self._mirror_rr += 1
            return unmeasured[idx]
        # 3. Prefer highest measured throughput; periodically rotate ties / near-ties (within 10%)
        top_bps = max(m.ema_bps for m in best_health)
        top_tier = [m for m in best_health if m.ema_bps >= top_bps * 0.90]
        other_healthy = [m for m in best_health if m not in top_tier]
        self._mirror_rr += 1
        # Every 6th request, probe a slower healthy mirror so recovering links can reclaim share
        if other_healthy and (self._mirror_rr % 6 == 0):
            return other_healthy[((self._mirror_rr // 6) - 1) % len(other_healthy)]
        return top_tier[self._mirror_rr % len(top_tier)]

    def update_rate(self, now: float) -> None:
        dt = now - self._last_rate_time
        if dt >= 0.5:
            delta = self.bytes_downloaded - self._last_bytes
            inst = delta / dt
            self.ema_bps = inst if self.ema_bps == 0.0 else (0.6 * self.ema_bps + 0.4 * inst)
            self._last_bytes = self.bytes_downloaded
            self._last_rate_time = now


class DownloadCoordinator:
    """Coordinates chunk stealing, tail splitting, and fail-safe state tracking."""

    def __init__(
        self,
        total_size: int,
        tracker: RangeTracker,
        chunks: list[ChunkTask],
        allow_tail_split: bool,
        max_net_retries: int,
        adaptive_chunk_bytes: bool = False,
        global_rate_limiter: object | None = None,
    ) -> None:
        self.total_size = total_size
        self.tracker = tracker
        self.pending: deque[ChunkTask] = deque(chunks)
        self.in_flight: dict[int, ChunkTask] = {}
        self.allow_tail_split = allow_tail_split
        self.max_net_retries = max_net_retries
        self.adaptive_chunk_bytes = adaptive_chunk_bytes
        self.global_rate_limiter = global_rate_limiter
        self._iface_ttfb: dict[int, float] = {}
        self._next_chunk_id = (max((c.chunk_id for c in chunks), default=0)) + 1
        self._iface_bps: dict[int, float] = {}
        self.cond = asyncio.Condition()
        self.done_event = asyncio.Event()
        self.stop_event = asyncio.Event()
        self.finished_event = asyncio.Event()
        self.fatal_error: str | None = None
        self.dirty_meta = False

        if self.tracker.is_complete(self.total_size):
            self.done_event.set()
            self.finished_event.set()

    def mark_done(self) -> None:
        self.done_event.set()
        self.finished_event.set()

    def mark_stopped(self, fatal_reason: str | None = None) -> None:
        if fatal_reason and self.fatal_error is None:
            self.fatal_error = fatal_reason
        self.stop_event.set()
        self.finished_event.set()

    def is_finished(self) -> bool:
        return self.done_event.is_set() or self.stop_event.is_set() or self.fatal_error is not None

    def _find_splittable_chunk(
        self,
        requester_iface_idx: int,
        now: float,
        iface_bps_map: dict[int, float] | None = None,
    ) -> ChunkTask | None:
        bps_map = iface_bps_map if iface_bps_map is not None else self._iface_bps
        req_bps = bps_map.get(requester_iface_idx, 0.0)
        best: ChunkTask | None = None
        best_score = -1.0
        for chunk in self.in_flight.values():
            remaining = chunk.end_excl - chunk.reserved_end
            if remaining < MIN_TAIL_SPLIT_BYTES:
                continue
            if now - chunk.last_split_time < 1.0:
                continue
            owner_bps = bps_map.get(chunk.iface_idx, 0.0)
            if owner_bps > 10_000 and req_bps > 10_000:
                est_owner_sec = remaining / owner_bps
                helper_ttfb = self._iface_ttfb.get(requester_iface_idx, 0.0)
                est_helper_sec = helper_ttfb + ((remaining / 2) / req_bps)
                # Avoid interrupting a chunk that will finish before a split pays off
                if chunk.iface_idx != requester_iface_idx and (
                    est_owner_sec < 0.25 or est_owner_sec <= est_helper_sec + 0.25
                ):
                    continue
                # Estimate time saved when requester steals half of the remaining bytes
                est_split_sec = max((remaining / 2) / owner_bps, est_helper_sec)
                score_val = max(0.0, est_owner_sec - est_split_sec) * 1_000_000.0 + est_owner_sec
            else:
                diff_iface_bonus = 1 if chunk.iface_idx != requester_iface_idx else 0
                score_val = float(remaining + (diff_iface_bonus * 1024 * 1024 * 1024))
            if score_val > best_score:
                best_score = score_val
                best = chunk
        return best

    async def acquire_chunk(
        self,
        iface: InterfaceRuntime,
        slot_id: int = 0,
    ) -> ChunkTask | None:
        async with self.cond:
            self._iface_bps[iface.idx] = iface.ema_bps
            while not self.is_finished():
                if slot_id >= iface.target_workers:
                    return None

                if not iface.is_available():
                    try:
                        await asyncio.wait_for(self.cond.wait(), timeout=0.5)
                    except asyncio.TimeoutError:
                        pass
                    continue

                if self.pending:
                    if iface.byte_cap is not None and (iface.remaining_cap_bytes or 0) <= 0:
                        try:
                            await asyncio.wait_for(self.cond.wait(), timeout=0.5)
                        except asyncio.TimeoutError:
                            pass
                        continue
                    chunk = self.pending.popleft()
                    if self.adaptive_chunk_bytes and iface.ema_bps > 0.0:
                        target_bytes = choose_adapter_chunk_bytes(
                            iface.ema_bps, chunk.end_excl - chunk.written_end
                        )
                        if iface.byte_cap is not None:
                            target_bytes = min(target_bytes, iface.remaining_cap_bytes or 0)
                        while (
                            self.pending
                            and (chunk.end_excl - chunk.written_end) < target_bytes
                            and self.pending[0].start == chunk.end_excl
                            and self.pending[0].retries == chunk.retries
                            and self.pending[0].net_retries == chunk.net_retries
                            and (self.pending[0].end_excl - chunk.written_end) <= target_bytes
                        ):
                            nxt = self.pending.popleft()
                            chunk.end_excl = nxt.end_excl
                    now = time.monotonic()
                    chunk.iface_idx = iface.idx
                    chunk.last_progress_time = now
                    chunk.rate_window_start = now
                    chunk.rate_window_bytes = 0
                    if iface.byte_cap is not None:
                        chunk.cap_reserved = iface.reserve_cap_bytes(chunk.end_excl - chunk.written_end)
                    self.in_flight[chunk.chunk_id] = chunk
                    return chunk

                if self.allow_tail_split and self.in_flight:
                    if iface.byte_cap is not None and (iface.remaining_cap_bytes or 0) <= 0:
                        try:
                            await asyncio.wait_for(self.cond.wait(), timeout=0.5)
                        except asyncio.TimeoutError:
                            pass
                        continue
                    now = time.monotonic()
                    victim = self._find_splittable_chunk(iface.idx, now, self._iface_bps)
                    if victim is not None:
                        remaining = victim.end_excl - victim.reserved_end
                        half = (remaining // 2) & ~0xFFFF
                        if half < MIN_TAIL_SPLIT_BYTES // 2:
                            half = remaining // 2
                        mid = victim.reserved_end + half
                        if victim.reserved_end < mid < victim.end_excl:
                            old_end = victim.end_excl
                            victim.end_excl = mid
                            victim.last_split_time = now
                            new_chunk = ChunkTask(
                                chunk_id=self._next_chunk_id,
                                start=mid,
                                end_excl=old_end,
                                written_end=mid,
                                reserved_end=mid,
                                retries=victim.retries,
                                net_retries=0,
                                last_progress_time=now,
                                iface_idx=iface.idx,
                            )
                            if iface.byte_cap is not None:
                                new_chunk.cap_reserved = iface.reserve_cap_bytes(
                                    new_chunk.end_excl - new_chunk.written_end
                                )
                            self._next_chunk_id += 1
                            self.in_flight[new_chunk.chunk_id] = new_chunk
                            return new_chunk

                try:
                    await asyncio.wait_for(self.cond.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
            return None

    async def record_written(self, chunk: ChunkTask, offset: int, length: int) -> None:
        self.tracker.add(offset, offset + length)
        chunk.written_end = max(chunk.written_end, offset + length)
        chunk.last_progress_time = time.monotonic()
        self.dirty_meta = True
        if self.tracker.is_complete(self.total_size):
            async with self.cond:
                self.mark_done()
                self.cond.notify_all()

    async def complete_or_requeue(
        self,
        chunk: ChunkTask,
        *,
        requeue: bool = False,
        front: bool = False,
        decrement_retry: bool = False,
        net_error: bool = False,
        fatal_reason: str | None = None,
    ) -> None:
        async with self.cond:
            self.in_flight.pop(chunk.chunk_id, None)
            chunk.attempt_task = None

            if fatal_reason and self.fatal_error is None:
                self.mark_stopped(fatal_reason)
                self.cond.notify_all()
                return

            remaining_start = chunk.written_end
            if remaining_start < chunk.end_excl and requeue and not self.stop_event.is_set():
                new_retries = chunk.retries - (1 if decrement_retry else 0)
                new_net_retries = chunk.net_retries + (1 if net_error else 0)

                if new_retries < 0 or new_net_retries > self.max_net_retries:
                    self.mark_stopped(
                        f"Chunk {remaining_start}-{chunk.end_excl - 1} exceeded retry limit"
                    )
                    self.cond.notify_all()
                    return

                next_chunk = ChunkTask(
                    chunk_id=chunk.chunk_id,
                    start=remaining_start,
                    end_excl=chunk.end_excl,
                    written_end=remaining_start,
                    reserved_end=remaining_start,
                    retries=new_retries,
                    net_retries=new_net_retries,
                )
                if front:
                    self.pending.appendleft(next_chunk)
                else:
                    self.pending.append(next_chunk)

            if self.tracker.is_complete(self.total_size):
                self.mark_done()
            elif (
                not self.pending
                and not self.in_flight
                and not self.stop_event.is_set()
                and not self.tracker.is_complete(self.total_size)
            ):
                missing = self.tracker.missing_intervals(self.total_size)
                self.mark_stopped(
                    f"Download incomplete: {len(missing)} missing byte range(s) remain"
                )

            self.cond.notify_all()


def choose_adapter_chunk_bytes(
    ema_bps: float,
    fallback_bytes: int,
    *,
    min_bytes: int = 256 * 1024,
    max_bytes: int = 32 * 1024 * 1024,
    target_seconds: float = 1.5,
) -> int:
    """Scale chunk size dynamically to ~1.5s of transfer on the adapter's measured rate."""
    if ema_bps <= 0.0:
        return fallback_bytes
    raw = max(min_bytes, int(ema_bps * target_seconds))
    aligned = (raw // 65536) * 65536
    return max(min_bytes, min(aligned, max_bytes))


def choose_chunk_bytes(total_size: int, total_workers: int, chunk_mb: int) -> int:
    if chunk_mb > 0:
        return chunk_mb * 1024 * 1024
    if total_size <= 512 * 1024:
        return max(total_size, 1)
    target_chunks = max(total_workers * 4, 8)
    raw = max(256 * 1024, total_size // target_chunks)
    aligned = (raw // 65536) * 65536
    return max(256 * 1024, min(aligned, 8 * 1024 * 1024))


def build_initial_chunks(
    missing_intervals: list[tuple[int, int]],
    chunk_bytes: int,
    max_retries: int,
) -> list[ChunkTask]:
    chunks: list[ChunkTask] = []
    cid = 1
    for gap_start, gap_end in missing_intervals:
        pos = gap_start
        while pos < gap_end:
            end_excl = min(pos + chunk_bytes, gap_end)
            chunks.append(
                ChunkTask(
                    chunk_id=cid,
                    start=pos,
                    end_excl=end_excl,
                    written_end=pos,
                    reserved_end=pos,
                    retries=max_retries,
                )
            )
            cid += 1
            pos = end_excl
    return chunks


def is_network_exception(exc: BaseException) -> bool:
    return isinstance(
        exc,
        (
            BackendDisconnectedError,
            BackendNetworkError,
            BackendTimeoutError,
            aiohttp.ClientConnectorError,
            aiohttp.ClientOSError,
            aiohttp.ServerDisconnectedError,
            aiohttp.ServerTimeoutError,
            aiohttp.ClientPayloadError,
            asyncio.TimeoutError,
            OSError,
        ),
    )
