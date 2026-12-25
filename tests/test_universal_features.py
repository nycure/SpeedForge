import asyncio
import hashlib
import io
import json
from pathlib import Path
import re
import socket
import sys
import tomllib
import types

import aiohttp
from aiohttp import web
import psutil
import pytest

import dual_dl
from dual_dl_core import (
    APP_NAME,
    APP_VERSION,
    DEFAULT_FIREFOX_EXTENSION_ID,
    GITHUB_REPO,
    NATIVE_HOST_NAME,
    DownloadError,
    DownloadQueueServer,
    InterfaceInfo,
    UpdateInfo,
    build_parser,
    create_tray_icon_image,
    detect_interfaces,
    download_and_verify_update,
    download_file,
    download_torrent,
    enable_windows_sparse,
    get_ffmpeg_install_command,
    get_windows_autostart,
    handle_native_command,
    install_native_host,
    is_downloadable_clipboard_url,
    is_ffmpeg_available,
    is_newer_version,
    is_torrent_target,
    launch_installer,
    parse_release_payload,
    parse_semver,
    parse_time_window,
    read_native_message,
    resolve_media_url,
    resolve_update_sha256,
    seconds_until_window_change,
    set_windows_autostart,
    uninstall_native_host,
    verify_update_sha256,
    write_native_message,
)
from dual_dl_core.interfaces import is_usable_ip
import dual_dl_core.queue_daemon as queue_daemon
import dual_dl_core.torrents as torrents_mod


ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Phase 1: IPv6 Support, NTFS Sparse Pre-Allocation, Presigned URL Refresh
# ---------------------------------------------------------------------------


def test_is_usable_ip_filters_ipv4_and_ipv6():
    assert is_usable_ip("192.168.1.25")
    assert not is_usable_ip("127.0.0.1")
    assert not is_usable_ip("169.254.10.20")

    assert is_usable_ip("2405:201:1234::5")
    assert not is_usable_ip("::1")
    assert not is_usable_ip("fe80::1")
    assert not is_usable_ip("fec0::1")
    assert not is_usable_ip("ff02::1")
    assert not is_usable_ip("not-an-ip")


def test_detect_interfaces_ipv6_opt_in(monkeypatch):
    fake_addrs = {
        "Wi-Fi": [types.SimpleNamespace(family=socket.AF_INET, address="192.168.1.50")],
        "Cellular 5G": [
            types.SimpleNamespace(family=socket.AF_INET6, address="fe80::1234%12"),
            types.SimpleNamespace(family=socket.AF_INET6, address="2405:201:abc::9%12"),
        ],
    }
    fake_stats = {
        "Wi-Fi": types.SimpleNamespace(isup=True, speed=150),
        "Cellular 5G": types.SimpleNamespace(isup=True, speed=350),
    }
    monkeypatch.setattr(psutil, "net_if_addrs", lambda: fake_addrs)
    monkeypatch.setattr(psutil, "net_if_stats", lambda: fake_stats)
    monkeypatch.setattr("dual_dl_core.interfaces.get_windows_if_index_map", lambda: {})
    monkeypatch.setattr("dual_dl_core.interfaces.get_windows_adapter_maps", lambda: ({}, {}))

    ipv4_only = detect_interfaces(include_ipv6=False)
    assert [i.ip for i in ipv4_only] == ["192.168.1.50"]

    with_v6 = detect_interfaces(include_ipv6=True)
    assert [i.ip for i in with_v6] == ["192.168.1.50", "2405:201:abc::9"]


def test_enable_windows_sparse_roundtrip(tmp_path):
    target = tmp_path / "sparse_test.part"
    payload = b"SPEEDFORGE-SPARSE-OK"
    with open(target, "wb") as f:
        enable_windows_sparse(f)
        f.truncate(1024 * 1024)
        f.seek(512 * 1024)
        f.write(payload)

    with open(target, "rb") as f:
        assert f.seek(0, 2) == 1024 * 1024
        f.seek(512 * 1024)
        assert f.read(len(payload)) == payload


