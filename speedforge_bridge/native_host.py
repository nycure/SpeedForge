from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request

from speedforge_core.models import APP_VERSION
from speedforge_core.storage import save_meta_atomic

from .server import DEFAULT_SERVER_PORT, load_or_create_server_token

NATIVE_HOST_NAME = "com.dualdl.host"
DEFAULT_STATE_DIR = Path.home() / ".dual_dl"
DEFAULT_EDGE_EXTENSION_ID = "kleflgkjpejdnlpfolgieaendghjpncf"
DEFAULT_FIREFOX_EXTENSION_ID = "speedforge@nycure.github.io"


def read_native_message(stream=None) -> dict | None:
    """Read one length-prefixed Native Messaging JSON object from stdin."""
    in_stream = stream or sys.stdin.buffer
    raw_len = in_stream.read(4)
    if not raw_len or len(raw_len) < 4:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    if msg_len == 0 or msg_len > 16 * 1024 * 1024:
        return None
    payload = in_stream.read(msg_len)
    if len(payload) < msg_len:
        return None
    return json.loads(payload.decode("utf-8"))


def write_native_message(data: dict, stream=None) -> None:
    """Write one length-prefixed Native Messaging JSON object to stdout."""
    out_stream = stream or sys.stdout.buffer
    encoded = json.dumps(data).encode("utf-8")
    out_stream.write(struct.pack("<I", len(encoded)))
    out_stream.write(encoded)
    out_stream.flush()


def read_server_state(state_dir: Path = DEFAULT_STATE_DIR) -> dict | None:
    state_file = state_dir / "server_state.json"
    if not state_file.exists():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, TypeError):
        return None


def _check_daemon_health(port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=0.6) as resp:
            if resp.status == 200:
                body = json.loads(resp.read().decode("utf-8"))
                return bool(body.get("ok"))
    except (OSError, urllib.error.URLError, ValueError):
        pass
    return False


def _is_msix_packaged() -> bool:
    """Return True when running inside a Microsoft Store / MSIX package identity."""
    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            import ctypes

            APPMODEL_ERROR_NO_PACKAGE = 15700
            length = ctypes.c_uint32(0)
            rc = ctypes.windll.kernel32.GetCurrentPackageFullName(ctypes.byref(length), None)
            if rc != APPMODEL_ERROR_NO_PACKAGE:
                return True
    return "windowsapps" in str(Path(sys.executable)).lower()


def _resolve_msix_alias_path() -> Path | None:
    """Return %LOCALAPPDATA%\\Microsoft\\WindowsApps\\speedforge.exe if it exists."""
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app_data:
        return None
    alias = Path(local_app_data) / "Microsoft" / "WindowsApps" / "speedforge.exe"
    return alias if alias.exists() else None


def _resolve_frozen_cli_executable() -> Path:
    exe = Path(sys.executable)
    low = exe.name.lower()
    if low == "speedforgecompanion.exe":
        return exe
    if _is_msix_packaged():
        alias = _resolve_msix_alias_path()
        if alias is not None:
            return alias
    if low == "speedforgegui.exe":
        cli_sibling = exe.with_name("SpeedForge.exe")
        if cli_sibling.exists():
            return cli_sibling
    return exe


def _expected_native_target_cmd(script_path: Path | None = None) -> tuple[Path, str]:
    """Return (resolved_exe_or_entry, launcher_command_line) for the Native Messaging host."""
    if getattr(sys, "frozen", False):
        resolved_exe = _resolve_frozen_cli_executable()
        return resolved_exe, f'"{resolved_exe}" --native-host %*'
    entry = script_path or (Path(__file__).resolve().parent.parent / "dual_dl.py")
    if entry.exists():
        return entry, f'"{sys.executable}" "{entry}" --native-host %*'
    return Path(sys.executable), f'"{sys.executable}" -m speedforge_cli.main --native-host %*'


def _detect_companion_mode() -> str:
    exe_low = Path(sys.executable).name.lower()
    main_mod = sys.modules.get("__main__")
    main_file = str(getattr(main_mod, "__file__", "") or "").lower()
    if "speedforgecompanion" in exe_low or "speedforge_companion" in main_file:
        return "companion"
    return "full"


def _load_owners(state_dir: Path) -> dict[str, dict[str, str]]:
    owners_file = state_dir / "native_host_owners.json"
    if not owners_file.exists():
        return {}
    try:
        raw = json.loads(owners_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                str(k): v
                for k, v in raw.items()
                if isinstance(v, dict) and isinstance(v.get("target_cmd"), str)
            }
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return {}


