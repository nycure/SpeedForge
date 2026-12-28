from __future__ import annotations

from pathlib import Path
import xml.etree.ElementTree as ET

from speedforge_cli.main import _strip_protocol_args

ROOT = Path(__file__).resolve().parent.parent


def test_appx_manifest_has_store_safe_protocol_and_startup_task() -> None:
    manifest_path = ROOT / "packaging" / "msix" / "AppxManifest.xml"
    raw = manifest_path.read_text(encoding="utf-8")
    assert "unvirtualizedResources" not in raw
    assert "RegistryWriteVirtualization" not in raw

    root = ET.fromstring(raw)
    ns = {
        "m": "http://schemas.microsoft.com/appx/manifest/foundation/windows10",
        "uap": "http://schemas.microsoft.com/appx/manifest/uap/windows10",
        "uap5": "http://schemas.microsoft.com/appx/manifest/uap/windows10/5",
        "desktop": "http://schemas.microsoft.com/appx/manifest/desktop/windows10",
    }

    proto = root.find(".//uap:Protocol", ns)
    assert proto is not None
    assert proto.attrib.get("Name") == "speedforge"

    startup = root.find(".//desktop:StartupTask", ns)
    assert startup is not None
    assert startup.attrib.get("TaskId") == "SpeedForgeStartupTask"
    assert startup.attrib.get("Enabled") == "false"

    alias = root.find(".//uap5:ExecutionAlias", ns)
    assert alias is not None
    assert alias.attrib.get("Alias") == "speedforge.exe"


def test_strip_protocol_args_discards_uri_and_query_params() -> None:
    cleaned, invoked = _strip_protocol_args(["speedforge://start"])
    assert invoked is True
    assert cleaned == []

    cleaned2, invoked2 = _strip_protocol_args(
        ["SPEEDFORGE://open?url=https://evil.example/a.exe&token=leak", "--minimized"]
    )
    assert invoked2 is True
    assert cleaned2 == ["--minimized"]

    cleaned3, invoked3 = _strip_protocol_args(["https://example.com/file.zip", "--tray"])
    assert invoked3 is False
    assert cleaned3 == ["https://example.com/file.zip", "--tray"]


def test_extension_wires_speedforge_protocol_wake_button() -> None:
    popup_js = (ROOT / "extension" / "common" / "popup.js").read_text(encoding="utf-8")
    setup_js = (ROOT / "extension" / "common" / "setup.js").read_text(encoding="utf-8")
    assert "speedforge://start" in popup_js
    assert "speedforge://start" in setup_js
    assert "openSpeedForgeBtn" in (ROOT / "extension" / "common" / "popup.html").read_text(
        encoding="utf-8"
    )
    assert "openProtocolBtn" in (ROOT / "extension" / "common" / "setup.html").read_text(
        encoding="utf-8"
    )
