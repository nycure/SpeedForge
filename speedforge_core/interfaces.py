from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wintypes
import ipaddress
import socket
import struct
import sys

import aiohttp
import aiohttp.abc
import psutil

from .models import (
    IGNORED_ADAPTERS,
    IPV6_UNICAST_IF,
    IP_UNICAST_IF,
    DownloadError,
    InterfaceInfo,
)


def get_windows_if_index_map() -> dict[str, int]:
    """Return {ipv4_address: windows_interface_index} via iphlpapi.GetIpAddrTable."""
    if sys.platform != "win32":
        return {}
    try:
        class MIB_IPADDRROW(ctypes.Structure):
            _fields_ = [
                ("dwAddr", wintypes.DWORD),
                ("dwIndex", wintypes.DWORD),
                ("dwMask", wintypes.DWORD),
                ("dwBCastAddr", wintypes.DWORD),
                ("dwReasmSize", wintypes.DWORD),
                ("unused1", ctypes.c_ushort),
                ("wType", ctypes.c_ushort),
            ]

        iphlpapi = ctypes.WinDLL("iphlpapi")
        size = wintypes.ULONG(0)
        iphlpapi.GetIpAddrTable(None, ctypes.byref(size), False)
        if size.value < 4:
            return {}
        buf = (ctypes.c_ubyte * size.value)()
        ret = iphlpapi.GetIpAddrTable(buf, ctypes.byref(size), False)
        if ret != 0:
            return {}
        num_entries = ctypes.c_uint32.from_buffer(buf).value
        row_size = ctypes.sizeof(MIB_IPADDRROW)
        max_rows = (len(buf) - 4) // row_size
        count = min(num_entries, max_rows)
        rows_ptr = ctypes.cast(
            ctypes.addressof(buf) + 4, ctypes.POINTER(MIB_IPADDRROW)
        )
        mapping: dict[str, int] = {}
        for i in range(count):
            row = rows_ptr[i]
            raw_ip = ctypes.string_at(ctypes.addressof(row), 4)
            ip_str = socket.inet_ntop(socket.AF_INET, raw_ip)
            mapping[ip_str] = int(row.dwIndex)
        return mapping
    except OSError:
        return {}


def _sockaddr_to_ip(sa_ptr) -> str | None:
    if not sa_ptr:
        return None
    fam = sa_ptr.contents.sa_family
    if fam == socket.AF_INET:
        raw = ctypes.string_at(ctypes.addressof(sa_ptr.contents) + 4, 4)
        return socket.inet_ntop(socket.AF_INET, raw)
    if fam == socket.AF_INET6:
        raw = ctypes.string_at(ctypes.addressof(sa_ptr.contents) + 8, 16)
        ip6 = socket.inet_ntop(socket.AF_INET6, raw)
        # Skip site-local Windows fec0:: default DNS placeholders
        if ip6.lower().startswith("fec0:"):
            return None
        return ip6
    return None


