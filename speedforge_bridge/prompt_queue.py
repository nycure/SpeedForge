"""Shared serialized FIFO queue for standalone native Save-As prompts."""

from __future__ import annotations

import asyncio
import queue
import threading
from typing import Any, Callable

from speedforge_core.native_dialog import prompt_save_path_native


class NativeSavePromptQueue:
    """Runs one native Save-As dialog at a time without blocking the event loop."""

    def __init__(
        self,
        server: Any,
        *,
        submit_async: Callable[[Any], None] | None = None,
        on_confirm_error: Callable[[str, Exception], None] | None = None,
    ) -> None:
        self.server = server
        self._submit_async = submit_async
        self._on_confirm_error = on_confirm_error
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        if loop is None:
            self._submit_async = None
            return
        self._submit_async = lambda coro: asyncio.run_coroutine_threadsafe(coro, loop)

    def enqueue(self, job_id: str) -> None:
        self._ensure_worker()
        self._queue.put_nowait(job_id)

    def stop(self) -> None:
        self._stop.set()
        self._queue.put_nowait(None)

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            t = threading.Thread(target=self._run_loop, daemon=True)
            self._worker = t
            t.start()

    def _dispatch(self, coro: Any) -> None:
        if self._submit_async is not None:
            self._submit_async(coro)
        else:
            coro.close()

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                job_id = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if job_id is None or self._stop.is_set():
                continue

            job = self.server.jobs.get(job_id)
            if job is None or job.status != "awaiting_save":
                continue

            recent = getattr(self.server.settings, "recent_folders", None) or []
            initial_dir = (
                (recent[0] if recent else None)
                or job.save_dir
                or self.server.settings.default_download_dir
                or str(self.server.download_dir)
            )
            default_name = (
                job.filename
                if job.filename and job.filename != "pending"
                else "download"
            )
            chosen = prompt_save_path_native(initial_dir, default_name)

            if self._stop.is_set():
                continue
            job_now = self.server.jobs.get(job_id)
            if job_now is None or job_now.status != "awaiting_save":
                continue

            if chosen is None:
                async def _do_cancel(jid: str = job_id) -> None:
                    self.server.cancel_and_remove_job(jid)

                self._dispatch(_do_cancel())
                continue

            chosen_dir, chosen_name = chosen

            async def _do_confirm(
                jid: str = job_id,
                d: str = chosen_dir,
                fn: str = chosen_name,
            ) -> None:
                try:
                    self.server.confirm_job_destination(
                        jid,
                        save_dir=d,
                        filename=fn,
                        start_now=True,
                    )
                except Exception as exc:
                    if self._on_confirm_error is not None:
                        self._on_confirm_error(jid, exc)

            self._dispatch(_do_confirm())
