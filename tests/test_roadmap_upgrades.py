from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import types

import aiohttp
from aiohttp import web
import pytest

from speedforge_bridge.server import DownloadQueueServer
from speedforge_core.adapter_stats import (
    compute_weighted_workers,
    load_adapter_stats,
    parse_byte_size,
    parse_iface_caps,
    record_adapter_stats,
    resolve_iface_byte_cap,
)
from speedforge_core.backends import (
    AiohttpBackendSession,
    HttpxH2BackendSession,
    create_backend_session,
)
from speedforge_core.benchmark import compute_benchmark_summary, run_bonding_benchmark
from speedforge_core.history import (
    clear_history,
    estimate_time_saved_sec,
    load_history,
    record_history_entry,
    summarize_history,
)
from speedforge_core.models import DownloadError, InterfaceInfo, MirrorTarget
import speedforge_core.resolver as resolver_mod
from speedforge_core.scheduler import BDPScaler, InterfaceRuntime
import speedforge_core.streams as streams_mod
from speedforge_core.streams import (
    SegmentSpec,
    _download_segment_track,
    download_stream,
    parse_hls_master_extended,
)
import speedforge_core.workers as workers_mod


def test_adapter_stats_caps_and_weighted_workers(tmp_path):
    assert parse_byte_size("2GB") == 2_000_000_000
    assert parse_byte_size("500MB") == 500_000_000
    assert parse_byte_size("1.5GiB") == int(round(1.5 * 1024**3))
    with pytest.raises(DownloadError):
        parse_byte_size("0GB")

    caps = parse_iface_caps(["Ethernet 2=2GB", "Wi-Fi=500MB"])
    eth = InterfaceInfo("Ethernet 2", "10.0.0.2", 1000)
    wifi = InterfaceInfo("Wi-Fi", "192.168.1.5", 150)
    assert resolve_iface_byte_cap(eth, caps) == 2_000_000_000
    assert resolve_iface_byte_cap(wifi, caps) == 500_000_000

    record_adapter_stats(
        {
            "Ethernet 2": {"avg_bps": 20_000_000.0, "avg_ttfb_sec": 0.12},
            "Wi-Fi": {"avg_bps": 4_000_000.0, "avg_ttfb_sec": 0.25},
        },
        state_dir=tmp_path,
    )
    loaded = load_adapter_stats(tmp_path)
    assert loaded["Ethernet 2"]["avg_bps"] == 20_000_000.0
    assert loaded["Wi-Fi"]["avg_ttfb_sec"] == 0.25

    weighted = compute_weighted_workers([eth, wifi], default_workers=4, max_workers=12, stats=loaded)
    assert weighted[eth.ip] > weighted[wifi.ip]
    assert weighted[wifi.ip] >= 1

    # Explicit override always wins
    override = compute_weighted_workers(
        [eth, wifi], default_workers=4, max_workers=12, stats=loaded, explicit_map={"Wi-Fi": 6}
    )
    assert override[wifi.ip] == 6


def test_iface_cap_and_adaptive_ttfb_stall_rescue():
    rt = InterfaceRuntime(
        idx=0,
        info=InterfaceInfo("5G", "10.0.0.2", 500),
        target_url="https://example.com/file",
        session=None,  # type: ignore[arg-type]
        task_id=0,  # type: ignore[arg-type]
        scaler=BDPScaler(2, 4),
        byte_cap=1000,
    )
    assert rt.is_available() is True
    assert rt.remaining_cap_bytes == 1000
    rt.bytes_downloaded = 1000
    assert rt.cap_reached is True
    assert rt.remaining_cap_bytes == 0
    assert rt.is_available() is False

    # Adaptive stall timeout responds to measured TTFB
    assert rt.adaptive_stall_timeout(20.0) == 20.0
    rt.record_ttfb(0.5)
    assert rt.adaptive_stall_timeout(20.0) == 4.0
    assert rt.adaptive_trickle_window(12.0) == 6.0
    rt.ttfb_ewma_sec = 0.0
    rt.record_ttfb(1.5)
    assert rt.adaptive_stall_timeout(20.0) == 12.0


