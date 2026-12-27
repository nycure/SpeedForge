from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
import contextlib
import importlib.util
import ipaddress
import socket
from urllib.parse import urljoin, urlparse, urlunparse

SENSITIVE_REQUEST_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})


def url_origin(url: str) -> tuple[str, str, int]:
    p = urlparse((url or "").strip())
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    port = p.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def is_ip_literal_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").strip()
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def strip_sensitive_headers(headers: dict[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    return {k: v for k, v in headers.items() if k.lower() not in SENSITIVE_REQUEST_HEADERS}

import aiohttp
import aiohttp.abc

from .interfaces import make_connector
from .models import DEFAULT_USER_AGENT, DownloadError, InterfaceInfo
from .resolver import resolve_host_for_interface


class BackendResponseError(Exception):
    def __init__(self, status: int, message: str = "", headers: Mapping[str, str] | None = None) -> None:
        super().__init__(f"HTTP {status}: {message}" if message else f"HTTP {status}")
        self.status = status
        self.reason = message
        self.headers = headers or {}


class BackendDisconnectedError(Exception):
    """Raised when the remote server disconnects unexpectedly."""


class BackendTimeoutError(TimeoutError):
    """Raised when a backend connect/read times out."""


class BackendNetworkError(OSError):
    """Raised on transient socket/transport failures."""


def _filter_cookie_jar(cookies_obj: object, url: str) -> dict[str, str]:
    """Filter an http.cookiejar-backed cookie store strictly by domain, path, scheme, and expiry."""
    jar = getattr(cookies_obj, "jar", None)
    if jar is None:
        return {}
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return {}
    req_path = parsed.path or "/"
    is_https = parsed.scheme.lower() == "https"
    matched: dict[str, str] = {}
    for cookie in jar:
        try:
            if cookie.is_expired():
                continue
            if getattr(cookie, "secure", False) and not is_https:
                continue
            c_domain = (getattr(cookie, "domain", "") or "").lower()
            if c_domain:
                bare = c_domain.lstrip(".")
                if getattr(cookie, "domain_specified", False) or c_domain.startswith("."):
                    if host != bare and not host.endswith("." + bare):
                        continue
                elif host != bare:
                    continue
            c_path = getattr(cookie, "path", "/") or "/"
            if c_path != "/":
                c_prefix = c_path.rstrip("/")
                if req_path != c_prefix and not req_path.startswith(c_prefix + "/"):
                    continue
            matched[cookie.name] = "" if cookie.value is None else str(cookie.value)
        except Exception:
            continue
    return matched


def is_backend_available(name: str) -> bool:
    key = name.lower()
    if key in ("auto", "aiohttp"):
        return True
    if key == "h2":
        return importlib.util.find_spec("httpx") is not None and importlib.util.find_spec("h2") is not None
    if key == "curl_cffi":
        return importlib.util.find_spec("curl_cffi") is not None
    return False


class _CaseInsensitiveHeaders:
    def __init__(self, raw: Mapping[str, str]) -> None:
        self._items = {k.lower(): v for k, v in raw.items()}

    def get(self, key: str, default: str | None = None) -> str | None:
        return self._items.get(key.lower(), default)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key.lower() in self._items


class UnifiedResponse:
    def __init__(
        self,
        *,
        status: int,
        reason: str,
        headers: Mapping[str, str],
        url: str,
        iter_fn,
        read_fn,
        close_fn,
    ) -> None:
        self.status = status
        self.reason = reason
        self.headers = _CaseInsensitiveHeaders(headers)
        self.url = url
        self._iter_fn = iter_fn
        self._read_fn = read_fn
        self._close_fn = close_fn

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise BackendResponseError(self.status, self.reason, self.headers._items)

    async def read(self) -> bytes:
        return await self._read_fn()

    def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        return self._iter_fn(size)

    def close(self) -> None:
        self._close_fn()


class BackendSession:
    name: str = "aiohttp"

    @contextlib.asynccontextmanager
    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        allow_redirects: bool = True,
    ) -> AsyncIterator[UnifiedResponse]:
        raise NotImplementedError
        yield  # pragma: no cover

    def update_cookies(self, cookies: dict[str, str]) -> None:
        pass

    def filter_cookies(self, url: str) -> dict[str, str]:
        return {}

    async def close(self) -> None:
        pass


class AiohttpBackendSession(BackendSession):
    name = "aiohttp"

    def __init__(
        self,
        iface: InterfaceInfo,
        limit: int,
        ssl_setting: bool,
        timeout_sec: float,
        headers: dict[str, str],
        resolver: aiohttp.abc.AbstractResolver | None = None,
        connect_timeout: float = 15.0,
        proxy: str | None = None,
        unsafe_cookies: bool = False,
    ) -> None:
        self._proxy: str | None = None
        if proxy:
            low = proxy.strip().lower()
            if low.startswith(("socks5://", "socks5h://", "socks4://", "socks4a://")):
                if importlib.util.find_spec("aiohttp_socks") is None:
                    raise DownloadError(
                        "SOCKS proxy with aiohttp requires 'aiohttp-socks' (run: pip install aiohttp-socks) "
                        "or use --backend h2 / curl_cffi."
                    )
                from aiohttp_socks import ProxyConnector

                connector = ProxyConnector.from_url(proxy, limit=limit, ssl=ssl_setting)
            else:
                self._proxy = proxy.strip()
                # Do not bind local_addr=(iface.ip, 0) when using an HTTP/HTTPS proxy (fails for localhost proxies)
                connector = aiohttp.TCPConnector(
                    limit=limit,
                    limit_per_host=limit,
                    ssl=ssl_setting,
                    keepalive_timeout=60,
                    enable_cleanup_closed=True,
                    ttl_dns_cache=300,
                )
        else:
            connector = make_connector(
                iface, limit=limit, ssl_setting=ssl_setting, resolver=resolver
            )
        timeout = aiohttp.ClientTimeout(
            total=None, connect=30, sock_connect=connect_timeout, sock_read=timeout_sec
        )
        self._session = aiohttp.ClientSession(
            connector=connector,
            headers=headers,
            timeout=timeout,
            read_bufsize=512 * 1024,
            cookie_jar=aiohttp.CookieJar(unsafe=bool(unsafe_cookies)),
        )

    @contextlib.asynccontextmanager
    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        allow_redirects: bool = True,
    ) -> AsyncIterator[UnifiedResponse]:
        try:
            req_kw = {"headers": headers, "allow_redirects": allow_redirects}
            if self._proxy:
                req_kw["proxy"] = self._proxy
            async with self._session.request(method, url, **req_kw) as resp:
                hdrs = {k: v for k, v in resp.headers.items()}
                yield UnifiedResponse(
                    status=resp.status,
                    reason=resp.reason or "",
                    headers=hdrs,
                    url=str(resp.url),
                    iter_fn=resp.content.iter_chunked,
                    read_fn=resp.read,
                    close_fn=resp.close,
                )
        except aiohttp.ServerDisconnectedError as exc:
            raise BackendDisconnectedError(str(exc)) from exc
        except (aiohttp.ServerTimeoutError, asyncio.TimeoutError) as exc:
            raise BackendTimeoutError(str(exc)) from exc
        except (aiohttp.ClientConnectorError, aiohttp.ClientOSError, aiohttp.ClientPayloadError, OSError) as exc:
            raise BackendNetworkError(str(exc)) from exc
        except aiohttp.ClientResponseError as exc:
            raise BackendResponseError(exc.status, exc.message) from exc

    def update_cookies(self, cookies: dict[str, str]) -> None:
        if cookies:
            self._session.cookie_jar.update_cookies(cookies)

    def filter_cookies(self, url: str) -> dict[str, str]:
        try:
            from yarl import URL

            filtered = self._session.cookie_jar.filter_cookies(URL(url))
            return {k: morsel.value for k, morsel in filtered.items()}
        except Exception:
            return {}

    async def close(self) -> None:
        await self._session.close()


