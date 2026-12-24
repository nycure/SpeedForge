import asyncio
import hashlib
import os
from pathlib import Path
import re
import socket
import sys

from aiohttp import web
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import dual_dl


# ---------------------------------------------------------------------------
# Helpers for local multi-interface mock HTTP servers
# ---------------------------------------------------------------------------

def _make_payload(size: int) -> bytes:
    """Deterministic pseudo-random binary payload for strict byte verification."""
    blocks = []
    counter = 0
    remaining = size
    while remaining > 0:
        h = hashlib.sha256(f"blk-{counter}".encode()).digest()
        take = min(len(h), remaining)
        blocks.append(h[:take])
        remaining -= take
        counter += 1
    return b"".join(blocks)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _loopback_ifaces(count: int = 2) -> list[dual_dl.InterfaceInfo]:
    ifaces = [dual_dl.InterfaceInfo(name="Loopback-1", ip="127.0.0.1", speed_mbps=1000)]
    if count >= 2:
        ifaces.append(dual_dl.InterfaceInfo(name="Loopback-2", ip="127.0.0.2", speed_mbps=1000))
    return ifaces


class LocalTestServer:
    """Async context manager running an aiohttp.web server bound to 127.0.0.1 & 127.0.0.2."""

    def __init__(self, app: web.Application) -> None:
        self.app = app
        self.runner: web.AppRunner | None = None
        self.port: int = 0

    async def __aenter__(self) -> "LocalTestServer":
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        site1 = web.TCPSite(self.runner, "127.0.0.1", self.port)
        await site1.start()
        try:
            site2 = web.TCPSite(self.runner, "127.0.0.2", self.port)
            await site2.start()
        except OSError:
            pass
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    def url(self, path: str = "/file.bin") -> str:
        return f"http://127.0.0.1:{self.port}{path}"


_RANGE_HEADER_RE = re.compile(r"^bytes=(\d+)-(\d*)$")


def _serve_range(payload: bytes, range_hdr: str | None, etag: str = '"v1"') -> web.Response:
    total = len(payload)
    if not range_hdr:
        return web.Response(
            body=payload,
            status=200,
            headers={
                "Accept-Ranges": "bytes",
                "ETag": etag,
                "Content-Type": "application/octet-stream",
            },
        )
    m = _RANGE_HEADER_RE.match(range_hdr.strip())
    if not m:
        return web.Response(status=416, headers={"Content-Range": f"bytes */{total}"})
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else total - 1
    if start >= total or end < start:
        return web.Response(status=416, headers={"Content-Range": f"bytes */{total}"})
    end = min(end, total - 1)
    slice_bytes = payload[start : end + 1]
    return web.Response(
        body=slice_bytes,
        status=206,
        headers={
            "Content-Range": f"bytes {start}-{end}/{total}",
            "Accept-Ranges": "bytes",
            "ETag": etag,
            "Content-Type": "application/octet-stream",
        },
    )


# ---------------------------------------------------------------------------
# Unit tests: RangeTracker, parsing, filename sanitization, resume validation
# ---------------------------------------------------------------------------

def test_range_tracker_merge_and_gaps():
    t = dual_dl.RangeTracker()
    t.add(100, 200)
    t.add(300, 400)
    t.add(200, 300)  # bridges adjacent
    t.add(50, 120)   # overlaps start
    assert t.intervals == [(50, 400)]
    assert t.completed_bytes() == 350
    assert t.missing_intervals(500) == [(0, 50), (400, 500)]
    assert not t.is_complete(500)

    t.add(0, 50)
    t.add(400, 500)
    assert t.is_complete(500)
    assert t.missing_intervals(500) == []


def test_range_tracker_from_list_validation():
    t = dual_dl.RangeTracker.from_list([[0, 100], [100, 250]], 300)
    assert t.intervals == [(0, 250)]

    with pytest.raises(ValueError):
        dual_dl.RangeTracker.from_list([[0, 350]], 300)
    with pytest.raises(ValueError):
        dual_dl.RangeTracker.from_list([[-1, 10]], 300)
    with pytest.raises(ValueError):
        dual_dl.RangeTracker.from_list([[10, 10]], 300)


def test_parse_content_range_variants():
    cr1 = dual_dl.parse_content_range("bytes 0-0/1073741824")
    assert cr1 == dual_dl.ContentRangeInfo(0, 0, 1073741824)

    cr2 = dual_dl.parse_content_range("Bytes 100-199/*")
    assert cr2 == dual_dl.ContentRangeInfo(100, 199, None)

    cr3 = dual_dl.parse_content_range("bytes */0")
    assert cr3 == dual_dl.ContentRangeInfo(None, None, 0)

    assert dual_dl.parse_content_range("bytes 200-100/500") is None
    assert dual_dl.parse_content_range("bytes 0-500/500") is None
    assert dual_dl.parse_content_range("invalid") is None


def test_content_disposition_and_windows_sanitization():
    cd1 = 'attachment; filename="evil:file?.zip"; filename*=UTF-8\'\'hello%20world%20%28v2%29.zip'
    assert dual_dl.extract_filename("https://example.com/dl?id=1", cd1) == "hello world (v2).zip"

    cd2 = 'attachment; filename="../../secret/CON.txt"'
    assert dual_dl.extract_filename("https://example.com/x", cd2) == "_CON.txt"

    assert dual_dl.sanitize_filename("nul") == "_nul"
    assert dual_dl.sanitize_filename("foo..  ") == "foo"
    assert dual_dl.sanitize_filename("a<b>c:d/e\\f|g?h*i") == "a_b_c_d_e_f_g_h_i"

    long_name = "x" * 250 + ".tar.gz"
    sanitized = dual_dl.sanitize_filename(long_name)
    assert len(sanitized) <= 200
    assert sanitized.endswith(".gz")


