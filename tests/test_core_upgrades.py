from __future__ import annotations

import asyncio
import http.cookiejar
from pathlib import Path
import shutil
import subprocess
import sys
import time
import types

from aiohttp import web

import speedforge_core.batch as batch_mod
from speedforge_core.backends import _filter_cookie_jar
import speedforge_core.engine as engine_mod
from speedforge_core.models import APP_VERSION, InterfaceInfo, MirrorTarget, ProbeResult
from speedforge_core.scheduler import (
    BDPScaler,
    ChunkTask,
    DownloadCoordinator,
    InterfaceRuntime,
    choose_adapter_chunk_bytes,
)
from speedforge_core.single_stream import download_single_stream
from speedforge_core.storage import RangeTracker
import speedforge_core.streams as streams_mod
from speedforge_core.streams import SegmentSpec, _download_segment_track, download_stream
from speedforge_core.torrents import _resume_file_for, download_torrent


def test_engine_split_reexports_and_size():
    for name in (
        "download_single_stream",
        "resolve_iface_initial_workers",
        "monitor_interface_recovery",
        "_flush_buffer",
        "_refresh_presigned_mirror",
        "_execute_chunk_attempt",
        "worker_loop",
        "reconcile_iface_workers",
    ):
        assert hasattr(engine_mod, name), f"Missing re-export: {name}"
    lines = (Path("speedforge_core/engine.py").read_text(encoding="utf-8")).splitlines()
    assert len(lines) < 1000


def test_scheduler_mirror_health_and_speed_ranking():
    dummy_iface = InterfaceInfo("Wi-Fi", "127.0.0.1", 300)
    m_slow = MirrorTarget("https://a.example/f", "https://a.example/f", ema_bps=1_000_000.0)
    m_fast = MirrorTarget("https://b.example/f", "https://b.example/f", ema_bps=10_000_000.0)
    m_bad = MirrorTarget(
        "https://c.example/f",
        "https://c.example/f",
        ema_bps=50_000_000.0,
        consecutive_errors=2,
    )
    rt = InterfaceRuntime(
        idx=0,
        info=dummy_iface,
        target_url=m_slow.final_url,
        session=None,  # type: ignore[arg-type]
        task_id=0,  # type: ignore[arg-type]
        scaler=BDPScaler(2, 4),
        mirrors=[m_slow, m_fast, m_bad],
    )
    # Healthy fast mirror must dominate over slow and errored mirrors
    picks = [rt.pick_mirror() for _ in range(5)]
    assert all(p is m_fast for p in picks)
    # 6th pick probes the slower healthy mirror (not index 0 and never the errored one)
    sixth = rt.pick_mirror()
    assert sixth is m_slow

    # 2-mirror setup MUST actually probe the slower mirror every 6th pick
    rt_two = InterfaceRuntime(
        idx=0,
        info=dummy_iface,
        target_url=m_fast.final_url,
        session=None,  # type: ignore[arg-type]
        task_id=0,  # type: ignore[arg-type]
        scaler=BDPScaler(2, 4),
        mirrors=[m_fast, m_slow],
    )
    two_picks = [rt_two.pick_mirror() for _ in range(18)]
    assert two_picks.count(m_slow) == 3
    assert two_picks.count(m_fast) == 15

    # Unmeasured mirrors are explored round-robin before speed ranking takes over
    m_u1 = MirrorTarget("https://u1.example/f", "https://u1.example/f")
    m_u2 = MirrorTarget("https://u2.example/f", "https://u2.example/f")
    rt2 = InterfaceRuntime(
        idx=1,
        info=dummy_iface,
        target_url=m_u1.final_url,
        session=None,  # type: ignore[arg-type]
        task_id=0,  # type: ignore[arg-type]
        scaler=BDPScaler(2, 4),
        mirrors=[m_u1, m_u2],
    )
    assert rt2.pick_mirror() is m_u1
    assert rt2.pick_mirror() is m_u2