def test_doh_fallback_and_h2_dns_pinning(monkeypatch):
    async def fake_udp_fail(*a, **kw):
        raise OSError("UDP blocked")

    async def fake_doh(host, **kw):
        return (["93.184.216.34"], 120)

    monkeypatch.setattr(resolver_mod, "query_dns_over_interface", fake_udp_fail)
    monkeypatch.setattr(resolver_mod, "query_doh", fake_doh)

    iface = InterfaceInfo("Wi-Fi", "127.0.0.1", 300, dns_servers=("1.1.1.1",))
    ips = asyncio.run(resolver_mod.resolve_host_for_interface("example.com", iface, use_doh=True))
    assert ips == ["93.184.216.34"]

    # HttpxH2BackendSession pins IP while preserving Host header and TLS SNI
    async def run_pin():
        sess = HttpxH2BackendSession(
            iface=iface,
            limit=2,
            ssl_setting=True,
            timeout_sec=5.0,
            headers={},
            per_iface_dns=True,
            use_doh=True,
        )
        try:
            pinned_url, hdrs, ext = await sess._prepare_dns_pinned("https://example.com/file.bin", {})
            assert pinned_url == "https://93.184.216.34/file.bin"
            assert hdrs is not None and hdrs["Host"] == "example.com"
            assert ext == {"sni_hostname": "example.com"}
        finally:
            await sess.close()

    asyncio.run(run_pin())


def test_proxy_threading_and_socks_hint(monkeypatch):
    async def scenario():
        iface = InterfaceInfo("Wi-Fi", "127.0.0.1", 300)
        sess = create_backend_session(
            "aiohttp",
            iface=iface,
            limit=2,
            ssl_setting=True,
            timeout_sec=5.0,
            headers={},
            proxy="http://127.0.0.1:8080",
        )
        assert isinstance(sess, AiohttpBackendSession)
        assert sess._proxy == "http://127.0.0.1:8080"
        await sess.close()

    asyncio.run(scenario())

    # If aiohttp_socks is missing, raise a clear actionable hint
    orig_find = workers_mod.__name__
    import importlib.util

    real_find = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name == "aiohttp_socks" else real_find(name))
    with pytest.raises(DownloadError, match="aiohttp-socks"):
        AiohttpBackendSession(
            iface=InterfaceInfo("Wi-Fi", "127.0.0.1", 300),
            limit=2,
            ssl_setting=True,
            timeout_sec=5.0,
            headers={},
            proxy="socks5://127.0.0.1:1080",
        )
    assert orig_find


def test_mid_download_backend_failover(monkeypatch):
    closed: list[str] = []
    cookies_seen: list[dict] = []

    class FakeSession:
        def __init__(self, name):
            self.name = name

        def update_cookies(self, c):
            cookies_seen.append(dict(c))

        async def close(self):
            closed.append(self.name)

    monkeypatch.setattr(workers_mod, "is_backend_available", lambda name: name in ("curl_cffi", "h2"))
    monkeypatch.setattr(workers_mod, "create_backend_session", lambda name, **kw: FakeSession(name))

    rt = InterfaceRuntime(
        idx=0,
        info=InterfaceInfo("Wi-Fi", "127.0.0.1", 300),
        target_url="https://example.com/file",
        session=FakeSession("aiohttp"),  # type: ignore[arg-type]
        task_id=0,  # type: ignore[arg-type]
        scaler=BDPScaler(2, 4),
        mirrors=[MirrorTarget("https://example.com/file", "https://example.com/file", cookies={"sid": "1"})],
    )
    switched = asyncio.run(
        workers_mod._try_failover_backend(
            rt, headers={}, ssl_setting=True, timeout_sec=5.0
        )
    )
    assert switched == "curl_cffi"
    assert rt.session.name == "curl_cffi"
    assert closed == []
    assert len(rt.retired_sessions) == 1
    assert cookies_seen == [{"sid": "1"}]


