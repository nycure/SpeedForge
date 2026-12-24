from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import tarfile
import time

import pytest

from speedforge_bridge.server import _is_allowed_origin
from speedforge_core.models import DownloadError, InterfaceInfo
from speedforge_core.post_actions import safe_extract_archive
from speedforge_core.scheduler import ChunkTask, DownloadCoordinator, InterfaceRuntime, BDPScaler
from speedforge_core.storage import RangeTracker
from speedforge_core.updater import (
    UpdateInfo,
    download_and_verify_update,
    parse_release_payload,
    parse_sha256_sidecar_text,
    resolve_update_sha256,
)
import speedforge_core.updater as updater_mod


def test_issue15_tar_blocks_root_relative_hardlink_and_symlink_chains(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    # 1. Hardlink escaping extraction root via parent-relative check
    hl_tar = tmp_path / "hardlink.tar"
    with tarfile.open(hl_tar, "w") as tf:
        hl = tarfile.TarInfo("sub/hl")
        hl.type = tarfile.LNKTYPE
        hl.linkname = "../outside.txt"
        tf.addfile(hl)
    with pytest.raises(DownloadError, match="hardlink"):
        safe_extract_archive(hl_tar, tmp_path / "out_hl")

    # 2. 2-step symlink chain escaping extraction root
    sym_tar = tmp_path / "chain.tar"
    with tarfile.open(sym_tar, "w") as tf:
        s1 = tarfile.TarInfo("a/b/s1")
        s1.type = tarfile.SYMTYPE
        s1.linkname = "../.."
        tf.addfile(s1)

        s2 = tarfile.TarInfo("a/b/s1/s2")
        s2.type = tarfile.SYMTYPE
        s2.linkname = "../.."
        tf.addfile(s2)

        f = tarfile.TarInfo("a/b/s1/s2/evil.txt")
        data = b"pwn"
        f.size = len(data)
        tf.addfile(f, io.BytesIO(data))
    with pytest.raises(DownloadError):
        safe_extract_archive(sym_tar, tmp_path / "out_sym")
    assert not (tmp_path / "evil.txt").exists()


def test_issue16_updater_matches_asset_hash_and_fails_closed(tmp_path, monkeypatch):
    ext_hash = "1" * 64
    setup_hash = "a" * 64
    payload = {
        "tag_name": "v1.4.0",
        "html_url": "https://github.com/nycure/SpeedForge/releases/tag/v1.4.0",
        "body": (
            f"{ext_hash}  SpeedForge-Extension-1.4.0.zip\n"
            f"{setup_hash}  SpeedForge-Setup-1.4.0-win64.exe\n"
        ),
        "assets": [
            {
                "name": "SpeedForge-Extension-1.4.0.zip",
                "browser_download_url": "https://github.com/nycure/SpeedForge/releases/download/v1.4.0/SpeedForge-Extension-1.4.0.zip",
            },
            {
                "name": "SpeedForge-Setup-1.4.0-win64.exe",
                "browser_download_url": "https://github.com/nycure/SpeedForge/releases/download/v1.4.0/SpeedForge-Setup-1.4.0-win64.exe",
            },
            {
                "name": "SpeedForge-Setup-1.4.0-win64.exe.sha256",
                "browser_download_url": "https://github.com/nycure/SpeedForge/releases/download/v1.4.0/SpeedForge-Setup-1.4.0-win64.exe.sha256",
            },
        ],
    }
    info = parse_release_payload(payload, current_version="1.3.0")
    assert info.asset_name == "SpeedForge-Setup-1.4.0-win64.exe"
    assert info.expected_sha256 == setup_hash

    # Must not fall back to unrelated hash when asset_name mismatches
    assert parse_sha256_sidecar_text(
        f"{ext_hash}  SpeedForge-Extension-1.4.0.zip\n",
        asset_name="SpeedForge-Setup-1.4.0-win64.exe",
    ) is None
    # Single bare hash line for dedicated .sha256 sidecar is accepted
    assert parse_sha256_sidecar_text(f"{setup_hash}\n", asset_name="SpeedForge-Setup-1.4.0-win64.exe") == setup_hash

    # Sidecar takes precedence over inline notes hash
    sidecar_hash = "b" * 64
    monkeypatch.setattr(updater_mod, "fetch_sidecar_sha256_sync", lambda *a, **kw: sidecar_hash)
    assert asyncio.run(resolve_update_sha256(info)) == sidecar_hash

    # Fail closed if no SHA-256 can be resolved
    no_hash_info = UpdateInfo(
        current_version="1.3.0",
        latest_version="1.4.0",
        update_available=True,
        release_url="https://github.com/nycure/SpeedForge/releases/tag/v1.4.0",
        asset_url="https://github.com/nycure/SpeedForge/releases/download/v1.4.0/SpeedForge-Setup-1.4.0-win64.exe",
        asset_name="SpeedForge-Setup-1.4.0-win64.exe",
        expected_sha256=None,
        sha_asset_url="https://github.com/nycure/SpeedForge/releases/download/v1.4.0/missing.sha256",
    )
    monkeypatch.setattr(updater_mod, "fetch_sidecar_sha256_sync", lambda *a, **kw: None)
    with pytest.raises(DownloadError, match="SHA-256 checksum unavailable"):
        asyncio.run(
            download_and_verify_update(
                no_hash_info,
                tmp_path,
                [InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
            )
        )


def test_issue17_cors_origin_rejects_prefix_bypass():
    assert _is_allowed_origin(None) is True
    assert _is_allowed_origin("http://127.0.0.1:9742") is True
    assert _is_allowed_origin("http://localhost:8080") is True
    assert _is_allowed_origin("http://[::1]:9742") is True
    assert _is_allowed_origin("chrome-extension://abcdef") is True
    assert _is_allowed_origin("http://localhost.attacker.tld") is False
    assert _is_allowed_origin("http://127.0.0.1.nip.io:9742") is False
    assert _is_allowed_origin("http://localhost@evil.com") is False
    assert _is_allowed_origin("https://evil.example") is False


def test_issue1_pause_with_empty_pending_does_not_set_fatal_error():
    async def scenario():
        chunk = ChunkTask(1, 0, 1024, 0, 0, retries=3)
        coord = DownloadCoordinator(
            total_size=1024,
            tracker=RangeTracker(),
            chunks=[chunk],
            allow_tail_split=False,
            max_net_retries=5,
        )
        rt = InterfaceRuntime(
            idx=0,
            info=InterfaceInfo("Wi-Fi", "127.0.0.1", 300),
            target_url="https://example.com/f",
            session=None,  # type: ignore[arg-type]
            task_id=0,  # type: ignore[arg-type]
            scaler=BDPScaler(1, 2),
        )
        acquired = await coord.acquire_chunk(rt, slot_id=0)
        assert acquired is not None
        assert not coord.pending
        coord.mark_stopped()
        await coord.complete_or_requeue(acquired, requeue=True)
        assert coord.fatal_error is None
        assert coord.stop_event.is_set()

    asyncio.run(scenario())


def test_issue2_acquire_chunk_resets_rate_window():
    async def scenario():
        old_t = time.monotonic() - 30.0
        chunk = ChunkTask(1, 0, 1024, 0, 0, retries=3)
        chunk.rate_window_start = old_t
        chunk.rate_window_bytes = 999
        coord = DownloadCoordinator(
            total_size=1024,
            tracker=RangeTracker(),
            chunks=[chunk],
            allow_tail_split=False,
            max_net_retries=5,
        )
        rt = InterfaceRuntime(
            idx=0,
            info=InterfaceInfo("Wi-Fi", "127.0.0.1", 300),
            target_url="https://example.com/f",
            session=None,  # type: ignore[arg-type]
            task_id=0,  # type: ignore[arg-type]
            scaler=BDPScaler(1, 2),
        )
        acquired = await coord.acquire_chunk(rt, slot_id=0)
        assert acquired is not None
        assert acquired.rate_window_bytes == 0
        assert (time.monotonic() - acquired.rate_window_start) < 2.0

    asyncio.run(scenario())


def test_issue19_extension_sends_before_cancel_and_registers_webrequest_sync():
    bg = Path("extension/common/background.js").read_text(encoding="utf-8")
    send_idx = bg.index("sendToDaemon({")
    # Search in chrome.downloads.onCreated listener specifically
    dl_block = bg[bg.index("chrome.downloads.onCreated.addListener"):]
    assert dl_block.index("sendToDaemon({") < dl_block.index("chrome.downloads.cancel(")
    assert "resolveReadySettings(true, true)" in dl_block
    assert "hydrateSessionMediaState()" in bg
    assert "if (chrome.webRequest?.onBeforeRequest)" in bg

    popup = Path("extension/common/popup.js").read_text(encoding="utf-8")
    assert 'String(firstErr).includes("HTTP 401")' in popup
    assert "await tryNativePair()" in popup