def get_windows_adapter_maps() -> tuple[dict[str, int], dict[int, tuple[str, ...]]]:
    """Return ({ip: if_index}, {if_index: (dns_server_ip, ...)}) via GetAdaptersAddresses."""
    if sys.platform != "win32":
        return {}, {}
    try:
        class SOCKADDR(ctypes.Structure):
            _fields_ = [("sa_family", ctypes.c_ushort), ("sa_data", ctypes.c_byte * 14)]

        class SOCKET_ADDRESS(ctypes.Structure):
            _fields_ = [("lpSockaddr", ctypes.POINTER(SOCKADDR)), ("iSockaddrLength", ctypes.c_int)]

        class IP_ADAPTER_UNICAST_ADDRESS_LH(ctypes.Structure):
            pass

        IP_ADAPTER_UNICAST_ADDRESS_LH._fields_ = [
            ("Length", wintypes.ULONG),
            ("Flags", wintypes.DWORD),
            ("Next", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS_LH)),
            ("Address", SOCKET_ADDRESS),
        ]

        class IP_ADAPTER_DNS_SERVER_ADDRESS_XP(ctypes.Structure):
            pass

        IP_ADAPTER_DNS_SERVER_ADDRESS_XP._fields_ = [
            ("Length", wintypes.ULONG),
            ("Reserved", wintypes.DWORD),
            ("Next", ctypes.POINTER(IP_ADAPTER_DNS_SERVER_ADDRESS_XP)),
            ("Address", SOCKET_ADDRESS),
        ]

        class IP_ADAPTER_ADDRESSES_PARTIAL(ctypes.Structure):
            pass

        IP_ADAPTER_ADDRESSES_PARTIAL._fields_ = [
            ("Length", wintypes.ULONG),
            ("IfIndex", wintypes.DWORD),
            ("Next", ctypes.POINTER(IP_ADAPTER_ADDRESSES_PARTIAL)),
            ("AdapterName", ctypes.c_char_p),
            ("FirstUnicastAddress", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS_LH)),
            ("FirstAnycastAddress", ctypes.c_void_p),
            ("FirstMulticastAddress", ctypes.c_void_p),
            ("FirstDnsServerAddress", ctypes.POINTER(IP_ADAPTER_DNS_SERVER_ADDRESS_XP)),
            ("DnsSuffix", wintypes.LPWSTR),
            ("Description", wintypes.LPWSTR),
            ("FriendlyName", wintypes.LPWSTR),
            ("PhysicalAddress", ctypes.c_ubyte * 8),
            ("PhysicalAddressLength", wintypes.DWORD),
            ("Flags", wintypes.DWORD),
            ("Mtu", wintypes.DWORD),
            ("IfType", wintypes.DWORD),
            ("OperStatus", ctypes.c_int),
            ("Ipv6IfIndex", wintypes.DWORD),
        ]

        iphlpapi = ctypes.WinDLL("iphlpapi")
        size = wintypes.ULONG(32768)
        buf = (ctypes.c_ubyte * size.value)()
        ret = iphlpapi.GetAdaptersAddresses(socket.AF_UNSPEC, 0, None, buf, ctypes.byref(size))
        if ret == 111 and size.value > 0:  # ERROR_BUFFER_OVERFLOW
            buf = (ctypes.c_ubyte * size.value)()
            ret = iphlpapi.GetAdaptersAddresses(socket.AF_UNSPEC, 0, None, buf, ctypes.byref(size))
        if ret != 0:
            return {}, {}

        ip_to_idx: dict[str, int] = {}
        dns_map: dict[int, tuple[str, ...]] = {}
        min_v6_len = ctypes.sizeof(IP_ADAPTER_ADDRESSES_PARTIAL)
        ptr = ctypes.cast(buf, ctypes.POINTER(IP_ADAPTER_ADDRESSES_PARTIAL))
        while ptr:
            item = ptr.contents
            if_idx_v4 = int(item.IfIndex)
            if_idx_v6 = int(item.Ipv6IfIndex) if item.Length >= min_v6_len else 0
            up = item.FirstUnicastAddress
            while up:
                uip = _sockaddr_to_ip(up.contents.Address.lpSockaddr)
                if uip and uip not in ip_to_idx:
                    is_v6 = ":" in uip
                    chosen = if_idx_v6 if is_v6 and if_idx_v6 > 0 else if_idx_v4
                    if chosen > 0:
                        ip_to_idx[uip] = chosen
                up = up.contents.Next
            servers: list[str] = []
            dp = item.FirstDnsServerAddress
            while dp:
                dip = _sockaddr_to_ip(dp.contents.Address.lpSockaddr)
                if dip and dip not in servers:
                    servers.append(dip)
                dp = dp.contents.Next
            if servers:
                for idx_key in (if_idx_v4, if_idx_v6):
                    if idx_key > 0:
                        dns_map[idx_key] = tuple(servers)
            ptr = item.Next
        return ip_to_idx, dns_map
    except OSError:
        return {}, {}


def get_windows_dns_map() -> dict[int, tuple[str, ...]]:
    """Return {windows_if_index: (dns_server_ip, ...)} via GetAdaptersAddresses."""
    _, dns_map = get_windows_adapter_maps()
    return dns_map


def is_usable_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str.split("%")[0])
    except ValueError:
        return False
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return False
    if addr.version == 6 and getattr(addr, "is_site_local", False):
        return False
    return True


def detect_interfaces(
    include_virtual: bool = False,
    include_ipv6: bool = False,
) -> list[InterfaceInfo]:
    """Auto-detect active IPv4 (and optionally IPv6-only) network interfaces."""
    stats = psutil.net_if_stats()
    addrs = psutil.net_if_addrs()
    if_indices = get_windows_if_index_map()
    adapter_indices, dns_map = get_windows_adapter_maps()
    merged_indices = {**adapter_indices, **if_indices}
    seen_ips: set[str] = set()
    active: list[InterfaceInfo] = []

    for name, addr_list in addrs.items():
        st = stats.get(name)
        if not st or not st.isup:
            continue
        lower_name = name.lower()
        if not include_virtual and any(bad in lower_name for bad in IGNORED_ADAPTERS):
            continue

        chosen_ip: str | None = None
        for addr in addr_list:
            if addr.family == socket.AF_INET:
                ip = addr.address
                if is_usable_ip(ip) and ip not in seen_ips:
                    chosen_ip = ip
                    break

        if chosen_ip is None and include_ipv6:
            for addr in addr_list:
                if addr.family == socket.AF_INET6:
                    ip6 = addr.address.split("%")[0]
                    if is_usable_ip(ip6) and ip6 not in seen_ips:
                        chosen_ip = ip6
                        break

        if chosen_ip is not None:
            seen_ips.add(chosen_ip)
            if_idx = merged_indices.get(chosen_ip)
            active.append(
                InterfaceInfo(
                    name=name,
                    ip=chosen_ip,
                    speed_mbps=int(st.speed or 0),
                    if_index=if_idx,
                    dns_servers=dns_map.get(if_idx, ()) if if_idx is not None else (),
                )
            )

    return active


