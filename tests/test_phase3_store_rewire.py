"""Static guard tests for Phase 3: extension & Desktop UI rewired to Microsoft Store."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_extension_has_no_companion_references() -> None:
    ext_dir = ROOT / "extension"
    for path in ext_dir.rglob("*"):
        if path.suffix.lower() not in {".js", ".html", ".json"}:
            continue
        text = path.read_text(encoding="utf-8")
        assert "companion" not in text.lower(), f"Stale Companion reference in {path.relative_to(ROOT)}"
        assert "SpeedForgeCompanion-Setup-win64.exe" not in text


def test_extension_links_to_microsoft_store_and_focuses_desktop() -> None:
    store_id = "9NGJZV3SFHX2"
    setup_js = (ROOT / "extension" / "common" / "setup.js").read_text(encoding="utf-8")
    popup_js = (ROOT / "extension" / "common" / "popup.js").read_text(encoding="utf-8")
    assert store_id in setup_js
    assert store_id in popup_js
    assert "chrome.downloads.download" not in setup_js

    show_idx = popup_js.index("/api/show-window")
    exchange_idx = popup_js.index("/api/auth/exchange")
    assert show_idx < exchange_idx


def test_desktop_ui_uses_updated_browser_connect_labels() -> None:
    html = (ROOT / "speedforge_bridge" / "web_ui" / "index.html").read_text(encoding="utf-8")
    assert "Connect Browser Extensions" in html
    assert "Install Browser Native Host" not in html
    assert 'id="setCustomExtIds"' in html
    assert "For Unpacked Chrome / Brave Extensions" in html
