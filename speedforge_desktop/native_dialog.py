"""Standalone topmost native Windows Save-As dialog (no WebView2 window required)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_OFN_OVERWRITEPROMPT = 0x00000002
_OFN_HIDEREADONLY = 0x00000004
_OFN_NOCHANGEDIR = 0x00000008
_OFN_PATHMUSTEXIST = 0x00000800
_OFN_EXPLORER = 0x00080000


def _prompt_win32_save_as(
    initial_dir: str | None,
    default_filename: str,
    title: str,
) -> tuple[str, str] | None:
    import ctypes
    from ctypes import wintypes

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", wintypes.DWORD),
            ("hwndOwner", wintypes.HWND),
            ("hInstance", wintypes.HINSTANCE),
            ("lpstrFilter", wintypes.LPCWSTR),
            ("lpstrCustomFilter", wintypes.LPWSTR),
            ("nMaxCustFilter", wintypes.DWORD),
            ("nFilterIndex", wintypes.DWORD),
            ("lpstrFile", wintypes.LPWSTR),
            ("nMaxFile", wintypes.DWORD),
            ("lpstrFileTitle", wintypes.LPWSTR),
            ("nMaxFileTitle", wintypes.DWORD),
            ("lpstrInitialDir", wintypes.LPCWSTR),
            ("lpstrTitle", wintypes.LPCWSTR),
            ("Flags", wintypes.DWORD),
            ("nFileOffset", wintypes.WORD),
            ("nFileExtension", wintypes.WORD),
            ("lpstrDefExt", wintypes.LPCWSTR),
            ("lCustData", wintypes.LPARAM),
            ("lpfnHook", ctypes.c_void_p),
            ("lpTemplateName", wintypes.LPCWSTR),
            ("pvReserved", ctypes.c_void_p),
            ("dwReserved", wintypes.DWORD),
            ("FlagsEx", wintypes.DWORD),
        ]

    buf_len = 32768
    file_buf = ctypes.create_unicode_buffer(default_filename or "download", buf_len)

    valid_dir = None
    if initial_dir:
        cand = Path(initial_dir).expanduser()
        if cand.exists() and cand.is_dir():
            valid_dir = str(cand)

    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    ofn.hwndOwner = None
    ofn.lpstrFilter = "All Files (*.*)\0*.*\0\0"
    ofn.nFilterIndex = 1
    ofn.lpstrFile = ctypes.cast(file_buf, wintypes.LPWSTR)
    ofn.nMaxFile = buf_len
    ofn.lpstrInitialDir = valid_dir
    ofn.lpstrTitle = title
    ofn.Flags = (
        _OFN_EXPLORER
        | _OFN_OVERWRITEPROMPT
        | _OFN_PATHMUSTEXIST
        | _OFN_NOCHANGEDIR
        | _OFN_HIDEREADONLY
    )

    comdlg32 = ctypes.WinDLL("comdlg32", use_last_error=True)
    ok = comdlg32.GetSaveFileNameW(ctypes.byref(ofn))
    if not ok:
        return None

    chosen = Path(file_buf.value)
    return str(chosen.parent), chosen.name


def _prompt_tkinter_save_as(
    initial_dir: str | None,
    default_filename: str,
    title: str,
) -> tuple[str, str] | None:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        valid_dir = None
        if initial_dir:
            cand = Path(initial_dir).expanduser()
            if cand.exists() and cand.is_dir():
                valid_dir = str(cand)
        chosen = filedialog.asksaveasfilename(
            parent=root,
            title=title,
            initialdir=valid_dir or str(Path.home() / "Downloads"),
            initialfile=default_filename or "download",
            confirmoverwrite=True,
        )
        if not chosen:
            return None
        path = Path(chosen)
        return str(path.parent), path.name
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def prompt_save_path_native(
    initial_dir: str | None,
    default_filename: str,
    title: str = "Save Download — SpeedForge",
) -> tuple[str, str] | None:
    """Open a standalone native Save-As dialog without showing the main app window.

    Returns ``(save_dir, filename)`` if the user clicks Save, or ``None`` on Cancel.
    """
    if os.environ.get("SPEEDFORGE_HEADLESS") == "1":
        return None
    if sys.platform == "win32":
        try:
            return _prompt_win32_save_as(initial_dir, default_filename, title)
        except Exception:
            pass
    try:
        return _prompt_tkinter_save_as(initial_dir, default_filename, title)
    except Exception:
        return None
