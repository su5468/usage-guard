"""프록시를 백그라운드로 켜고 끄기, 살아 있는지 확인하기."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import config, paths
from .fsutil import code_fingerprint

# 시스템 프록시 설정(회사망 등)이 127.0.0.1 요청을 가로채지 않도록 프록시 없이 접속합니다.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _control(cfg: dict, action: str, method: str = "GET", timeout: float = 1.5) -> dict | None:
    url = f"{config.proxy_url(cfg)}/__usage_guard/{action}"
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None,
                                 headers={"X-Usage-Guard": "1"})
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def health(cfg: dict, timeout: float = 1.5) -> dict | None:
    data = _control(cfg, "health", timeout=timeout)
    return data if data and data.get("ok") else None


def stable_python() -> str:
    """훅과 자동 시작에 적어 둘, 오래 유지되는 Python 경로.

    - 가상환경(uv run의 임시 환경 포함)은 지워질 수 있으므로 그 바탕이 된 Python을 씁니다.
    - uv는 cpython-3.13.4-... 처럼 패치 버전별 폴더를 쓰고, 최신 uv는 cpython-3.13-... 링크도 만듭니다.
      링크가 있으면 링크를 써서 패치 업그레이드 뒤에도 경로가 유지되게 합니다.
    """
    exe = Path(sys.executable)
    if sys.prefix != sys.base_prefix:
        base = Path(getattr(sys, "_base_executable", None) or sys.executable)
        exe = base if base.exists() else exe
    for folder in exe.parents:
        match = re.match(r"(cpython-\d+\.\d+)\.\d+(-.+)$", folder.name)
        if match:
            linked = folder.with_name(match.group(1) + match.group(2)) / exe.relative_to(folder)
            return str(linked if linked.exists() else exe)
    return str(exe)


def find_uv() -> str | None:
    """훅에 적어 둘 uv 경로. 없으면 None.

    Homebrew의 uv는 실제 경로가 버전마다 바뀌므로, 바뀌지 않는 PATH의 링크를 먼저 씁니다.
    가상환경에 설치된 uv는 지워질 수 있어 쓰지 않습니다.
    """
    for found in (shutil.which("uv"), os.environ.get("UV")):
        if not found:
            continue
        exe = Path(os.path.abspath(found))
        if exe.is_file() and not (exe.parent.parent / "pyvenv.cfg").exists():
            return str(exe)
    return None


TERMINAL = "PowerShell" if os.name == "nt" else "터미널"


def user_command(args: str) -> str:
    """사용자가 터미널에 그대로 붙여 넣을 수 있는 명령 (python이 PATH에 없어도 동작)."""
    if os.name == "nt":
        return f'& "{stable_python()}" "{paths.launcher_file()}" {args}'
    return f"{shlex.quote(stable_python())} {shlex.quote(str(paths.launcher_file()))} {args}"


def pythonw_executable() -> str:
    """Windows에서는 콘솔 창이 뜨지 않는 pythonw.exe를 우선 사용합니다."""
    exe = Path(stable_python())
    if os.name == "nt":
        candidate = exe.with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return str(exe)


def self_command(python: str | None = None) -> list[str]:
    """이 도구를 다시 실행하는 명령. 설치된 런처가 있으면 그것을 씁니다."""
    python = python or stable_python()
    launcher = paths.launcher_file()
    if launcher.exists():
        return [python, str(launcher)]
    return [python, "-m", "claude_usage_guard"]


def _is_current(info: dict, cfg: dict) -> bool:
    """실행 중인 프록시가 지금 코드와 설정 그대로인지."""
    return (info.get("fingerprint") == code_fingerprint()
            and info.get("upstream") == cfg["upstream"]
            and info.get("upstream_timeout") == float(cfg.get("upstream_timeout_seconds", 600)))


def _wait_port_free(cfg: dict, wait_seconds: float = 5.0) -> None:
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        with socket.socket() as s:
            if os.name != "nt":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((cfg["host"], cfg["port"]))
                return
            except OSError:
                time.sleep(0.1)


def spawn(cmd: list[str]) -> None:
    """이 프로세스가 끝나도 계속 도는 백그라운드 프로세스를 띄웁니다."""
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


def start_background(cfg: dict, wait_seconds: float = 6.0) -> tuple[bool, str]:
    info = health(cfg)
    restarted = False
    if info:
        if _is_current(info, cfg):
            return True, f"이미 실행 중입니다 (pid {info.get('pid')})."
        ok, text = stop(cfg)
        if not ok:
            return False, f"예전 프록시를 끄지 못했습니다: {text}"
        _wait_port_free(cfg)
        restarted = True

    spawn(self_command(pythonw_executable()) + ["run"])

    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        info = health(cfg, timeout=0.5)
        if info:
            verb = "새 코드와 설정으로 다시 시작했습니다" if restarted else "시작했습니다"
            return True, f"{verb} (pid {info.get('pid')}, {config.proxy_url(cfg)})."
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