class HttpxH2BackendSession(BackendSession):
    name = "h2"

    def __init__(
        self,
        iface: InterfaceInfo,
        limit: int,
        ssl_setting: bool,
        timeout_sec: float,
        headers: dict[str, str],
        connect_timeout: float = 15.0,
        proxy: str | None = None,
        per_iface_dns: bool = False,
        use_doh: bool = False,
    ) -> None:
        if not is_backend_available("h2"):
            raise DownloadError("HTTP/2 backend requires 'httpx' and 'h2'. Run: pip install h2")
        import httpx

        self._iface = iface
        self._proxy = proxy.strip() if proxy else None
        self._per_iface_dns = bool(per_iface_dns and not self._proxy)
        self._use_doh = bool(use_doh)
        self._dns_cache: dict[str, str] = {}

        if self._proxy:
            self._client = httpx.AsyncClient(
                proxy=self._proxy,
                headers=headers,
                verify=ssl_setting,
                http2=True,
                trust_env=False,
                follow_redirects=True,
                timeout=httpx.Timeout(None, connect=connect_timeout, read=timeout_sec),
            )
        else:
            transport = httpx.AsyncHTTPTransport(
                http2=True,
                verify=ssl_setting,
                trust_env=False,
                local_address=iface.ip,
                limits=httpx.Limits(max_connections=limit, max_keepalive_connections=limit),
            )
            self._client = httpx.AsyncClient(
                transport=transport,
                headers=headers,
                verify=ssl_setting,
                http2=True,
                trust_env=False,
                follow_redirects=True,
                timeout=httpx.Timeout(None, connect=connect_timeout, read=timeout_sec),
            )

    async def _prepare_dns_pinned(
        self, url: str, headers: dict[str, str] | None
    ) -> tuple[str, dict[str, str] | None, dict[str, object] | None]:
        if not self._per_iface_dns or not self._iface.dns_servers:
            return url, headers, None
        parsed = urlparse(url)
        host = parsed.hostname
        if not host:
            return url, headers, None
        # Skip literal IPs
        try:
            import ipaddress

            ipaddress.ip_address(host.split("%")[0])
            return url, headers, None
        except ValueError:
            pass
        pinned_ip = self._dns_cache.get(host)
        if not pinned_ip:
            fam = socket.AF_INET6 if self._iface.family == socket.AF_INET6 else socket.AF_INET
            ips = await resolve_host_for_interface(
                host, self._iface, family=fam, use_doh=self._use_doh
            )
            if not ips:
                return url, headers, None
            pinned_ip = ips[0]
            self._dns_cache[host] = pinned_ip
        host_fmt = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
        netloc = f"{host_fmt}:{parsed.port}" if parsed.port else host_fmt
        pinned_url = urlunparse(parsed._replace(netloc=netloc))
        merged_headers = dict(headers or {})
        if not any(k.lower() == "host" for k in merged_headers):
            merged_headers["Host"] = f"{host}:{parsed.port}" if parsed.port else host
        ext = {"sni_hostname": host} if parsed.scheme.lower() == "https" else None
        return pinned_url, merged_headers, ext

    @contextlib.asynccontextmanager
    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        allow_redirects: bool = True,
    ) -> AsyncIterator[UnifiedResponse]:
        import httpx

        cur_method = method.upper()
        cur_url = url
        cur_headers = dict(headers) if headers else None
        max_redirects = 10 if allow_redirects else 0
        hops = 0

        try:
            while True:
                req_url, req_headers, ext = await self._prepare_dns_pinned(cur_url, cur_headers)
                is_pinned = (req_url != cur_url) or (ext is not None)
                stream_kw: dict[str, object] = {
                    "headers": req_headers,
                    "follow_redirects": allow_redirects if not is_pinned else False,
                }
                if ext is not None:
                    stream_kw["extensions"] = ext

                async with self._client.stream(cur_method, req_url, **stream_kw) as resp:
                    if (
                        is_pinned
                        and allow_redirects
                        and resp.status_code in (301, 302, 303, 307, 308)
                        and hops < max_redirects
                    ):
                        loc = resp.headers.get("location")
                        if loc:
                            next_url = urljoin(cur_url, loc)
                            old_p = urlparse(cur_url)
                            new_p = urlparse(next_url)
                            old_origin = (
                                old_p.scheme.lower(),
                                (old_p.hostname or "").lower(),
                                old_p.port or (443 if old_p.scheme.lower() == "https" else 80),
                            )
                            new_origin = (
                                new_p.scheme.lower(),
                                (new_p.hostname or "").lower(),
                                new_p.port or (443 if new_p.scheme.lower() == "https" else 80),
                            )
                            is_cross_origin = old_origin != new_origin
                            is_downgrade = old_p.scheme.lower() == "https" and new_p.scheme.lower() == "http"
                            hops += 1
                            cur_url = next_url
                            if cur_headers:
                                drop = {"host"}
                                if is_cross_origin or is_downgrade:
                                    drop.update({"authorization", "proxy-authorization", "cookie"})
                                cur_headers = {
                                    k: v for k, v in cur_headers.items() if k.lower() not in drop
                                }
                            if resp.status_code == 303 or (
                                resp.status_code in (301, 302) and cur_method not in ("GET", "HEAD")
                            ):
                                cur_method = "GET"
                            continue

                    hdrs = {k: v for k, v in resp.headers.items()}
                    final_url = cur_url if is_pinned else str(resp.url)

                    async def _iter(sz: int) -> AsyncIterator[bytes]:
                        try:
                            async for chunk in resp.aiter_bytes(sz):
                                yield chunk
                        except httpx.TimeoutException as exc:
                            raise BackendTimeoutError(str(exc)) from exc
                        except httpx.RemoteProtocolError as exc:
                            raise BackendDisconnectedError(str(exc)) from exc
                        except (httpx.TransportError, OSError) as exc:
                            raise BackendNetworkError(str(exc)) from exc

                    async def _read() -> bytes:
                        return await resp.aread()

                    def _close() -> None:
                        # Exiting stream context closes underlying stream
                        pass

                    yield UnifiedResponse(
                        status=resp.status_code,
                        reason=resp.reason_phrase or "",
                        headers=hdrs,
                        url=final_url,
                        iter_fn=_iter,
                        read_fn=_read,
                        close_fn=_close,
                    )
                    return
        except httpx.TimeoutException as exc:
            raise BackendTimeoutError(str(exc)) from exc
        except httpx.RemoteProtocolError as exc:
            raise BackendDisconnectedError(str(exc)) from exc
        except (httpx.TransportError, OSError) as exc:
            raise BackendNetworkError(str(exc)) from exc

    def update_cookies(self, cookies: dict[str, str]) -> None:
        if cookies:
            self._client.cookies.update(cookies)

    def filter_cookies(self, url: str) -> dict[str, str]:
        try:
            return _filter_cookie_jar(self._client.cookies, url)
        except Exception:
            return {}

    async def close(self) -> None:
        await self._client.aclose()