def _spawn_windows_via_cim(cmd: list[str], cwd: str) -> bool:
    """Spawn a process via WMI/CIM (wmiprvse.exe) so it lives outside browser Job Objects."""
    CREATE_NO_WINDOW = 0x08000000
    cmd_line = subprocess.list2cmdline(cmd)
    ps_script = (
        "$si = New-CimInstance -ClassName Win32_ProcessStartup "
        "-Property @{ ShowWindow = [uint16]0 } -ClientOnly; "
        "$res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ "
        "CommandLine = $env:SF_DAEMON_CMD; "
        "CurrentDirectory = $env:SF_DAEMON_CWD; "
        "ProcessStartupInformation = $si }; "
        "if ($null -eq $res -or $res.ReturnValue -ne 0) { exit 1 }"
    )
    env = dict(os.environ)
    env["SF_DAEMON_CMD"] = cmd_line
    env["SF_DAEMON_CWD"] = cwd
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8.0,
            creationflags=CREATE_NO_WINDOW,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _spawn_windows_detached(cmd: list[str]) -> None:
    """Launch daemon outside browser Native Messaging Job Objects (Firefox & Chromium)."""
    CREATE_NO_WINDOW = 0x08000000
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    CREATE_BREAKAWAY_FROM_JOB = 0x01000000
    DETACHED_PROCESS = 0x00000008

    # Tier 1: Direct breakaway (fast, works when parent Job Object allows JOB_OBJECT_LIMIT_BREAKAWAY_OK)
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB,
        )
        return
    except OSError:
        pass

    # Tier 2: Out-of-job spawn via WMI/CIM when browser forbids CREATE_BREAKAWAY_FROM_JOB
    exe_parent = Path(cmd[0]).parent if cmd else Path.home()
    safe_cwd = str(exe_parent if exe_parent.is_dir() else Path.home())
    if _spawn_windows_via_cim(cmd, safe_cwd):
        return

    # Tier 3: Best-effort fallback if WMI/CIM is unavailable
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
    )


def _launch_detached_daemon(port: int, script_path: Path | None = None) -> None:
    if getattr(sys, "frozen", False):
        cmd = [str(_resolve_frozen_cli_executable()), "--server", "--port", str(port)]
    else:
        entry = script_path or (Path(__file__).resolve().parent.parent / "dual_dl.py")
        if entry.exists():
            cmd = [sys.executable, str(entry), "--server", "--port", str(port)]
        else:
            cmd = [sys.executable, "-m", "speedforge_cli.main", "--server", "--port", str(port)]

    if sys.platform == "win32":
        _spawn_windows_detached(cmd)
        return

    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )


def handle_native_command(
    msg: dict,
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    script_path: Path | None = None,
    spawn_if_needed: bool = True,
) -> dict:
    """Process one Native Messaging command and return a response dict."""
    cmd = str(msg.get("cmd") or "").lower()
    if cmd == "ping":
        return {"ok": True, "version": APP_VERSION}

    token = load_or_create_server_token(state_dir)
    state = read_server_state(state_dir) or {}
    port = int(msg.get("port") or state.get("port") or DEFAULT_SERVER_PORT)

    if cmd == "get_credentials":
        running = _check_daemon_health(port)
        return {
            "ok": True,
            "port": port,
            "token": token,
            "running": running,
            "mode": _detect_companion_mode(),
        }

    if cmd == "ensure_daemon":
        mode = _detect_companion_mode()
        if _check_daemon_health(port):
            return {"ok": True, "port": port, "token": token, "started": False, "mode": mode}
        if not spawn_if_needed:
            return {"ok": False, "error": "Daemon is not running"}
        _launch_detached_daemon(port, script_path=script_path)
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if _check_daemon_health(port):
                return {"ok": True, "port": port, "token": token, "started": True, "mode": mode}
            time.sleep(0.2)
        return {"ok": False, "error": "Timed out waiting for daemon startup", "port": port, "token": token}

    return {"ok": False, "error": f"Unknown command: {cmd!r}"}


def run_native_host_loop(state_dir: Path = DEFAULT_STATE_DIR) -> int:
    """Run the stdio Native Messaging loop for Chrome / Edge."""
    if sys.platform == "win32":
        import msvcrt

        with contextlib.suppress(OSError, ValueError):
            msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
            msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)

    while True:
        msg = read_native_message()
        if msg is None:
            return 0
        try:
            reply = handle_native_command(msg, state_dir=state_dir)
        except Exception as exc:
            reply = {"ok": False, "error": str(exc)}
        write_native_message(reply)