def test_scheduler_eta_tail_split_and_adaptive_chunk_coalescing():
    # Adaptive chunk scaling scales up to 32 MB for fast links
    assert choose_adapter_chunk_bytes(0.0, 2 * 1024 * 1024) == 2 * 1024 * 1024
    assert choose_adapter_chunk_bytes(10_000_000.0, 4 * 1024 * 1024) == 14_942_208
    assert choose_adapter_chunk_bytes(50_000_000.0, 4 * 1024 * 1024) == 32 * 1024 * 1024

    # ETA-based tail split skips fast chunk finishing in <0.25s
    c_fast = ChunkTask(1, 0, 1_000_000, 0, 0, retries=3, iface_idx=0, last_split_time=0.0)
    c_slow = ChunkTask(2, 1_000_000, 5_000_000, 1_000_000, 1_000_000, retries=3, iface_idx=2, last_split_time=0.0)
    coord = DownloadCoordinator(
        total_size=5_000_000,
        tracker=RangeTracker(),
        chunks=[],
        allow_tail_split=True,
        max_net_retries=10,
        adaptive_chunk_bytes=True,
    )
    coord.in_flight = {1: c_fast, 2: c_slow}
    now = time.monotonic()
    # iface 0 runs at 50 MB/s (1 MB = 0.02s -> skip); iface 2 runs at 1 MB/s (4 MB = 4.0s -> pick)
    victim = coord._find_splittable_chunk(
        requester_iface_idx=1,
        now=now,
        iface_bps_map={0: 50_000_000.0, 1: 5_000_000.0, 2: 1_000_000.0},
    )
    assert victim is c_slow

    # Only the <0.25s fast chunk left -> do not interrupt it
    coord.in_flight = {1: c_fast}
    assert coord._find_splittable_chunk(1, now, {0: 50_000_000.0, 1: 5_000_000.0}) is None

    # Adaptive coalescing merges contiguous 1 MB chunks for a fast adapter
    async def run_coalesce():
        one_mb = 1024 * 1024
        chunks = [
            ChunkTask(i + 1, i * one_mb, (i + 1) * one_mb, i * one_mb, i * one_mb, retries=3)
            for i in range(6)
        ]
        c = DownloadCoordinator(
            total_size=6 * one_mb,
            tracker=RangeTracker(),
            chunks=chunks,
            allow_tail_split=False,
            max_net_retries=10,
            adaptive_chunk_bytes=True,
        )
        rt_fast = InterfaceRuntime(
            idx=0,
            info=InterfaceInfo("5G", "127.0.0.1", 500),
            target_url="https://example.com/f",
            session=None,  # type: ignore[arg-type]
            task_id=0,  # type: ignore[arg-type]
            scaler=BDPScaler(1, 1),
            ema_bps=4_000_000.0,  # target ~ 6 MB (5.93 MB aligned) -> merges 5x 1 MB chunks
        )
        got = await c.acquire_chunk(rt_fast)
        assert got is not None
        assert (got.end_excl - got.start) == 5 * one_mb
        assert len(c.pending) == 1

    asyncio.run(run_coalesce())