def test_presigned_url_refresh_on_403_end_to_end(tmp_path):
    async def scenario():
        total_size = 3 * 1024 * 1024
        raw_data = bytes((i * 17) % 251 for i in range(total_size))
        redirect_version = {"ver": 1}

        async def handle_entry(request: web.Request) -> web.Response:
            target = f"/cdn-v{redirect_version['ver']}"
            raise web.HTTPFound(location=target)

        async def serve_range(request: web.Request, *, expired: bool) -> web.Response:
            range_hdr = request.headers.get("Range", "bytes=0-0")
            spec = range_hdr.replace("bytes=", "")
            start_s, end_s = spec.split("-", 1)
            start = int(start_s)
            end = int(end_s) if end_s else total_size - 1
            end = min(end, total_size - 1)

            if expired and start >= 1024 * 1024:
                # Flip to v2 once expired hit occurs so subsequent refresh gets fresh signed URL
                redirect_version["ver"] = 2
                return web.Response(status=403, text="Presigned URL expired")

            chunk = raw_data[start : end + 1]
            return web.Response(
                status=206,
                body=chunk,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{total_size}",
                    "Content-Length": str(len(chunk)),
                    "Accept-Ranges": "bytes",
                },
            )

        async def handle_v1(request: web.Request) -> web.Response:
            return await serve_range(request, expired=True)

        async def handle_v2(request: web.Request) -> web.Response:
            return await serve_range(request, expired=False)

        app = web.Application()
        app.router.add_get("/asset.bin", handle_entry)
        app.router.add_get("/cdn-v1", handle_v1)
        app.router.add_get("/cdn-v2", handle_v2)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        try:
            out_file = tmp_path / "refreshed.bin"
            cands = [InterfaceInfo("Loop1", "127.0.0.1", 1000)]
            final_path = await download_file(
                url=f"http://127.0.0.1:{port}/asset.bin",
                output=str(out_file),
                candidates=cands,
                workers_per_iface=1,
                auto_scale=False,
                chunk_mb=1,
                manual_ips=True,
                hot_plug=False,
                per_iface_dns=False,
                allow_tail_split=False,
                quiet=True,
            )
            assert final_path == out_file
            assert out_file.read_bytes() == raw_data
            assert redirect_version["ver"] == 2
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Phase 2: Native Messaging Host & Chrome/Edge Extension
# ---------------------------------------------------------------------------


def test_native_messaging_binary_framing_roundtrip():
    buf = io.BytesIO()
    payload = {"cmd": "ping", "port": 9742, "nested": ["a", 1]}
    write_native_message(payload, stream=buf)
    buf.seek(0)
    decoded = read_native_message(stream=buf)
    assert decoded == payload
    assert read_native_message(stream=io.BytesIO(b"")) is None


def test_native_host_commands_ping_and_credentials(tmp_path):
    assert handle_native_command({"cmd": "ping"}, state_dir=tmp_path) == {
        "ok": True,
        "version": APP_VERSION,
    }

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        unused_port = s.getsockname()[1]

    creds = handle_native_command({"cmd": "get_credentials", "port": unused_port}, state_dir=tmp_path)
    assert creds["ok"] is True
    assert creds["port"] == unused_port
    assert len(creds["token"]) == 64
    assert creds["running"] is False

    denied = handle_native_command(
        {"cmd": "ensure_daemon", "port": unused_port},
        state_dir=tmp_path,
        spawn_if_needed=False,
    )
    assert denied["ok"] is False


def test_install_and_uninstall_native_host_files(tmp_path):
    written = install_native_host(
        state_dir=tmp_path,
        extension_ids=["abcdefghijklmnopabcdefghijklmnop"],
        register_windows_registry=False,
    )
    assert written["launcher"].exists()
    assert "@echo off" in written["launcher"].read_text(encoding="utf-8")

    chrome_manifest = json.loads(written["chrome_manifest"].read_text(encoding="utf-8"))
    edge_manifest = json.loads(written["edge_manifest"].read_text(encoding="utf-8"))
    firefox_manifest = json.loads(written["firefox_manifest"].read_text(encoding="utf-8"))
    assert chrome_manifest["name"] == NATIVE_HOST_NAME
    assert edge_manifest["name"] == NATIVE_HOST_NAME
    assert firefox_manifest["name"] == NATIVE_HOST_NAME
    assert chrome_manifest["allowed_origins"] == [
        "chrome-extension://abcdefghijklmnopabcdefghijklmnop/"
    ]
    assert firefox_manifest["allowed_extensions"] == [DEFAULT_FIREFOX_EXTENSION_ID]

    uninstall_native_host(state_dir=tmp_path, unregister_windows_registry=False)
    assert not written["launcher"].exists()
    assert not written["chrome_manifest"].exists()
    assert not written["edge_manifest"].exists()
    assert not written["firefox_manifest"].exists()