def test_streams_subtitles_key_retry_and_disk_check(tmp_path, monkeypatch):
    master = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",LANGUAGE="en",NAME="English",URI="en.vtt"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720\n'
        "video.m3u8\n"
    )
    v_url, a_url, subs = parse_hls_master_extended(master, "https://cdn.example/master.m3u8")
    assert v_url == "https://cdn.example/video.m3u8"
    assert a_url is None
    assert subs == [("en", "https://cdn.example/en.vtt")]

    # Disk space check aborts cleanly when free space < estimated remaining bytes
    async def disk_scenario():
        async def handle_seg(req):
            return web.Response(body=b"D" * 16384)

        app = web.Application()
        app.router.add_get("/seg_{i}.ts", handle_seg)
        app.router.add_get("/master.m3u8", lambda r: web.Response(text=master))
        app.router.add_get(
            "/video.m3u8",
            lambda r: web.Response(text="#EXTM3U\n#EXTINF:2.0,\nseg_0.ts\n#EXT-X-ENDLIST\n"),
        )
        app.router.add_get("/en.vtt", lambda r: web.Response(text="WEBVTT\n\n00:00.000 --> 00:01.000\nHi\n"))
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        try:
            # 1. Subtitle sidecar saved cleanly alongside video
            out_path = await download_stream(
                f"http://127.0.0.1:{port}/master.m3u8",
                str(tmp_path / "movie.mp4"),
                [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
                stream_kind="hls",
                workers_per_iface=1,
                per_iface_dns=False,
            )
            assert out_path.exists()
            sub_file = tmp_path / "movie.en.vtt"
            assert sub_file.exists()
            assert "WEBVTT" in sub_file.read_text(encoding="utf-8")

            # 2. Disk-space guard rejects insufficient space
            monkeypatch.setattr(
                shutil,
                "disk_usage",
                lambda p: types.SimpleNamespace(total=1000, used=999, free=1),
            )
            segs = [SegmentSpec(i, f"http://127.0.0.1:{port}/seg_{i}.ts") for i in range(4)]
            with pytest.raises(DownloadError, match="Insufficient disk space"):
                await _download_segment_track(
                    segs,
                    tmp_path / "lowdisk",
                    [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
                    {},
                    False,
                    5.0,
                    workers_per_iface=1,
                    max_retries=1,
                    backend="aiohttp",
                    per_iface_dns=False,
                    label="HLS-Disk",
                )
        finally:
            await runner.cleanup()

    asyncio.run(disk_scenario())


def test_benchmark_history_and_server_endpoints(tmp_path):
    summary = compute_benchmark_summary(
        [{"name": "Wi-Fi", "bps": 10_000_000.0}, {"name": "5G", "bps": 15_000_000.0}],
        combined_bps=24_000_000.0,
        combined_bytes=48_000_000,
        combined_elapsed=2.0,
    )
    assert summary["speedup_ratio"] == 1.6
    assert "Bonding active" in summary["note"]

    saved = estimate_time_saved_sec(
        total_bytes=100_000_000,
        elapsed_sec=10.0,
        interfaces={"Wi-Fi": {"bytes": 40_000_000}, "5G": {"bytes": 60_000_000}},
    )
    # Fastest link alone = 6 MB/s -> 100 MB / 6 MB/s = 16.67s -> saved 6.67s
    assert 6.5 <= saved <= 6.8

    record_history_entry(
        filename="ubuntu.iso",
        url="https://example.com/ubuntu.iso",
        total_bytes=100_000_000,
        elapsed_sec=10.0,
        interfaces={"Wi-Fi": {"bytes": 40_000_000}, "5G": {"bytes": 60_000_000}},
        state_dir=tmp_path,
    )
    hist_sum = summarize_history(load_history(tmp_path))
    assert hist_sum["total_jobs"] == 1
    assert hist_sum["total_bytes"] == 100_000_000
    assert hist_sum["total_time_saved_sec"] > 6.0

    async def server_scenario():
        payload = b"B" * (512 * 1024)

        async def handle_bench(request: web.Request) -> web.Response:
            rng = request.headers.get("Range")
            if rng and rng.startswith("bytes="):
                s, e = rng[6:].split("-", 1)
                si, ei = int(s), min(int(e), len(payload) - 1)
                return web.Response(
                    body=payload[si : ei + 1],
                    status=206,
                    headers={"Content-Range": f"bytes {si}-{ei}/{len(payload)}"},
                )
            return web.Response(body=payload)

        app = web.Application()
        app.router.add_get("/bench.bin", handle_bench)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        b_port = site._server.sockets[0].getsockname()[1]

        srv = DownloadQueueServer(
            port=0,
            state_dir=tmp_path,
            download_dir=tmp_path / "dl",
            candidates_override=[InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
            notify=False,
            allow_private_benchmark=True,
        )
        s_port = await srv.start()
        try:
            headers = {"Authorization": f"Bearer {srv.token}"}
            base = f"http://127.0.0.1:{s_port}"
            async with aiohttp.ClientSession() as client:
                async with client.get(f"{base}/api/history", headers=headers) as r:
                    assert r.status == 200
                    data = await r.json()
                    assert data["summary"]["total_jobs"] == 1

                async with client.post(
                    f"{base}/api/benchmark",
                    headers=headers,
                    json={"url": f"http://127.0.0.1:{b_port}/bench.bin", "duration_sec": 1.0},
                ) as r:
                    assert r.status == 200
                    bres = await r.json()
                    assert bres["combined_bytes"] > 0
                    assert len(bres["adapters"]) == 1

                async with client.post(
                    f"{base}/api/downloads/batch",
                    headers=headers,
                    json={
                        "urls": [f"http://127.0.0.1:{b_port}/bench.bin | custom_batch.bin"],
                        "auto_start": False,
                    },
                ) as r:
                    assert r.status == 201
                    bj = await r.json()
                    assert bj["jobs"][0]["filename"] == "custom_batch.bin"

                async with client.delete(f"{base}/api/history", headers=headers) as r:
                    assert r.status == 200
                assert load_history(tmp_path) == []
        finally:
            await srv.stop()
            await runner.cleanup()

    asyncio.run(server_scenario())
    clear_history(tmp_path)
