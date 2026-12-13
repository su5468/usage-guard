"""프록시를 백그라운드로 켜고 끄기, 살아 있는지 확인하기."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import config, paths

# 시스템 프록시 설정(회사망 등)이 127.0.0.1 요청을 가로채지 않도록 프록시 없이 접속합니다.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _control(cfg: dict, action: str, method: str = "GET", timeout: float = 1.5) -> dict | None:
    url = f"{config.proxy_url(cfg)}/__usage_guard/{action}"
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def health(cfg: dict, timeout: float = 1.5) -> dict | None:
    data = _control(cfg, "health", timeout=timeout)
    return data if data and data.get("ok") else None


def pythonw_executable() -> str:
    """Windows에서는 콘솔 창이 뜨지 않는 pythonw.exe를 우선 사용합니다."""
    exe = Path(sys.executable)
    if os.name == "nt":
        candidate = exe.with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return str(exe)


def self_command(python: str | None = None) -> list[str]:
    """이 도구를 다시 실행하는 명령. 설치된 런처가 있으면 그것을 씁니다."""
    python = python or sys.executable
    launcher = paths.launcher_file()
    if launcher.exists():
        return [python, str(launcher)]
    return [python, "-m", "claude_usage_guard"]


def start_background(cfg: dict, wait_seconds: float = 6.0) -> tuple[bool, str]:
    info = health(cfg)
    if info:
        return True, f"이미 실행 중입니다 (pid {info.get('pid')})."

    cmd = self_command(pythonw_executable()) + ["run"]
    env = os.environ.copy()
    if cmd[1:3] == ["-m", "claude_usage_guard"]:
        pkg_parent = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = pkg_parent + os.pathsep + env.get("PYTHONPATH", "")

    kwargs: dict = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        close_fds=True, env=env, cwd=str(paths.guard_dir()) if paths.guard_dir().exists() else None)
    if os.name == "nt":
        detached = 0x00000008          # DETACHED_PROCESS
        new_group = 0x00000200         # CREATE_NEW_PROCESS_GROUP
        breakaway = 0x01000000         # CREATE_BREAKAWAY_FROM_JOB (터미널을 닫아도 같이 꺼지지 않게)
        try:
            subprocess.Popen(cmd, creationflags=detached | new_group | breakaway, **kwargs)
        except OSError:
            subprocess.Popen(cmd, creationflags=detached | new_group, **kwargs)
    else:
        subprocess.Popen(cmd, start_new_session=True, **kwargs)

    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        info = health(cfg, timeout=0.5)
        if info:
            return True, f"시작했습니다 (pid {info.get('pid')}, {config.proxy_url(cfg)})."
        time.sleep(0.2)
    return False, f"시작하지 못했습니다. 기록 파일을 확인하세요: {paths.log_file('proxy')}"


def stop(cfg: dict, wait_seconds: float = 5.0) -> tuple[bool, str]:
    if not health(cfg):
        _cleanup_stale_pid()
        return True, "실행 중이 아닙니다."
    _control(cfg, "shutdown", method="POST")
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if not health(cfg, timeout=0.5):
            return True, "종료했습니다."
        time.sleep(0.2)
    # 응답이 없으면 pid로 강제 종료합니다.
    pid = _read_pid()
    if pid:
        try:
            os.kill(pid, 15)
            return True, f"강제 종료했습니다 (pid {pid})."
        except OSError as exc:
            return False, f"종료하지 못했습니다: {exc}"
    return False, "종료하지 못했습니다."


def _read_pid() -> int | None:
    try:
        return int(paths.pid_file().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _cleanup_stale_pid() -> None:
    try:
        paths.pid_file().unlink()
    except OSError:
        pass
