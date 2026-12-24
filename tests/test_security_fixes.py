from __future__ import annotations

from pathlib import Path
import zipfile

import pytest

from speedforge_bridge.server import (
    DownloadJob,
    _is_allowed_host,
    _is_allowed_origin,
    _is_private_or_loopback_url,
)
from speedforge_core.backends import is_ip_literal_url, strip_sensitive_headers
from speedforge_core.batch import _resolve_batch_output, parse_batch_file
from speedforge_core.models import DownloadError
from speedforge_core.post_actions import MAX_ARCHIVE_MEMBERS, safe_extract_archive
from speedforge_core.resolver import build_dns_query
from speedforge_core.settings import load_settings, validate_save_dir
from speedforge_core.storage import save_meta_atomic
from speedforge_core.streams import (
    MAX_DASH_SEGMENTS,
    _strip_auth_headers_if_cross_origin,
    _validate_stream_resource_url,
    parse_dash_mpd,
)
from speedforge_core.torrents import _validate_torrent_url
from speedforge_core.updater import (
    launch_installer,
    parse_release_payload,
    verify_update_signature,
)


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


def test_bridge_host_origin_and_benchmark_guards():
    assert _is_allowed_origin("http://127.0.0.1:9742", expected_port=9742) is True
    assert _is_allowed_origin("http://127.0.0.1:5555", expected_port=9742) is False
    assert _is_allowed_origin("chrome-extension://abcdefghijklmnop", expected_port=9742) is True

    assert _is_allowed_host("127.0.0.1:9742", expected_port=9742) is True
    assert _is_allowed_host("localhost:9742", expected_port=9742) is True
    assert _is_allowed_host("evil.rebind.test:9742", expected_port=9742) is False
    assert _is_allowed_host("127.0.0.1:1234", expected_port=9742) is False

    assert _is_private_or_loopback_url("http://127.0.0.1:9742/a") is True
    assert _is_private_or_loopback_url("http://169.254.169.254/latest/meta-data") is True
    assert _is_private_or_loopback_url("http://192.168.1.1/file.bin") is True
    assert _is_private_or_loopback_url("https://proof.ovh.net/files/10Mb.dat") is False


def test_backends_ip_literal_and_header_strip():
    assert is_ip_literal_url("http://127.0.0.1:8080/a") is True
    assert is_ip_literal_url("https://example.com/a") is False
    stripped = strip_sensitive_headers({"Authorization": "x", "Cookie": "a=1", "Accept": "*/*"})
    assert stripped == {"Accept": "*/*"}


def test_stream_and_torrent_url_validation():
    _validate_stream_resource_url("https://cdn.example.com/key.bin", origin_url="https://example.com/m.m3u8", is_key=True)
    with pytest.raises(DownloadError, match="downgrade"):
        _validate_stream_resource_url("http://cdn.example.com/key.bin", origin_url="https://example.com/m.m3u8", is_key=True)
    with pytest.raises(DownloadError, match="scheme"):
        _validate_stream_resource_url("file:///C:/Windows/win.ini")

    _validate_torrent_url("https://example.com/test.torrent")
    with pytest.raises(DownloadError, match="scheme"):
        _validate_torrent_url("file:///C:/test.torrent")


def test_save_meta_atomic_cleans_unique_tmp_and_load_settings_sanitizes(tmp_path: Path):
    target = tmp_path / "meta.json"
    save_meta_atomic(target, {"ok": True})
    assert target.exists()
    assert not list(tmp_path.glob("*.tmp"))

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "settings.json").write_text(
        '{"default_download_dir": "\\\\\\\\evil\\\\share"}', encoding="utf-8"
    )
    fallback = tmp_path / "SafeDL"
    loaded = load_settings(state_dir, fallback_download_dir=fallback)
    assert loaded.default_download_dir == str(fallback.resolve())


def test_launch_installer_rechecks_sha256(tmp_path: Path):
    inst = tmp_path / "setup.exe"
    inst.write_bytes(b"legit-bytes")
    with pytest.raises(DownloadError, match="integrity check failed"):
        launch_installer(inst, dry_run=True, expected_sha256="0" * 64)


def test_auth_exchange_single_use_and_cookie(tmp_path: Path):
    from speedforge_bridge.server import DownloadQueueServer

    srv = DownloadQueueServer(
        port=0,
        state_dir=tmp_path / "state",
        download_dir=tmp_path / "dl",
        notify=False,
    )
    code = srv.issue_exchange_code()
    sid = srv.consume_exchange_code(code)
    assert sid is not None
    # Replay must fail (single-use)
    assert srv.consume_exchange_code(code) is None
    assert srv._is_valid_session_cookie(sid) is True
    assert srv._is_valid_session_cookie("invalid-session") is False


def test_ed25519_update_signature_roundtrip(tmp_path: Path):
    import base64
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")

    other_priv = Ed25519PrivateKey.generate()
    other_pub_b64 = base64.b64encode(
        other_priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    ).decode("ascii")

    installer = tmp_path / "SpeedForge-Setup-1.4.2-win64.exe"
    installer.write_bytes(b"MZ-signed-installer-content")
    sig_b64 = base64.b64encode(priv.sign(installer.read_bytes())).decode("ascii")

    assert verify_update_signature(installer, sig_b64, public_key_b64=pub_b64) is True
    assert verify_update_signature(installer, sig_b64, public_key_b64=other_pub_b64) is False

    installer.write_bytes(b"MZ-tampered-installer-content")
    assert verify_update_signature(installer, sig_b64, public_key_b64=pub_b64) is False

    payload = {
        "tag_name": "v1.4.2",
        "html_url": "https://github.com/nycure/SpeedForge/releases/tag/v1.4.2",
        "assets": [
            {
                "name": "SpeedForge-Setup-1.4.2-win64.exe",
                "browser_download_url": "https://github.com/nycure/SpeedForge/releases/download/v1.4.2/SpeedForge-Setup-1.4.2-win64.exe",
            },
            {
                "name": "SpeedForge-Setup-1.4.2-win64.exe.sig",
                "browser_download_url": "https://github.com/nycure/SpeedForge/releases/download/v1.4.2/SpeedForge-Setup-1.4.2-win64.exe.sig",
            },
        ],
    }
    info = parse_release_payload(payload, current_version="1.4.1")
    assert info.sig_asset_url is not None and info.sig_asset_url.endswith(".sig")
