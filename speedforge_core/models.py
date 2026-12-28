from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
import socket

APP_NAME = "SpeedForge"
APP_VERSION = "1.4.6"
GITHUB_REPO = "nycure/SpeedForge"

DEFAULT_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
FALLBACK_USER_AGENTS = ("curl/8.11.0", "dual_dl/1.0")

# Virtual, tunnel, and non-WAN adapter keywords ignored by default auto-detection
IGNORED_ADAPTERS = (
    "loopback",
    "vmware",
    "vmnet",
    "virtualbox",
    "vbox",
    "vethernet",
    "hyper-v",
    "wsl",
    "docker",
    "br-",
    "veth",
    "tailscale",
    "zerotier",
    "nordlynx",
    "wireguard",
    "proton",
    "mullvad",
    "openvpn",
    "hamachi",
    "radmin",
    "npcap",
    "tun",
    "tap",
    "ppp",
    "teredo",
    "isatap",
    "6to4",
    "bluetooth",
)

WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

META_VERSION = 1
STREAM_READ_SIZE = 262144  # 256 KB network read chunks
WRITE_BUFFER_SIZE = 1048576  # 1 MB write batching
MIN_TAIL_SPLIT_BYTES = 1024 * 1024  # 1 MB minimum remaining to split a tail chunk
IP_UNICAST_IF = 31
IPV6_UNICAST_IF = 31


class DownloadError(Exception):
    """Structured fatal error during probing or downloading."""


@dataclass(frozen=True)
class InterfaceInfo:
    name: str
    ip: str
    speed_mbps: int = 0
    if_index: int | None = None
    dns_servers: tuple[str, ...] = ()

    @property
    def family(self) -> socket.AddressFamily:
        addr = ipaddress.ip_address(self.ip)
        return socket.AF_INET6 if addr.version == 6 else socket.AF_INET

    @property
    def short_name(self) -> str:
        return (self.name[:14] + "..") if len(self.name) > 16 else self.name


@dataclass(frozen=True)
class ContentRangeInfo:
    start: int | None
    end: int | None
    total: int | None


@dataclass
class ProbeResult:
    final_url: str
    total_size: int | None
    supports_ranges: bool
    filename: str
    etag: str
    last_modified: str
    content_type: str
    status: int
    cookies: dict[str, str] = field(default_factory=dict)
    effective_user_agent: str = DEFAULT_USER_AGENT
    effective_backend: str = "aiohttp"
    source_url: str = ""


@dataclass
class MirrorTarget:
    source_url: str
    final_url: str
    cookies: dict[str, str] = field(default_factory=dict)
    ema_bps: float = 0.0
    consecutive_errors: int = 0
    cooldown_until: float = 0.0
    permanently_blocked: bool = False

    def is_available(self, now: float) -> bool:
        return not self.permanently_blocked and now >= self.cooldown_until
