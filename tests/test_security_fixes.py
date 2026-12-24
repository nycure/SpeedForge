from __future__ import annotations

from pathlib import Path
import zipfile

import pytest

from speedforge_bridge.server import DownloadJob
from speedforge_core.batch import _resolve_batch_output, parse_batch_file
from speedforge_core.models import DownloadError
from speedforge_core.post_actions import MAX_ARCHIVE_MEMBERS, safe_extract_archive
from speedforge_core.resolver import build_dns_query
from speedforge_core.settings import validate_save_dir
from speedforge_core.streams import (
    MAX_DASH_SEGMENTS,
    _strip_auth_headers_if_cross_origin,
    parse_dash_mpd,
)
from speedforge_core.updater import parse_release_payload


def test_batch_output_blocks_traversal_and_unc(tmp_path: Path):
    batch_file = tmp_path / "bad_unc.txt"
    batch_file.write_text("https://example.com/a.bin | \\\\server\\share\\evil.exe\n", encoding="utf-8")
    with pytest.raises(DownloadError, match="UNC"):
        parse_batch_file(batch_file)

    batch_trav = tmp_path / "bad_trav.txt"
    batch_trav.write_text("https://example.com/a.bin | ../evil.exe\n", encoding="utf-8")
    with pytest.raises(DownloadError, match="traversal"):
        parse_batch_file(batch_trav)

    out_dir = tmp_path / "downloads"
    with pytest.raises(DownloadError, match="override"):
        _resolve_batch_output("C:\\Windows\\System32\\evil.exe", str(out_dir))

    safe = _resolve_batch_output("sub/file.bin", str(out_dir))
    assert safe is not None
    assert Path(safe).parent == out_dir.resolve()
    assert Path(safe).name == "file.bin"


def test_validate_save_dir_blocks_unc_device_and_sensitive():
    with pytest.raises(DownloadError):
        validate_save_dir("\\\\evil-server\\share")
    with pytest.raises(DownloadError):
        validate_save_dir("\\\\?\\C:\\temp")
    with pytest.raises(DownloadError):
        validate_save_dir("C:\\Users\\test\\AppData\\Roaming\\Microsoft\\Windows\\Start Menu\\Programs\\Startup")
    with pytest.raises(DownloadError):
        validate_save_dir(Path.home() / ".ssh")


def test_download_job_redacts_and_strips_sensitive_headers():
    job = DownloadJob(
        id="j1",
        url="https://example.com/file.bin",
        filename="file.bin",
        output_path="file.bin",
        status="downloading",
        headers={
            "Cookie": "sid=secret",
            "Authorization": "Bearer abc",
            "User-Agent": "SpeedForge",
        },
    )
    public = job.to_dict()
    assert public["headers"]["Cookie"] == "[REDACTED]"
    assert public["headers"]["Authorization"] == "[REDACTED]"
    assert public["headers"]["User-Agent"] == "SpeedForge"

    persisted_active = job.to_dict(include_secrets=True)
    assert persisted_active["headers"]["Cookie"] == "sid=secret"

    job.status = "completed"
    persisted_done = job.to_dict(include_secrets=True)
    assert "Cookie" not in persisted_done["headers"]
    assert "Authorization" not in persisted_done["headers"]
    assert persisted_done["headers"]["User-Agent"] == "SpeedForge"


def test_dash_mpd_rejects_excessive_repeat():
    huge_r = MAX_DASH_SEGMENTS + 10
    xml = f"""<?xml version="1.0"?>
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
      <Period>
        <AdaptationSet contentType="video">
          <Representation id="1" bandwidth="1000">
            <SegmentTemplate media="seg_$Number$.m4s" timescale="1" startNumber="1">
              <SegmentTimeline>
                <S t="0" d="1" r="{huge_r}"/>
              </SegmentTimeline>
            </SegmentTemplate>
          </Representation>
        </AdaptationSet>
      </Period>
    </MPD>"""
    with pytest.raises(DownloadError, match="segment limit"):
        parse_dash_mpd(xml, "https://example.com/manifest.mpd")


def test_strip_auth_headers_cross_origin():
    hdrs = {"Authorization": "Bearer tok", "Cookie": "a=b", "User-Agent": "SF"}
    same = _strip_auth_headers_if_cross_origin(hdrs, "https://cdn.example.com/a", "https://cdn.example.com/b")
    assert same is not None and same["Authorization"] == "Bearer tok"
    cross = _strip_auth_headers_if_cross_origin(hdrs, "https://a.example.com/m.m3u8", "https://b.example.com/s.ts")
    assert cross is not None
    assert "Authorization" not in cross and "Cookie" not in cross
    assert cross["User-Agent"] == "SF"


def test_zip_compression_ratio_blocked(tmp_path: Path):
    bomb_zip = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("zeros.bin", b"\x00" * (2 * 1024 * 1024))
    with pytest.raises(DownloadError, match="compression ratio"):
        safe_extract_archive(bomb_zip, tmp_path / "out")


def test_zip_member_count_limit_enforced():
    assert MAX_ARCHIVE_MEMBERS >= 1000


def test_updater_rejects_untrusted_asset_urls():
    payload = {
        "tag_name": "v9.9.9",
        "html_url": "http://evil.example/release",
        "assets": [
            {
                "name": "SpeedForge-Setup-9.9.9-win64.exe",
                "browser_download_url": "http://evil.example/SpeedForge-Setup-9.9.9-win64.exe",
            },
            {
                "name": "SpeedForge-Setup-9.9.9-win64.exe.sha256",
                "browser_download_url": "https://evil.example/setup.sha256",
            },
        ],
    }
    info = parse_release_payload(payload, current_version="1.4.1")
    assert info.asset_url is None
    assert info.sha_asset_url is None
    assert info.release_url.startswith("https://github.com/")


def test_dns_query_txid_bounds():
    tid, pkt = build_dns_query("example.com")
    assert 0 <= tid <= 0xFFFF
    assert len(pkt) > 12
