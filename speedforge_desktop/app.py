from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import Future
import contextlib
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import uuid
import webbrowser

from speedforge_bridge.server import DownloadJob, DownloadQueueServer
from speedforge_core.models import APP_NAME, APP_VERSION
from speedforge_core.post_actions import is_ffmpeg_available
from speedforge_core.storage import compute_sha256
from speedforge_core.time_schedule import is_within_schedule

from .dialogs import (
    ACCENT_AMBER,
    ACCENT_BLUE,
    ACCENT_GREEN,
    ACCENT_RED,
    ACCENT_RED_SOFT,
    BG_CANVAS,
    BG_CARD,
    BG_DARK,
    BG_HOVER,
    BG_INPUT,
    BG_WELL,
    BORDER_COLOR,
    BTN_PRIMARY,
    BTN_PRIMARY_TEXT,
    FG_MUTED,
    FG_TEXT,
    NewDownloadDialog,
    SettingsDialog,
    _configure_dark_ttk_styles,
    apply_dark_titlebar,
    apply_titlebar_by_title,
    bind_wraplength,
    browse_folder_dialog,
    enable_windows_dpi_awareness,
    format_bytes,
    format_speed,
    make_primary_button,
    make_secondary_button,
)


def format_job_inspector(job_dict: dict) -> tuple[str, str]:
    """Format a compact 2-line adapter breakdown & status summary for the Desktop UI."""
    name = str(job_dict.get("filename") or job_dict.get("url") or "Download")
    status = str(job_dict.get("status") or "unknown")
    pct = float(job_dict.get("progress_pct") or 0.0)
    done_str = format_bytes(job_dict.get("completed_bytes"))
    total_raw = job_dict.get("total_size")
    total_str = format_bytes(total_raw) if total_raw else "?"
    allowed = job_dict.get("allowed_interfaces") or []
    filter_tag = f" | Links: {', '.join(allowed)}" if allowed else ""
    headline = f"{name} — {status} ({pct:.1f}%, {done_str} / {total_str}){filter_tag}"

    ifaces = job_dict.get("interfaces") or {}
    if isinstance(ifaces, dict) and ifaces:
        parts = []
        for if_name, st in ifaces.items():
            if not isinstance(st, dict):
                continue
            b_str = format_bytes(st.get("bytes"))
            s_str = format_speed(st.get("bps"))
            w_cnt = st.get("workers")
            w_tag = f" ({w_cnt}w)" if w_cnt else ""
            parts.append(f"{if_name}: {b_str} @ {s_str}{w_tag}")
        detail = "  |  ".join(parts)
    elif job_dict.get("error"):
        detail = f"Error: {job_dict['error']}"
    else:
        detail = f"Saved path: {job_dict.get('output_path') or job_dict.get('save_dir') or '-'}"
    return headline, detail

def _read_clipboard_text_win32() -> str:
    """Read Unicode text from Windows clipboard without requiring a Tkinter root."""
    if sys.platform != "win32":
        return ""
    import ctypes

    CF_UNICODETEXT = 13
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    opened = False
    try:
        if not user32.OpenClipboard(None):
            return ""
        opened = True
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        user32.GetClipboardData.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return str(ctypes.wstring_at(ptr) or "")
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return ""
    finally:
        if opened:
            with contextlib.suppress(Exception):
                user32.CloseClipboard()


