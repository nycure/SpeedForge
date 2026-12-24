from __future__ import annotations

import subprocess
from types import SimpleNamespace

import speedforge_bridge.native_host as nh


def test_spawn_windows_detached_uses_breakaway_first(monkeypatch):
    calls: list[dict] = []

    def fake_popen(cmd, **kwargs):
        calls.append({"cmd": cmd, "kwargs": kwargs})
        return SimpleNamespace(pid=1234)

    monkeypatch.setattr(nh.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(nh, "_spawn_windows_via_cim", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("CIM should not run")))

    nh._spawn_windows_detached(["C:\\App\\SpeedForgeCompanion.exe", "--server", "--port", "9742"])
    assert len(calls) == 1
    flags = calls[0]["kwargs"]["creationflags"]
    assert flags & 0x01000000  # CREATE_BREAKAWAY_FROM_JOB
    assert flags & 0x08000000  # CREATE_NO_WINDOW
    assert flags & 0x00000200  # CREATE_NEW_PROCESS_GROUP
    assert calls[0]["kwargs"]["close_fds"] is True


def test_spawn_windows_detached_falls_back_to_cim_on_access_denied(monkeypatch):
    cim_calls: list[tuple[list[str], str]] = []

    def fake_popen(cmd, **kwargs):
        raise PermissionError("WinError 5: Access is denied")

    def fake_cim(cmd, cwd):
        cim_calls.append((cmd, cwd))
        return True

    monkeypatch.setattr(nh.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(nh, "_spawn_windows_via_cim", fake_cim)

    cmd = ["C:\\App\\SpeedForgeCompanion.exe", "--server", "--port", "9742"]
    nh._spawn_windows_detached(cmd)
    assert len(cim_calls) == 1
    assert cim_calls[0][0] == cmd


def test_spawn_windows_detached_falls_back_to_detached_process_if_cim_fails(monkeypatch):
    popen_flags: list[int] = []

    def fake_popen(cmd, **kwargs):
        flags = kwargs["creationflags"]
        popen_flags.append(flags)
        if flags & 0x01000000:
            raise PermissionError("breakaway forbidden")
        return SimpleNamespace(pid=4321)

    monkeypatch.setattr(nh.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(nh, "_spawn_windows_via_cim", lambda *a, **kw: False)

    nh._spawn_windows_detached(["C:\\App\\SpeedForgeCompanion.exe", "--server", "--port", "9742"])
    assert len(popen_flags) == 2
    assert popen_flags[0] & 0x01000000  # CREATE_BREAKAWAY_FROM_JOB
    assert popen_flags[1] & 0x00000008  # DETACHED_PROCESS
    assert popen_flags[1] & 0x00000200  # CREATE_NEW_PROCESS_GROUP


def test_spawn_windows_via_cim_uses_env_vars(monkeypatch):
    seen: dict = {}

    def fake_run(args, **kwargs):
        seen["args"] = args
        seen["env"] = kwargs["env"]
        seen["timeout"] = kwargs["timeout"]
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(nh.subprocess, "run", fake_run)
    ok = nh._spawn_windows_via_cim(
        ["C:\\My App\\SpeedForgeCompanion.exe", "--server", "--port", "9742"],
        "C:\\My App",
    )
    assert ok is True
    assert "$env:SF_DAEMON_CMD" in seen["args"][-1]
    assert "$env:SF_DAEMON_CWD" in seen["args"][-1]
    assert "C:\\My App\\SpeedForgeCompanion.exe" in seen["env"]["SF_DAEMON_CMD"]
    assert seen["env"]["SF_DAEMON_CWD"] == "C:\\My App"
    assert seen["args"][0] == "powershell"
    assert isinstance(subprocess.list2cmdline(["a"]), str)