def test_filter_cookie_jar_scopes_domain_path_secure_and_expiry():
    jar = http.cookiejar.CookieJar()
    now = time.time()

    def add_cookie(name, value, domain, path="/", secure=False, expires=None, domain_specified=True):
        c = http.cookiejar.Cookie(
            version=0,
            name=name,
            value=value,
            port=None,
            port_specified=False,
            domain=domain,
            domain_specified=domain_specified,
            domain_initial_dot=domain.startswith("."),
            path=path,
            path_specified=True,
            secure=secure,
            expires=expires,
            discard=expires is None,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
        jar.set_cookie(c)

    add_cookie("session", "abc", ".example.com", path="/dl", secure=True, expires=now + 3600)
    add_cookie("hostonly", "xyz", "cdn.example.com", path="/", secure=False, domain_specified=False)
    add_cookie("expired", "old", ".example.com", path="/", secure=False, expires=now - 10)
    add_cookie("other", "nope", "evil-example.com", path="/", secure=False)

    wrapper = types.SimpleNamespace(jar=jar)

    assert _filter_cookie_jar(wrapper, "https://cdn.example.com/dl/file.bin") == {
        "session": "abc",
        "hostonly": "xyz",
    }
    assert _filter_cookie_jar(wrapper, "http://cdn.example.com/dl/file.bin") == {
        "hostonly": "xyz",
    }
    assert _filter_cookie_jar(wrapper, "https://sub.example.com/other/file.bin") == {}
    assert _filter_cookie_jar(wrapper, "https://evil-example.com/dl/file.bin") == {
        "other": "nope"
    }
    # Object without .jar returns empty dict safely instead of leaking all cookies
    assert _filter_cookie_jar({"session": "abc"}, "https://unrelated.test/") == {}


def test_streams_resume_bytes_live_rates_quarantine_and_ffmpeg_fallback(tmp_path, monkeypatch):
    seg_payload = b"S" * 32768

    async def handle_seg(request: web.Request) -> web.Response:
        if request.match_info["idx"] == "0":
            return web.Response(body=seg_payload)
        return web.Response(body=seg_payload)

    async def scenario():
        app = web.Application()
        app.router.add_get("/seg_{idx}.ts", handle_seg)
        app.router.add_get(
            "/master.m3u8",
            lambda r: web.Response(
                text=(
                    "#EXTM3U\n"
                    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a1",DEFAULT=YES,URI="audio.m3u8"\n'
                    '#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720,AUDIO="a1"\n'
                    "video.m3u8\n"
                )
            ),
        )
        app.router.add_get(
            "/video.m3u8",
            lambda r: web.Response(text="#EXTM3U\n#EXTINF:2.0,\nseg_0.ts\n#EXT-X-ENDLIST\n"),
        )
        app.router.add_get(
            "/audio.m3u8",
            lambda r: web.Response(text="#EXTM3U\n#EXTINF:2.0,\nseg_1.ts\n#EXT-X-ENDLIST\n"),
        )
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        try:
            # 1. Pre-existing seg_000000.bin is counted in completed_bytes on resume
            seg_dir = tmp_path / "segs"
            seg_dir.mkdir()
            (seg_dir / "seg_000000.bin").write_bytes(seg_payload)
            events: list[dict] = []
            segs = [
                SegmentSpec(0, f"http://127.0.0.1:{port}/seg_0.ts"),
                SegmentSpec(1, f"http://127.0.0.1:{port}/seg_1.ts"),
            ]
            paths = await _download_segment_track(
                segs,
                seg_dir,
                [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
                {},
                False,
                10.0,
                workers_per_iface=1,
                max_retries=2,
                backend="aiohttp",
                per_iface_dns=False,
                label="HLS",
                progress_callback=events.append,
            )
            assert len(paths) == 2
            assert events
            last = events[-1]
            assert last["completed_bytes"] == len(seg_payload) * 2
            assert last["total_size"] == len(seg_payload) * 2
            assert last["interfaces"]["Wi-Fi"]["workers"] == 1
            assert last["interfaces"]["Wi-Fi"]["available"] is True
            assert last["interfaces"]["Wi-Fi"]["bytes"] == len(seg_payload)

            # 2. ffmpeg mux failure falls back to saving .video and .audio tracks cleanly
            monkeypatch.setattr(shutil, "which", lambda name: "fake-ffmpeg" if name == "ffmpeg" else None)
            monkeypatch.setattr(
                subprocess,
                "run",
                lambda *a, **kw: subprocess.CompletedProcess(a[0], returncode=1, stderr=b"bad codec"),
            )
            out_file = tmp_path / "clip.mp4"
            res = await download_stream(
                f"http://127.0.0.1:{port}/master.m3u8",
                str(out_file),
                [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
                stream_kind="hls",
                workers_per_iface=1,
                per_iface_dns=False,
            )
            assert res == tmp_path / "clip.video.mp4"
            assert (tmp_path / "clip.video.mp4").exists()
            assert (tmp_path / "clip.audio.mp4").exists()
            assert not (tmp_path / "clip.mp4.segments").exists()
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_batch_forwards_stop_event_and_progress_callback(tmp_path, monkeypatch):
    seen: dict = {}

    async def fake_download_stream(**kwargs):
        seen.update(kwargs)
        out = tmp_path / "stream.mp4"
        out.write_bytes(b"ok")
        return out

    monkeypatch.setattr(batch_mod, "download_stream", fake_download_stream)
    stop_ev = asyncio.Event()
    cb = lambda data: None
    entries = [batch_mod.BatchEntry(url="https://example.com/live.m3u8")]
    ok, bad = asyncio.run(
        batch_mod.run_batch_downloads(
            entries,
            [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
            external_stop_event=stop_ev,
            progress_callback=cb,
        )
    )
    assert len(ok) == 1 and not bad
    assert seen["external_stop_event"] is stop_ev
    assert seen["progress_callback"] is cb


def test_torrent_uses_app_version_and_saves_fastresume(tmp_path, monkeypatch):
    captured: dict = {}

    class FakeAlert:
        def __init__(self, data):
            self.resume_data = data

    class FakeHandle:
        def status(self):
            return types.SimpleNamespace(
                total_wanted=100,
                total_wanted_done=25,
                download_rate=1234.0,
                is_seeding=False,
                name="Sample",
            )

        def get_peer_info(self):
            return [
                types.SimpleNamespace(
                    local_endpoint=("127.0.0.1", 51413),
                    total_download=25,
                    payload_down_rate=1234.0,
                )
            ]

        def save_resume_data(self):
            captured["saved"] = True

    class FakeSession:
        def __init__(self, settings):
            captured["settings"] = settings

        def add_torrent(self, params):
            captured["params"] = params
            return FakeHandle()

        def pop_alerts(self):
            return [FakeAlert({"info": "ok"})]

        def pause(self):
            captured["paused"] = True

    fake_lt = types.SimpleNamespace(
        alert=types.SimpleNamespace(category_t=types.SimpleNamespace(storage_notification=4)),
        session=FakeSession,
        parse_magnet_uri=lambda uri: {"url": uri},
        bencode=lambda obj: b"bencoded-resume",
    )
    monkeypatch.setattr("speedforge_core.torrents.is_libtorrent_available", lambda: True)
    monkeypatch.setitem(sys.modules, "libtorrent", fake_lt)

    stop_ev = asyncio.Event()
    events: list[dict] = []

    async def scenario():
        def on_prog(data):
            events.append(data)
            stop_ev.set()

        target = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
        try:
            await download_torrent(
                target,
                tmp_path,
                [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
                progress_callback=on_prog,
                stop_event=stop_ev,
            )
            raise AssertionError("Expected KeyboardInterrupt on stop_event")
        except KeyboardInterrupt:
            pass
        assert captured["settings"]["user_agent"] == f"SpeedForge/{APP_VERSION}"
        assert captured["saved"] is True
        assert captured["paused"] is True
        assert _resume_file_for(tmp_path, target).read_bytes() == b"bencoded-resume"
        assert events[0]["interfaces"]["Wi-Fi"]["bytes"] == 25
        assert events[0]["interfaces"]["Wi-Fi"]["bps"] == 1234.0
        assert events[0]["interfaces"]["Wi-Fi"]["workers"] == 1

        # Restarting magnet link loads .fastresume, including libtorrent 2.x object params
        resume_bytes_seen: list[bytes] = []

        class FakeAddTorrentParams:
            def __init__(self, raw):
                resume_bytes_seen.append(raw)
                self.save_path = ""

        fake_lt.read_resume_data = lambda raw: FakeAddTorrentParams(raw)
        stop_ev.clear()
        try:
            await download_torrent(
                target,
                tmp_path,
                [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
                progress_callback=on_prog,
                stop_event=stop_ev,
            )
            raise AssertionError("Expected KeyboardInterrupt on stop_event")
        except KeyboardInterrupt:
            pass
        assert resume_bytes_seen == [b"bencoded-resume"]
        assert isinstance(captured["params"], FakeAddTorrentParams)
        assert captured["params"].save_path == str(tmp_path)

    asyncio.run(scenario())


def test_single_stream_ema_callback(tmp_path):
    chunk_data = b"A" * 65536

    async def handle_slow(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Length": str(len(chunk_data) * 2)})
        await resp.prepare(request)
        await resp.write(chunk_data)
        await asyncio.sleep(0.6)
        await resp.write(chunk_data)
        await resp.write_eof()
        return resp

    async def scenario():
        app = web.Application()
        app.router.add_get("/file.bin", handle_slow)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/file.bin"
        probe = ProbeResult(
            final_url=url,
            total_size=len(chunk_data) * 2,
            supports_ranges=False,
            filename="file.bin",
            etag="",
            last_modified="",
            content_type="application/octet-stream",
            status=200,
        )
        events: list[dict] = []
        try:
            res = await download_single_stream(
                probe,
                [(InterfaceInfo("Wi-Fi", "127.0.0.1", 300), probe)],
                tmp_path / "file.bin.part",
                {},
                False,
                10.0,
                1,
                asyncio.Event(),
                progress_callback=events.append,
            )
            assert res["Wi-Fi"] == len(chunk_data) * 2
            assert events and events[-1]["speed_bps"] > 0
            assert events[-1]["completed_bytes"] == len(chunk_data) * 2
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_streams_quarantines_failing_interface_while_healthy_finishes(tmp_path, monkeypatch):
    seg_payload = b"Q" * 16384
    orig_fetch = streams_mod._fetch_bytes
    bad_calls = 0

    async def flaky_fetch(sess, url, byte_range=None):
        nonlocal bad_calls
        if getattr(sess, "_sf_tag", "") == "BadLink":
            bad_calls += 1
            raise RuntimeError("simulated link failure")
        await asyncio.sleep(0.25)
        return await orig_fetch(sess, url, byte_range)

    orig_create = streams_mod.create_backend_session

    def tagged_create(backend_name, **kwargs):
        sess = orig_create(backend_name, **kwargs)
        sess._sf_tag = kwargs["iface"].name
        return sess

    monkeypatch.setattr(streams_mod, "_fetch_bytes", flaky_fetch)
    monkeypatch.setattr(streams_mod, "create_backend_session", tagged_create)

    async def scenario():
        app = web.Application()
        app.router.add_get("/seg_{idx}.ts", lambda r: web.Response(body=seg_payload))
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        events: list[dict] = []
        try:
            segs = [SegmentSpec(i, f"http://127.0.0.1:{port}/seg_{i}.ts") for i in range(10)]
            paths = await _download_segment_track(
                segs,
                tmp_path / "qsegs",
                [
                    InterfaceInfo("BadLink", "127.0.0.1", 100),
                    InterfaceInfo("GoodLink", "127.0.0.1", 300),
                ],
                {},
                False,
                10.0,
                workers_per_iface=1,
                max_retries=5,
                backend="aiohttp",
                per_iface_dns=False,
                label="HLS-Q",
                progress_callback=events.append,
            )
            assert len(paths) == 10
            assert all(p.exists() for p in paths)
            assert bad_calls >= 3
            assert any(e["interfaces"]["BadLink"]["available"] is False for e in events)
            assert events[-1]["interfaces"]["GoodLink"]["available"] is True
        finally:
            await runner.cleanup()

    asyncio.run(scenario())