class CurlCffiBackendSession(BackendSession):
    name = "curl_cffi"

    def __init__(
        self,
        iface: InterfaceInfo,
        limit: int,
        ssl_setting: bool,
        timeout_sec: float,
        headers: dict[str, str],
        impersonate: str = "chrome",
        connect_timeout: float = 15.0,
        proxy: str | None = None,
        per_iface_dns: bool = False,
        use_doh: bool = False,
    ) -> None:
        if not is_backend_available("curl_cffi"):
            raise DownloadError(
                "Browser-TLS backend requires 'curl_cffi'. Run: pip install curl_cffi"
            )
        from curl_cffi.requests import AsyncSession

        clean_headers = {k: v for k, v in headers.items() if k.lower() != "accept-encoding"}
        # Let impersonate manage default browser User-Agent unless user provided non-default UA
        if clean_headers.get("User-Agent") == DEFAULT_USER_AGENT:
            clean_headers.pop("User-Agent", None)
        dns_list = (
            [d for d in iface.dns_servers]
            if per_iface_dns and iface.dns_servers and not proxy
            else None
        )
        sess_kw: dict[str, object] = {
            "impersonate": impersonate,
            "verify": ssl_setting,
            "trust_env": False,
            "max_clients": max(limit, 4),
            "allow_redirects": True,
            "timeout": (connect_timeout, timeout_sec),
            "headers": clean_headers,
        }
        if proxy:
            p = proxy.strip()
            sess_kw["proxies"] = {"http": p, "https": p}
        else:
            sess_kw["interface"] = iface.ip
            if dns_list:
                sess_kw["dns"] = dns_list
        self._session = AsyncSession(**sess_kw)

    @contextlib.asynccontextmanager
    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        allow_redirects: bool = True,
    ) -> AsyncIterator[UnifiedResponse]:
        from curl_cffi.requests import errors as curl_errors

        try:
            async with self._session.stream(
                method,
                url,
                headers=headers,
                allow_redirects=allow_redirects,
                accept_encoding="identity",
            ) as resp:
                hdrs = {k: str(v) for k, v in resp.headers.items()}

                async def _iter(sz: int) -> AsyncIterator[bytes]:
                    try:
                        async for chunk in resp.aiter_content(chunk_size=sz):
                            if chunk:
                                yield chunk
                    except curl_errors.RequestsError as exc:
                        msg = str(exc).lower()
                        if "timed out" in msg or "timeout" in msg:
                            raise BackendTimeoutError(str(exc)) from exc
                        raise BackendNetworkError(str(exc)) from exc

                async def _read() -> bytes:
                    return await resp.acontent()

                def _close() -> None:
                    pass

                yield UnifiedResponse(
                    status=int(resp.status_code),
                    reason=str(getattr(resp, "reason", "") or ""),
                    headers=hdrs,
                    url=str(resp.url),
                    iter_fn=_iter,
                    read_fn=_read,
                    close_fn=_close,
                )
        except curl_errors.RequestsError as exc:
            msg = str(exc).lower()
            if "timed out" in msg or "timeout" in msg:
                raise BackendTimeoutError(str(exc)) from exc
            if "empty reply" in msg or "reset" in msg or "closed" in msg:
                raise BackendDisconnectedError(str(exc)) from exc
            raise BackendNetworkError(str(exc)) from exc

    def update_cookies(self, cookies: dict[str, str]) -> None:
        if cookies:
            self._session.cookies.update(cookies)

    def filter_cookies(self, url: str) -> dict[str, str]:
        try:
            return _filter_cookie_jar(self._session.cookies, url)
        except Exception:
            return {}

    async def close(self) -> None:
        await self._session.close()


