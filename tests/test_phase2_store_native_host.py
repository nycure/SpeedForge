"""Tests for Phase 2: MSIX AppExecutionAlias, MSIX-aware native host, and auto-registration."""

from __future__ import annotations

import asyncio
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from aiohttp import ClientSession

from speedforge_bridge import native_host as nh
from speedforge_bridge.server import DownloadQueueServer
from speedforge_desktop.app import SpeedForgeDesktopApp

ROOT = Path(__file__).resolve().parent.parent


def test_appx_manifest_has_app_execution_alias() -> None:
    manifest_path = ROOT / "packaging" / "msix" / "AppxManifest.xml"
    text = manifest_path.read_text(encoding="utf-8")
    assert "http://schemas.microsoft.com/appx/manifest/uap/windows10/5" in text

    tree = ET.fromstring(text)
    ns = {
        "f": "http://schemas.microsoft.com/appx/manifest/foundation/windows10",
        "uap5": "http://schemas.microsoft.com/appx/manifest/uap/windows10/5",
    }
    ext = tree.find(".//uap5:Extension", ns)
    assert ext is not None
    assert ext.attrib.get("Category") == "windows.appExecutionAlias"
    assert ext.attrib.get("Executable") == "SpeedForge.exe"

    alias = ext.find(".//uap5:ExecutionAlias", ns)
    assert alias is not None
    assert alias.attrib.get("Alias") == "speedforge.exe"


def test_resolve_frozen_cli_executable_prefers_msix_alias(tmp_path, monkeypatch) -> None:
    fake_local = tmp_path / "LocalAppData"
    alias_dir = fake_local / "Microsoft" / "WindowsApps"
    alias_dir.mkdir(parents=True)
    alias_exe = alias_dir / "speedforge.exe"
    alias_exe.write_bytes(b"")

    store_dir = tmp_path / "Program Files" / "WindowsApps" / "nycure.SpeedForge_1.4.6.0_x64__abc"
    store_dir.mkdir(parents=True)
    store_gui = store_dir / "SpeedForgeGUI.exe"
    store_cli = store_dir / "SpeedForge.exe"
    store_gui.write_bytes(b"")
    store_cli.write_bytes(b"")

    monkeypatch.setattr(sys, "executable", str(store_gui))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setattr(nh, "_is_msix_packaged", lambda: True)
    assert nh._resolve_frozen_cli_executable() == alias_exe

    # Without alias file present, falls back cleanly to sibling SpeedForge.exe
    alias_exe.unlink()
    assert nh._resolve_frozen_cli_executable() == store_cli

    # Non-MSIX install never uses the WindowsApps alias even if present
    alias_exe.write_bytes(b"")
    monkeypatch.setattr(nh, "_is_msix_packaged", lambda: False)
    assert nh._resolve_frozen_cli_executable() == store_cli


def test_ensure_native_host_registered_is_idempotent(tmp_path, monkeypatch) -> None:
    state_dir = tmp_path / "state"
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    exe1 = app_dir / "SpeedForge.exe"
    exe2 = app_dir / "SpeedForgeV2.exe"
    exe1.write_bytes(b"")
    exe2.write_bytes(b"")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe1))
    monkeypatch.setattr(nh, "_is_msix_packaged", lambda: False)

    # First call writes files
    assert nh.ensure_native_host_registered(
        state_dir=state_dir,
        register_windows_registry=False,
        owner="full",
    ) is True

    # Second identical call skips rewriting
    assert nh.ensure_native_host_registered(
        state_dir=state_dir,
        register_windows_registry=False,
        owner="full",
    ) is False

    # Adding a custom extension ID triggers update
    custom_id = "a" * 32
    assert nh.ensure_native_host_registered(
        state_dir=state_dir,
        extension_ids=[custom_id],
        register_windows_registry=False,
        owner="full",
    ) is True
    edge_manifest = json.loads((state_dir / f"{nh.NATIVE_HOST_NAME}.edge.json").read_text(encoding="utf-8"))
    assert f"chrome-extension://{custom_id}/" in edge_manifest["allowed_origins"]

    # Same custom extension ID is idempotent again
    assert nh.ensure_native_host_registered(
        state_dir=state_dir,
        extension_ids=[custom_id],
        register_windows_registry=False,
        owner="full",
    ) is False

    # Executable path change triggers update
    monkeypatch.setattr(sys, "executable", str(exe2))
    assert nh.ensure_native_host_registered(
        state_dir=state_dir,
        extension_ids=[custom_id],
        register_windows_registry=False,
        owner="full",
    ) is True
    assert "SpeedForgeV2.exe" in (state_dir / "speedforge_native_host.bat").read_text(encoding="utf-8")


def test_desktop_auto_register_native_host_respects_skip_and_custom_ids(tmp_path, monkeypatch) -> None:
    seen: list[dict] = []

    def fake_ensure(**kwargs):
        seen.append(kwargs)
        return True

    monkeypatch.setattr(nh, "ensure_native_host_registered", fake_ensure)

    app = SpeedForgeDesktopApp(
        port=0,
        download_dir=tmp_path / "dl",
        state_dir=tmp_path / "state",
    )
    custom_id = "b" * 32
    app.server.settings.custom_extension_ids = [custom_id]

    monkeypatch.setenv("SPEEDFORGE_SKIP_AUTO_NATIVE_HOST", "1")
    app._auto_register_native_host()
    assert seen == []

    monkeypatch.delenv("SPEEDFORGE_SKIP_AUTO_NATIVE_HOST", raising=False)
    app._auto_register_native_host()
    assert len(seen) == 1
    assert seen[0]["state_dir"] == tmp_path / "state"
    assert seen[0]["extension_ids"] == [custom_id]
    assert seen[0]["owner"] == "full"


def test_show_window_endpoint_reports_shown_state(tmp_path) -> None:
    async def run() -> None:
        shown_calls: list[bool] = []
        srv_desktop = DownloadQueueServer(
            port=0,
            download_dir=tmp_path / "dl1",
            state_dir=tmp_path / "s1",
            notify=False,
            show_window_handler=lambda: shown_calls.append(True),
        )
        p1 = await srv_desktop.start()
        try:
            async with ClientSession(headers={"Authorization": f"Bearer {srv_desktop.token}"}) as client:
                async with client.post(f"http://127.0.0.1:{p1}/api/show-window") as resp:
                    assert resp.status == 200
                    assert await resp.json() == {"ok": True, "shown": True}
            assert shown_calls == [True]
        finally:
            await srv_desktop.stop()

        srv_headless = DownloadQueueServer(
            port=0,
            download_dir=tmp_path / "dl2",
            state_dir=tmp_path / "s2",
            notify=False,
            show_window_handler=None,
        )
        p2 = await srv_headless.start()
        try:
            async with ClientSession(headers={"Authorization": f"Bearer {srv_headless.token}"}) as client:
                async with client.post(f"http://127.0.0.1:{p2}/api/show-window") as resp:
                    assert resp.status == 200
                    assert await resp.json() == {"ok": True, "shown": False}
        finally:
            await srv_headless.stop()

    asyncio.run(run())