def build_native_host_manifests(
    launcher_path: Path,
    extension_ids: list[str] | None = None,
) -> tuple[dict, dict]:
    from speedforge_core.settings import normalize_chromium_extension_ids

    clean_ids = normalize_chromium_extension_ids(extension_ids, strict=False)
    origins = [f"chrome-extension://{eid}/" for eid in clean_ids]
    chrome_origins = list(origins) if origins else ["chrome-extension://REPLACE_WITH_YOUR_EXTENSION_ID/"]
    edge_default = f"chrome-extension://{DEFAULT_EDGE_EXTENSION_ID}/"
    edge_origins = list(origins) if origins else [edge_default]
    if edge_default not in edge_origins:
        edge_origins.append(edge_default)

    chrome_manifest = {
        "name": NATIVE_HOST_NAME,
        "description": "SpeedForge / DualDL Native Messaging Host",
        "path": str(launcher_path),
        "type": "stdio",
        "allowed_origins": chrome_origins,
    }
    edge_manifest = {
        "name": NATIVE_HOST_NAME,
        "description": "SpeedForge / DualDL Native Messaging Host",
        "path": str(launcher_path),
        "type": "stdio",
        "allowed_origins": edge_origins,
    }
    return chrome_manifest, edge_manifest


def build_firefox_native_host_manifest(
    launcher_path: Path,
    firefox_extension_ids: list[str] | None = None,
) -> dict:
    """Build Native Messaging manifest in Firefox's `allowed_extensions` schema."""
    allowed = [fid.strip() for fid in (firefox_extension_ids or []) if fid.strip()]
    if DEFAULT_FIREFOX_EXTENSION_ID not in allowed:
        allowed.append(DEFAULT_FIREFOX_EXTENSION_ID)
    return {
        "name": NATIVE_HOST_NAME,
        "description": "SpeedForge / DualDL Native Messaging Host",
        "path": str(launcher_path),
        "type": "stdio",
        "allowed_extensions": allowed,
    }


def install_native_host(
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    extension_ids: list[str] | None = None,
    firefox_extension_ids: list[str] | None = None,
    script_path: Path | None = None,
    register_windows_registry: bool = True,
    owner: str | None = None,
) -> dict[str, Path]:
    """Write Native Messaging launcher + JSON manifests and register HKCU keys on Windows."""
    state_dir.mkdir(parents=True, exist_ok=True)
    launcher_path = state_dir / "speedforge_native_host.bat"
    resolved_exe, target_cmd = _expected_native_target_cmd(script_path=script_path)
    launcher_path.write_text(f"@echo off\r\n{target_cmd}\r\n", encoding="utf-8", newline="")

    eff_owner = (owner or _detect_companion_mode()).strip().lower()
    owners = _load_owners(state_dir)
    owners[eff_owner] = {"target_cmd": target_cmd, "exe": str(resolved_exe)}
    save_meta_atomic(state_dir / "native_host_owners.json", owners)

    chrome_data, edge_data = build_native_host_manifests(launcher_path, extension_ids)
    firefox_data = build_firefox_native_host_manifest(launcher_path, firefox_extension_ids)
    chrome_json = state_dir / f"{NATIVE_HOST_NAME}.chrome.json"
    edge_json = state_dir / f"{NATIVE_HOST_NAME}.edge.json"
    firefox_json = state_dir / f"{NATIVE_HOST_NAME}.firefox.json"
    save_meta_atomic(chrome_json, chrome_data)
    save_meta_atomic(edge_json, edge_data)
    save_meta_atomic(firefox_json, firefox_data)

    if register_windows_registry and sys.platform == "win32":
        import winreg

        reg_targets = [
            (rf"Software\Google\Chrome\NativeMessagingHosts\{NATIVE_HOST_NAME}", chrome_json),
            (rf"Software\Microsoft\Edge\NativeMessagingHosts\{NATIVE_HOST_NAME}", edge_json),
            (rf"Software\Mozilla\NativeMessagingHosts\{NATIVE_HOST_NAME}", firefox_json),
        ]
        for subkey, manifest_file in reg_targets:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(manifest_file))

    return {
        "launcher": launcher_path,
        "chrome_manifest": chrome_json,
        "edge_manifest": edge_json,
        "firefox_manifest": firefox_json,
    }