def all_local_ips() -> dict[str, tuple[str, int]]:
    """Return {ip: (adapter_name, speed_mbps)} for all local interfaces currently UP."""
    stats = psutil.net_if_stats()
    addrs = psutil.net_if_addrs()
    found: dict[str, tuple[str, int]] = {}
    for name, addr_list in addrs.items():
        st = stats.get(name)
        if not st or not st.isup:
            continue
        for addr in addr_list:
            if addr.family in (socket.AF_INET, socket.AF_INET6):
                ip = addr.address.split("%")[0]
                if ip not in found:
                    found[ip] = (name, int(st.speed or 0))
    return found


def resolve_requested_interfaces(
    ips_arg: list[str] | None,
    iface_filters: list[str] | None,
    include_virtual: bool,
    include_ipv6: bool = False,
) -> list[InterfaceInfo]:
    if_indices = get_windows_if_index_map()
    adapter_indices, dns_map = get_windows_adapter_maps()
    merged_indices = {**adapter_indices, **if_indices}

    if ips_arg:
        local_map = all_local_ips()
        result: list[InterfaceInfo] = []
        seen: set[str] = set()
        for idx, raw_ip in enumerate(ips_arg, start=1):
            try:
                ip_obj = ipaddress.ip_address(raw_ip.strip())
            except ValueError as exc:
                raise DownloadError(f"Invalid IP address in --ips: {raw_ip!r}") from exc
            ip_norm = str(ip_obj)
            if ip_norm in seen:
                continue
            if local_map and ip_norm not in local_map:
                can_bind = False
                family = socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET
                try:
                    with socket.socket(family, socket.SOCK_STREAM) as probe_sock:
                        probe_sock.bind((ip_norm, 0))
                        can_bind = True
                except OSError:
                    can_bind = False
                if not can_bind:
                    avail = ", ".join(f"{ip} ({name})" for ip, (name, _) in local_map.items())
                    raise DownloadError(
                        f"IP {ip_norm} is not assigned to an active local adapter. "
                        f"Active local IPs: {avail or 'none'}"
                    )
            seen.add(ip_norm)
            adapter_name, speed = local_map.get(ip_norm, (f"Manual-{idx}", 0))
            if_idx = merged_indices.get(ip_norm)
            result.append(
                InterfaceInfo(
                    name=adapter_name,
                    ip=ip_norm,
                    speed_mbps=speed,
                    if_index=if_idx,
                    dns_servers=dns_map.get(if_idx, ()) if if_idx is not None else (),
                )
            )
        return result

    detected = (
        detect_interfaces(include_virtual=include_virtual, include_ipv6=True)
        if include_ipv6
        else detect_interfaces(include_virtual=include_virtual)
    )
    if iface_filters:
        filters_lower = [f.lower() for f in iface_filters]
        filtered = [
            iface
            for iface in detected
            if any(f in iface.name.lower() or f == iface.ip.lower() for f in filters_lower)
        ]
        if not filtered:
            names = ", ".join(f"{i.name} ({i.ip})" for i in detected) or "none"
            raise DownloadError(
                f"No active interfaces matched --interfaces {iface_filters}. "
                f"Detected: {names}"
            )
        return filtered

    return detected


def make_socket_factory(iface: InterfaceInfo):
    """Build a socket_factory that pins Windows sockets to iface.if_index."""
    local_addr_obj = ipaddress.ip_address(iface.ip)
    if_index = iface.if_index

    def socket_factory(addr_info: tuple) -> socket.socket:
        family, sock_type, proto, _, sockaddr = addr_info
        sock = socket.socket(family=family, type=sock_type, proto=proto)
        if sock_type == socket.SOCK_STREAM:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if (
            sys.platform == "win32"
            and if_index is not None
            and not local_addr_obj.is_loopback
        ):
            try:
                dest_ip = ipaddress.ip_address(sockaddr[0].split("%")[0])
                if not dest_ip.is_loopback:
                    if family == socket.AF_INET:
                        sock.setsockopt(
                            socket.IPPROTO_IP,
                            IP_UNICAST_IF,
                            struct.pack("!I", if_index),
                        )
                    elif family == socket.AF_INET6:
                        sock.setsockopt(
                            socket.IPPROTO_IPV6,
                            IPV6_UNICAST_IF,
                            struct.pack("=I", if_index),
                        )
            except (OSError, ValueError):
                pass
        return sock

    return socket_factory


def make_connector(
    iface: InterfaceInfo,
    limit: int,
    ssl_setting: bool,
    resolver: aiohttp.abc.AbstractResolver | None = None,
) -> aiohttp.TCPConnector:
    """Create an aiohttp TCPConnector pinned to a specific local IP and Windows NIC."""
    return aiohttp.TCPConnector(
        family=iface.family,
        local_addr=(iface.ip, 0),
        limit=limit,
        ssl=ssl_setting,
        resolver=resolver,
        keepalive_timeout=60,
        enable_cleanup_closed=True,
        ttl_dns_cache=300,
        socket_factory=make_socket_factory(iface),
    )