def test_extension_manifest_and_privacy_policy():
    manifest = json.loads(
        (ROOT / "extension" / "targets" / "chromium" / "manifest.json").read_text(encoding="utf-8")
    )
    assert "nativeMessaging" in manifest["permissions"]
    assert "downloads" in manifest["permissions"]
    assert "webRequest" in manifest["optional_permissions"]
    assert "scripting" in manifest["optional_permissions"]
    assert "SpeedForge" in manifest["name"]
    assert manifest["version"] == APP_VERSION

    ff_manifest = json.loads(
        (ROOT / "extension" / "targets" / "firefox" / "manifest.json").read_text(encoding="utf-8")
    )
    assert ff_manifest["browser_specific_settings"]["gecko"]["id"] == DEFAULT_FIREFOX_EXTENSION_ID
    assert ff_manifest["browser_specific_settings"]["gecko"]["data_collection_permissions"]["required"] == ["none"]
    assert ff_manifest["background"]["scripts"] == ["background.js"]
    assert (ROOT / "PRIVACY.md").exists()


# ---------------------------------------------------------------------------
# Phase 3: Local Web Dashboard, Updates API & System Tray Helpers
# ---------------------------------------------------------------------------


def test_queue_server_dashboard_updates_and_magnet_job(tmp_path, monkeypatch):
    async def fake_check_updates(**kwargs):
        return UpdateInfo(
            current_version="1.0.0",
            latest_version="1.2.0",
            update_available=True,
            release_url=f"https://github.com/{GITHUB_REPO}/releases/tag/v1.2.0",
            asset_url=f"https://github.com/{GITHUB_REPO}/releases/download/v1.2.0/SpeedForge-Setup-1.2.0-win64.exe",
            asset_name="SpeedForge-Setup-1.2.0-win64.exe",
            expected_sha256="a" * 64,
        )

    monkeypatch.setattr(queue_daemon, "check_for_updates", fake_check_updates)

    async def scenario():
        srv = DownloadQueueServer(
            port=0,
            state_dir=tmp_path / "state",
            download_dir=tmp_path / "downloads",
            candidates_override=[InterfaceInfo("Wi-Fi", "127.0.0.1", 150)],
            notify=False,
        )
        port = await srv.start()
        state_file = tmp_path / "state" / "server_state.json"
        assert state_file.exists()
        try:
            base = f"http://127.0.0.1:{port}"
            auth_headers = {"Authorization": f"Bearer {srv.token}"}
            async with aiohttp.ClientSession() as client:
                async with client.get(f"{base}/") as resp:
                    assert resp.status == 200
                    html = await resp.text()
                    assert "SpeedForge" in html

                async with client.get(f"{base}/api/updates", headers=auth_headers) as resp:
                    assert resp.status == 200
                    up_data = await resp.json()
                    assert up_data["update_available"] is True
                    assert up_data["latest_version"] == "1.2.0"

                # auto_start=False checks validation/serialization without launching libtorrent
                async with client.post(
                    f"{base}/api/downloads",
                    headers=auth_headers,
                    json={
                        "url": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=UbuntuISO",
                        "auto_start": False,
                    },
                ) as resp:
                    assert resp.status == 201
                    body = await resp.json()
                    assert body["job"]["filename"] == "UbuntuISO"

                async with client.post(
                    f"{base}/api/downloads",
                    headers=auth_headers,
                    json={
                        "url": "https://example.com/watch?v=abc",
                        "extract_media": True,
                        "auto_start": False,
                    },
                ) as resp:
                    assert resp.status == 201
                    body = await resp.json()
                    assert body["job"]["extract_media"] is True
                    assert body["job"]["filename"] == "pending"
        finally:
            await srv.stop()

        assert not state_file.exists()

    asyncio.run(scenario())


def test_clipboard_url_filter_and_tray_icon():
    assert is_downloadable_clipboard_url("https://cdn.example.com/archive.zip")
    assert is_downloadable_clipboard_url("https://cdn.example.com/movie.mkv?token=123")
    assert not is_downloadable_clipboard_url("https://example.com/article")
    assert not is_downloadable_clipboard_url("ftp://example.com/file.zip")
    assert not is_downloadable_clipboard_url("https://example.com/a file.zip")

    img = create_tray_icon_image(64)
    assert img.size == (64, 64)
    assert img.mode == "RGBA"


