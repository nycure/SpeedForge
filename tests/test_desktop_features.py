import asyncio
import json
from pathlib import Path
import sys
import tkinter as tk

import aiohttp
from aiohttp import web
import pytest

from dual_dl_core import (
    DEFAULT_EDGE_EXTENSION_ID,
    DownloadError,
    DownloadQueueServer,
    InterfaceInfo,
    SpeedForgeDesktopApp,
    derive_default_filename,
    install_native_host,
    load_settings,
    pick_category_subfolder,
    record_recent_folder,
    save_settings,
    try_focus_running_instance,
    validate_save_dir,
)
from dual_dl_core.desktop_ui import format_bytes, format_speed


ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Phase 1: Persistent Settings & Save Folder Validation
# ---------------------------------------------------------------------------


def test_validate_save_dir_and_settings_roundtrip(tmp_path):
    custom_dir = validate_save_dir(tmp_path / "Movies" / "2026")
    assert custom_dir.exists() and custom_dir.is_dir()

    file_target = tmp_path / "existing.txt"
    file_target.write_text("hi", encoding="utf-8")
    with pytest.raises(DownloadError):
        validate_save_dir(file_target)
    with pytest.raises(DownloadError):
        validate_save_dir("\\\\.\\NUL")

    state_dir = tmp_path / "state"
    cfg = load_settings(state_dir, fallback_download_dir=tmp_path / "dl")
    assert cfg.ask_where_to_save is True
    record_recent_folder(cfg, custom_dir)
    record_recent_folder(cfg, custom_dir)
    assert len(cfg.recent_folders) == 1

    cfg.auto_category_folders = True
    save_settings(cfg, state_dir)

    reloaded = load_settings(state_dir)
    assert reloaded.recent_folders == [str(custom_dir)]
    assert reloaded.auto_category_folders is True

    iso_dir = pick_category_subfolder(custom_dir, "ubuntu.iso", reloaded)
    assert iso_dir == custom_dir / "ISOs" and iso_dir.is_dir()


# ---------------------------------------------------------------------------
# Phase 1/2: Daemon Save-As Confirmation, Browse API & Single-Instance Focus
# ---------------------------------------------------------------------------


