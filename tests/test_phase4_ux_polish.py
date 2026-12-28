"""Static UX & safety guard tests for Phase 4: extension-first non-tech UX polish."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXT_COMMON = ROOT / "extension" / "common"


def test_setup_page_has_inline_svg_diagrams_and_no_markdown_artifacts() -> None:
    html = (EXT_COMMON / "setup.html").read_text(encoding="utf-8")
    assert 'id="stepNode1"' in html and 'id="stepNode2"' in html and 'id="stepNode3"' in html
    assert "<svg" in html
    assert "USB Tethering" in html
    assert "http://" not in html and "https://" not in html
    assert "*(" not in html and ")*" not in html


def test_popup_uses_keyed_updates_friendly_statuses_and_calm_offline() -> None:
    popup_html = (EXT_COMMON / "popup.html").read_text(encoding="utf-8")
    popup_js = (EXT_COMMON / "popup.js").read_text(encoding="utf-8")

    assert "function escHtml" in popup_js
    assert "function patchJobCardInPlace" in popup_js
    assert "dataset.jobId" in popup_js
    assert "Pick folder" in popup_js
    assert "Scheduled" in popup_js
    assert "function friendlyError" in popup_js
    # Must NOT auto-expand token box just because a token exists while offline
    assert "manualBoxExpanded || hasToken" not in popup_js
    assert "Detect Videos" in popup_html
    assert "Save Multiple Links" in popup_html
    assert 'aria-label="Video quality"' in popup_html
    # Single unified adapter bar (no duplicate IP checkbox row)
    assert 'id="ifacesBox"' not in popup_html


def test_options_places_port_and_token_inside_advanced_details() -> None:
    html = (EXT_COMMON / "options.html").read_text(encoding="utf-8")
    adv_start = html.index("<details class=\"adv\">")
    adv_end = html.index("</details>", adv_start)
    adv_block = html[adv_start:adv_end]
    assert 'id="port"' in adv_block
    assert 'id="token"' in adv_block
    assert 'id="testConn"' in adv_block


def test_batch_and_background_use_plain_english_and_single_offline_hint() -> None:
    batch_html = (EXT_COMMON / "batch.html").read_text(encoding="utf-8")
    batch_js = (EXT_COMMON / "batch.js").read_text(encoding="utf-8")
    bg_js = (EXT_COMMON / "background.js").read_text(encoding="utf-8")

    assert "Allow Reading Links on This Page" in batch_html
    assert "Allow Reading Links on This Page" in batch_js
    assert "function escHtml" in batch_js
    assert "sfOfflineHintShown" in bg_js
    assert "function friendlyBgError" in bg_js


def test_desktop_ui_has_single_adapter_tip_and_plain_labels() -> None:
    html = (ROOT / "speedforge_bridge" / "web_ui" / "index.html").read_text(encoding="utf-8")
    assert 'id="singleAdapterTip"' in html
    assert "USB Tethering" in html
    assert "counts toward mobile data" in html
    assert "Video Merging (FFmpeg)" in html
    assert "Torrents (.torrent / magnet)" in html
    assert "Backup Links (optional)" in html
    assert "Video page link (YouTube, etc.)" in html
    assert "Verify file integrity checksum" in html
    assert "daemon bearer token" not in html