def test_resolve_output_paths_collision_and_resume(tmp_path: Path):
    existing = tmp_path / "movie.mp4"
    existing.write_bytes(b"already-here")

    final_p, part_p, _ = dual_dl.resolve_output_paths(
        str(tmp_path / "movie.mp4"), "ignored.bin", overwrite=False, restart=False
    )
    assert final_p == tmp_path / "movie (1).mp4"
    assert part_p == tmp_path / "movie (1).mp4.part"

    final_ow, _, _ = dual_dl.resolve_output_paths(
        str(tmp_path / "movie.mp4"), "ignored.bin", overwrite=True, restart=False
    )
    assert final_ow == existing

    final_dir, _, _ = dual_dl.resolve_output_paths(
        str(tmp_path) + os.sep, "detected.bin", overwrite=False, restart=False
    )
    assert final_dir == tmp_path / "detected.bin"

    resumable_target = tmp_path / "iso.img"
    resumable_part = tmp_path / "iso.img.part"
    resumable_meta = tmp_path / "iso.img.part.meta.json"
    resumable_part.write_bytes(b"0000")
    resumable_meta.write_text("{}", encoding="utf-8")
    final_res, part_res, meta_res = dual_dl.resolve_output_paths(
        str(resumable_target), "iso.img", overwrite=False, restart=False
    )
    assert final_res == resumable_target
    assert part_res == resumable_part
    assert meta_res == resumable_meta


def test_validate_resume_safety_checks(tmp_path: Path):
    part = tmp_path / "f.bin.part"
    part.write_bytes(b"\x00" * 1000)
    probe = dual_dl.ProbeResult(
        final_url="http://example.com/f.bin",
        total_size=1000,
        supports_ranges=True,
        filename="f.bin",
        etag='"abc"',
        last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
        content_type="application/octet-stream",
        status=206,
    )
    good_meta = {
        "version": dual_dl.META_VERSION,
        "url": "http://example.com/f.bin",
        "total_size": 1000,
        "etag": '"abc"',
        "last_modified": "Mon, 01 Jan 2026 00:00:00 GMT",
        "completed_ranges": [[0, 400]],
    }
    ok, _, tracker = dual_dl.validate_resume(good_meta, part, probe, "http://example.com/f.bin")
    assert ok and tracker.intervals == [(0, 400)]

    bad_etag_meta = dict(good_meta, etag='"old"')
    ok_etag, reason_etag, _ = dual_dl.validate_resume(
        bad_etag_meta, part, probe, "http://example.com/f.bin"
    )
    assert not ok_etag and "ETag" in reason_etag

    ok_url, _, _ = dual_dl.validate_resume(good_meta, part, probe, "http://example.com/other.bin")
    assert not ok_url

    part.write_bytes(b"\x00" * 500)
    ok_sz, _, _ = dual_dl.validate_resume(good_meta, part, probe, "http://example.com/f.bin")
    assert not ok_sz


def test_parse_retry_after_and_url_validation():
    assert dual_dl.parse_retry_after("3.5") == 3.5
    assert dual_dl.parse_retry_after("999", max_wait=30.0) == 30.0
    assert dual_dl.parse_retry_after("garbage") is None
    assert dual_dl.validate_url(" https://example.com/a.bin ") == "https://example.com/a.bin"
    with pytest.raises(dual_dl.DownloadError):
        dual_dl.validate_url("ftp://example.com/a.bin")
    with pytest.raises(dual_dl.DownloadError):
        dual_dl.validate_url("not-a-url")


# ---------------------------------------------------------------------------
# Integration tests against real local HTTP servers
# ---------------------------------------------------------------------------

