"""Tests for hidden-window native Save-As prompt queueing and cancel/remove."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

from speedforge_bridge.server import DownloadJob, DownloadQueueServer
from speedforge_desktop.app import SpeedForgeDesktopApp


def _make_app(tmp_path: Path) -> SpeedForgeDesktopApp:
    app = SpeedForgeDesktopApp(
        download_dir=tmp_path / "downloads",
        state_dir=tmp_path / "state",
        start_minimized=True,
    )
    app._webview_win = MagicMock()
    app._window_visible = False
    return app


def _make_job(tmp_path: Path, job_id: str, filename: str = "file.zip") -> DownloadJob:
    return DownloadJob(
        id=job_id,
        url=f"https://example.com/{filename}",
        filename=filename,
        save_dir=str(tmp_path / "downloads"),
        output_path=str(tmp_path / "downloads" / filename),
        status="awaiting_save",
    )


def _attach_sync_submit(app: SpeedForgeDesktopApp) -> None:
    def _run_now(coro):
        asyncio.run(coro)

    app.submit_async = _run_now  # type: ignore[method-assign]


def test_visible_window_uses_in_app_modal(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    app._window_visible = True
    job = _make_job(tmp_path, "j1")
    app.server.jobs[job.id] = job

    with patch.object(app, "_request_show_window") as mock_show, patch.object(
        app.server, "push_ui_event"
    ) as mock_push:
        app._on_daemon_confirm_save(job)
        mock_show.assert_called_once()
        mock_push.assert_called_once_with("confirm_save", job_id="j1")
        assert app._native_prompt_queue.empty()


def test_hidden_window_queues_native_prompt_without_showing_app(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    app._window_visible = False
    job = _make_job(tmp_path, "j2", "ubuntu.iso")
    app.server.jobs[job.id] = job

    with patch.object(app, "_request_show_window") as mock_show, patch.object(
        app, "_ensure_native_prompt_worker"
    ) as mock_worker:
        app._on_daemon_confirm_save(job)
        mock_show.assert_not_called()
        mock_worker.assert_called_once()
        assert app._native_prompt_queue.get_nowait() == "j2"


def test_native_dialog_save_confirms_with_renamed_file(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _attach_sync_submit(app)
    dest = tmp_path / "picked"
    dest.mkdir()
    job = _make_job(tmp_path, "j3", "orig.iso")
    app.server.jobs[job.id] = job

    confirmed: list[tuple[str, str | None, str | None]] = []

    def _fake_confirm(jid: str, *, save_dir=None, filename=None, start_now=True):
        confirmed.append((jid, str(save_dir), filename))
        app.server.jobs[jid].status = "queued"
        return app.server.jobs[jid]

    with patch.object(app.server, "confirm_job_destination", side_effect=_fake_confirm), patch(
        "speedforge_desktop.native_dialog.prompt_save_path_native",
        return_value=(str(dest), "renamed.iso"),
    ):
        app._native_prompt_queue.put("j3")
        app._ensure_native_prompt_worker()
        deadline = time.time() + 3.0
        while not confirmed and time.time() < deadline:
            time.sleep(0.02)
        app._quitting = True
        app._stop_flag.set()
        app._native_prompt_queue.put(None)

    assert confirmed == [("j3", str(dest), "renamed.iso")]


def test_native_dialog_cancel_removes_pending_job(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _attach_sync_submit(app)
    job = _make_job(tmp_path, "j4", "drop.bin")
    app.server.jobs[job.id] = job

    with patch(
        "speedforge_desktop.native_dialog.prompt_save_path_native",
        return_value=None,
    ):
        app._native_prompt_queue.put("j4")
        app._ensure_native_prompt_worker()
        deadline = time.time() + 3.0
        while "j4" in app.server.jobs and time.time() < deadline:
            time.sleep(0.02)
        app._quitting = True
        app._stop_flag.set()
        app._native_prompt_queue.put(None)

    assert "j4" not in app.server.jobs


def test_native_dialog_skips_already_cancelled_and_serializes_burst(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _attach_sync_submit(app)
    j_dead = _make_job(tmp_path, "dead", "dead.zip")
    j_dead.status = "cancelled"
    j1 = _make_job(tmp_path, "b1", "one.zip")
    j2 = _make_job(tmp_path, "b2", "two.zip")
    app.server.jobs.update({"dead": j_dead, "b1": j1, "b2": j2})

    calls: list[str] = []
    active = 0
    max_active = 0
    lock = threading.Lock()

    def _fake_prompt(initial_dir, default_filename, title=""):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            calls.append(default_filename)
        time.sleep(0.05)
        with lock:
            active -= 1
        return None

    with patch("speedforge_desktop.native_dialog.prompt_save_path_native", side_effect=_fake_prompt):
        app._native_prompt_queue.put("dead")
        app._native_prompt_queue.put("b1")
        app._native_prompt_queue.put("b2")
        app._ensure_native_prompt_worker()
        deadline = time.time() + 3.0
        while ("b1" in app.server.jobs or "b2" in app.server.jobs) and time.time() < deadline:
            time.sleep(0.02)
        app._quitting = True
        app._stop_flag.set()
        app._native_prompt_queue.put(None)

    assert calls == ["one.zip", "two.zip"]
    assert max_active == 1
    assert "b1" not in app.server.jobs
    assert "b2" not in app.server.jobs


def test_cancel_and_remove_job_ignores_downloading_job(tmp_path: Path) -> None:
    srv = DownloadQueueServer(download_dir=tmp_path / "dl", state_dir=tmp_path / "st")
    j = _make_job(tmp_path, "act1")
    j.status = "downloading"
    srv.jobs["act1"] = j
    assert srv.cancel_and_remove_job("act1") is False
    assert "act1" in srv.jobs
