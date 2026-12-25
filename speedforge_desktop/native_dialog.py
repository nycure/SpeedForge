"""Desktop native Save-As dialog wrapper with Tkinter fallback for non-Windows."""

from __future__ import annotations

import os
from pathlib import Path

from speedforge_core.native_dialog import prompt_save_path_native as _win32_prompt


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
    if os.environ.get("SPEEDFORGE_HEADLESS") == "1":
        return None
    res = _win32_prompt(initial_dir, default_filename, title)
    if res is not None:
        return res
    import sys

    if sys.platform != "win32":
        try:
            return _prompt_tkinter_save_as(initial_dir, default_filename, title)
        except Exception:
            return None
    return None