# ---------------------------------------------------------------------------
# Phase 4: yt-dlp Extractor, Torrent Engine Fallback, Auto-Updater
# ---------------------------------------------------------------------------


def test_extractors_resolve_media_url_mocked(monkeypatch):
    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            return {
                "title": "Sample: Video/1080p?",
                "ext": "mp4",
                "url": "https://cdn.video.example/stream.m3u8",
                "protocol": "m3u8_native",
                "filesize": 98765432,
                "http_headers": {"Referer": "https://video.example/"},
            }

    fake_mod = types.SimpleNamespace(YoutubeDL=FakeYDL)
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_mod)
    monkeypatch.setattr("dual_dl_core.extractors.is_ytdlp_available", lambda: True)

    media = asyncio.run(resolve_media_url("https://video.example/watch?v=1", quality="1080p"))
    assert media.url == "https://cdn.video.example/stream.m3u8"
    assert media.filename.endswith(".mp4")
    assert ":" not in media.filename and "/" not in media.filename
    assert media.is_manifest is True
    assert media.filesize == 98765432
    assert media.headers["Referer"] == "https://video.example/"


def test_torrents_target_detection_and_missing_libtorrent(tmp_path, monkeypatch):
    assert is_torrent_target("magnet:?xt=urn:btih:12345")
    assert is_torrent_target("https://example.com/linux.torrent")
    assert not is_torrent_target("https://example.com/linux.iso")

    monkeypatch.setattr(torrents_mod, "is_libtorrent_available", lambda: False)
    with pytest.raises(DownloadError, match="libtorrent"):
        asyncio.run(
            download_torrent(
                "magnet:?xt=urn:btih:12345",
                tmp_path,
                [InterfaceInfo("Wi-Fi", "127.0.0.1", 150)],
            )
        )


def test_updater_semver_and_release_payload_and_sha256(tmp_path):
    assert parse_semver("v1.2.10") == (1, 2, 10)
    assert is_newer_version("1.0.1", "1.0.0")
    assert is_newer_version("v2.0.0", "1.9.9")
    assert not is_newer_version("1.0.0", "1.0.0")

    digest = "ab" * 32
    payload = {
        "tag_name": "v1.1.0",
        "html_url": f"https://github.com/{GITHUB_REPO}/releases/tag/v1.1.0",
        "body": f"SHA256: `{digest}`",
        "assets": [
            {
                "name": "SpeedForge-Portable-1.1.0-win64.zip",
                "browser_download_url": "https://example.com/portable.zip",
            },
            {
                "name": "SpeedForge-Setup-1.1.0-win64.exe",
                "browser_download_url": "https://github.com/nycure/SpeedForge/releases/download/v1.1.0/setup.exe",
            },
            {
                "name": "SpeedForgeCompanion-Setup-win64.exe",
                "browser_download_url": "https://github.com/nycure/SpeedForge/releases/download/v1.1.0/companion-setup.exe",
            },
        ],
    }
    info = parse_release_payload(payload, current_version="1.0.0")
    assert info.update_available is True
    assert info.latest_version == "1.1.0"
    assert info.asset_name == "SpeedForge-Setup-1.1.0-win64.exe"
    assert info.expected_sha256 == digest

    sample = tmp_path / "setup.exe"
    raw = b"SpeedForge installer payload"
    sample.write_bytes(raw)
    real_hash = hashlib.sha256(raw).hexdigest()
    assert verify_update_sha256(sample, real_hash.upper())
    assert not verify_update_sha256(sample, "0" * 64)


# ---------------------------------------------------------------------------
# Phase 5: Packaging Configs & CLI Flags
# ---------------------------------------------------------------------------