def create_backend_session(
    backend_name: str,
    *,
    iface: InterfaceInfo,
    limit: int,
    ssl_setting: bool,
    timeout_sec: float,
    headers: dict[str, str],
    resolver: aiohttp.abc.AbstractResolver | None = None,
    connect_timeout: float = 15.0,
    proxy: str | None = None,
    per_iface_dns: bool = False,
    use_doh: bool = False,
    unsafe_cookies: bool = False,
) -> BackendSession:
    key = backend_name.lower()
    if key in ("auto", "aiohttp"):
        return AiohttpBackendSession(
            iface=iface,
            limit=limit,
            ssl_setting=ssl_setting,
            timeout_sec=timeout_sec,
            headers=headers,
            resolver=resolver,
            connect_timeout=connect_timeout,
            proxy=proxy,
            unsafe_cookies=unsafe_cookies,
        )
    if key == "h2":
        return HttpxH2BackendSession(
            iface=iface,
            limit=limit,
            ssl_setting=ssl_setting,
            timeout_sec=timeout_sec,
            headers=headers,
            connect_timeout=connect_timeout,
            proxy=proxy,
            per_iface_dns=per_iface_dns,
            use_doh=use_doh,
        )
    if key == "curl_cffi":
        return CurlCffiBackendSession(
            iface=iface,
            limit=limit,
            ssl_setting=ssl_setting,
            timeout_sec=timeout_sec,
            headers=headers,
            connect_timeout=connect_timeout,
            proxy=proxy,
            per_iface_dns=per_iface_dns,
            use_doh=use_doh,
        )
    raise DownloadError(f"Unknown backend {backend_name!r}; expected auto, aiohttp, h2, or curl_cffi")
