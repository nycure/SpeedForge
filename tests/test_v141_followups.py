from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
from pathlib import Path
import sys
import urllib.request

from speedforge_core.batch import BatchEntry, run_batch_downloads
import speedforge_core.batch as batch_mod
from speedforge_core.models import DownloadError, InterfaceInfo
from speedforge_core.post_actions import get_windows_autostart_command
import speedforge_core.post_actions as post_actions_mod
from speedforge_core.progress import NullProgressBar
from speedforge_core.scheduler import BDPScaler, ChunkTask, DownloadCoordinator, InterfaceRuntime
from speedforge_core.storage import RangeTracker
import speedforge_core.streams as streams_mod
import speedforge_core.torrents as torrents_mod
import speedforge_core.workers as workers_mod


def test_issue21_fetch_remote_torrent_file_imports_hashlib(tmp_path, monkeypatch):
    payload = b"d8:announce19:http://tracker/annoe"
    url = "https://example.com/sample.torrent"

    class FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=20.0: FakeResp(payload))
    out = torrents_mod._fetch_remote_torrent_file(url, tmp_path)
    expected_digest = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()[:12]
    assert out == tmp_path / f".speedforge_{expected_digest}.torrent"
    assert out.read_bytes() == payload


def test_issue7_batch_passes_quiet_to_concurrent_download_stream(tmp_path, monkeypatch):
    seen_quiet: list[bool] = []

    async def fake_download_stream(**kwargs):
        seen_quiet.append(bool(kwargs.get("quiet")))
        out = tmp_path / "stream.mp4"
        out.write_bytes(b"ok")
        return out

    monkeypatch.setattr(batch_mod, "download_stream", fake_download_stream)
    entries = [
        BatchEntry(url="https://example.com/a.m3u8"),
        BatchEntry(url="https://example.com/b.m3u8"),
    ]
    succeeded, failed = asyncio.run(
        run_batch_downloads(
            entries,
            [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
            max_jobs=2,
        )
    )
    assert not failed
    assert len(succeeded) == 2
    assert seen_quiet == [True, True]


def test_issue7_download_segment_track_passes_disabled_quiet_flag(tmp_path, monkeypatch):
    seen_disabled: list[bool] = []

    class FakeReporter:
        def log(self, message: str, *, style: str | None = None) -> None:
            pass

        def create_progress(self, *, disabled: bool = False, spinner_name: str = "line"):
            seen_disabled.append(disabled)
            return NullProgressBar()

    class FakeResp:
        url = "https://example.com/seg.ts"

        def raise_for_status(self):
            pass

        async def read(self):
            return b"segment-bytes"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def request(self, *args, **kwargs):
            return FakeResp()

        async def close(self):
            pass

    monkeypatch.setattr(streams_mod, "create_backend_session", lambda *a, **kw: FakeSession())
    seg = streams_mod.SegmentSpec(index=0, url="https://example.com/seg.ts")
    paths = asyncio.run(
        streams_mod._download_segment_track(
            [seg],
            tmp_path / "segs",
            [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
            {},
            True,
            5.0,
            1,
            1,
            "aiohttp",
            False,
            label="HLS VIDEO",
            reporter=FakeReporter(),
            quiet=True,
        )
    )
    assert seen_disabled == [True]
    assert paths[0].read_bytes() == b"segment-bytes"


def test_issue8_flush_buffer_shields_write_and_record_together():
    async def scenario():
        written: list[tuple[int, bytes]] = []
        write_started = asyncio.Event()
        release_write = asyncio.Event()

        class SlowWriter:
            async def write_at(self, offset: int, data: bytes) -> None:
                write_started.set()
                await release_write.wait()
                written.append((offset, data))

        chunk = ChunkTask(1, 0, 10, 0, 0, retries=2)
        coord = DownloadCoordinator(
            total_size=10,
            tracker=RangeTracker(),
            chunks=[chunk],
            allow_tail_split=False,
            max_net_retries=2,
        )
        rt = InterfaceRuntime(
            idx=0,
            info=InterfaceInfo("Wi-Fi", "127.0.0.1", 300),
            target_url="https://example.com/file.bin",
            session=object(),  # type: ignore[arg-type]
            task_id=0,
            scaler=BDPScaler(1, 2),
        )
        buf = bytearray(b"0123456789")
        task = asyncio.create_task(
            workers_mod._flush_buffer(buf, chunk, SlowWriter(), coord, NullProgressBar(), 0, rt)
        )
        await write_started.wait()
        task.cancel()
        release_write.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        # Let shielded coroutine finish its record_written step
        await asyncio.sleep(0.05)
        assert written == [(0, b"0123456789")]
        assert chunk.written_end == 10
        assert coord.tracker.is_complete(10)

    asyncio.run(scenario())


def test_issue18_change_job_folder_rejects_active_or_completed(tmp_path):
    from speedforge_bridge.server import DownloadQueueServer

    async def scenario():
        srv = DownloadQueueServer(
            port=0,
            state_dir=tmp_path,
            download_dir=tmp_path / "dl",
            candidates_override=[InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
            notify=False,
        )
        job, _ = srv._build_job_from_dict({"url": "https://example.com/file.bin", "auto_start": False})
        srv.jobs[job.id] = job

        class FakeReq:
            match_info = {"id": job.id}

            async def json(self):
                return {"save_dir": str(tmp_path / "other")}

        for bad_status in ("downloading", "completed"):
            job.status = bad_status
            resp = await srv._handle_change_job_folder(FakeReq())
            assert resp.status == 409

    asyncio.run(scenario())


def test_issue20_autostart_fallback_when_source_gui_missing(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(Path, "exists", lambda self: False)
    monkeypatch.setattr(post_actions_mod.shutil, "which", lambda name: None)
    cmd = get_windows_autostart_command()
    assert "speedforge_gui.py" not in cmd
    assert "-m speedforge_cli.main --tray --minimized" in cmd

    monkeypatch.setattr(post_actions_mod.shutil, "which", lambda name: r"C:\Scripts\speedforge-gui.exe")
    cmd_script = get_windows_autostart_command()
    assert cmd_script == r'"C:\Scripts\speedforge-gui.exe" --minimized'


def test_issue20_cli_benchmark_and_tray_catch_download_error(monkeypatch):
    import importlib

    cli_main = importlib.import_module("speedforge_cli.main")
    tray_mod = importlib.import_module("speedforge_desktop.tray")

    def raise_err(*args, **kwargs):
        raise DownloadError("bad interface")

    monkeypatch.setattr(cli_main, "resolve_requested_interfaces", raise_err)
    monkeypatch.setattr(sys, "argv", ["speedforge", "--benchmark", "--interfaces", "NoSuchAdapter"])
    assert cli_main.main() == 1

    monkeypatch.setattr(tray_mod, "SpeedForgeTrayApp", raise_err)
    monkeypatch.setattr(cli_main, "try_focus_running_instance", lambda port=9742: False)
    monkeypatch.setattr(sys, "argv", ["speedforge", "--tray", "--download-dir", r"C:\invalid\path"])
    assert cli_main.main() == 1


def test_issue13_dash_skips_image_adaptation_set():
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
  <Period>
    <AdaptationSet contentType="image" mimeType="image/jpeg">
      <Representation id="thumb" bandwidth="50"><BaseURL>thumb.jpg</BaseURL></Representation>
    </AdaptationSet>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="v1" bandwidth="1000" height="720"><BaseURL>v.mp4</BaseURL></Representation>
    </AdaptationSet>
  </Period>
</MPD>"""
    tracks = streams_mod.parse_dash_mpd(mpd, "https://cdn.example/manifest.mpd")
    assert tracks["video"][0].url == "https://cdn.example/v.mp4"


def test_issue16_updater_does_not_pick_unrelated_sha256_sidecar():
    from speedforge_core.updater import parse_release_payload

    payload = {
        "tag_name": "v1.4.2",
        "html_url": "https://github.com/nycure/SpeedForge/releases/tag/v1.4.2",
        "body": "",
        "assets": [
            {
                "name": "SpeedForge-Setup-1.4.2-win64.exe",
                "browser_download_url": "https://github.com/nycure/SpeedForge/releases/download/v1.4.2/SpeedForge-Setup-1.4.2-win64.exe",
            },
            {
                "name": "SpeedForge-Extension-1.4.2.zip.sha256",
                "browser_download_url": "https://github.com/nycure/SpeedForge/releases/download/v1.4.2/SpeedForge-Extension-1.4.2.zip.sha256",
            },
        ],
    }
    info = parse_release_payload(payload, current_version="1.4.1")
    assert info.asset_name == "SpeedForge-Setup-1.4.2-win64.exe"
    assert info.sha_asset_url is None


def test_workers_pending_commit_task_tracked_and_drained():
    async def scenario():
        release = asyncio.Event()
        started = asyncio.Event()
        recorded = False

        class SlowWriter:
            async def write_at(self, offset: int, data: bytes) -> None:
                started.set()
                await release.wait()

        chunk = ChunkTask(1, 0, 4, 0, 0, retries=1)
        coord = DownloadCoordinator(
            total_size=4,
            tracker=RangeTracker(),
            chunks=[chunk],
            allow_tail_split=False,
            max_net_retries=1,
        )
        orig_rec = coord.record_written

        async def wrapped_rec(c, off, n):
            nonlocal recorded
            await orig_rec(c, off, n)
            recorded = True

        coord.record_written = wrapped_rec  # type: ignore[method-assign]
        rt = InterfaceRuntime(
            idx=0,
            info=InterfaceInfo("Wi-Fi", "127.0.0.1", 300),
            target_url="https://example.com/file.bin",
            session=object(),  # type: ignore[arg-type]
            task_id=0,
            scaler=BDPScaler(1, 2),
        )
        task = asyncio.create_task(
            workers_mod._flush_buffer(bytearray(b"test"), chunk, SlowWriter(), coord, NullProgressBar(), 0, rt)
        )
        await started.wait()
        assert len(workers_mod._PENDING_COMMIT_TASKS) == 1
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        release.set()
        await workers_mod.drain_pending_commits()
        assert recorded is True
        assert len(workers_mod._PENDING_COMMIT_TASKS) == 0

    asyncio.run(scenario())


def test_torrents_fetch_remote_torrent_async_uses_proxy_and_enforces_limit(tmp_path, monkeypatch):
    seen_kw: list[dict] = []

    def make_fake_session(chunks: list[bytes]):
        def fake_create(backend, **kw):
            seen_kw.append(kw)

            class FakeResp:
                def raise_for_status(self):
                    pass

                async def iter_chunked(self, size):
                    for ch in chunks:
                        yield ch

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

            class FakeSess:
                def request(self, *args, **kwargs):
                    return FakeResp()

                async def close(self):
                    pass

            return FakeSess()

        return fake_create

    monkeypatch.setattr(torrents_mod, "create_backend_session", make_fake_session([b"d8:test"]))
    out = asyncio.run(
        torrents_mod._fetch_remote_torrent_async(
            "https://example.com/file.torrent",
            tmp_path,
            [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
            proxy="http://127.0.0.1:8080",
        )
    )
    assert out.read_bytes() == b"d8:test"
    assert seen_kw[0]["proxy"] == "http://127.0.0.1:8080"
    assert seen_kw[0]["per_iface_dns"] is False

    monkeypatch.setattr(
        torrents_mod,
        "create_backend_session",
        make_fake_session([b"x" * (20 * 1024 * 1024 + 1)]),
    )
    import pytest

    with pytest.raises(DownloadError, match="20 MB"):
        asyncio.run(
            torrents_mod._fetch_remote_torrent_async(
                "https://example.com/huge.torrent",
                tmp_path,
                [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
            )
        )


def test_server_safe_target_path_leaves_stream_ext_to_download_stream(tmp_path):
    from speedforge_bridge.server import DownloadQueueServer

    srv = DownloadQueueServer(
        port=0,
        state_dir=tmp_path,
        download_dir=tmp_path / "dl",
        candidates_override=[InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
        notify=False,
    )
    name, out = srv._safe_target_path(None, "https://cdn.example/live.m3u8", save_dir=tmp_path / "dl")
    assert name == "live"
    assert Path(out).suffix == ""


def test_updater_rejects_bare_hash_when_disallowed():
    from speedforge_core.updater import parse_release_payload, parse_sha256_sidecar_text

    bare = "a" * 64
    assert (
        parse_sha256_sidecar_text(bare, asset_name="SpeedForge-Setup-1.4.2-win64.exe", allow_bare_hash=False)
        is None
    )
    assert (
        parse_sha256_sidecar_text(bare, asset_name="SpeedForge-Setup-1.4.2-win64.exe", allow_bare_hash=True)
        == bare
    )
    info = parse_release_payload(
        {
            "tag_name": "v1.4.2",
            "body": bare,
            "assets": [
                {
                    "name": "SpeedForge-Setup-1.4.2-win64.exe",
                    "browser_download_url": "https://github.com/nycure/SpeedForge/releases/download/v1.4.2/SpeedForge-Setup-1.4.2-win64.exe",
                },
                {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": "https://github.com/nycure/SpeedForge/releases/download/v1.4.2/SHA256SUMS.txt",
                },
            ],
        },
        current_version="1.4.1",
    )
    assert info.expected_sha256 is None