def test_packaging_manifests_valid_and_branded(capsys):
    assert APP_NAME == "SpeedForge"
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:[a-zA-Z0-9.-]+)?", APP_VERSION)
    assert GITHUB_REPO == "nycure/SpeedForge"

    pyproj = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproj["project"]["name"] == "speedforge"
    assert pyproj["project"]["version"] == APP_VERSION
    assert pyproj["project"]["urls"]["Repository"] == f"https://github.com/{GITHUB_REPO}"

    for fname in ("com.dualdl.host.chrome.json", "com.dualdl.host.edge.json"):
        data = json.loads((ROOT / "packaging" / fname).read_text(encoding="utf-8"))
        assert data["name"] == NATIVE_HOST_NAME
        assert data["type"] == "stdio"

    for check_path in (
        ROOT / "packaging" / "installer.iss",
        ROOT / "packaging" / "build_windows.ps1",
        ROOT / ".github" / "workflows" / "release.yml",
        ROOT / ".github" / "workflows" / "pypi.yml",
        ROOT / "packaging" / "winget" / "nycure.SpeedForge.yaml",
        ROOT / "packaging" / "winget" / "nycure.SpeedForge.installer.yaml",
        ROOT / "packaging" / "winget" / "nycure.SpeedForge.locale.en-US.yaml",
        ROOT / "packaging" / "winget-companion" / "nycure.SpeedForgeCompanion.yaml",
        ROOT / "packaging" / "winget-companion" / "nycure.SpeedForgeCompanion.installer.yaml",
        ROOT / "packaging" / "winget-companion" / "nycure.SpeedForgeCompanion.locale.en-US.yaml",
    ):
        txt = check_path.read_text(encoding="utf-8")
        assert "SpeedForge" in txt

    parser = build_parser()
    args = parser.parse_args(
        [
            "--ipv6",
            "--tray",
            "--minimized",
            "--open-browser",
            "--schedule",
            "01:00-07:00",
            "--extract-media",
            "--torrent",
            "--self-update",
            "--no-launch",
            "https://example.com/file.bin",
        ]
    )
    assert args.ipv6 is True
    assert args.tray is True
    assert args.minimized is True
    assert args.open_browser is True
    assert args.schedule == "01:00-07:00"
    assert args.extract_media is True
    assert args.torrent is True
    assert args.self_update is True
    assert args.no_launch is True

    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["--version"])
    assert exc.value.code == 0
    assert f"{APP_NAME} {APP_VERSION}" in capsys.readouterr().out
    assert hasattr(dual_dl, "SpeedForgeTrayApp")


