from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import secrets
import socket
import struct
import time
from typing import Any
from urllib.parse import quote
import urllib.request

import aiohttp
import aiohttp.abc

from .interfaces import make_socket_factory
from .models import InterfaceInfo

_DNS_TYPE_A = 1
_DNS_TYPE_AAAA = 28
_DNS_CLASS_IN = 1


def build_dns_query(hostname: str, qtype: int = _DNS_TYPE_A, txid: int | None = None) -> tuple[int, bytes]:
    """Encode an RFC 1035 standard DNS UDP query packet."""
    tid = txid if txid is not None else secrets.randbelow(0x10000)
    header = struct.pack("!HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    ascii_host = hostname.strip().encode("idna").decode("ascii").rstrip(".")
    labels = ascii_host.split(".")
    qname = b"".join(bytes([len(lbl.encode("ascii"))]) + lbl.encode("ascii") for lbl in labels if lbl) + b"\x00"
    question = qname + struct.pack("!HH", qtype, _DNS_CLASS_IN)
    return tid, header + question


def _skip_dns_name(packet: bytes, offset: int) -> int:
    n = len(packet)
    while offset < n:
        length = packet[offset]
        if length == 0:
            return offset + 1
        if (length & 0xC0) == 0xC0:
            if offset + 2 > n:
                raise ValueError("Truncated DNS compression pointer")
            return offset + 2
        offset += 1 + length
    raise ValueError("Truncated DNS name")


def parse_dns_response(packet: bytes, expected_txid: int, expected_qtype: int = _DNS_TYPE_A) -> tuple[list[str], int]:
    """Parse A/AAAA addresses and minimum TTL from an RFC 1035 DNS response."""
    if len(packet) < 12:
        raise ValueError("DNS packet shorter than header")
    txid, flags, qdcount, ancount, _, _ = struct.unpack("!HHHHHH", packet[:12])
    if txid != expected_txid:
        raise ValueError("DNS transaction ID mismatch")
    rcode = flags & 0x000F
    if rcode != 0:
        raise ValueError(f"DNS error rcode={rcode}")

    offset = 12
    for _ in range(qdcount):
        offset = _skip_dns_name(packet, offset)
        if offset + 4 > len(packet):
            raise ValueError("Truncated DNS question")
        offset += 4

    ips: list[str] = []
    min_ttl = 60
    for _ in range(ancount):
        offset = _skip_dns_name(packet, offset)
        if offset + 10 > len(packet):
            raise ValueError("Truncated DNS answer header")
        rtype, rclass, ttl, rdlength = struct.unpack("!HHIH", packet[offset : offset + 10])
        offset += 10
        if offset + rdlength > len(packet):
            raise ValueError("Truncated DNS rdata")
        rdata = packet[offset : offset + rdlength]
        offset += rdlength
        if rclass == _DNS_CLASS_IN and rtype == expected_qtype:
            if rtype == _DNS_TYPE_A and rdlength == 4:
                ips.append(socket.inet_ntop(socket.AF_INET, rdata))
                min_ttl = min(min_ttl, max(10, ttl))
            elif rtype == _DNS_TYPE_AAAA and rdlength == 16:
                ips.append(socket.inet_ntop(socket.AF_INET6, rdata))
                min_ttl = min(min_ttl, max(10, ttl))
    return ips, min_ttl


async def query_dns_over_interface(
    hostname: str,
    iface: InterfaceInfo,
    dns_server: str,
    qtype: int = _DNS_TYPE_A,
    timeout_sec: float = 2.5,
    dns_port: int = 53,
) -> tuple[list[str], int]:
    """Send a UDP DNS query pinned to iface.ip toward dns_server."""
    txid, query_bytes = build_dns_query(hostname, qtype=qtype)
    loop = asyncio.get_running_loop()

    dns_addr = ipaddress.ip_address(dns_server)
    family = socket.AF_INET6 if dns_addr.version == 6 else socket.AF_INET
    sock_factory = make_socket_factory(iface)
    sock = sock_factory((family, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", (dns_server, dns_port)))

    class _DnsProto(asyncio.DatagramProtocol):
        def __init__(self) -> None:
            self.fut: asyncio.Future[bytes] = loop.create_future()

        def datagram_received(self, data: bytes, addr: Any) -> None:
            if isinstance(addr, tuple) and len(addr) >= 2:
                src_ip, src_port = str(addr[0]), int(addr[1])
                if src_port != dns_port:
                    return
                with contextlib.suppress(ValueError):
                    if ipaddress.ip_address(src_ip) != dns_addr:
                        return
            if not self.fut.done():
                self.fut.set_result(data)

        def error_received(self, exc: Exception) -> None:
            if not self.fut.done():
                self.fut.set_exception(exc)

    transport = None
    try:
        sock.setblocking(False)
        local_bind_ip = iface.ip
        sock.bind((local_bind_ip, 0))
        transport, protocol = await loop.create_datagram_endpoint(
            _DnsProto, sock=sock
        )
        transport.sendto(query_bytes, (dns_server, dns_port))
        reply = await asyncio.wait_for(protocol.fut, timeout=timeout_sec)
        return parse_dns_response(reply, txid, expected_qtype=qtype)
    except BaseException:
        if transport is None:
            try:
                sock.close()
            except OSError:
                pass
        raise
    finally:
        if transport is not None:
            transport.close()


async def query_doh(
    hostname: str,
    *,
    qtype: int = _DNS_TYPE_A,
    endpoint: str = "https://1.1.1.1/dns-query",
    timeout_sec: float = 4.0,
) -> tuple[list[str], int]:
    """Resolve A/AAAA records via DNS-over-HTTPS (JSON wire format) as an opt-in fallback."""
    rtype_name = "AAAA" if qtype == _DNS_TYPE_AAAA else "A"
    url = f"{endpoint}?name={quote(hostname.strip().rstrip('.'))}&type={rtype_name}"

    def _fetch_sync() -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/dns-json", "User-Agent": "SpeedForge"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout_sec) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    payload = await asyncio.to_thread(_fetch_sync)
    if int(payload.get("Status", 1) or 0) != 0:
        return [], 60
    ips: list[str] = []
    min_ttl = 60
    for ans in payload.get("Answer") or []:
        if int(ans.get("type", 0) or 0) != qtype:
            continue
        data = str(ans.get("data") or "").strip()
        try:
            ipaddress.ip_address(data)
        except ValueError:
            continue
        ips.append(data)
        min_ttl = min(min_ttl, max(10, int(ans.get("TTL", 60) or 60)))
    return ips, min_ttl


async def resolve_host_for_interface(
    hostname: str,
    iface: InterfaceInfo,
    *,
    family: socket.AddressFamily = socket.AF_INET,
    dns_port: int = 53,
    use_doh: bool = False,
    doh_endpoint: str = "https://1.1.1.1/dns-query",
) -> list[str]:
    """Resolve hostname via adapter DNS servers (with optional DoH fallback), returning IP strings."""
    try:
        ip_obj = ipaddress.ip_address(hostname.split("%")[0])
        return [str(ip_obj)]
    except ValueError:
        pass
    qtype = _DNS_TYPE_AAAA if family == socket.AF_INET6 else _DNS_TYPE_A
    target_ver = 6 if qtype == _DNS_TYPE_AAAA else 4
    dns_candidates = [
        d for d in iface.dns_servers if ipaddress.ip_address(d).version == target_ver
    ]
    for dns_srv in dns_candidates:
        try:
            found, _ttl = await query_dns_over_interface(
                hostname, iface, dns_srv, qtype=qtype, dns_port=dns_port
            )
            if found:
                return found
        except Exception:
            continue
    if use_doh:
        try:
            found, _ttl = await query_doh(hostname, qtype=qtype, endpoint=doh_endpoint)
            if found:
                return found
        except Exception:
            pass
    return []


class InterfaceAwareResolver(aiohttp.abc.AbstractResolver):
    """Per-interface DNS resolver using adapter DNS servers with optional DoH and OS fallback."""

    def __init__(
        self,
        iface: InterfaceInfo,
        dns_port: int = 53,
        rotate_ips: bool = True,
        use_doh: bool = False,
        doh_endpoint: str = "https://1.1.1.1/dns-query",
    ) -> None:
        self.iface = iface
        self.dns_port = dns_port
        self.rotate_ips = rotate_ips
        self.use_doh = use_doh
        self.doh_endpoint = doh_endpoint
        self._fallback = aiohttp.ThreadedResolver()
        self._cache: dict[tuple[str, int], tuple[list[str], float]] = {}
        self._rr_index: dict[str, int] = {}

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[aiohttp.abc.ResolveResult]:
        # Literal IP addresses never need DNS
        try:
            ip_obj = ipaddress.ip_address(host.split("%")[0])
            return [
                {
                    "hostname": host,
                    "host": str(ip_obj),
                    "port": port,
                    "family": socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET,
                    "proto": socket.IPPROTO_TCP,
                    "flags": socket.AI_NUMERICHOST,
                }
            ]
        except ValueError:
            pass

        qtype = _DNS_TYPE_AAAA if family == socket.AF_INET6 else _DNS_TYPE_A
        dns_candidates = [
            d for d in self.iface.dns_servers
            if ipaddress.ip_address(d).version == (6 if qtype == _DNS_TYPE_AAAA else 4)
        ]

        now = time.monotonic()
        cached = self._cache.get((host, qtype))
        ips: list[str] = []
        if cached and now < cached[1]:
            ips = cached[0]
        elif dns_candidates:
            for dns_srv in dns_candidates:
                try:
                    found, ttl = await query_dns_over_interface(
                        host,
                        self.iface,
                        dns_srv,
                        qtype=qtype,
                        dns_port=self.dns_port,
                    )
                    if found:
                        ips = found
                        self._cache[(host, qtype)] = (found, now + min(ttl, 300))
                        break
                except Exception:
                    continue

        if not ips and self.use_doh:
            try:
                found, ttl = await query_doh(host, qtype=qtype, endpoint=self.doh_endpoint)
                if found:
                    ips = found
                    self._cache[(host, qtype)] = (found, now + min(ttl, 300))
            except Exception:
                pass

        if ips:
            ordered = list(ips)
            if self.rotate_ips and len(ordered) > 1:
                idx = self._rr_index.get(host, 0) % len(ordered)
                self._rr_index[host] = idx + 1
                ordered = ordered[idx:] + ordered[:idx]
            res_family = socket.AF_INET6 if qtype == _DNS_TYPE_AAAA else socket.AF_INET
            return [
                {
                    "hostname": host,
                    "host": ip,
                    "port": port,
                    "family": res_family,
                    "proto": socket.IPPROTO_TCP,
                    "flags": socket.AI_NUMERICHOST,
                }
                for ip in ordered
            ]

        return await self._fallback.resolve(host, port, family)

    async def close(self) -> None:
        await self._fallback.close()