def ensure_native_host_registered(
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    extension_ids: list[str] | None = None,
    firefox_extension_ids: list[str] | None = None,
    script_path: Path | None = None,
    register_windows_registry: bool = True,
    owner: str | None = "full",
) -> bool:
    """Idempotently register the Native Messaging host when missing or stale.

    Returns True if files/registry were written or updated, False if already current.
    """
    launcher_path = state_dir / "speedforge_native_host.bat"
    chrome_json = state_dir / f"{NATIVE_HOST_NAME}.chrome.json"
    edge_json = state_dir / f"{NATIVE_HOST_NAME}.edge.json"
    firefox_json = state_dir / f"{NATIVE_HOST_NAME}.firefox.json"

    up_to_date = all(p.is_file() for p in (launcher_path, chrome_json, edge_json, firefox_json))
    if up_to_date:
        _, expected_cmd = _expected_native_target_cmd(script_path=script_path)
        expected_bat = f"@echo off\r\n{expected_cmd}\r\n"
        try:
            current_bat = launcher_path.read_text(encoding="utf-8")
            if current_bat.replace("\r\n", "\n") != expected_bat.replace("\r\n", "\n"):
                up_to_date = False
        except OSError:
            up_to_date = False

    if up_to_date:
        expected_chrome, expected_edge = build_native_host_manifests(launcher_path, extension_ids)
        expected_firefox = build_firefox_native_host_manifest(launcher_path, firefox_extension_ids)
        for path, expected in (
            (chrome_json, expected_chrome),
            (edge_json, expected_edge),
            (firefox_json, expected_firefox),
        ):
            try:
                if json.loads(path.read_text(encoding="utf-8")) != expected:
                    up_to_date = False
                    break
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                up_to_date = False
                break

    if up_to_date and register_windows_registry and sys.platform == "win32":
        import winreg

        reg_targets = [
            (rf"Software\Google\Chrome\NativeMessagingHosts\{NATIVE_HOST_NAME}", chrome_json),
            (rf"Software\Microsoft\Edge\NativeMessagingHosts\{NATIVE_HOST_NAME}", edge_json),
            (rf"Software\Mozilla\NativeMessagingHosts\{NATIVE_HOST_NAME}", firefox_json),
        ]
        for subkey, manifest_file in reg_targets:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
                    val, _ = winreg.QueryValueEx(key, "")
                if str(val) != str(manifest_file):
                    up_to_date = False
                    break
            except OSError:
                up_to_date = False
                break

    if up_to_date:
        return False

    install_native_host(
        state_dir=state_dir,
        extension_ids=extension_ids,
        firefox_extension_ids=firefox_extension_ids,
        script_path=script_path,
        register_windows_registry=register_windows_registry,
        owner=owner,
    )
    return True


def uninstall_native_host(
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    unregister_windows_registry: bool = True,
    owner: str | None = None,
) -> None:
    owners_file = state_dir / "native_host_owners.json"
    if owner is not None:
        owners = _load_owners(state_dir)
        owners.pop(owner.strip().lower(), None)
        surviving = next(
            (
                info
                for info in owners.values()
                if info.get("target_cmd") and info.get("exe") and Path(info["exe"]).exists()
            ),
            None,
        )
        if surviving is not None:
            save_meta_atomic(owners_file, owners)
            launcher_path = state_dir / "speedforge_native_host.bat"
            launcher_path.write_text(f"@echo off\r\n{surviving['target_cmd']}\r\n", encoding="utf-8", newline="")
            return

    if unregister_windows_registry and sys.platform == "win32":
        import winreg

        for subkey in (
            rf"Software\Google\Chrome\NativeMessagingHosts\{NATIVE_HOST_NAME}",
            rf"Software\Microsoft\Edge\NativeMessagingHosts\{NATIVE_HOST_NAME}",
            rf"Software\Mozilla\NativeMessagingHosts\{NATIVE_HOST_NAME}",
        ):
            with contextlib.suppress(FileNotFoundError, OSError):
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)

    for fname in (
        "speedforge_native_host.bat",
        f"{NATIVE_HOST_NAME}.chrome.json",
        f"{NATIVE_HOST_NAME}.edge.json",
        f"{NATIVE_HOST_NAME}.firefox.json",
        "native_host_owners.json",
    ):
        with contextlib.suppress(OSError):
            (state_dir / fname).unlink(missing_ok=True)