def test_time_window_schedule_and_daemon_night_mode(tmp_path):
    from datetime import datetime

    win_day = parse_time_window("9:00-17:30")
    assert win_day.raw == "09:00-17:30"
    assert win_day.contains(datetime(2026, 12, 21, 10, 0))
    assert not win_day.contains(datetime(2026, 12, 21, 18, 0))

    win_night = parse_time_window("23:00-06:00")
    assert win_night.overnight is True
    assert win_night.contains(datetime(2026, 12, 21, 23, 45))
    assert win_night.contains(datetime(2026, 12, 21, 3, 15))
    assert not win_night.contains(datetime(2026, 12, 21, 12, 0))
    assert seconds_until_window_change("23:00-06:00", datetime(2026, 12, 21, 22, 0)) == 3600.0

    for bad in ("invalid", "25:00-01:00", "01:00-01:00"):
        with pytest.raises(DownloadError):
            parse_time_window(bad)

    payload = b"NightModePayload" * 512
    clock = [datetime(2026, 12, 21, 12, 0)]  # Outside 01:00-07:00

    async def handle_file(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        if rng == "bytes=0-0":
            return web.Response(
                body=payload[:1],
                status=206,
                headers={
                    "Content-Range": f"bytes 0-0/{len(payload)}",
                    "Accept-Ranges": "bytes",
                },
            )
        if rng and rng.startswith("bytes="):
            s, e = rng[6:].split("-", 1)
            si, ei = int(s), int(e)
            return web.Response(
                body=payload[si : ei + 1],
                status=206,
                headers={
                    "Content-Range": f"bytes {si}-{ei}/{len(payload)}",
                    "Accept-Ranges": "bytes",
                },
            )
        return web.Response(body=payload)

    async def scenario():
        app = web.Application()
        app.router.add_get("/night.bin", handle_file)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        fport = site._server.sockets[0].getsockname()[1]

        srv = DownloadQueueServer(
            port=0,
            state_dir=tmp_path / "state",
            download_dir=tmp_path / "dl",
            candidates_override=[InterfaceInfo("Wi-Fi", "127.0.0.1", 150)],
            notify=False,
            schedule_window_override="01:00-07:00",
            now_fn=lambda: clock[0],
        )
        port = await srv.start()
        try:
            base = f"http://127.0.0.1:{port}"
            headers = {"Authorization": f"Bearer {srv.token}"}
            async with aiohttp.ClientSession() as client:
                async with client.post(
                    f"{base}/api/downloads",
                    headers=headers,
                    json={"url": f"http://127.0.0.1:{fport}/night.bin", "auto_start": True},
                ) as resp:
                    assert resp.status == 201
                    job = (await resp.json())["job"]
                    assert job["status"] == "waiting_schedule"

                clock[0] = datetime(2026, 12, 21, 2, 0)
                srv._apply_schedule_policy()
                for _ in range(40):
                    async with client.get(f"{base}/api/downloads", headers=headers) as r:
                        cur = (await r.json())["jobs"][0]
                        if cur["status"] == "completed":
                            break
                    await asyncio.sleep(0.1)
                else:
                    raise AssertionError("Scheduled job did not finish once window opened")
                assert (tmp_path / "dl" / "night.bin").read_bytes() == payload
        finally:
            await srv.stop()
            await runner.cleanup()

    asyncio.run(scenario())


def test_updater_sidecar_sha256_download_and_mismatch_rejection(tmp_path):
    installer_bytes = b"MZ-SpeedForge-Setup-1.2.0" * 1024
    real_sha = hashlib.sha256(installer_bytes).hexdigest()

    async def handle_setup(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        if rng == "bytes=0-0":
            return web.Response(
                body=installer_bytes[:1],
                status=206,
                headers={"Content-Range": f"bytes 0-0/{len(installer_bytes)}", "Accept-Ranges": "bytes"},
            )
        if rng and rng.startswith("bytes="):
            s, e = rng[6:].split("-", 1)
            si, ei = int(s), int(e)
            return web.Response(
                body=installer_bytes[si : ei + 1],
                status=206,
                headers={"Content-Range": f"bytes {si}-{ei}/{len(installer_bytes)}", "Accept-Ranges": "bytes"},
            )
        return web.Response(body=installer_bytes)

    async def handle_good_sha(request: web.Request) -> web.Response:
        return web.Response(text=f"{real_sha}  SpeedForge-Setup-1.2.0-win64.exe\n")

    async def scenario():
        app = web.Application()
        app.router.add_get("/SpeedForge-Setup-1.2.0-win64.exe", handle_setup)
        app.router.add_get("/SpeedForge-Setup-1.2.0-win64.exe.sha256", handle_good_sha)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        try:
            payload = {
                "tag_name": "v1.2.0",
                "html_url": "https://github.com/nycure/SpeedForge/releases/tag/v1.2.0",
                "body": "SpeedForge release without inline digest",
                "assets": [
                    {
                        "name": "SpeedForgeCompanion-Setup-win64.exe.sha256",
                        "browser_download_url": f"http://127.0.0.1:{port}/companion.sha256",
                    },
                    {
                        "name": "SpeedForge-Setup-1.2.0-win64.exe",
                        "browser_download_url": f"http://127.0.0.1:{port}/SpeedForge-Setup-1.2.0-win64.exe",
                    },
                    {
                        "name": "SpeedForge-Setup-1.2.0-win64.exe.sha256",
                        "browser_download_url": f"http://127.0.0.1:{port}/SpeedForge-Setup-1.2.0-win64.exe.sha256",
                    },
                ],
            }
            info = parse_release_payload(payload, current_version="1.1.0", allow_loopback_http=True)
            assert info.update_available is True
            assert info.sha_asset_url.endswith("/SpeedForge-Setup-1.2.0-win64.exe.sha256")

            resolved = await resolve_update_sha256(info)
            assert resolved == real_sha

            candidates = [InterfaceInfo("Wi-Fi", "127.0.0.1", 500)]
            # Unsigned mock release must be rejected while PINNED_UPDATE_PUBLIC_KEY_B64 is active
            with pytest.raises(DownloadError, match="Ed25519 signature"):
                await download_and_verify_update(info, tmp_path / "unsigned_dl", candidates)
            assert not (tmp_path / "unsigned_dl" / "SpeedForge-Setup-1.2.0-win64.exe").exists()

            dl_path = await download_and_verify_update(
                info, tmp_path / "dl", candidates, public_key_b64=""
            )
            assert dl_path.exists()
            assert verify_update_sha256(dl_path, real_sha)
            assert launch_installer(dl_path, dry_run=True) == [str(dl_path)]

            with pytest.raises(DownloadError):
                await download_and_verify_update(
                    info,
                    tmp_path / "bad_dl",
                    candidates,
                    expected_sha256="f" * 64,
                    public_key_b64="",
                )
            assert not (tmp_path / "bad_dl" / "SpeedForge-Setup-1.2.0-win64.exe").exists()
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_batch_downloads_adapter_filter_and_sha256_endpoint(tmp_path):
    payload_a = b"BatchAlpha" * 400
    payload_b = b"BatchBeta" * 400

    async def serve_a(request: web.Request) -> web.Response:
        return web.Response(body=payload_a)

    async def serve_b(request: web.Request) -> web.Response:
        return web.Response(body=payload_b)

    async def scenario():
        app = web.Application()
        app.router.add_get("/a.bin", serve_a)
        app.router.add_get("/b.bin", serve_b)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        fport = site._server.sockets[0].getsockname()[1]

        srv = DownloadQueueServer(
            port=0,
            state_dir=tmp_path / "state",
            download_dir=tmp_path / "dl",
            candidates_override=[
                InterfaceInfo("Wi-Fi", "127.0.0.1", 150),
                InterfaceInfo("BadLink", "203.0.113.99", 10),
            ],
            notify=False,
        )
        port = await srv.start()
        try:
            base = f"http://127.0.0.1:{port}"
            headers = {"Authorization": f"Bearer {srv.token}"}
            async with aiohttp.ClientSession() as client:
                async with client.post(
                    f"{base}/api/downloads/batch",
                    headers=headers,
                    json={
                        "urls": [
                            f"http://127.0.0.1:{fport}/a.bin",
                            f"http://127.0.0.1:{fport}/b.bin",
                        ],
                        "allowed_interfaces": ["Wi-Fi"],
                    },
                ) as resp:
                    assert resp.status == 201
                    jobs = (await resp.json())["jobs"]
                    assert len(jobs) == 2
                    assert all(j["allowed_interfaces"] == ["Wi-Fi"] for j in jobs)

                for _ in range(50):
                    async with client.get(f"{base}/api/downloads", headers=headers) as r:
                        cur = (await r.json())["jobs"]
                        if all(j["status"] == "completed" for j in cur):
                            break
                    await asyncio.sleep(0.1)
                else:
                    raise AssertionError("Batch jobs did not complete using allowed Wi-Fi filter")

                async with client.post(
                    f"{base}/api/downloads/{jobs[0]['id']}/sha256",
                    headers=headers,
                ) as r:
                    assert r.status == 200
                    sdata = await r.json()
                    assert sdata["sha256"] == hashlib.sha256(payload_a).hexdigest()
        finally:
            await srv.stop()
            await runner.cleanup()

    asyncio.run(scenario())


def test_windows_autostart_and_ffmpeg_helpers(monkeypatch):
    store: dict[tuple[str, str], str] = {}

    class FakeKey:
        def __init__(self, subkey: str):
            self.subkey = subkey

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeWinreg:
        HKEY_CURRENT_USER = "HKCU"
        KEY_READ = 1
        KEY_SET_VALUE = 2
        REG_SZ = 1

        @staticmethod
        def CreateKey(_hive, subkey):
            return FakeKey(subkey)

        @staticmethod
        def OpenKey(_hive, subkey, _res=0, _acc=0):
            return FakeKey(subkey)

        @staticmethod
        def SetValueEx(key, name, _res, _typ, val):
            store[(key.subkey, name)] = val

        @staticmethod
        def QueryValueEx(key, name):
            if (key.subkey, name) not in store:
                raise FileNotFoundError()
            return (store[(key.subkey, name)], 1)

        @staticmethod
        def DeleteValue(key, name):
            if (key.subkey, name) not in store:
                raise FileNotFoundError()
            del store[(key.subkey, name)]

    assert get_windows_autostart(reg_module=FakeWinreg) is False
    assert set_windows_autostart(True, command='"SpeedForgeGUI.exe" --minimized', reg_module=FakeWinreg) is True
    assert get_windows_autostart(reg_module=FakeWinreg) is True
    assert set_windows_autostart(False, reg_module=FakeWinreg) is False
    assert get_windows_autostart(reg_module=FakeWinreg) is False

    monkeypatch.setattr("shutil.which", lambda name: None)
    assert is_ffmpeg_available() is False
    assert "winget install" in get_ffmpeg_install_command()
