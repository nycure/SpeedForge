import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _collect_imported_roots(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_speedforge_core_is_free_of_ui_and_terminal_dependencies():
    core_dir = ROOT / "speedforge_core"
    py_files = sorted(core_dir.glob("*.py"))
    assert len(py_files) >= 15

    forbidden = {
        "tkinter",
        "rich",
        "pystray",
        "PIL",
        "speedforge_bridge",
        "speedforge_cli",
        "speedforge_desktop",
        "dual_dl_core",
    }
    for py_file in py_files:
        found = _collect_imported_roots(py_file)
        overlap = found & forbidden
        assert not overlap, f"{py_file.name} imports forbidden modules: {sorted(overlap)}"


def test_speedforge_bridge_is_free_of_desktop_and_rich_dependencies():
    bridge_dir = ROOT / "speedforge_bridge"
    py_files = sorted(bridge_dir.glob("*.py"))
    assert len(py_files) >= 3

    forbidden = {
        "tkinter",
        "rich",
        "pystray",
        "PIL",
        "speedforge_cli",
        "speedforge_desktop",
        "dual_dl_core",
    }
    for py_file in py_files:
        found = _collect_imported_roots(py_file)
        overlap = found & forbidden
        assert not overlap, f"{py_file.name} imports forbidden modules: {sorted(overlap)}"

    assert (bridge_dir / "web_ui" / "index.html").is_file()
    assert not (ROOT / "dual_dl_core" / "web_ui").exists()


def test_dual_dl_core_compatibility_shims_preserve_module_identity():
    import dual_dl_core
    import dual_dl_core.cli as cli_shim
    import dual_dl_core.engine as engine_shim
    import dual_dl_core.extractors as ext_shim
    import dual_dl_core.interfaces as iface_shim
    import dual_dl_core.native_host as nh_shim
    import dual_dl_core.queue_daemon as qd_shim
    import dual_dl_core.torrents as tor_shim
    import dual_dl_core.tray as tray_shim
    import speedforge_bridge.native_host
    import speedforge_bridge.server
    import speedforge_cli.main
    import speedforge_core.engine
    import speedforge_core.extractors
    import speedforge_core.interfaces
    import speedforge_core.torrents
    import speedforge_desktop.tray

    assert engine_shim is speedforge_core.engine
    assert iface_shim is speedforge_core.interfaces
    assert ext_shim is speedforge_core.extractors
    assert tor_shim is speedforge_core.torrents
    assert qd_shim is speedforge_bridge.server
    assert nh_shim is speedforge_bridge.native_host
    assert cli_shim is speedforge_cli.main
    assert tray_shim is speedforge_desktop.tray

    for symbol in (
        "APP_NAME",
        "BatchEntry",
        "DownloadQueueServer",
        "SpeedForgeDesktopApp",
        "SpeedForgeTrayApp",
        "browse_folder_dialog",
        "console",
        "download_file",
    ):
        assert hasattr(dual_dl_core, symbol), f"Missing dual_dl_core.{symbol}"


def test_dashboard_html_resolves_from_bridge():
    from speedforge_bridge.server import _resolve_dashboard_html

    resolved = _resolve_dashboard_html()
    assert resolved.is_file()
    assert resolved.parent.parent.name == "speedforge_bridge"


def test_extension_and_installer_packaging_sanity():
    full_iss = (ROOT / "packaging" / "installer.iss").read_text(encoding="utf-8")
    assert "{{8F6E2F9A-4D2C-4E1B-9F1A-62E8C01D4E31}" in full_iss

    ext_dir = ROOT / "extension"
    common_dir = ext_dir / "common"
    assert (common_dir / "setup.html").is_file()
    assert (common_dir / "setup.js").is_file()
    assert (common_dir / "batch.html").is_file()
    assert (common_dir / "batch.js").is_file()
    assert (ext_dir / "targets" / "chromium" / "manifest.json").is_file()
    assert (ext_dir / "targets" / "firefox" / "manifest.json").is_file()
    popup_js = (common_dir / "popup.js").read_text(encoding="utf-8")
    batch_js = (common_dir / "batch.js").read_text(encoding="utf-8")
    assert "function escHtml" in popup_js
    assert "function escHtml" in batch_js
