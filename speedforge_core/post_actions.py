from __future__ import annotations

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile

from .models import DownloadError


MAX_ARCHIVE_MEMBERS = 10_000
MAX_ARCHIVE_TOTAL_BYTES = 20 * 1024 * 1024 * 1024  # 20 GiB
MAX_ARCHIVE_COMPRESSION_RATIO = 100.0
_RATIO_CHECK_MIN_BYTES = 1024 * 1024  # 1 MiB


def _is_within_directory(base: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def is_supported_archive(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith((".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz"))


def safe_extract_archive(archive_path: Path, dest_dir: Path | None = None) -> Path:
    """Safely extract .zip or .tar.* archives while blocking Zip-Slip path traversal."""
    if not archive_path.exists():
        raise DownloadError(f"Archive not found: {archive_path}")
    target_dir = dest_dir if dest_dir is not None else archive_path.parent / archive_path.stem
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_root = target_dir.resolve()
    name = archive_path.name.lower()

    if name.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ARCHIVE_MEMBERS:
                raise DownloadError(
                    f"Blocked archive with too many entries ({len(infos)} > {MAX_ARCHIVE_MEMBERS})"
                )
            total_uncompressed = 0
            for member in infos:
                member_path = (resolved_root / member.filename).resolve()
                if not _is_within_directory(resolved_root, member_path):
                    raise DownloadError(
                        f"Blocked unsafe archive member path (Zip-Slip): {member.filename}"
                    )
                total_uncompressed += max(0, int(member.file_size))
                if total_uncompressed > MAX_ARCHIVE_TOTAL_BYTES:
                    raise DownloadError(
                        "Blocked archive exceeding maximum uncompressed size limit"
                    )
                if member.file_size >= _RATIO_CHECK_MIN_BYTES and member.compress_size > 0:
                    ratio = member.file_size / member.compress_size
                    if ratio > MAX_ARCHIVE_COMPRESSION_RATIO:
                        raise DownloadError(
                            f"Blocked suspicious archive compression ratio ({ratio:.0f}x): {member.filename}"
                        )
            zf.extractall(resolved_root)
        return target_dir

    if any(name.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        with tarfile.open(archive_path, "r:*") as tf:
            members = tf.getmembers()
            if len(members) > MAX_ARCHIVE_MEMBERS:
                raise DownloadError(
                    f"Blocked archive with too many entries ({len(members)} > {MAX_ARCHIVE_MEMBERS})"
                )
            total_uncompressed = 0
            has_data_filter = hasattr(tarfile, "data_filter")
            # Track simulated symlink mappings so multi-step symlink chains cannot escape on Python <3.12
            symlink_map: dict[str, Path] = {}
            for member in members:
                total_uncompressed += max(0, int(member.size))
                if total_uncompressed > MAX_ARCHIVE_TOTAL_BYTES:
                    raise DownloadError(
                        "Blocked archive exceeding maximum uncompressed size limit"
                    )
                parts = Path(member.name).parts
                cur = resolved_root
                for part in parts:
                    cur = cur / part
                    key = os.path.normcase(os.path.normpath(str(cur)))
                    if key in symlink_map:
                        cur = symlink_map[key]
                member_path = cur.resolve()
                if not _is_within_directory(resolved_root, member_path):
                    raise DownloadError(
                        f"Blocked unsafe tar member path (traversal): {member.name}"
                    )
                if member.issym():
                    if not has_data_filter:
                        raise DownloadError(
                            f"Blocked tar symlink on Python without data_filter: {member.name}"
                        )
                    link_target = (member_path.parent / member.linkname).resolve()
                    if not _is_within_directory(resolved_root, link_target):
                        raise DownloadError(
                            f"Blocked unsafe tar symlink target: {member.name} -> {member.linkname}"
                        )
                    symlink_map[os.path.normcase(os.path.normpath(str(member_path)))] = link_target
                elif member.islnk():
                    if not has_data_filter:
                        raise DownloadError(
                            f"Blocked tar hardlink on Python without data_filter: {member.name}"
                        )
                    # Hardlink targets in tarfile are relative to the extraction root, NOT member_path.parent
                    if Path(member.linkname).is_absolute():
                        raise DownloadError(
                            f"Blocked unsafe tar hardlink target: {member.name} -> {member.linkname}"
                        )
                    hl_cur = resolved_root
                    for part in Path(member.linkname).parts:
                        hl_cur = hl_cur / part
                        hl_key = os.path.normcase(os.path.normpath(str(hl_cur)))
                        if hl_key in symlink_map:
                            hl_cur = symlink_map[hl_key]
                    link_target = hl_cur.resolve()
                    if not _is_within_directory(resolved_root, link_target):
                        raise DownloadError(
                            f"Blocked unsafe tar hardlink target: {member.name} -> {member.linkname}"
                        )
                elif member.isdev() or member.isfifo():
                    raise DownloadError(
                        f"Blocked unsafe tar special file: {member.name}"
                    )
            if has_data_filter:
                tf.extractall(resolved_root, filter="data")
            else:
                tf.extractall(resolved_root)
        return target_dir

    raise DownloadError(f"Unsupported archive format: {archive_path.name}")


def send_windows_notification(title: str, message: str) -> bool:
    """Best-effort native Windows desktop notification without external dependencies."""
    if sys.platform != "win32":
        return False
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Information; "
        "$n.BalloonTipTitle = $env:SF_NOTIFY_TITLE; "
        "$n.BalloonTipText = $env:SF_NOTIFY_MSG; "
        "$n.Visible = $true; "
        "$n.ShowBalloonTip(5000); "
        "Start-Sleep -Milliseconds 300; "
        "$n.Dispose()"
    )
    env = dict(os.environ)
    env["SF_NOTIFY_TITLE"] = str(title or "")
    env["SF_NOTIFY_MSG"] = str(message or "")
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        return False


def execute_power_action(
    action: str | None,
    *,
    delay_sec: int = 60,
    dry_run: bool = False,
) -> list[str] | None:
    """Execute or simulate Windows sleep / shutdown after download completion."""
    if not action or action == "none":
        return None
    act = action.lower()
    if act == "sleep":
        cmd = ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"]
    elif act == "shutdown":
        cmd = ["shutdown", "/s", "/t", str(max(0, delay_sec))]
    else:
        raise DownloadError(f"Unsupported power action {action!r}; expected 'sleep' or 'shutdown'")

    if dry_run:
        return cmd

    if sys.platform == "win32":
        subprocess.run(cmd, check=False)
    return cmd


def run_post_actions(
    final_path: Path,
    *,
    extract: bool = False,
    extract_dir: Path | None = None,
    notify: bool = False,
    power_action: str | None = None,
    dry_run_power: bool = False,
) -> dict[str, object]:
    """Run archive extraction, toast notification, and power actions safely."""
    summary: dict[str, object] = {}
    if extract and is_supported_archive(final_path):
        out_dir = safe_extract_archive(final_path, dest_dir=extract_dir)
        summary["extracted_to"] = out_dir
    if notify:
        summary["notified"] = send_windows_notification(
            "SpeedForge Download Complete", f"Saved: {final_path.name}"
        )
    if power_action and power_action != "none":
        summary["power_cmd"] = execute_power_action(power_action, dry_run=dry_run_power)
    return summary


_WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_WIN_RUN_NAME = "SpeedForge"


def is_ffmpeg_available() -> bool:
    """Return True if ffmpeg executable is discoverable on PATH."""
    return shutil.which("ffmpeg") is not None


def get_ffmpeg_install_command() -> str:
    return "winget install Gyan.FFmpeg"


def get_windows_autostart_command(exe_path: Path | None = None) -> str:
    """Build Windows startup command launching SpeedForge minimized in tray."""
    if exe_path is not None:
        return f'"{exe_path}" --minimized'
    if getattr(sys, "frozen", False):
        cur = Path(sys.executable)
        gui_sib = cur.with_name("SpeedForgeGUI.exe")
        if gui_sib.exists():
            return f'"{gui_sib}" --minimized'
        if cur.name.lower() in ("speedforgegui.exe", "speedforgecompanion.exe"):
            flag = "--server" if cur.name.lower() == "speedforgecompanion.exe" else "--minimized"
            return f'"{cur}" {flag}'
        return f'"{cur}" --tray'
    root_gui = Path(__file__).resolve().parent.parent / "speedforge_gui.py"
    if root_gui.exists():
        return f'"{sys.executable}" "{root_gui}" --minimized'
    gui_cmd = shutil.which("speedforge-gui")
    if gui_cmd:
        return f'"{gui_cmd}" --minimized'
    return f'"{sys.executable}" -m speedforge_cli.main --tray --minimized'


def get_windows_autostart(*, reg_module=None) -> bool:
    """Check whether SpeedForge startup Run registry entry exists on Windows."""
    if sys.platform != "win32" and reg_module is None:
        return False
    if reg_module is None:
        import winreg

        reg_module = winreg
    try:
        with reg_module.OpenKey(reg_module.HKEY_CURRENT_USER, _WIN_RUN_KEY, 0, reg_module.KEY_READ) as key:
            val, _ = reg_module.QueryValueEx(key, _WIN_RUN_NAME)
            return bool(str(val or "").strip())
    except OSError:
        return False


def set_windows_autostart(
    enabled: bool,
    *,
    command: str | None = None,
    reg_module=None,
) -> bool:
    """Enable or remove SpeedForge auto-start entry in HKCU\\...\\Run."""
    if sys.platform != "win32" and reg_module is None:
        return False
    if reg_module is None:
        import winreg

        reg_module = winreg
    try:
        if enabled:
            cmd = command or get_windows_autostart_command()
            with reg_module.CreateKey(reg_module.HKEY_CURRENT_USER, _WIN_RUN_KEY) as key:
                reg_module.SetValueEx(key, _WIN_RUN_NAME, 0, reg_module.REG_SZ, cmd)
            return True
        with reg_module.OpenKey(
            reg_module.HKEY_CURRENT_USER,
            _WIN_RUN_KEY,
            0,
            reg_module.KEY_SET_VALUE,
        ) as key:
            try:
                reg_module.DeleteValue(key, _WIN_RUN_NAME)
            except FileNotFoundError:
                pass
        return False
    except OSError as exc:
        raise DownloadError(f"Failed to update Windows startup setting: {exc}") from exc