def test_dual_interface_split_download_and_sha256(tmp_path: Path):
    payload = _make_payload(2 * 1024 * 1024 + 12345)
    expected_hash = _sha256_bytes(payload)
    seen_remote_ips: set[str] = set()

    async def handler(request: web.Request) -> web.Response:
        if request.remote:
            seen_remote_ips.add(request.remote)
        return _serve_range(payload, request.headers.get("Range"))

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/test.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "test.bin"
            res = await dual_dl.download_file(
                url=srv.url("/test.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                chunk_mb=0,
                expected_sha256=expected_hash,
                manual_ips=True,
            )
            assert res == out
            assert out.read_bytes() == payload
            assert not (tmp_path / "test.bin.part").exists()
            assert not (tmp_path / "test.bin.part.meta.json").exists()

    asyncio.run(run())
    assert "127.0.0.1" in seen_remote_ips
    assert "127.0.0.2" in seen_remote_ips


def test_head_dropped_like_hetzner_succeeds(tmp_path: Path):
    payload = _make_payload(1024 * 1024)

    async def handler(request: web.Request) -> web.Response:
        if request.method == "HEAD":
            if request.transport is not None:
                request.transport.abort()
            raise web.HTTPInternalServerError()
        return _serve_range(payload, request.headers.get("Range"))

    async def run() -> None:
        app = web.Application()
        app.router.add_route("*", "/1GB.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "hetzner.bin"
            await dual_dl.download_file(
                url=srv.url("/1GB.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())



def test_probe_fallback_to_plain_get_without_draining_body(tmp_path: Path):
    payload = _make_payload(1500 * 1024)
    seen_methods: list[str] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        seen_methods.append(request.method)
        if request.method == "HEAD" or "Range" in request.headers:
            return web.Response(status=405)
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Length": str(len(payload)),
                "Content-Type": "application/octet-stream",
            },
        )
        await resp.prepare(request)
        for off in range(0, len(payload), 65536):
            try:
                await resp.write(payload[off : off + 65536])
            except ConnectionResetError:
                return resp
        await resp.write_eof()
        return resp

    async def run() -> None:
        app = web.Application()
        app.router.add_route("*", "/noranges.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "noranges.bin"
            await dual_dl.download_file(
                url=srv.url("/noranges.bin"),
                output=str(out),
                candidates=_loopback_ifaces(1),
                workers_per_iface=2,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())

    assert "GET" in seen_methods


def test_server_ignores_range_with_200_never_corrupts_file(tmp_path: Path):
    payload = _make_payload(1024 * 1024)
    chunk_req_count = 0

    async def handler(request: web.Request) -> web.Response:
        nonlocal chunk_req_count
        rng = request.headers.get("Range")
        if rng == "bytes=0-0":
            return _serve_range(payload, rng)
        chunk_req_count += 1
        if chunk_req_count <= 2:
            return web.Response(body=b"CORRUPT_HTML_PAGE" * 500, status=200)
        return _serve_range(payload, rng)

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/flaky200.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "flaky200.bin"
            await dual_dl.download_file(
                url=srv.url("/flaky200.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())



def test_persistent_200_on_ranges_never_produces_final_file(tmp_path: Path):
    payload = _make_payload(600 * 1024)

    async def handler(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        if rng == "bytes=0-0":
            return _serve_range(payload, rng)
        return web.Response(body=b"BAD200" * 1000, status=200)

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/always200.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "always200.bin"
            with pytest.raises(dual_dl.DownloadError):
                await dual_dl.download_file(
                    url=srv.url("/always200.bin"),
                    output=str(out),
                    candidates=_loopback_ifaces(1),
                    workers_per_iface=1,
                    max_retries=1,
                    manual_ips=True,
                )
            assert not out.exists()

    asyncio.run(run())


def test_mismatched_content_range_and_excess_bytes_fail_safe(tmp_path: Path):
    payload = _make_payload(900 * 1024)
    calls = 0

    async def handler(request: web.Request) -> web.Response:
        nonlocal calls
        rng = request.headers.get("Range")
        if rng == "bytes=0-0":
            return _serve_range(payload, rng)
        calls += 1
        if calls == 1:
            return web.Response(
                body=b"\xff" * 1000,
                status=206,
                headers={"Content-Range": f"bytes 999999-1000998/{len(payload)}"},
            )
        if calls == 2 and rng:
            m = _RANGE_HEADER_RE.match(rng)
            assert m
            start = int(m.group(1))
            end = int(m.group(2))
            actual = payload[start : end + 1]
            return web.Response(
                body=actual + b"OVERFLOW_GARBAGE" * 100,
                status=206,
                headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
            )
        return _serve_range(payload, rng)

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/weird.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "weird.bin"
            await dual_dl.download_file(
                url=srv.url("/weird.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())



def test_truncated_chunk_stream_and_429_503_retries(tmp_path: Path):
    payload = _make_payload(1200 * 1024)
    hits = 0

    async def handler(request: web.Request) -> web.StreamResponse:
        nonlocal hits
        rng = request.headers.get("Range")
        if rng == "bytes=0-0":
            return _serve_range(payload, rng)
        hits += 1
        if hits == 1:
            return web.Response(status=429, headers={"Retry-After": "0.1"})
        if hits == 2:
            return web.Response(status=503, headers={"Retry-After": "0.1"})
        if hits == 3 and rng:
            m = _RANGE_HEADER_RE.match(rng)
            assert m
            start = int(m.group(1))
            end = int(m.group(2))
            half_end = start + (end - start) // 2
            resp = web.StreamResponse(
                status=206,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                    "Content-Length": str(end - start + 1),
                },
            )
            await resp.prepare(request)
            await resp.write(payload[start : half_end + 1])
            if request.transport is not None:
                request.transport.abort()
            return resp
        return _serve_range(payload, rng)

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/retry.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "retry.bin"
            await dual_dl.download_file(
                url=srv.url("/retry.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())



def test_blocked_interface_403_fails_over_to_healthy_interface(tmp_path: Path):
    payload = _make_payload(1024 * 1024)

    async def handler(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        if rng != "bytes=0-0" and request.remote == "127.0.0.2":
            return web.Response(status=403)
        return _serve_range(payload, rng)

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/ipblock.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "ipblock.bin"
            await dual_dl.download_file(
                url=srv.url("/ipblock.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())



def test_captive_portal_interface_rejected_in_preflight(tmp_path: Path):
    payload = _make_payload(800 * 1024)

    async def handler(request: web.Request) -> web.Response:
        if request.remote == "127.0.0.2":
            return web.Response(
                text="<html><body>Wi-Fi Login Required</body></html>",
                status=200,
                content_type="text/html",
            )
        return _serve_range(payload, request.headers.get("Range"))

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/captive.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "captive.bin"
            await dual_dl.download_file(
                url=srv.url("/captive.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())



def test_dead_second_interface_mid_download_completes_on_first(tmp_path: Path):
    payload = _make_payload(1200 * 1024)

    async def handler(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        if rng != "bytes=0-0" and request.remote == "127.0.0.2":
            if request.transport is not None:
                request.transport.abort()
            raise web.HTTPInternalServerError()
        return _serve_range(payload, rng)

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/unplug.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "unplug.bin"
            await dual_dl.download_file(
                url=srv.url("/unplug.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                offline_wait_sec=5.0,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())



def test_resume_downloads_only_missing_ranges(tmp_path: Path):
    payload = _make_payload(1024 * 1024)
    requested_ranges: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        if rng:
            requested_ranges.append(rng)
        return _serve_range(payload, rng, etag='"resume-v1"')

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/resume.bin", handler)
        async with LocalTestServer(app) as srv:
            url = srv.url("/resume.bin")
            out = tmp_path / "resume.bin"
            part = tmp_path / "resume.bin.part"
            meta = tmp_path / "resume.bin.part.meta.json"

            half = 512 * 1024
            buf = bytearray(len(payload))
            buf[:half] = payload[:half]
            part.write_bytes(bytes(buf))
            dual_dl.save_meta_atomic(
                meta,
                {
                    "version": dual_dl.META_VERSION,
                    "url": url,
                    "total_size": len(payload),
                    "etag": '"resume-v1"',
                    "last_modified": "",
                    "supports_ranges": True,
                    "completed_ranges": [[0, half]],
                },
            )

            await dual_dl.download_file(
                url=url,
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload
            assert not part.exists()
            assert not meta.exists()

            chunk_requests = [r for r in requested_ranges if r != "bytes=0-0"]
            assert chunk_requests
            for r in chunk_requests:
                m = _RANGE_HEADER_RE.match(r)
                assert m and int(m.group(1)) >= half

    asyncio.run(run())


def test_etag_change_restarts_cleanly_without_mixed_corruption(tmp_path: Path):
    old_payload = _make_payload(600 * 1024)
    new_payload = b"NEW!" * (150 * 1024)

    async def handler(request: web.Request) -> web.Response:
        return _serve_range(new_payload, request.headers.get("Range"), etag='"v2"')

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/changed.bin", handler)
        async with LocalTestServer(app) as srv:
            url = srv.url("/changed.bin")
            out = tmp_path / "changed.bin"
            part = tmp_path / "changed.bin.part"
            meta = tmp_path / "changed.bin.part.meta.json"
            part.write_bytes(old_payload)
            dual_dl.save_meta_atomic(
                meta,
                {
                    "version": dual_dl.META_VERSION,
                    "url": url,
                    "total_size": len(old_payload),
                    "etag": '"v1"',
                    "last_modified": "",
                    "supports_ranges": True,
                    "completed_ranges": [[0, 300 * 1024]],
                },
            )
            await dual_dl.download_file(
                url=url,
                output=str(out),
                candidates=_loopback_ifaces(2),
                expected_sha256=_sha256_bytes(new_payload),
                manual_ips=True,
            )
            assert out.read_bytes() == new_payload

    asyncio.run(run())


def test_different_url_partial_is_protected(tmp_path: Path):
    payload = _make_payload(300 * 1024)

    async def handler(request: web.Request) -> web.Response:
        return _serve_range(payload, request.headers.get("Range"))

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/new.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "shared.bin"
            part = tmp_path / "shared.bin.part"
            meta = tmp_path / "shared.bin.part.meta.json"
            part.write_bytes(b"\x00" * len(payload))
            dual_dl.save_meta_atomic(
                meta,
                {
                    "version": dual_dl.META_VERSION,
                    "url": "http://example.com/other.bin",
                    "total_size": len(payload),
                    "etag": "",
                    "last_modified": "",
                    "supports_ranges": True,
                    "completed_ranges": [[0, 1024]],
                },
            )
            with pytest.raises(dual_dl.DownloadError):
                await dual_dl.download_file(
                    url=srv.url("/new.bin"),
                    output=str(out),
                    candidates=_loopback_ifaces(1),
                    manual_ips=True,
                )

    asyncio.run(run())


def test_404_fails_fast_without_corrupt_output(tmp_path: Path):
    async def handler(request: web.Request) -> web.Response:
        return web.Response(status=404)

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/missing.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "missing.bin"
            with pytest.raises(dual_dl.DownloadError):
                await dual_dl.download_file(
                    url=srv.url("/missing.bin"),
                    output=str(out),
                    candidates=_loopback_ifaces(2),
                    manual_ips=True,
                )
            assert not out.exists()

    asyncio.run(run())


def test_zero_byte_file_and_chunked_unknown_length(tmp_path: Path):
    chunked_payload = _make_payload(300 * 1024)

    async def empty_handler(request: web.Request) -> web.Response:
        return _serve_range(b"", request.headers.get("Range"))

    async def chunked_handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "application/octet-stream"})
        await resp.prepare(request)
        for off in range(0, len(chunked_payload), 32768):
            await resp.write(chunked_payload[off : off + 32768])
        await resp.write_eof()
        return resp

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/empty.bin", empty_handler)
        app.router.add_get("/stream.bin", chunked_handler)
        async with LocalTestServer(app) as srv:
            empty_out = tmp_path / "empty.bin"
            await dual_dl.download_file(
                url=srv.url("/empty.bin"),
                output=str(empty_out),
                candidates=_loopback_ifaces(2),
                expected_sha256=_sha256_bytes(b""),
                manual_ips=True,
            )
            assert empty_out.read_bytes() == b""

            stream_out = tmp_path / "stream.bin"
            await dual_dl.download_file(
                url=srv.url("/stream.bin"),
                output=str(stream_out),
                candidates=_loopback_ifaces(2),
                expected_sha256=_sha256_bytes(chunked_payload),
                manual_ips=True,
            )
            assert stream_out.read_bytes() == chunked_payload

    asyncio.run(run())


def test_redirect_with_cookie_and_content_disposition(tmp_path: Path):
    payload = _make_payload(500 * 1024)

    async def start_handler(request: web.Request) -> web.Response:
        raise web.HTTPFound(
            location="/real-download",
            headers={"Set-Cookie": "dl_token=secret123; Path=/"},
        )

    async def target_handler(request: web.Request) -> web.Response:
        if request.cookies.get("dl_token") != "secret123":
            return web.Response(status=403)
        resp = _serve_range(payload, request.headers.get("Range"))
        resp.headers["Content-Disposition"] = 'attachment; filename="final_pkg.bin"'
        return resp

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/go", start_handler)
        app.router.add_get("/real-download", target_handler)
        async with LocalTestServer(app) as srv:
            res = await dual_dl.download_file(
                url=srv.url("/go"),
                output=str(tmp_path) + os.sep,
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert res == tmp_path / "final_pkg.bin"
            assert res.read_bytes() == payload

    asyncio.run(run())


def test_single_stream_failover_across_interfaces(tmp_path: Path):
    payload = _make_payload(512 * 1024)
    attempt = 0

    async def handler(request: web.Request) -> web.StreamResponse:
        nonlocal attempt
        if request.method == "HEAD" or "Range" in request.headers:
            return web.Response(status=405)
        attempt += 1
        resp = web.StreamResponse(
            status=200,
            headers={"Content-Length": str(len(payload))},
        )
        await resp.prepare(request)
        if attempt == 1:
            await resp.write(payload[:100000])
            if request.transport is not None:
                request.transport.abort()
            return resp
        await resp.write(payload)
        await resp.write_eof()
        return resp

    async def run() -> None:
        app = web.Application()
        app.router.add_route("*", "/single.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "single.bin"
            await dual_dl.download_file(
                url=srv.url("/single.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())



def test_tail_splitting_and_watchdog_stall_rescue(tmp_path: Path):
    payload = _make_payload(1536 * 1024)

    async def handler(request: web.Request) -> web.StreamResponse:
        rng = request.headers.get("Range")
        if rng == "bytes=0-0":
            return _serve_range(payload, rng)
        if request.remote == "127.0.0.2":
            await asyncio.sleep(0.35)
        return _serve_range(payload, rng)

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/tail.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "tail.bin"
            await dual_dl.download_file(
                url=srv.url("/tail.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=1,
                chunk_mb=1,
                allow_tail_split=True,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())



def test_watchdog_stall_eviction_keeps_worker_alive(tmp_path: Path):
    payload = _make_payload(600 * 1024)
    stalled_once = False

    async def handler(request: web.Request) -> web.StreamResponse:
        nonlocal stalled_once
        rng = request.headers.get("Range")
        if rng == "bytes=0-0":
            return _serve_range(payload, rng)
        if not stalled_once:
            stalled_once = True
            await asyncio.sleep(2.5)
        return _serve_range(payload, rng)

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/stall.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "stall.bin"
            await dual_dl.download_file(
                url=srv.url("/stall.bin"),
                output=str(out),
                candidates=_loopback_ifaces(1),
                workers_per_iface=1,
                timeout_sec=1.0,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())



def test_cli_list_interfaces_and_invalid_ips(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["dual_dl.py", "--list-interfaces"])
    assert dual_dl.main() == 0

    monkeypatch.setattr(
        sys, "argv", ["dual_dl.py", "https://example.com/a.bin", "--ips", "999.999.999.999"]
    )
    assert dual_dl.main() == 1

    monkeypatch.setattr(sys, "argv", ["dual_dl.py", "ftp://example.com/a.bin"])
    assert dual_dl.main() == 1


def test_graceful_sigint_pause_and_resume_end_to_end(tmp_path: Path):
    import json
    import signal

    payload = _make_payload(1024 * 1024)
    chunks_served = 0

    async def handler(request: web.Request) -> web.Response:
        nonlocal chunks_served
        rng = request.headers.get("Range")
        if rng and rng != "bytes=0-0":
            chunks_served += 1
            if chunks_served == 2:
                # Trigger graceful pause signal mid-download
                handler_fn = signal.getsignal(signal.SIGINT)
                if callable(handler_fn):
                    handler_fn(signal.SIGINT, None)
            await asyncio.sleep(0.05)
        return _serve_range(payload, rng, etag='"pause-v1"')

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/pause.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "pause.bin"
            part = tmp_path / "pause.bin.part"
            meta = tmp_path / "pause.bin.part.meta.json"

            with pytest.raises(KeyboardInterrupt):
                await dual_dl.download_file(
                    url=srv.url("/pause.bin"),
                    output=str(out),
                    candidates=_loopback_ifaces(1),
                    workers_per_iface=1,
                    chunk_mb=0,
                    manual_ips=True,
                )

            assert not out.exists()
            assert part.exists()
            assert meta.exists()
            saved = json.loads(meta.read_text(encoding="utf-8"))
            assert saved["total_size"] == len(payload)
            assert len(saved["completed_ranges"]) >= 1

            # Resume and complete cleanly
            await dual_dl.download_file(
                url=srv.url("/pause.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload
            assert not part.exists()
            assert not meta.exists()

    asyncio.run(run())


def test_user_agent_fallback_when_server_drops_default_ua(tmp_path: Path):
    payload = _make_payload(600 * 1024)

    async def handler(request: web.Request) -> web.Response:
        ua = request.headers.get("User-Agent", "")
        if "Mozilla/" in ua:
            if request.transport is not None:
                request.transport.abort()
            raise web.HTTPInternalServerError()
        return _serve_range(payload, request.headers.get("Range"))

    async def run() -> None:
        app = web.Application()
        app.router.add_route("*", "/uacheck.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "uacheck.bin"
            await dual_dl.download_file(
                url=srv.url("/uacheck.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())


def test_bdp_scaler_ramp_plateau_and_congestion():
    scaler = dual_dl.BDPScaler(initial_workers=2, max_workers=6, enabled=True, scale_interval_sec=1.0)
    t = scaler.last_eval_time
    assert scaler.evaluate(1_000_000, has_pending_work=True, now=t + 1.0) == 3
    assert scaler.evaluate(2_500_000, has_pending_work=True, now=t + 2.0) == 5
    assert scaler.evaluate(3_500_000, has_pending_work=True, now=t + 3.0) == 4
    assert scaler.on_congestion(now=t + 3.5) == 3


def test_parse_iface_workers_and_per_iface_download(tmp_path: Path):
    parsed = dual_dl.parse_iface_workers(["Ethernet 2=8", "Wi-Fi=4"])
    assert parsed == {"Ethernet 2": 8, "Wi-Fi": 4}
    with pytest.raises(dual_dl.DownloadError):
        dual_dl.parse_iface_workers(["invalid_format"])
    with pytest.raises(dual_dl.DownloadError):
        dual_dl.parse_iface_workers(["Wi-Fi=0"])

    payload = _make_payload(1200 * 1024)

    async def handler(request: web.Request) -> web.Response:
        return _serve_range(payload, request.headers.get("Range"))

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/scaled.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "scaled.bin"
            await dual_dl.download_file(
                url=srv.url("/scaled.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                iface_workers={"Loopback-1": 2, "Loopback-2": 3},
                auto_scale=True,
                max_workers_per_iface=6,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())


def test_per_interface_dns_resolver_and_cdn_rotation():
    import struct

    def make_dns_reply(query_pkt: bytes, ips: list[str]) -> bytes:
        txid = struct.unpack("!H", query_pkt[:2])[0]
        # Question starts at byte 12 up to null + 4 bytes (qtype+qclass)
        pos = 12
        while query_pkt[pos] != 0:
            pos += 1 + query_pkt[pos]
        q_end = pos + 5
        question = query_pkt[12:q_end]
        header = struct.pack("!HHHHHH", txid, 0x8180, 1, len(ips), 0, 0)
        answers = b"".join(
            b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + socket.inet_aton(ip)
            for ip in ips
        )
        return header + question + answers

    class MockDnsServer(asyncio.DatagramProtocol):
        def __init__(self, ips: list[str]) -> None:
            self.ips = ips
            self.queries_seen = 0
            self.transport = None

        def connection_made(self, transport) -> None:
            self.transport = transport

        def datagram_received(self, data: bytes, addr) -> None:
            self.queries_seen += 1
            self.transport.sendto(make_dns_reply(data, self.ips), addr)

    async def run() -> None:
        loop = asyncio.get_running_loop()
        srv1 = MockDnsServer(["10.1.0.1", "10.1.0.2"])
        srv2 = MockDnsServer(["10.2.0.1", "10.2.0.2"])
        t1, _ = await loop.create_datagram_endpoint(lambda: srv1, local_addr=("127.0.0.1", 0))
        t2, _ = await loop.create_datagram_endpoint(lambda: srv2, local_addr=("127.0.0.2", 0))
        try:
            port1 = t1.get_extra_info("sockname")[1]
            port2 = t2.get_extra_info("sockname")[1]

            iface1 = dual_dl.InterfaceInfo("Iface1", "127.0.0.1", dns_servers=("127.0.0.1",))
            iface2 = dual_dl.InterfaceInfo("Iface2", "127.0.0.2", dns_servers=("127.0.0.2",))
            r1 = dual_dl.InterfaceAwareResolver(iface1, dns_port=port1, rotate_ips=True)
            r2 = dual_dl.InterfaceAwareResolver(iface2, dns_port=port2, rotate_ips=True)
            try:
                res1a = await r1.resolve("cdn.example.com", 443, socket.AF_INET)
                res1b = await r1.resolve("cdn.example.com", 443, socket.AF_INET)
                res2a = await r2.resolve("cdn.example.com", 443, socket.AF_INET)
                assert [x["host"] for x in res1a] == ["10.1.0.1", "10.1.0.2"]
                assert [x["host"] for x in res1b] == ["10.1.0.2", "10.1.0.1"]
                assert [x["host"] for x in res2a] == ["10.2.0.1", "10.2.0.2"]
                assert srv1.queries_seen == 1  # TTL cached
                assert srv2.queries_seen == 1
            finally:
                await r1.close()
                await r2.close()
        finally:
            t1.close()
            t2.close()

    asyncio.run(run())


def test_hotplug_interface_discovered_mid_download(tmp_path: Path, monkeypatch):
    import dual_dl_core.engine as engine_mod

    payload = _make_payload(1536 * 1024)
    seen_remote_ips: set[str] = set()
    plug_in_time = 0.0

    def fake_detect(include_virtual: bool = False):
        import time as _t
        if _t.monotonic() >= plug_in_time:
            return _loopback_ifaces(2)
        return _loopback_ifaces(1)

    monkeypatch.setattr(engine_mod, "detect_interfaces", fake_detect)

    async def handler(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        if request.remote:
            seen_remote_ips.add(request.remote)
        if rng != "bytes=0-0" and request.remote == "127.0.0.1":
            await asyncio.sleep(0.35)
        return _serve_range(payload, rng)

    async def run() -> None:
        nonlocal plug_in_time
        import time as _t
        plug_in_time = _t.monotonic() + 0.5
        app = web.Application()
        app.router.add_get("/hotplug.bin", handler)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "hotplug.bin"
            await dual_dl.download_file(
                url=srv.url("/hotplug.bin"),
                output=str(out),
                candidates=_loopback_ifaces(1),
                workers_per_iface=1,
                chunk_mb=0,
                hot_plug=True,
                hot_plug_interval_sec=0.3,
                expected_sha256=_sha256_bytes(payload),
                manual_ips=False,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())
    assert "127.0.0.1" in seen_remote_ips
    assert "127.0.0.2" in seen_remote_ips


def test_multi_mirror_bonding_splits_requests_and_rejects_mismatched_mirror(tmp_path: Path):
    payload = _make_payload(1400 * 1024)
    mirror_hits: dict[str, int] = {"m1": 0, "m2": 0, "bad": 0}

    async def h_m1(request: web.Request) -> web.Response:
        if request.headers.get("Range") != "bytes=0-0":
            mirror_hits["m1"] += 1
        return _serve_range(payload, request.headers.get("Range"), etag='"etag-m1"')

    async def h_m2(request: web.Request) -> web.Response:
        if request.headers.get("Range") != "bytes=0-0":
            mirror_hits["m2"] += 1
        return _serve_range(payload, request.headers.get("Range"), etag='"etag-m2"')

    async def h_bad(request: web.Request) -> web.Response:
        if request.headers.get("Range") != "bytes=0-0":
            mirror_hits["bad"] += 1
        return _serve_range(payload[:50000], request.headers.get("Range"), etag='"etag-bad"')

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/m1.bin", h_m1)
        app.router.add_get("/m2.bin", h_m2)
        app.router.add_get("/bad.bin", h_bad)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "bonded.bin"
            await dual_dl.download_file(
                url=srv.url("/m1.bin"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=2,
                mirrors=[srv.url("/m2.bin"), srv.url("/bad.bin")],
                expected_sha256=_sha256_bytes(payload),
                manual_ips=True,
            )
            assert out.read_bytes() == payload

    asyncio.run(run())
    assert mirror_hits["m1"] > 0
    assert mirror_hits["m2"] > 0
    assert mirror_hits["bad"] == 0


def test_h2_and_curl_cffi_backends_end_to_end(tmp_path: Path):
    payload = _make_payload(640 * 1024)
    seen_ips: set[str] = set()

    async def handler(request: web.Request) -> web.Response:
        if request.remote:
            seen_ips.add(request.remote)
        return _serve_range(payload, request.headers.get("Range"))

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/backend.bin", handler)
        async with LocalTestServer(app) as srv:
            for bname in ("h2", "curl_cffi"):
                seen_ips.clear()
                out = tmp_path / f"{bname}.bin"
                await dual_dl.download_file(
                    url=srv.url("/backend.bin"),
                    output=str(out),
                    candidates=_loopback_ifaces(2),
                    workers_per_iface=2,
                    backend=bname,
                    expected_sha256=_sha256_bytes(payload),
                    manual_ips=True,
                )
                assert out.read_bytes() == payload
                assert "127.0.0.1" in seen_ips
                assert "127.0.0.2" in seen_ips

    asyncio.run(run())


def test_hls_encrypted_master_and_media_stream_assembly(tmp_path: Path):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key = b"0123456789abcdef"
    iv = b"abcdef9876543210"
    segs_plain = [f"TS_SEGMENT_{i}_".encode() * 4096 for i in range(4)]

    def enc(data: bytes) -> bytes:
        pad = 16 - (len(data) % 16)
        padded = data + bytes([pad]) * pad
        encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        return encryptor.update(padded) + encryptor.finalize()

    segs_enc = [enc(s) for s in segs_plain]
    seen_ips: set[str] = set()

    master_m3u8 = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720\n"
        "/low.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\n"
        "/high.m3u8\n"
    )
    high_m3u8 = (
        "#EXTM3U\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        f'#EXT-X-KEY:METHOD=AES-128,URI="/key.bin",IV=0x{iv.hex()}\n'
        + "".join(f"#EXTINF:2.0,\n/seg_{i}.ts\n" for i in range(4))
        + "#EXT-X-ENDLIST\n"
    )

    async def h_master(req: web.Request) -> web.Response:
        return web.Response(text=master_m3u8, content_type="application/vnd.apple.mpegurl")

    async def h_high(req: web.Request) -> web.Response:
        return web.Response(text=high_m3u8, content_type="application/vnd.apple.mpegurl")

    async def h_key(req: web.Request) -> web.Response:
        return web.Response(body=key)

    async def h_seg(req: web.Request) -> web.Response:
        if req.remote:
            seen_ips.add(req.remote)
        idx = int(req.match_info["idx"])
        return web.Response(body=segs_enc[idx])

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/master.m3u8", h_master)
        app.router.add_get("/high.m3u8", h_high)
        app.router.add_get("/key.bin", h_key)
        app.router.add_get(r"/seg_{idx:\d+}.ts", h_seg)
        async with LocalTestServer(app) as srv:
            out = tmp_path / "video.ts"
            await dual_dl.download_file(
                url=srv.url("/master.m3u8"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=1,
                stream_quality="1080p",
                manual_ips=True,
            )
            assert out.read_bytes() == b"".join(segs_plain)

    asyncio.run(run())
    assert "127.0.0.1" in seen_ips
    assert "127.0.0.2" in seen_ips


def test_dash_mpd_segment_template_assembly(tmp_path: Path):
    init_bytes = b"MP4INIT" * 100
    chunk0 = b"SEG_A_" * 1000
    chunk1 = b"SEG_B_" * 1000
    mpd_xml = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT4S">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <SegmentTemplate initialization="/init_$RepresentationID$.mp4" media="/chunk_$RepresentationID$_$Number$.m4s" startNumber="1" timescale="1000">
        <SegmentTimeline>
          <S t="0" d="2000" r="1"/>
        </SegmentTimeline>
      </SegmentTemplate>
      <Representation id="v1080" bandwidth="4000000" height="1080"/>
    </AdaptationSet>
  </Period>
</MPD>"""

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/manifest.mpd", lambda r: web.Response(text=mpd_xml, content_type="application/dash+xml"))
        app.router.add_get("/init_v1080.mp4", lambda r: web.Response(body=init_bytes))
        app.router.add_get("/chunk_v1080_1.m4s", lambda r: web.Response(body=chunk0))
        app.router.add_get("/chunk_v1080_2.m4s", lambda r: web.Response(body=chunk1))
        async with LocalTestServer(app) as srv:
            out = tmp_path / "dash.mp4"
            await dual_dl.download_file(
                url=srv.url("/manifest.mpd"),
                output=str(out),
                candidates=_loopback_ifaces(2),
                workers_per_iface=1,
                manual_ips=True,
            )
            assert out.read_bytes() == init_bytes + chunk0 + chunk1

    asyncio.run(run())


def test_batch_file_parsing_and_run_with_extract(tmp_path: Path):
    import io
    import zipfile

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("hello.txt", "extracted-content")
    zip_bytes = zip_buf.getvalue()
    bin_bytes = _make_payload(120 * 1024)

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/bundle.zip", lambda r: _serve_range(zip_bytes, r.headers.get("Range")))
        app.router.add_get("/data.bin", lambda r: _serve_range(bin_bytes, r.headers.get("Range")))
        async with LocalTestServer(app) as srv:
            batch_txt = tmp_path / "urls.txt"
            batch_txt.write_text(
                f"# comment line\n{srv.url('/bundle.zip')} | {tmp_path / 'bundle.zip'}\n{srv.url('/data.bin')} | {tmp_path / 'data.bin'}\n",
                encoding="utf-8",
            )
            entries = dual_dl.parse_batch_file(batch_txt)
            assert len(entries) == 2
            ok, bad = await dual_dl.run_batch_downloads(
                entries,
                _loopback_ifaces(2),
                max_jobs=2,
                extract=True,
                workers_per_iface=1,
                manual_ips=True,
            )
            assert len(ok) == 2 and not bad
            assert (tmp_path / "data.bin").read_bytes() == bin_bytes
            assert (tmp_path / "bundle" / "hello.txt").read_text(encoding="utf-8") == "extracted-content"

    asyncio.run(run())


def test_post_actions_zip_slip_blocked_and_power_dry_run(tmp_path: Path):
    import zipfile

    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../../escaped.txt", "oops")

    with pytest.raises(dual_dl.DownloadError):
        dual_dl.safe_extract_archive(bad_zip, dest_dir=tmp_path / "out")
    assert not (tmp_path.parent / "escaped.txt").exists()

    assert dual_dl.execute_power_action("shutdown", delay_sec=45, dry_run=True) == [
        "shutdown",
        "/s",
        "/t",
        "45",
    ]
    assert dual_dl.execute_power_action("sleep", dry_run=True) == [
        "rundll32.exe",
        "powrprof.dll,SetSuspendState",
        "0,1,0",
    ]


def test_daemon_auth_cors_and_end_to_end_download_with_cookies(tmp_path: Path):
    import aiohttp

    payload = _make_payload(512 * 1024)

    async def file_handler(req: web.Request) -> web.Response:
        if req.cookies.get("session") != "ok":
            return web.Response(status=403)
        return _serve_range(payload, req.headers.get("Range"))

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/auth.bin", file_handler)
        dl_dir = tmp_path / "dl"
        state_dir = tmp_path / "state"
        async with LocalTestServer(app) as srv:
            daemon = dual_dl.DownloadQueueServer(
                port=0,
                download_dir=dl_dir,
                state_dir=state_dir,
                notify=False,
                candidates_override=_loopback_ifaces(2),
                manual_ips=True,
            )
            port = await daemon.start()
            try:
                base = f"http://127.0.0.1:{port}"
                async with aiohttp.ClientSession() as client:
                    # Health endpoint works without auth
                    async with client.get(f"{base}/api/health") as r:
                        assert r.status == 200
                        assert (await r.json())["ok"] is True

                    # Missing auth rejected
                    async with client.get(f"{base}/api/downloads") as r:
                        assert r.status == 401

                    # Arbitrary website origin blocked (CSRF/CORS protection)
                    async with client.get(
                        f"{base}/api/downloads",
                        headers={"Origin": "https://evil.example", "Authorization": f"Bearer {daemon.token}"},
                    ) as r:
                        assert r.status == 403

                    # Extension origin allowed + cookie/filename sanitization
                    hdrs = {
                        "Origin": "chrome-extension://abcdefghijklmnop",
                        "Authorization": f"Bearer {daemon.token}",
                    }
                    async with client.post(
                        f"{base}/api/downloads",
                        headers=hdrs,
                        json={
                            "url": srv.url("/auth.bin"),
                            "filename": "../../safe_out.bin",
                            "cookies": "session=ok",
                            "referer": "https://example.com/",
                        },
                    ) as r:
                        assert r.status == 201
                        job_id = (await r.json())["job"]["id"]

                    # Legacy ?token= query param is rejected; exchange code -> HttpOnly cookie powers SSE
                    async with client.get(f"{base}/api/events?token={daemon.token}") as old_sse:
                        assert old_sse.status == 401
                    async with client.post(f"{base}/api/auth/session", headers=hdrs) as sess_r:
                        assert sess_r.status == 200
                        sf_cookie = sess_r.cookies["sf_session"]
                        assert sf_cookie["httponly"]
                        assert sf_cookie["samesite"].lower() == "strict"
                        cookie_hdr = {"Cookie": f"sf_session={sf_cookie.value}"}
                    async with client.get(f"{base}/api/events", headers=cookie_hdr) as sse_r:
                        assert sse_r.status == 200
                        line = await sse_r.content.readline()
                        assert line.startswith(b"data:")

                    # Poll until complete
                    for _ in range(50):
                        async with client.get(f"{base}/api/downloads", headers=hdrs) as r:
                            jobs = (await r.json())["jobs"]
                            j = next(x for x in jobs if x["id"] == job_id)
                            if j["status"] == "completed":
                                break
                            assert j["status"] != "failed", j.get("error")
                        await asyncio.sleep(0.1)
                    else:
                        raise AssertionError("Daemon job did not complete in time")

                    saved_file = dl_dir / "safe_out.bin"
                    assert saved_file.exists()
                    assert saved_file.read_bytes() == payload
            finally:
                await daemon.stop()

    asyncio.run(run())


def test_daemon_pause_persist_and_resume_across_restart(tmp_path: Path):
    import aiohttp

    payload = _make_payload(1024 * 1024)
    slow_delay = 0.25

    async def file_handler(req: web.Request) -> web.Response:
        if req.headers.get("Range") != "bytes=0-0":
            await asyncio.sleep(slow_delay)
        return _serve_range(payload, req.headers.get("Range"), etag='"daemon-v1"')

    async def run() -> None:
        nonlocal slow_delay
        app = web.Application()
        app.router.add_get("/persist.bin", file_handler)
        dl_dir = tmp_path / "dl"
        state_dir = tmp_path / "state"
        async with LocalTestServer(app) as srv:
            daemon1 = dual_dl.DownloadQueueServer(
                port=0,
                download_dir=dl_dir,
                state_dir=state_dir,
                default_workers=1,
                auto_scale=False,
                notify=False,
                candidates_override=_loopback_ifaces(1),
                manual_ips=True,
            )
            port1 = await daemon1.start()
            hdrs = {"Authorization": f"Bearer {daemon1.token}"}
            async with aiohttp.ClientSession(headers=hdrs) as client:
                async with client.post(
                    f"http://127.0.0.1:{port1}/api/downloads",
                    json={"url": srv.url("/persist.bin"), "filename": "persist.bin"},
                ) as r:
                    job_id = (await r.json())["job"]["id"]
                await asyncio.sleep(0.35)
                async with client.post(
                    f"http://127.0.0.1:{port1}/api/downloads/{job_id}/pause"
                ) as r:
                    assert r.status == 200
            await daemon1.stop()

            # Speed up server and restart fresh daemon on same state_dir
            slow_delay = 0.0
            daemon2 = dual_dl.DownloadQueueServer(
                port=0,
                download_dir=dl_dir,
                state_dir=state_dir,
                default_workers=2,
                auto_scale=False,
                notify=False,
                candidates_override=_loopback_ifaces(2),
                manual_ips=True,
            )
            assert daemon2.jobs[job_id].status == "paused"
            port2 = await daemon2.start()
            try:
                async with aiohttp.ClientSession(headers=hdrs) as client:
                    async with client.post(
                        f"http://127.0.0.1:{port2}/api/downloads/{job_id}/resume"
                    ) as r:
                        assert r.status == 200
                    for _ in range(60):
                        async with client.get(f"http://127.0.0.1:{port2}/api/downloads") as r:
                            jobs = (await r.json())["jobs"]
                            j = next(x for x in jobs if x["id"] == job_id)
                            if j["status"] == "completed":
                                break
                            assert j["status"] != "failed", j.get("error")
                        await asyncio.sleep(0.1)
                    else:
                        raise AssertionError("Resumed daemon job did not complete")
                    assert (dl_dir / "persist.bin").read_bytes() == payload
            finally:
                await daemon2.stop()

    asyncio.run(run())


def test_extension_manifest_and_assets_valid():
    import json

    ext_dir = Path(__file__).resolve().parent.parent / "extension"
    common_dir = ext_dir / "common"
    manifest = json.loads((ext_dir / "targets" / "chromium" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert "downloads" in manifest["permissions"]
    assert "cookies" in manifest["permissions"]
    assert (common_dir / manifest["background"]["service_worker"]).exists()
    assert (common_dir / manifest["action"]["default_popup"]).exists()
    assert (common_dir / manifest["options_page"]).exists()
    for icon_path in manifest["icons"].values():
        assert (common_dir / icon_path).exists()





