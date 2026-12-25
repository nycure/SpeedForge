"""Async token-bucket rate limiter and human-readable speed limit parsers."""

from __future__ import annotations

import asyncio
import re
import time

from .adapter_stats import _match_iface_key
from .models import DownloadError, InterfaceInfo

_RATE_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*([kKmMgG]?[iI]?[bB](?:ps|/s)?|[kKmMgG]|)\s*$"
)
_RATE_BYTE_MULT = {
    "": 1,
    "b": 1,
    "b/s": 1,
    "k": 1000,
    "kb": 1000,
    "kb/s": 1000,
    "kib": 1024,
    "kib/s": 1024,
    "m": 1_000_000,
    "mb": 1_000_000,
    "mb/s": 1_000_000,
    "mib": 1024**2,
    "mib/s": 1024**2,
    "g": 1_000_000_000,
    "gb": 1_000_000_000,
    "gb/s": 1_000_000_000,
    "gib": 1024**3,
    "gib/s": 1024**3,
}
_RATE_BIT_MULT = {
    "bps": 1 / 8,
    "kbps": 1000 / 8,
    "kibps": 1024 / 8,
    "mbps": 1_000_000 / 8,
    "mibps": (1024**2) / 8,
    "gbps": 1_000_000_000 / 8,
    "gibps": (1024**3) / 8,
}


def parse_rate_limit(raw: str | int | float | None) -> int:
    """Parse a speed limit like '5MB', '500KB/s', '20Mbps', or '0' into bytes/sec (0 = unlimited)."""
    if raw is None:
        return 0
    if isinstance(raw, bool):
        raise DownloadError("Speed limit must be a non-negative rate (e.g. '5MB', '20Mbps', or '0').")
    if isinstance(raw, (int, float)):
        val = int(round(raw))
        if val < 0:
            raise DownloadError(f"Speed limit must be >= 0, got {raw!r}")
        return val

    text = str(raw).strip()
    if not text or text.lower() in ("0", "none", "off", "unlimited", "inf"):
        return 0

    m = _RATE_RE.match(text)
    if not m:
        raise DownloadError(
            f"Invalid speed limit {raw!r}; expected e.g. '5MB/s', '500KB', '20Mbps', or '0'."
        )
    value = float(m.group(1))
    unit = m.group(2).lower()
    if unit in _RATE_BYTE_MULT:
        mult = _RATE_BYTE_MULT[unit]
    elif unit in _RATE_BIT_MULT:
        mult = _RATE_BIT_MULT[unit]
    else:
        raise DownloadError(f"Unsupported speed unit in {raw!r}")
    bps = int(round(value * mult))
    if bps < 0:
        raise DownloadError(f"Speed limit must be >= 0, got {raw!r}")
    return bps


def parse_iface_limits(specs: list[str] | dict[str, int | str] | None) -> dict[str, int]:
    """Parse repeatable --iface-limit entries like ['Ethernet 2=5MB', 'Wi-Fi=10Mbps']."""
    if not specs:
        return {}
    mapping: dict[str, int] = {}
    if isinstance(specs, dict):
        for name, val in specs.items():
            clean = str(name).strip()
            if not clean:
                continue
            rate = parse_rate_limit(val)
            if rate > 0:
                mapping[clean] = rate
        return mapping
    for spec in specs:
        if "=" not in spec:
            raise DownloadError(
                f"Invalid --iface-limit {spec!r}; expected 'InterfaceName=Rate' (e.g. 'Ethernet 2=5MB')"
            )
        name, raw_rate = spec.rsplit("=", 1)
        clean_name = name.strip()
        if not clean_name:
            raise DownloadError(f"Missing interface name in --iface-limit {spec!r}")
        rate = parse_rate_limit(raw_rate)
        if rate > 0:
            mapping[clean_name] = rate
    return mapping


def resolve_iface_rate_limit(
    iface: InterfaceInfo,
    iface_limits_map: dict[str, int] | None,
) -> int | None:
    val = _match_iface_key(iface, iface_limits_map)
    return val if (val is not None and val > 0) else None


class AsyncTokenBucket:
    """Shared asyncio token-bucket rate limiter supporting live rate updates."""

    def __init__(self, rate_bps: int = 0) -> None:
        self._rate_bps = max(0, int(rate_bps))
        self._tokens = float(self._capacity())
        self._last = time.monotonic()
        self._lock = asyncio.Lock()

    @property
    def rate_bps(self) -> int:
        return self._rate_bps

    def _capacity(self) -> int:
        if self._rate_bps <= 0:
            return 0
        return max(32 * 1024, int(self._rate_bps * 0.25))

    def set_rate(self, rate_bps: int) -> None:
        new_rate = max(0, int(rate_bps))
        self._rate_bps = new_rate
        cap = self._capacity()
        if self._tokens > cap:
            self._tokens = float(cap)
        self._last = time.monotonic()

    async def acquire(
        self,
        n_bytes: int,
        *,
        stop_event: asyncio.Event | None = None,
        done_event: asyncio.Event | None = None,
    ) -> None:
        if n_bytes <= 0 or self._rate_bps <= 0:
            return

        remaining = float(n_bytes)
        while remaining > 0.0:
            if (stop_event is not None and stop_event.is_set()) or (
                done_event is not None and done_event.is_set()
            ):
                return
            rate = self._rate_bps
            if rate <= 0:
                return
            async with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self._last)
                self._last = now
                cap = float(self._capacity())
                self._tokens = min(cap, self._tokens + elapsed * rate)
                if self._tokens >= 1.0:
                    take = min(remaining, self._tokens)
                    self._tokens -= take
                    remaining -= take
                    if remaining <= 0.0:
                        return
                wait_sec = min(0.1, max(0.005, (min(remaining, cap) - self._tokens) / rate))
            await asyncio.sleep(wait_sec)