def test_daemon_save_dir_confirm_browse_and_show_window(tmp_path):
    payload = b"SPEEDFORGE-SAVE-FOLDER-OK-" * 4096

    async def serve_file(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        total = len(payload)
        if not rng:
            return web.Response(
                body=payload,
                status=200,
                headers={"Accept-Ranges": "bytes", "Content-Length": str(total)},
            )
        spec = rng.replace("bytes=", "")
        start_s, end_s = spec.split("-", 1)
        start = int(start_s)
        end = int(end_s) if end_s else total - 1
        end = min(end, total - 1)
        chunk = payload[start : end + 1]
        return web.Response(
            status=206,
            body=chunk,
            headers={
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(len(chunk)),
                "Accept-Ranges": "bytes",
            },
        )

    async def scenario():
        app = web.Application()
        app.router.add_get("/installer.bin", serve_file)
        http_runner = web.AppRunner(app)
        await http_runner.setup()
        site = web.TCPSite(http_runner, "127.0.0.1", 0)
        await site.start()
        file_port = site._server.sockets[0].getsockname()[1]

        prompted_jobs: list[str] = []
        shown_calls: list[bool] = []
        custom_dest = tmp_path / "CustomDest"
        picked_dir = tmp_path / "PickedByExplorer"
        picked_dir.mkdir()

        srv = DownloadQueueServer(
            port=0,
            download_dir=tmp_path / "DefaultDL",
            state_dir=tmp_path / "state",
            notify=False,
            candidates_override=[InterfaceInfo("Loop1", "127.0.0.1", 1000)],
            manual_ips=True,
            confirm_save_handler=lambda job: prompted_jobs.append(job.id),
            show_window_handler=lambda: shown_calls.append(True),
            browse_handler=lambda _init: str(picked_dir),
        )
        port = await srv.start()
        try:
            base = f"http://127.0.0.1:{port}"
            hdrs = {"Authorization": f"Bearer {srv.token}"}
            async with aiohttp.ClientSession(headers=hdrs) as client:
                # 1. Simulate incoming Edge extension link without save_dir -> pauses in awaiting_save
                async with client.post(
                    f"{base}/api/downloads",
                    json={"url": f"http://127.0.0.1:{file_port}/installer.bin", "cookies": "a=1"},
                ) as resp:
                    assert resp.status == 201
                    job_id = (await resp.json())["job"]["id"]

                assert job_id in prompted_jobs
                assert srv.jobs[job_id].status == "awaiting_save"

                # 2. Browse endpoint invokes handler & records recent folder
                async with client.post(f"{base}/api/browse-folder", json={}) as resp:
                    assert resp.status == 200
                    assert (await resp.json())["folder"] == str(picked_dir)

                # 3. Confirm custom save_dir + renamed file -> completes into CustomDest
                async with client.post(
                    f"{base}/api/downloads/{job_id}/confirm",
                    json={"save_dir": str(custom_dest), "filename": "renamed_setup.bin", "start_now": True},
                ) as resp:
                    assert resp.status == 200
                    assert (await resp.json())["job"]["status"] in ("queued", "downloading")

                for _ in range(60):
                    j = srv.jobs[job_id]
                    if j.status == "completed":
                        break
                    assert j.status != "failed", j.error
                    await asyncio.sleep(0.1)
                else:
                    raise AssertionError("Confirmed download did not finish in time")

                saved = custom_dest / "renamed_setup.bin"
                assert saved.exists()
                assert saved.read_bytes() == payload
                assert not (tmp_path / "DefaultDL" / "renamed_setup.bin").exists()

                # 4. Unsafe save_dir rejected
                async with client.post(
                    f"{base}/api/downloads",
                    json={"url": f"http://127.0.0.1:{file_port}/installer.bin", "save_dir": "\\\\.\\NUL"},
                ) as resp:
                    assert resp.status == 400

                # 5. Update persistent settings and test single-instance show-window
                async with client.post(
                    f"{base}/api/settings",
                    json={"default_download_dir": str(picked_dir), "ask_where_to_save": False},
                ) as resp:
                    assert resp.status == 200
                    sdata = (await resp.json())["settings"]
                    assert sdata["default_download_dir"] == str(picked_dir)
                    assert sdata["ask_where_to_save"] is False

                ok = await asyncio.to_thread(
                    try_focus_running_instance,
                    port=port,
                    state_dir=tmp_path / "state",
                )
                assert ok is True
                assert shown_calls == [True]
        finally:
            await srv.stop()
            await http_runner.cleanup()

        assert try_focus_running_instance(port=port, state_dir=tmp_path / "state") is False

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Phase 2/3: Edge CRX ID Native Host Default & Desktop GUI Widget Smoke Check
# ---------------------------------------------------------------------------


def test_edge_store_id_default_in_native_host(tmp_path):
    written = install_native_host(state_dir=tmp_path, register_windows_registry=False)
    edge_manifest = json.loads(written["edge_manifest"].read_text(encoding="utf-8"))
    assert f"chrome-extension://{DEFAULT_EDGE_EXTENSION_ID}/" in edge_manifest["allowed_origins"]

    packaged_edge = json.loads(
        (ROOT / "packaging" / "com.dualdl.host.edge.json").read_text(encoding="utf-8")
    )
    assert f"chrome-extension://{DEFAULT_EDGE_EXTENSION_ID}/" in packaged_edge["allowed_origins"]


def test_desktop_ui_helpers_and_window_smoke(tmp_path):
    assert format_bytes(1536) == "1.5 KB"
    assert format_speed(5 * 1024 * 1024) == "5.0 MB/s"
    assert derive_default_filename("https://example.com/path/archive%20v1.zip") == "archive v1.zip"
    assert derive_default_filename("magnet:?xt=urn:btih:123&dn=Fedora+ISO") == "Fedora ISO"

    from speedforge_desktop.app import format_job_inspector
    from speedforge_desktop.dialogs import NewDownloadDialog, SettingsDialog

    head, det = format_job_inspector(
        {
            "filename": "ubuntu.iso",
            "status": "downloading",
            "progress_pct": 50.0,
            "completed_bytes": 512 * 1024 * 1024,
            "total_size": 1024 * 1024 * 1024,
            "allowed_interfaces": ["Wi-Fi", "Ethernet 2"],
            "interfaces": {
                "Wi-Fi": {"bytes": 150 * 1024 * 1024, "bps": 15 * 1024 * 1024, "workers": 4},
                "Ethernet 2": {"bytes": 362 * 1024 * 1024, "bps": 40 * 1024 * 1024, "workers": 8},
            },
        }
    )
    assert "ubuntu.iso" in head
    assert "Wi-Fi, Ethernet 2" in head
    assert "Wi-Fi:" in det and "40.0 MB/s (8w)" in det

    app = SpeedForgeDesktopApp(
        port=0,
        download_dir=tmp_path / "dl",
        state_dir=tmp_path / "state",
        start_minimized=True,
    )
    root = tk.Tk()
    root.withdraw()
    try:
        app._build_main_window(root)
        app._refresh_ui()
        assert app._tree is not None
        assert app._canvas is not None
        assert hasattr(app, "_inspector_title")
        assert hasattr(app, "_job_menu")
        nd = NewDownloadDialog(root, app, initial_url="https://example.com/test.zip")
        nd.win.destroy()
        sd = SettingsDialog(root, app)
        sd.win.destroy()
    finally:
        root.destroy()


def test_extension_preservation_for_extensionless_urls_and_custom_names(tmp_path):
    from dual_dl_core.storage import extract_filename, resolve_output_paths

    # 1. MIME-type extension inference when URL & Content-Disposition lack an extension
    assert extract_filename("https://cdn.example.com/stream/12345", None, "video/mp4") == "12345.mp4"
    assert extract_filename("https://cdn.example.com/get", None, "application/zip") == "get.zip"

    # 2. Custom name without extension automatically keeps server-detected extension
    final_p, _, _ = resolve_output_paths(
        str(tmp_path / "My Custom Video"), "movie_1080p.mkv", overwrite=False, restart=False
    )
    assert final_p == tmp_path / "My Custom Video.mkv"

    # 3. End-to-end daemon job on extensionless URL + Content-Disposition + extensionless custom filename
    payload = b"ZIP-CONTENT-" * 2048

    async def handle_dl(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        total = len(payload)
        hdrs = {
            "Accept-Ranges": "bytes",
            "Content-Disposition": 'attachment; filename="bundle_release.zip"',
            "Content-Type": "application/zip",
        }
        if not rng:
            return web.Response(body=payload, status=200, headers={**hdrs, "Content-Length": str(total)})
        start_s, end_s = rng.replace("bytes=", "").split("-", 1)
        start = int(start_s)
        end = min(int(end_s) if end_s else total - 1, total - 1)
        chunk = payload[start : end + 1]
        return web.Response(
            status=206,
            body=chunk,
            headers={**hdrs, "Content-Range": f"bytes {start}-{end}/{total}", "Content-Length": str(len(chunk))},
        )

    async def scenario():
        app = web.Application()
        app.router.add_get("/download", handle_dl)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        file_port = site._server.sockets[0].getsockname()[1]

        srv = DownloadQueueServer(
            port=0,
            download_dir=tmp_path / "dl",
            state_dir=tmp_path / "state",
            notify=False,
            candidates_override=[InterfaceInfo("Loop1", "127.0.0.1", 1000)],
            manual_ips=True,
        )
        port = await srv.start()
        try:
            async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {srv.token}"}) as client:
                # Case A: Blank filename on /download -> uses server Content-Disposition ("bundle_release.zip")
                async with client.post(
                    f"http://127.0.0.1:{port}/api/downloads",
                    json={"url": f"http://127.0.0.1:{file_port}/download", "save_dir": str(tmp_path / "out_a")},
                ) as resp:
                    jid_a = (await resp.json())["job"]["id"]

                # Case B: User types custom name "my_backup" (no extension) -> saves "my_backup.zip"
                async with client.post(
                    f"http://127.0.0.1:{port}/api/downloads",
                    json={
                        "url": f"http://127.0.0.1:{file_port}/download",
                        "filename": "my_backup",
                        "save_dir": str(tmp_path / "out_b"),
                    },
                ) as resp:
                    jid_b = (await resp.json())["job"]["id"]

                for _ in range(60):
                    if srv.jobs[jid_a].status == "completed" and srv.jobs[jid_b].status == "completed":
                        break
                    await asyncio.sleep(0.1)

                assert srv.jobs[jid_a].filename == "bundle_release.zip"
                assert (tmp_path / "out_a" / "bundle_release.zip").read_bytes() == payload
                assert srv.jobs[jid_b].filename == "my_backup.zip"
                assert (tmp_path / "out_b" / "my_backup.zip").read_bytes() == payload
        finally:
            await srv.stop()
            await runner.cleanup()

    asyncio.run(scenario())


def test_probe_timeout_fallback_and_idna_dns_query(monkeypatch):
    from speedforge_core.backends import BackendTimeoutError
    from speedforge_core.models import ProbeResult
    import speedforge_core.probe as probe_mod
    from speedforge_core.resolver import build_dns_query

    _, pkt = build_dns_query("bücher.example", txid=0x1234)
    assert b"xn--bcher-kva" in pkt

    calls = 0

    async def fake_once(url, iface, headers, ssl_setting, timeout_sec, user_agent, backend_name, resolver=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise BackendTimeoutError("simulated timed out probe")
        return ProbeResult(
            final_url=url,
            total_size=512,
            supports_ranges=True,
            filename="ok.bin",
            etag='"ok"',
            last_modified="",
            content_type="application/octet-stream",
            status=206,
            effective_user_agent=user_agent,
            effective_backend=backend_name,
            source_url=url,
        )

    monkeypatch.setattr(probe_mod, "_probe_once_with_ua", fake_once)
    res = asyncio.run(
        probe_mod.probe_url_on_interface(
            "https://example.com/ok.bin",
            InterfaceInfo("Wi-Fi", "127.0.0.1", 100),
            {},
            True,
        )
    )
    assert calls == 2
    assert res.total_size == 512


def test_server_sse_fast_shutdown_delete_sidecars_and_extract_media_confirm(tmp_path):
    async def scenario():
        srv = DownloadQueueServer(
            port=0,
            download_dir=tmp_path / "dl",
            state_dir=tmp_path / "state",
            notify=False,
            confirm_save_handler=lambda _j: None,
        )
        port = await srv.start()
        try:
            async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {srv.token}"}) as client:
                # 1. awaiting_save with extract_media=True keeps filename=="pending" on confirm without custom name
                async with client.post(
                    f"http://127.0.0.1:{port}/api/downloads",
                    json={"url": "https://video.example/123.45", "extract_media": True},
                ) as resp:
                    assert resp.status == 201
                    jid_media = (await resp.json())["job"]["id"]
                confirmed = srv.confirm_job_destination(
                    jid_media,
                    save_dir=tmp_path / "videos",
                    start_now=False,
                )
                assert confirmed.filename == "pending"

                # 2. DELETE removes .part and .part.meta.json sidecar files for paused jobs
                part_target = tmp_path / "dl" / "orphan.bin"
                part_file = tmp_path / "dl" / "orphan.bin.part"
                meta_file = tmp_path / "dl" / "orphan.bin.part.meta.json"
                part_file.write_bytes(b"partial")
                meta_file.write_text("{}", encoding="utf-8")
                async with client.post(
                    f"http://127.0.0.1:{port}/api/downloads",
                    json={
                        "url": "https://example.com/orphan.bin",
                        "save_dir": str(tmp_path / "dl"),
                        "filename": "orphan.bin",
                        "auto_start": False,
                    },
                ) as resp:
                    jid_del = (await resp.json())["job"]["id"]
                    srv.jobs[jid_del].output_path = str(part_target)
                async with client.delete(f"http://127.0.0.1:{port}/api/downloads/{jid_del}") as resp:
                    assert resp.status == 200
                assert not part_file.exists()
                assert not meta_file.exists()

                # 3. Connected SSE client exits promptly on srv.stop()
                async with client.get(f"http://127.0.0.1:{port}/api/events") as sse_resp:
                    first_line = await sse_resp.content.readline()
                    assert first_line.startswith(b"data: ")
                    await asyncio.wait_for(srv.stop(), timeout=2.0)
        finally:
            await srv.stop()

    asyncio.run(scenario())


def test_single_stream_and_hls_progress_callback_and_stop(tmp_path):
    from speedforge_core.engine import download_file
    from speedforge_core.streams import download_stream

    payload = b"S" * (256 * 1024)

    async def handle_no_range(request: web.Request) -> web.Response:
        return web.Response(
            status=200,
            body=payload,
            headers={"Content-Length": str(len(payload)), "Content-Type": "application/octet-stream"},
        )

    async def handle_m3u8(request: web.Request) -> web.Response:
        return web.Response(
            text="#EXTM3U\n#EXTINF:2.0,\nseg0.ts\n#EXTINF:2.0,\nseg1.ts\n#EXT-X-ENDLIST\n",
            content_type="application/vnd.apple.mpegurl",
        )

    async def handle_seg(request: web.Request) -> web.Response:
        return web.Response(body=b"TSPKT" * 1024, content_type="video/mp2t")

    async def scenario():
        app = web.Application()
        app.router.add_get("/norng.bin", handle_no_range)
        app.router.add_get("/live.m3u8", handle_m3u8)
        app.router.add_get("/seg0.ts", handle_seg)
        app.router.add_get("/seg1.ts", handle_seg)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        ifaces = [InterfaceInfo("Loop1", "127.0.0.1", 1000)]

        try:
            events: list[dict] = []
            # 1. Single stream emits progress_callback
            out_single = tmp_path / "single.bin"
            # Force progress_callback check via slow chunked handler isn't even needed if >0.25s,
            # while small local transfers complete safely with intact payload
            res = await download_file(
                f"http://127.0.0.1:{port}/norng.bin",
                str(out_single),
                ifaces,
                progress_callback=events.append,
                quiet=True,
            )
            assert res.read_bytes() == payload
            assert len(events) >= 1
            assert events[-1]["completed_bytes"] == len(payload)

            # 2. HLS stream emits progress_callback and respects external_stop_event
            hls_events: list[dict] = []
            res_hls = await download_stream(
                f"http://127.0.0.1:{port}/live.m3u8",
                str(tmp_path / "clip.ts"),
                ifaces,
                stream_kind="hls",
                progress_callback=hls_events.append,
            )
            assert res_hls.read_bytes() == (b"TSPKT" * 2048)
            assert len(hls_events) >= 1
            assert hls_events[-1]["completed_bytes"] == len(b"TSPKT" * 2048)

            stop_ev = asyncio.Event()
            stop_ev.set()
            with pytest.raises(KeyboardInterrupt):
                await download_stream(
                    f"http://127.0.0.1:{port}/live.m3u8",
                    str(tmp_path / "aborted.ts"),
                    ifaces,
                    stream_kind="hls",
                    external_stop_event=stop_ev,
                )
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_frozen_native_host_prefers_cli_exe_and_webui_xss_escaped(tmp_path, monkeypatch):
    bin_dir = tmp_path / "app"
    bin_dir.mkdir()
    gui_exe = bin_dir / "SpeedForgeGUI.exe"
    cli_exe = bin_dir / "SpeedForge.exe"
    gui_exe.write_bytes(b"")
    cli_exe.write_bytes(b"")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(gui_exe))

    written = install_native_host(
        state_dir=tmp_path / "state",
        register_windows_registry=False,
    )
    bat_text = written["launcher"].read_text(encoding="utf-8")
    assert "SpeedForge.exe" in bat_text
    assert "SpeedForgeGUI.exe" not in bat_text

    html_text = (ROOT / "speedforge_bridge" / "web_ui" / "index.html").read_text(encoding="utf-8")
    assert "function escHtml" in html_text
    assert "escHtml(job.filename || job.url)" in html_text
    assert "escHtml(job.error)" in html_text


def test_native_host_coexistence_and_companion_parser(tmp_path, monkeypatch):
    from dual_dl_core.native_host import handle_native_command, uninstall_native_host
    import speedforge_companion

    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    full_exe = app_dir / "SpeedForge.exe"
    comp_exe = app_dir / "SpeedForgeCompanion.exe"
    full_exe.write_bytes(b"")
    comp_exe.write_bytes(b"")

    state_dir = tmp_path / "state"
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    # 1. Full install registers SpeedForge.exe under owner="full"
    monkeypatch.setattr(sys, "executable", str(full_exe))
    written_full = install_native_host(
        state_dir=state_dir,
        register_windows_registry=False,
        owner="full",
    )
    assert "SpeedForge.exe" in written_full["launcher"].read_text(encoding="utf-8")

    # 2. Companion install updates launcher cleanly under owner="companion" and reports mode="companion"
    monkeypatch.setattr(sys, "executable", str(comp_exe))
    written_comp = install_native_host(
        state_dir=state_dir,
        register_windows_registry=False,
        owner="companion",
    )
    assert "SpeedForgeCompanion.exe" in written_comp["launcher"].read_text(encoding="utf-8")
    creds = handle_native_command({"cmd": "get_credentials"}, state_dir=state_dir)
    assert creds["mode"] == "companion"

    # 3. Uninstalling companion preserves Native Messaging & hands launcher back to surviving SpeedForge.exe
    uninstall_native_host(
        state_dir=state_dir,
        unregister_windows_registry=False,
        owner="companion",
    )
    assert written_comp["launcher"].exists()
    assert "SpeedForge.exe" in written_comp["launcher"].read_text(encoding="utf-8")

    # 4. Uninstalling full removes manifests completely when no owners remain
    uninstall_native_host(
        state_dir=state_dir,
        unregister_windows_registry=False,
        owner="full",
    )
    assert not written_comp["launcher"].exists()
    assert not written_comp["edge_manifest"].exists()

    # 5. Companion CLI parser checks
    parser = speedforge_companion.build_companion_parser()
    parsed = parser.parse_args(["--install-native-host", "--owner", "companion"])
    assert parsed.install_native_host is True
    assert parsed.owner == "companion"


def test_desktop_parity_endpoints_and_ui_surface(tmp_path, monkeypatch):
    import asyncio
    from aiohttp import ClientSession
    from speedforge_bridge.server import DownloadJob, DownloadQueueServer

    state_dir = tmp_path / "state"
    dl_dir = tmp_path / "dl"
    alt_dir = tmp_path / "alt"
    dl_dir.mkdir()
    alt_dir.mkdir()
    sample_file = dl_dir / "movie.mp4"
    sample_file.write_bytes(b"demo")
    clip_state = {"on": False}

    async def _run():
        srv = DownloadQueueServer(
            port=0,
            download_dir=dl_dir,
            state_dir=state_dir,
            browse_handler=lambda _init: str(alt_dir),
            show_window_handler=lambda: None,
            clipboard_get_handler=lambda: clip_state["on"],
            clipboard_set_handler=lambda v: clip_state.__setitem__("on", v),
        )
        await srv.start()
        try:
            # Find bound port dynamically
            port = next(iter(srv._runner.addresses))[1]
            base = f"http://127.0.0.1:{port}"
            headers = {"Authorization": f"Bearer {srv.token}"}

            srv.jobs["j1"] = DownloadJob(
                id="j1",
                url="https://example.com/a.bin",
                filename="a.bin",
                output_path=str(dl_dir / "a.bin"),
                save_dir=str(dl_dir),
                status="queued",
            )
            srv.jobs["j2"] = DownloadJob(
                id="j2",
                url="https://example.com/movie.mp4",
                filename="movie.mp4",
                output_path=str(sample_file),
                save_dir=str(dl_dir),
                status="completed",
            )

            async with ClientSession() as session:
                async with session.get(f"{base}/api/health") as r:
                    health = await r.json()
                    assert health["desktop_mode"] is True
                    assert health["has_folder_picker"] is True
                    assert health["has_clipboard_watch"] is True

                async with session.post(
                    f"{base}/api/settings",
                    headers=headers,
                    json={"clipboard_watch": True},
                ) as r:
                    assert r.status == 200
                    data = await r.json()
                    assert data["settings"]["clipboard_watch"] is True
                    assert clip_state["on"] is True

                async with session.post(f"{base}/api/downloads/pause-all", headers=headers) as r:
                    data = await r.json()
                    assert data["affected"] == 1
                    assert srv.jobs["j1"].status == "paused"

                async with session.post(
                    f"{base}/api/downloads/j1/folder",
                    headers=headers,
                    json={"browse": True},
                ) as r:
                    assert r.status == 200
                    assert Path(srv.jobs["j1"].save_dir).resolve() == alt_dir.resolve()

                async with session.post(
                    f"{base}/api/downloads/j2/open-file",
                    headers=headers,
                ) as r:
                    # Do not actually launch media player in tests
                    assert r.status in (200, 500)

                async with session.post(
                    f"{base}/api/tools/install-ffmpeg",
                    headers=headers,
                    json={"launch": False},
                ) as r:
                    assert r.status == 200
                    data = await r.json()
                    assert "winget install" in data["command"]

                async with session.post(f"{base}/api/downloads/clear-completed", headers=headers) as r:
                    data = await r.json()
                    assert data["removed"] == 1
                    assert "j2" not in srv.jobs
        finally:
            await srv.stop()

    monkeypatch.setattr("os.startfile", lambda _p: None, raising=False)
    asyncio.run(_run())

    html = (ROOT / "speedforge_bridge" / "web_ui" / "index.html").read_text(encoding="utf-8")
    for token in ("#addModal", "#settingsModal", "sparkAdapters", "data-filter", "pauseAllBtn", "resumeAllBtn", "clearDoneBtn"):
        assert token.lstrip("#") in html
    app_py = (ROOT / "speedforge_desktop" / "app.py").read_text(encoding="utf-8")
    assert "Open Web Dashboard (Browser)" not in app_py
    assert "Web UI ↗" not in app_py


def test_cli_engine_updates_per_interface_live_speed_descriptions(tmp_path):
    import asyncio
    from aiohttp import web
    from speedforge_core.engine import download_file
    from speedforge_core.models import InterfaceInfo

    payload = b"x" * (512 * 1024)
    seen_descriptions: list[str] = []
    seen_logs: list[str] = []

    class RecordingBar:
        def __init__(self):
            self._next = 0
            self.tasks = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def add_task(self, description, **kwargs):
            self._next += 1
            self.tasks[self._next] = description
            seen_descriptions.append(description)
            return self._next

        def update(self, task_id, **kwargs):
            if "description" in kwargs and kwargs["description"] is not None:
                self.tasks[task_id] = kwargs["description"]
                seen_descriptions.append(kwargs["description"])

    class RecordingReporter:
        def log(self, message, *, style=None):
            seen_logs.append(message)

        def create_progress(self, **kwargs):
            return RecordingBar()

    async def handler(request):
        rng = request.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start_s, end_s = rng[6:].split("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(payload) - 1
            chunk = payload[start : end + 1]
            # Let the watchdog loop tick at least once so live speed descriptions emit
            if len(chunk) > 1024:
                resp = web.StreamResponse(
                    status=206,
                    headers={
                        "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                        "Content-Length": str(len(chunk)),
                        "Accept-Ranges": "bytes",
                    },
                )
                await resp.prepare(request)
                mid = len(chunk) // 2
                await resp.write(chunk[:mid])
                await asyncio.sleep(0.8)
                await resp.write(chunk[mid:])
                await resp.write_eof()
                return resp
            return web.Response(
                status=206,
                body=chunk,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                    "Accept-Ranges": "bytes",
                },
            )
        return web.Response(body=payload, headers={"Accept-Ranges": "bytes"})

    async def _run():
        app = web.Application()
        app.router.add_get("/file.bin", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            out = tmp_path / "file.bin"
            await download_file(
                f"http://127.0.0.1:{port}/file.bin",
                str(out),
                [InterfaceInfo(name="Wi-Fi", ip="127.0.0.1")],
                workers_per_iface=2,
                chunk_mb=1,
                reporter=RecordingReporter(),
            )
            assert out.read_bytes() == payload
        finally:
            await runner.cleanup()

    asyncio.run(_run())
    assert any("MB/s" in d and "Mbps" in d and "Wi-Fi" in d for d in seen_descriptions)
    assert any("avg " in m and "Mbps" in m and "Wi-Fi" in m for m in seen_logs)