class SpeedForgeDesktopApp:
    """Native Windows Desktop GUI (WebView2 primary, Tkinter fallback) + System Tray."""

    def __init__(
        self,
        *,
        port: int = 9742,
        download_dir: Path | None = None,
        state_dir: Path | None = None,
        max_jobs: int | None = None,
        default_workers: int = 4,
        auto_scale: bool = True,
        backend: str = "auto",
        open_browser: bool = False,
        start_minimized: bool = False,
        schedule_window_override: str | None = None,
    ) -> None:
        self.open_browser = open_browser
        self.start_minimized = start_minimized
        self.clipboard_watch = False
        self._stop_flag = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server_ready = threading.Event()
        self._daemon_error: BaseException | None = None
        self._clip_stop = threading.Event()
        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._speed_history: deque[float] = deque([0.0] * 60, maxlen=60)
        self._last_clip = ""
        self._icon = None
        self._root = None
        self._tree = None
        self._webview_win = None
        self._window_visible = not self.start_minimized
        self._native_prompt_queue: queue.Queue[str | None] = queue.Queue()
        self._native_prompt_worker: threading.Thread | None = None
        self._native_prompt_lock = threading.Lock()
        self._quitting = False
        self._tray_hint_shown = False
        self._open_job_dialogs: dict[str, NewDownloadDialog] = {}

        self.server = DownloadQueueServer(
            host="127.0.0.1",
            port=port,
            download_dir=download_dir,
            state_dir=state_dir,
            max_jobs=max_jobs,
            default_workers=default_workers,
            auto_scale=auto_scale,
            backend=backend,
            notify=True,
            confirm_save_handler=self._on_daemon_confirm_save,
            show_window_handler=self._request_show_window,
            browse_handler=self._on_daemon_browse_folder,
            clipboard_get_handler=lambda: self.clipboard_watch,
            clipboard_set_handler=self._set_clipboard_watch,
            schedule_window_override=schedule_window_override,
        )

    def _set_clipboard_watch(self, enabled: bool) -> None:
        self.clipboard_watch = bool(enabled)

    def dashboard_url(self) -> str:
        code = self.server.issue_exchange_code()
        return f"http://{self.server.host}:{self.server.port}/?code={code}"

    def desktop_url(self) -> str:
        code = self.server.issue_exchange_code()
        return f"http://{self.server.host}:{self.server.port}/?desktop=1&code={code}"

    def _request_show_window(self) -> None:
        self._window_visible = True
        if self._webview_win is not None:
            with contextlib.suppress(Exception):
                self._webview_win.show()
                self._webview_win.restore()
            return
        self.enqueue_ui("show_window", None)

    def enqueue_ui(self, kind: str, payload: object) -> None:
        self._ui_queue.put_nowait((kind, payload))

    def submit_async(self, coro) -> None:
        if self._loop is not None and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(coro, self._loop)
        else:
            with contextlib.suppress(Exception):
                coro.close()

    def _ensure_native_prompt_worker(self) -> None:
        with self._native_prompt_lock:
            if self._native_prompt_worker is not None and self._native_prompt_worker.is_alive():
                return
            t = threading.Thread(target=self._native_prompt_loop, daemon=True)
            self._native_prompt_worker = t
            t.start()

    def _native_prompt_loop(self) -> None:
        from speedforge_desktop.native_dialog import prompt_save_path_native

        while not self._quitting and not self._stop_flag.is_set():
            try:
                job_id = self._native_prompt_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if job_id is None or self._quitting or self._stop_flag.is_set():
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

            if self._quitting or self._stop_flag.is_set():
                continue
            job_now = self.server.jobs.get(job_id)
            if job_now is None or job_now.status != "awaiting_save":
                continue

            if chosen is None:
                async def _do_cancel(jid: str = job_id) -> None:
                    self.server.cancel_and_remove_job(jid)

                self.submit_async(_do_cancel())
                continue

            chosen_dir, chosen_name = chosen

            async def _do_confirm(jid: str = job_id, d: str = chosen_dir, fn: str = chosen_name) -> None:
                try:
                    self.server.confirm_job_destination(
                        jid,
                        save_dir=d,
                        filename=fn,
                        start_now=True,
                    )
                except Exception:
                    self._request_show_window()
                    self.server.push_ui_event("confirm_save", job_id=jid)

            self.submit_async(_do_confirm())

    def _on_daemon_confirm_save(self, job: DownloadJob) -> None:
        if self._webview_win is not None:
            if self._window_visible:
                self._request_show_window()
                self.server.push_ui_event("confirm_save", job_id=job.id)
                return
            self._ensure_native_prompt_worker()
            self._native_prompt_queue.put_nowait(job.id)
            return
        self.enqueue_ui("confirm_save", job.id)

    def _on_daemon_browse_folder(self, initial_dir: str | None) -> str | None:
        if self._webview_win is not None:
            try:
                import webview

                dlg_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
                if dlg_type is None:
                    dlg_type = webview.FOLDER_DIALOG  # type: ignore[attr-defined]
                result = self._webview_win.create_file_dialog(
                    dlg_type, directory=str(initial_dir or self.server.download_dir)
                )
                if result:
                    chosen = result[0] if isinstance(result, (list, tuple)) else result
                    return str(Path(chosen).resolve()) if chosen else None
                return None
            except Exception:
                pass
        if self._root is None:
            return browse_folder_dialog(initial_dir)
        fut: Future[str | None] = Future()
        self.enqueue_ui("browse_folder", (initial_dir, fut))
        return fut.result(timeout=120.0)

    def _run_daemon_thread(self) -> None:
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop

        async def _runner() -> None:
            await self.server.start()
            self._server_ready.set()
            while not self._stop_flag.is_set():
                await asyncio.sleep(0.25)
            await self.server.stop()

        try:
            loop.run_until_complete(_runner())
        except BaseException as exc:
            self._daemon_error = exc
            self._server_ready.set()
        finally:
            loop.close()

    def _build_main_window(self, root):
        import tkinter as tk
        from tkinter import ttk

        self._root = root
        enable_windows_dpi_awareness()
        root.title(f"{APP_NAME} v{APP_VERSION} — Multi-Interface Downloader")
        root.geometry("1020x660")
        root.minsize(780, 500)
        root.configure(bg=BG_CANVAS)
        apply_dark_titlebar(root)
        _configure_dark_ttk_styles(root)

        with contextlib.suppress(Exception):
            from PIL import ImageTk
            from .tray import create_tray_icon_image

            self._win_icon = ImageTk.PhotoImage(create_tray_icon_image(64))
            root.iconphoto(True, self._win_icon)

        # Top Warm Editorial header bar
        hdr = tk.Frame(root, bg=BG_CANVAS)
        hdr.pack(fill=tk.X, padx=18, pady=(14, 10))

        brand_left = tk.Frame(hdr, bg=BG_CANVAS)
        brand_left.pack(side=tk.LEFT)
        tk.Label(
            brand_left,
            text="SF",
            bg=BTN_PRIMARY,
            fg=BTN_PRIMARY_TEXT,
            font=("Segoe UI", 10, "bold"),
            padx=9,
            pady=4,
        ).pack(side=tk.LEFT, padx=(0, 10))
        tk.Label(
            brand_left,
            text=f"{APP_NAME}",
            bg=BG_CANVAS,
            fg=FG_TEXT,
            font=("Segoe UI", 15, "bold"),
        ).pack(side=tk.LEFT)
        tk.Label(
            brand_left,
            text=f"v{APP_VERSION} • Multi-Interface Bonding",
            bg=BG_CANVAS,
            fg=FG_MUTED,
            font=("Segoe UI", 9),
        ).pack(side=tk.LEFT, padx=(10, 0), pady=(3, 0))

        speed_pill = tk.Frame(
            hdr, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER_COLOR
        )
        speed_pill.pack(side=tk.RIGHT)
        self._speed_dot_canvas = tk.Canvas(
            speed_pill, width=14, height=14, bg=BG_CARD, highlightthickness=0
        )
        self._speed_dot_canvas.pack(side=tk.LEFT, padx=(10, 4), pady=6)
        self._speed_dot_id = self._speed_dot_canvas.create_oval(3, 3, 11, 11, fill=FG_MUTED, outline="")

        self._speed_var = tk.StringVar(value="0.0 MB/s (0 Mbps)")
        tk.Label(
            speed_pill,
            textvariable=self._speed_var,
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Consolas", 11, "bold"),
            padx=10,
            pady=5,
        ).pack(side=tk.RIGHT)

        # Adapter + default folder strip
        info_bar = tk.Frame(
            root, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER_COLOR
        )
        info_bar.pack(fill=tk.X, padx=18, pady=(0, 10))
        self._ifaces_var = tk.StringVar(value="Detecting active network interfaces...")
        iface_lbl = tk.Label(
            info_bar,
            textvariable=self._ifaces_var,
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            padx=12,
            pady=7,
        )
        iface_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
        bind_wraplength(iface_lbl, min_width=220, pad=280)

        self._default_dir_var = tk.StringVar(value=f"Save Folder: {self.server.download_dir}")
        tk.Label(
            info_bar,
            textvariable=self._default_dir_var,
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Segoe UI", 9),
            padx=12,
            pady=7,
        ).pack(side=tk.RIGHT)

        # Toolbar
        tb = tk.Frame(root, bg=BG_CANVAS)
        tb.pack(fill=tk.X, padx=18, pady=(0, 10))

        def _pack_left(btn):
            btn.pack(side=tk.LEFT, padx=(0, 6))
            return btn

        _pack_left(make_primary_button(tb, "+ Add URL", lambda: self.open_add_dialog(), padx=12, pady=5, bold=True))
        _pack_left(make_secondary_button(tb, "Change Folder...", self._change_default_folder, padx=10, pady=5))
        _pack_left(make_secondary_button(tb, "Pause", self._pause_selected, padx=10, pady=5))
        _pack_left(make_secondary_button(tb, "Resume", self._resume_selected, padx=10, pady=5))
        _pack_left(make_secondary_button(tb, "Open Folder", self._open_selected_folder, padx=10, pady=5))
        _pack_left(
            make_secondary_button(
                tb,
                "Remove",
                self._remove_selected,
                padx=10,
                pady=5,
                bg=ACCENT_RED_SOFT,
                fg=ACCENT_RED,
                hover_bg="#FEE2E2",
                border="#FECACA",
            )
        )
        _pack_left(make_secondary_button(tb, "Settings", lambda: SettingsDialog(root, self), padx=10, pady=5))

        # Live throughput sparkline card
        spark_card = tk.Frame(
            root, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER_COLOR
        )
        spark_card.pack(fill=tk.X, padx=18, pady=(0, 10))
        self._canvas = tk.Canvas(spark_card, height=72, bg=BG_CARD, highlightthickness=0)
        self._canvas.pack(fill=tk.X, padx=8, pady=6)

        # Queue Treeview inside bordered white card
        tree_wrap = tk.Frame(
            root, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER_COLOR
        )
        tree_wrap.pack(fill=tk.BOTH, expand=True, padx=18, pady=(0, 10))
        tree_wrap.rowconfigure(0, weight=1)
        tree_wrap.columnconfigure(0, weight=1)

        cols = ("filename", "status", "progress", "size", "speed", "folder")
        self._tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", selectmode="browse")
        headings = {
            "filename": ("FILE NAME", 250, 160, True, "w"),
            "status": ("STATUS", 104, 84, False, "center"),
            "progress": ("PROGRESS", 80, 68, False, "e"),
            "size": ("SIZE", 116, 92, False, "e"),
            "speed": ("SPEED", 102, 82, False, "e"),
            "folder": ("SAVE FOLDER", 240, 140, True, "w"),
        }
        for key, (title, width, minw, stretch, anchor) in headings.items():
            self._tree.heading(key, text=title)
            self._tree.column(key, width=width, minwidth=minw, stretch=stretch, anchor=anchor)  # type: ignore[arg-type]

        self._tree.tag_configure("completed", foreground=ACCENT_GREEN)
        self._tree.tag_configure("failed", foreground=ACCENT_RED)
        self._tree.tag_configure("awaiting_save", foreground=ACCENT_AMBER)
        self._tree.tag_configure("paused", foreground=FG_MUTED)
        self._tree.tag_configure("waiting_schedule", foreground=FG_MUTED)
        self._tree.tag_configure("downloading", foreground=FG_TEXT)

        v_scroll = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self._tree.yview)
        h_scroll = ttk.Scrollbar(tree_wrap, orient=tk.HORIZONTAL, command=self._tree.xview)
        self._tree.configure(yscrollcommand=v_scroll.set, xscrollcommand=h_scroll.set)
        self._tree.grid(row=0, column=0, sticky="nsew")
        v_scroll.grid(row=0, column=1, sticky="ns")
        h_scroll.grid(row=1, column=0, sticky="ew")

        self._tree.bind("<Double-1>", lambda _e: self._open_selected_folder())
        self._tree.bind("<<TreeviewSelect>>", lambda _e: self._update_inspector())
        self._tree.bind("<Button-3>", self._on_tree_right_click)

        # Context menu for selected job
        self._job_menu = tk.Menu(
            root,
            tearoff=0,
            bg=BG_CARD,
            fg=FG_TEXT,
            activebackground=BG_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            bd=1,
        )
        self._job_menu.add_command(label="Open File", command=self._open_selected_file)
        self._job_menu.add_command(label="Open Containing Folder", command=self._open_selected_folder)
        self._job_menu.add_command(label="Copy Download URL", command=self._copy_selected_url)
        self._job_menu.add_command(label="Compute SHA-256 Hash", command=self._compute_selected_sha256)
        self._job_menu.add_command(label="Change Save Folder...", command=self._change_selected_folder)
        self._job_menu.add_separator()
        self._job_menu.add_command(label="Pause", command=self._pause_selected)
        self._job_menu.add_command(label="Resume / Retry", command=self._resume_selected)
        self._job_menu.add_command(label="Remove", command=self._remove_selected)

        # Live per-adapter inspector card
        insp = tk.Frame(root, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER_COLOR)
        insp.pack(fill=tk.X, padx=18, pady=(0, 8))
        tk.Label(
            insp,
            text="LIVE ADAPTER INSPECTOR",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 7, "bold"),
            anchor="w",
            padx=12,
        ).pack(fill=tk.X, pady=(6, 0))
        self._inspector_title = tk.StringVar(
            value="Select a download above to inspect per-adapter (Wi-Fi / 5G) speeds"
        )
        self._inspector_detail = tk.StringVar(value="")
        insp_head_lbl = tk.Label(
            insp,
            textvariable=self._inspector_title,
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            padx=12,
            pady=1,
        )
        insp_head_lbl.pack(fill=tk.X, pady=(2, 0))
        bind_wraplength(insp_head_lbl, min_width=320, pad=30)

        insp_det_lbl = tk.Label(
            insp,
            textvariable=self._inspector_detail,
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Consolas", 9),
            anchor="w",
            padx=12,
            pady=1,
        )
        insp_det_lbl.pack(fill=tk.X, pady=(0, 6))
        bind_wraplength(insp_det_lbl, min_width=320, pad=30)

        # Footer
        foot = tk.Frame(root, bg=BG_CANVAS)
        foot.pack(fill=tk.X, padx=18, pady=(0, 12))
        self._status_footer = tk.StringVar(
            value=f"Extension API: http://{self.server.host}:{self.server.port}"
        )
        tk.Label(
            foot, textvariable=self._status_footer, bg=BG_CANVAS, fg=FG_MUTED, font=("Segoe UI", 8), anchor="w"
        ).pack(side=tk.LEFT)
        self._sched_var = tk.StringVar(value="")
        tk.Label(
            foot, textvariable=self._sched_var, bg=BG_CANVAS, fg=FG_MUTED, font=("Segoe UI", 8), anchor="e"
        ).pack(side=tk.RIGHT)

        root.protocol("WM_DELETE_WINDOW", self._on_close_button)
        return root

    def open_add_dialog(self, initial_url: str = "") -> None:
        if self._root is not None:
            self._show_window()
            NewDownloadDialog(self._root, self, initial_url=initial_url)

    def _show_window(self) -> None:
        if self._root is not None:
            with contextlib.suppress(Exception):
                self._root.deiconify()
                self._root.lift()
                self._root.focus_force()

    def _on_close_button(self) -> None:
        if self.server.settings.minimize_to_tray_on_close and self._icon is not None and self._root is not None:
            self._root.withdraw()
        else:
            self.shutdown()

    def shutdown(self) -> None:
        self._stop_flag.set()
        if self._icon is not None:
            with contextlib.suppress(Exception):
                self._icon.stop()
        if self._root is not None:
            with contextlib.suppress(Exception):
                self._root.quit()
                self._root.destroy()

    def _selected_job_id(self) -> str | None:
        if self._tree is None:
            return None
        sel = self._tree.selection()
        return str(sel[0]) if sel else None

    def _change_default_folder(self) -> None:
        chosen = browse_folder_dialog(str(self.server.download_dir), parent=self._root)
        if chosen:
            self.submit_async(self._set_default_dir_async(chosen))

    async def _set_default_dir_async(self, chosen: str) -> None:
        self.server.update_settings(default_download_dir=chosen)

    def _pause_selected(self) -> None:
        jid = self._selected_job_id()
        if not jid:
            return

        async def _act() -> None:
            job = self.server.jobs.get(jid)
            if job and job.status in ("queued", "downloading", "waiting_schedule"):
                if job.stop_event is not None:
                    job.stop_event.set()
                if job.status in ("queued", "waiting_schedule"):
                    job.status = "paused"
                self.server._save_queue()
                self.server._broadcast_snapshot()

        self.submit_async(_act())

    def _resume_selected(self) -> None:
        jid = self._selected_job_id()
        if not jid:
            return
        job = self.server.jobs.get(jid)
        if job and job.status == "awaiting_save" and self._root is not None:
            NewDownloadDialog(self._root, self, existing_job=job)
            return

        async def _act() -> None:
            j = self.server.jobs.get(jid)
            if j and j.status in ("paused", "failed", "waiting_schedule"):
                if j.status == "waiting_schedule":
                    j.ignore_schedule = True
                j.status = "queued"
                j.error = None
                j.cancel_requested = False
                j.pause_for_schedule = False
                self.server._save_queue()
                self.server._broadcast_snapshot()
                self.server._schedule_pending()

        self.submit_async(_act())

    def _on_tree_right_click(self, event) -> None:
        if self._tree is None:
            return
        row_id = self._tree.identify_row(event.y)
        if row_id:
            self._tree.selection_set(row_id)
            self._update_inspector()
            with contextlib.suppress(Exception):
                self._job_menu.tk_popup(event.x_root, event.y_root)

    def _open_selected_file(self) -> None:
        jid = self._selected_job_id()
        job = self.server.jobs.get(jid) if jid else None
        if not job or not job.output_path:
            return
        fp = Path(job.output_path)
        dangerous = {
            ".exe", ".msi", ".msp", ".bat", ".cmd", ".ps1", ".psm1",
            ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta",
            ".lnk", ".scr", ".pif", ".com", ".reg", ".cpl",
        }
        if job.status == "completed" and fp.exists() and fp.is_file() and sys.platform == "win32":
            target = fp.parent if fp.suffix.lower() in dangerous else fp
            with contextlib.suppress(OSError):
                os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            self._open_selected_folder()

    def _copy_selected_url(self) -> None:
        jid = self._selected_job_id()
        job = self.server.jobs.get(jid) if jid else None
        if not job or self._root is None:
            return
        with contextlib.suppress(Exception):
            self._root.clipboard_clear()
            self._root.clipboard_append(job.url)
            self._status_footer.set(f"Copied URL for {job.filename}")

    def _change_selected_folder(self) -> None:
        jid = self._selected_job_id()
        job = self.server.jobs.get(jid) if jid else None
        if not job or self._root is None:
            return
        if job.status in ("downloading", "completed"):
            self._status_footer.set("Pause active download before changing its save folder.")
            return
        chosen = browse_folder_dialog(job.save_dir or str(self.server.download_dir), parent=self._root)
        if not chosen:
            return

        async def _act() -> None:
            with contextlib.suppress(Exception):
                self.server.confirm_job_destination(
                    jid,
                    save_dir=chosen,
                    start_now=(job.status not in ("completed", "paused")),
                )

        self.submit_async(_act())

    def _compute_selected_sha256(self) -> None:
        from tkinter import messagebox

        jid = self._selected_job_id()
        job = self.server.jobs.get(jid) if jid else None
        if not job or not job.output_path:
            return
        fp = Path(job.output_path)
        if not fp.exists() or not fp.is_file():
            if self._root is not None:
                messagebox.showinfo("SHA-256", "File has not finished saving to disk yet.", parent=self._root)
            return
        self._status_footer.set(f"Computing SHA-256 for {fp.name}...")

        async def _calc() -> None:
            digest = await asyncio.to_thread(compute_sha256, fp)
            self.enqueue_ui("sha256_result", (fp.name, digest))

        self.submit_async(_calc())

    def _update_inspector(self) -> None:
        jid = self._selected_job_id()
        job = self.server.jobs.get(jid) if jid else None
        if job is None:
            if self.server.jobs:
                latest = max(self.server.jobs.values(), key=lambda j: j.created_at)
                head, det = format_job_inspector(latest.to_dict())
            else:
                head = "Select a download above to inspect per-adapter (Wi-Fi / 5G) speeds"
                det = ""
        else:
            head, det = format_job_inspector(job.to_dict())
        if hasattr(self, "_inspector_title"):
            self._inspector_title.set(head)
            self._inspector_detail.set(det)

    def _open_selected_folder(self) -> None:
        jid = self._selected_job_id()
        if not jid:
            return
        job = self.server.jobs.get(jid)
        if not job:
            return
        target = Path(job.output_path) if job.output_path else self.server.download_dir
        if sys.platform == "win32":
            with contextlib.suppress(OSError):
                if target.exists() and target.is_file():
                    subprocess.Popen(["explorer.exe", f"/select,{target}"])
                else:
                    folder = target if target.is_dir() else Path(job.save_dir or self.server.download_dir)
                    if folder.exists():
                        os.startfile(str(folder))  # type: ignore[attr-defined]

    def _remove_selected(self) -> None:
        jid = self._selected_job_id()
        if not jid:
            return

        async def _act() -> None:
            job = self.server.jobs.get(jid)
            if not job:
                return
            if job.status == "downloading" or (job.task is not None and not job.task.done()):
                job.cancel_requested = True
                if job.stop_event is not None:
                    job.stop_event.set()
            else:
                if job.status != "completed":
                    self.server._cleanup_job_sidecars(job)
                self.server.jobs.pop(jid, None)
                self.server._save_queue()
                self.server._broadcast_snapshot()

        self.submit_async(_act())

    def _pause_all(self) -> None:
        async def _act() -> None:
            for job in self.server.jobs.values():
                if job.status in ("queued", "downloading", "waiting_schedule"):
                    if job.stop_event is not None:
                        job.stop_event.set()
                    if job.status in ("queued", "waiting_schedule"):
                        job.status = "paused"
            self.server._save_queue()
            self.server._broadcast_snapshot()

        self.submit_async(_act())

    def _refresh_ui(self) -> None:
        if self._root is None or self._tree is None:
            return
        try:
            if not self._root.winfo_exists():
                return
        except Exception:
            return
        if self._stop_flag.is_set():
            self.shutdown()
            return

        # Drain queued cross-thread GUI events
        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "confirm_save":
                job = self.server.jobs.get(str(payload))
                if job is not None and job.status == "awaiting_save":
                    self._show_window()
                    existing = self._open_job_dialogs.get(job.id)
                    if existing is not None:
                        with contextlib.suppress(Exception):
                            if existing.win.winfo_exists():
                                existing.win.lift()
                                existing.win.focus_force()
                                continue
                    NewDownloadDialog(self._root, self, existing_job=job)
            elif kind == "show_window":
                self._show_window()
            elif kind == "add_url":
                self.open_add_dialog(str(payload or ""))
            elif kind == "change_default":
                self._show_window()
                self._change_default_folder()
            elif kind == "browse_folder":
                init_dir, fut = payload  # type: ignore[misc]
                try:
                    chosen = browse_folder_dialog(init_dir, parent=self._root)
                    fut.set_result(chosen)
                except Exception as exc:
                    fut.set_exception(exc)
            elif kind == "status_msg":
                self._status_footer.set(str(payload))
            elif kind == "sha256_result":
                from tkinter import messagebox

                fname, digest = payload  # type: ignore[misc]
                self._status_footer.set(f"SHA-256 ({fname}): {digest}")
                with contextlib.suppress(Exception):
                    self._root.clipboard_clear()
                    self._root.clipboard_append(digest)
                    messagebox.showinfo(
                        "SHA-256 Checksum (Copied)",
                        f"File: {fname}\n\nSHA-256:\n{digest}\n\n(Copied to clipboard)",
                        parent=self._root,
                    )
            elif kind == "quit":
                self.shutdown()
                return

        # Clipboard monitoring (routes through NewDownloadDialog if ask_where_to_save=True)
        if self.clipboard_watch:
            import tkinter as tk
            from .tray import is_downloadable_clipboard_url

            with contextlib.suppress(tk.TclError):
                clip = self._root.clipboard_get()
                if clip != self._last_clip and is_downloadable_clipboard_url(clip):
                    self._last_clip = clip
                    if self.server.settings.ask_where_to_save:
                        self.open_add_dialog(clip.strip())
                    else:
                        self.submit_async(self._quick_enqueue_clipboard(clip.strip()))

        # Update speed + interface bar
        jobs = sorted(self.server.jobs.values(), key=lambda j: j.created_at, reverse=True)
        active_dl = any(j.status == "downloading" for j in jobs)
        total_bps = sum(j.speed_bps for j in jobs if j.status == "downloading")
        self._speed_var.set(f"{format_speed(total_bps)} ({(total_bps * 8) / 1e6:.0f} Mbps)")
        if hasattr(self, "_speed_dot_canvas"):
            with contextlib.suppress(Exception):
                self._speed_dot_canvas.itemconfig(
                    self._speed_dot_id, fill=ACCENT_GREEN if active_dl else FG_MUTED
                )
        self._default_dir_var.set(f"Save Folder: {self.server.download_dir}")

        ifaces = self.server._get_candidates()
        if ifaces:
            self._ifaces_var.set("Adapters: " + "  +  ".join(f"{i.name} ({i.ip})" for i in ifaces))
        else:
            self._ifaces_var.set("No active adapters detected")

        # Update monochrome editorial area + line sparkline canvas
        self._speed_history.append(total_bps)
        w = max(200, self._canvas.winfo_width())
        h = max(40, self._canvas.winfo_height())
        self._canvas.delete("all")
        for frac in (0.33, 0.66):
            gy = int(4 + frac * (h - 10))
            self._canvas.create_line(4, gy, w - 4, gy, fill=BG_WELL, width=1)
        max_bps = max(1024 * 1024, max(self._speed_history))
        pts: list[float] = []
        n_samples = len(self._speed_history)
        for idx, bps in enumerate(self._speed_history):
            x = (idx / max(1, n_samples - 1)) * (w - 8) + 4
            y = (h - 6) - (bps / max_bps) * (h - 14)
            pts.extend((x, y))
        if len(pts) >= 4:
            poly_pts = [*pts, pts[-2], h - 4, pts[0], h - 4]
            self._canvas.create_polygon(*poly_pts, fill=BG_WELL, outline="")
            self._canvas.create_line(*pts, fill=FG_TEXT, width=2)

        # Sync Treeview rows preserving selection & semantic status color tags
        selected = self._selected_job_id()
        existing_ids = set(self._tree.get_children())
        wanted_ids = [j.id for j in jobs]
        for old_id in existing_ids - set(wanted_ids):
            self._tree.delete(old_id)
        for pos, job in enumerate(jobs):
            d = job.to_dict()
            vals = (
                d["filename"],
                d["status"],
                f"{d['progress_pct']:.1f}%",
                f"{format_bytes(d['completed_bytes'])} / {format_bytes(d['total_size']) if d['total_size'] else '?'}",
                format_speed(d["speed_bps"]) if d["status"] == "downloading" else "-",
                d["save_dir"],
            )
            tag = (d["status"],) if d["status"] in (
                "completed", "failed", "awaiting_save", "paused", "waiting_schedule", "downloading"
            ) else ()
            if job.id in existing_ids:
                self._tree.item(job.id, values=vals, tags=tag)
                self._tree.move(job.id, "", pos)
            else:
                self._tree.insert("", pos, iid=job.id, values=vals, tags=tag)
        if selected and selected in wanted_ids:
            with contextlib.suppress(Exception):
                self._tree.selection_set(selected)

        if self.server.settings.schedule_enabled:
            active_now = False
            with contextlib.suppress(Exception):
                active_now = is_within_schedule(self.server.settings.schedule_window)
            state_txt = "Active Now" if active_now else "Waiting for Window"
            self._sched_var.set(f"Night Schedule ({self.server.settings.schedule_window}): {state_txt}")
        else:
            ff_ok = is_ffmpeg_available()
            self._sched_var.set("Night Schedule: Off" + ("" if ff_ok else "  |  ffmpeg missing"))

        self._update_inspector()
        self._root.after(300, self._refresh_ui)

    async def _quick_enqueue_clipboard(self, url: str) -> None:
        fname, out_path = self.server._safe_target_path(None, url)
        job = DownloadJob(
            id=uuid.uuid4().hex[:12],
            url=url,
            filename=fname or "pending",
            output_path=out_path,
            save_dir=str(self.server.download_dir),
            source="clipboard",
            status="queued",
        )
        self.server.jobs[job.id] = job
        self.server._save_queue()
        self.server._broadcast_snapshot()
        self.server._schedule_pending()

    def _start_tray_icon(self) -> None:
        import pystray
        from .tray import create_tray_icon_image

        def _on_open(*_args) -> None:
            self._request_show_window()

        def _on_new(*_args) -> None:
            if self._webview_win is not None:
                self._request_show_window()
                self.server.push_ui_event("open_add_modal", url="")
            else:
                self.enqueue_ui("add_url", "")

        def _on_change_dir(*_args) -> None:
            if self._webview_win is not None:
                chosen = self._on_daemon_browse_folder(str(self.server.download_dir))
                if chosen:
                    self.submit_async(self._set_default_dir_async(chosen))
                    self.server.push_ui_event("toast", message=f"Default folder: {chosen}", kind="ok")
            else:
                self.enqueue_ui("change_default", None)

        def _on_quit(*_args) -> None:
            self._quitting = True
            self._stop_flag.set()
            if self._webview_win is not None:
                with contextlib.suppress(Exception):
                    self._webview_win.destroy()
            else:
                self.enqueue_ui("quit", None)

        menu = pystray.Menu(
            pystray.MenuItem("Open SpeedForge", _on_open, default=True),
            pystray.MenuItem("New Download...", _on_new),
            pystray.MenuItem("Change Default Save Folder...", _on_change_dir),
            pystray.MenuItem(
                "Clipboard Link Monitor",
                self._toggle_clipboard,
                checked=lambda _item: self.clipboard_watch,
            ),
            pystray.MenuItem("Pause All Downloads", lambda *_: self._pause_all()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit SpeedForge", _on_quit),
        )
        self._icon = pystray.Icon("SpeedForge", create_tray_icon_image(), "SpeedForge", menu)
        self._icon.run_detached()

    def _toggle_clipboard(self, *_args) -> None:
        self.clipboard_watch = not self.clipboard_watch

    def _clipboard_watch_loop(self) -> None:
        from .tray import is_downloadable_clipboard_url

        while not self._stop_flag.is_set() and not self._clip_stop.is_set():
            if self.clipboard_watch:
                clip = _read_clipboard_text_win32()
                if clip and clip != self._last_clip and is_downloadable_clipboard_url(clip):
                    self._last_clip = clip
                    url = clip.strip()
                    if self.server.settings.ask_where_to_save:
                        self._request_show_window()
                        self.server.push_ui_event("open_add_modal", url=url)
                    else:
                        self.submit_async(self._quick_enqueue_clipboard(url))
            self._stop_flag.wait(0.8)

    def _run_webview(self) -> bool:
        if os.environ.get("SPEEDFORGE_FORCE_TK") == "1":
            return False
        try:
            import webview
        except ImportError:
            return False

        try:
            win = webview.create_window(
                APP_NAME,
                self.desktop_url(),
                width=1080,
                height=720,
                min_size=(820, 560),
                background_color=BG_CANVAS,
                hidden=self.start_minimized,
            )
            self._webview_win = win

            def _on_closing() -> bool:
                if (
                    self.server.settings.minimize_to_tray_on_close
                    and self._icon is not None
                    and not self._quitting
                ):
                    self._window_visible = False
                    with contextlib.suppress(Exception):
                        win.hide()
                    if not self._tray_hint_shown:
                        self._tray_hint_shown = True
                        with contextlib.suppress(Exception):
                            self._icon.notify(
                                "SpeedForge is still running in your system tray so browser downloads stay fast. Right-click the tray icon to quit.",
                                APP_NAME,
                            )
                    return False
                self._window_visible = False
                self._quitting = True
                self._stop_flag.set()
                with contextlib.suppress(Exception):
                    self._native_prompt_queue.put_nowait(None)
                return True

            win.events.closing += _on_closing

            def _apply_webview_titlebar() -> None:
                import time

                for delay in (0.0, 0.15, 0.45):
                    if delay:
                        time.sleep(delay)
                    if apply_titlebar_by_title(APP_NAME, pid=os.getpid()):
                        return

            def _on_shown() -> None:
                self._window_visible = True
                threading.Thread(target=_apply_webview_titlebar, daemon=True).start()

            def _on_minimized() -> None:
                self._window_visible = False

            def _on_restored() -> None:
                self._window_visible = True

            with contextlib.suppress(Exception):
                win.events.shown += _on_shown
            with contextlib.suppress(Exception):
                win.events.minimized += _on_minimized
            with contextlib.suppress(Exception):
                win.events.restored += _on_restored

            clip_thread = threading.Thread(target=self._clipboard_watch_loop, daemon=True)
            clip_thread.start()

            icon_path = Path(__file__).resolve().parent.parent / "packaging" / "speedforge.ico"
            start_kwargs: dict[str, object] = {}
            if sys.platform == "win32":
                start_kwargs["gui"] = "edgechromium"
                if icon_path.exists():
                    start_kwargs["icon"] = str(icon_path)
            try:
                webview.start(**start_kwargs)
            except TypeError:
                start_kwargs.pop("icon", None)
                webview.start(**start_kwargs)
            return True
        except Exception:
            self._clip_stop.set()
            self._webview_win = None
            return False

    def _run_tkinter(self) -> None:
        import tkinter as tk

        root = tk.Tk()
        self._build_main_window(root)
        if self.start_minimized:
            root.withdraw()
        root.after(250, self._refresh_ui)
        root.mainloop()

    def _auto_register_native_host(self) -> None:
        if os.environ.get("SPEEDFORGE_SKIP_AUTO_NATIVE_HOST") == "1":
            return
        with contextlib.suppress(Exception):
            from speedforge_bridge.native_host import ensure_native_host_registered

            custom_ids = list(getattr(self.server.settings, "custom_extension_ids", None) or [])
            ensure_native_host_registered(
                state_dir=self.server.state_dir,
                extension_ids=custom_ids or None,
                owner="full",
            )

    def run(self) -> None:
        daemon_thread = threading.Thread(target=self._run_daemon_thread, daemon=True)
        daemon_thread.start()
        if not self._server_ready.wait(timeout=5.0):
            raise DownloadError("Timed out waiting for local queue daemon to start.")
        if self._daemon_error is not None:
            raise DownloadError(f"Failed to start local queue daemon: {self._daemon_error}") from self._daemon_error

        threading.Thread(target=self._auto_register_native_host, daemon=True).start()

        if self.open_browser:
            import webbrowser

            webbrowser.open(self.dashboard_url())

        with contextlib.suppress(Exception):
            self._start_tray_icon()

        try:
            if not self._run_webview():
                self._clip_stop.set()
                self._run_tkinter()
        finally:
            self._quitting = True
            self._stop_flag.set()
            self._clip_stop.set()
            if self._icon is not None:
                with contextlib.suppress(Exception):
                    self._icon.stop()
            daemon_thread.join(timeout=5.0)
