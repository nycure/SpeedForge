"""Tests for Phase 1 enhancements: max_jobs, custom extension IDs, and Desktop native prompts."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from speedforge_bridge.native_host import DEFAULT_EDGE_EXTENSION_ID, build_native_host_manifests
from speedforge_bridge.prompt_queue import NativeSavePromptQueue
from speedforge_bridge.server import DownloadJob, DownloadQueueServer
from speedforge_core.models import DownloadError
from speedforge_core.native_dialog import prompt_save_path_native
from speedforge_core.settings import AppSettings, load_settings, normalize_chromium_extension_ids

ID_A = "a" * 32
ID_B = "b" * 32


def test_normalize_chromium_extension_ids() -> None:
    raw = f"chrome-extension://{ID_A.upper()}/, {ID_B}\n{ID_A}  "
    assert normalize_chromium_extension_ids(raw, strict=True) == [ID_A, ID_B]
    assert normalize_chromium_extension_ids(f"invalid, {ID_A}", strict=False) == [ID_A]
    with pytest.raises(DownloadError):
        normalize_chromium_extension_ids("not-a-valid-id", strict=True)
    with pytest.raises(DownloadError):
        normalize_chromium_extension_ids("q" * 32, strict=True)  # 'q' outside a-p


def test_app_settings_max_jobs_and_ext_ids_defaults_and_clamping() -> None:
    assert AppSettings.from_dict({}).max_jobs == 2
    assert AppSettings.from_dict({"max_jobs": 0}).max_jobs == 1
    assert AppSettings.from_dict({"max_jobs": 99}).max_jobs == 4
    assert AppSettings.from_dict({"max_jobs": "bad"}).max_jobs == 2
    loaded = AppSettings.from_dict({"max_jobs": 3, "custom_extension_ids": [ID_A, "bad!"]})
    assert loaded.max_jobs == 3
    assert loaded.custom_extension_ids == [ID_A]


def test_server_max_jobs_and_ext_ids_persistence_and_validation(tmp_path: Path) -> None:
    dl = tmp_path / "dl"
    st = tmp_path / "st"
    srv = DownloadQueueServer(download_dir=dl, state_dir=st)
    assert srv.max_jobs == 2

    srv.update_settings(max_jobs=4, custom_extension_ids=f"chrome-extension://{ID_A}/, {ID_B}")
    assert srv.max_jobs == 4
    assert srv.settings.custom_extension_ids == [ID_A, ID_B]

    reloaded = load_settings(st)
    assert reloaded.max_jobs == 4
    assert reloaded.custom_extension_ids == [ID_A, ID_B]

    srv2 = DownloadQueueServer(download_dir=dl, state_dir=st)
    assert srv2.max_jobs == 4

    with pytest.raises(DownloadError):
        srv.update_settings(max_jobs=0)
    with pytest.raises(DownloadError):
        srv.update_settings(max_jobs=5)
    with pytest.raises(DownloadError):
        srv.update_settings(max_jobs=True)  # type: ignore[arg-type]
    with pytest.raises(DownloadError):
        srv.update_settings(custom_extension_ids="bad_id")
    # Failed validation leaves saved state intact
    assert srv.max_jobs == 4
    assert srv.settings.custom_extension_ids == [ID_A, ID_B]


def test_build_native_host_manifests_keeps_edge_default(tmp_path: Path) -> None:
    chrome, edge = build_native_host_manifests(
        tmp_path / "host.bat",
        extension_ids=[f"chrome-extension://{ID_A}/", ID_A, ID_B],
    )
    assert chrome["allowed_origins"] == [
        f"chrome-extension://{ID_A}/",
        f"chrome-extension://{ID_B}/",
    ]
    assert f"chrome-extension://{DEFAULT_EDGE_EXTENSION_ID}/" in edge["allowed_origins"]
    assert f"chrome-extension://{ID_A}/" in edge["allowed_origins"]


def test_install_native_host_endpoint_persists_custom_ids(tmp_path: Path) -> None:
    from aiohttp.test_utils import make_mocked_request

    srv = DownloadQueueServer(download_dir=tmp_path / "dl", state_dir=tmp_path / "st")

    async def _run() -> None:
        async def _json_ok():
            return {"extension_ids": f"{ID_A}, chrome-extension://{ID_B}/"}

        req = make_mocked_request("POST", "/api/tools/install-native-host")
        req.json = _json_ok  # type: ignore[method-assign]
        with patch("speedforge_bridge.native_host.install_native_host") as mock_install:
            resp = await srv._handle_install_native_host(req)
            assert resp.status == 200
            data = json.loads(resp.text)
            assert data["extension_ids"] == [ID_A, ID_B]
            mock_install.assert_called_once_with(
                state_dir=srv.state_dir,
                extension_ids=[ID_A, ID_B],
                owner="full",
            )

        async def _json_bad():
            return {"extension_ids": "zzzzz"}

        req_bad = make_mocked_request("POST", "/api/tools/install-native-host")
        req_bad.json = _json_bad  # type: ignore[method-assign]
        resp_bad = await srv._handle_install_native_host(req_bad)
        assert resp_bad.status == 400

    asyncio.run(_run())


def test_native_save_prompt_queue_serializes_and_cancels(tmp_path: Path) -> None:
    srv = DownloadQueueServer(download_dir=tmp_path / "dl", state_dir=tmp_path / "st")
    j_dead = DownloadJob(id="dead", url="https://x/d", filename="d.zip", output_path=str(tmp_path / "d.zip"), status="cancelled")
    j1 = DownloadJob(id="j1", url="https://x/1", filename="1.zip", output_path=str(tmp_path / "1.zip"), status="awaiting_save")
    j2 = DownloadJob(id="j2", url="https://x/2", filename="2.zip", output_path=str(tmp_path / "2.zip"), status="awaiting_save")
    srv.jobs.update({"dead": j_dead, "j1": j1, "j2": j2})

    seen: list[str] = []
    active = 0
    max_active = 0
    lock = threading.Lock()
    dest = tmp_path / "out"
    dest.mkdir()

    def _fake_prompt(initial_dir, default_filename, title=""):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            seen.append(default_filename)
        time.sleep(0.04)
        with lock:
            active -= 1
        if default_filename == "1.zip":
            return (str(dest), "one_renamed.zip")
        return None

    confirmed: list[tuple[str, str, str]] = []

    def _fake_confirm(jid, *, save_dir=None, filename=None, start_now=True):
        confirmed.append((jid, str(save_dir), str(filename)))
        srv.jobs[jid].status = "queued"
        return srv.jobs[jid]

    pq = NativeSavePromptQueue(srv, submit_async=lambda coro: asyncio.run(coro))
    with patch("speedforge_bridge.prompt_queue.prompt_save_path_native", side_effect=_fake_prompt), patch.object(
        srv, "confirm_job_destination", side_effect=_fake_confirm
    ):
        pq.enqueue("dead")
        pq.enqueue("j1")
        pq.enqueue("j2")
        deadline = time.time() + 3.0
        while (srv.jobs["j1"].status == "awaiting_save" or "j2" in srv.jobs) and time.time() < deadline:
            time.sleep(0.02)
        pq.stop()

    assert seen == ["1.zip", "2.zip"]
    assert max_active == 1
    assert confirmed == [("j1", str(dest), "one_renamed.zip")]
    assert "j2" not in srv.jobs


def test_native_dialog_respects_headless_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SPEEDFORGE_HEADLESS", "1")
    assert prompt_save_path_native(str(tmp_path), "file.bin") is None
