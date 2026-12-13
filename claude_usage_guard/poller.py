"""프록시 없이 사용량 조회하기.

Claude 실행 파일을 잠깐 띄워 get_usage 요청만 보내고 끝냅니다. 메시지를 보내지 않으므로
요금제 사용량을 쓰지 않습니다. 로그인 정보는 Claude가 직접 다루고, 이 도구는 읽지 않습니다.
get_usage는 공식 문서에 없는 기능이라 바뀔 수 있습니다 (계속 실패하면 route.py가 프록시로 전환).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from . import paths, usage

CHILD_FLAG = "CLAUDE_USAGE_GUARD_CHILD"  # 조회용 Claude가 이 도구의 훅을 다시 부르지 않게 합니다.
# 부모 세션의 정보가 조회용 Claude에 섞이지 않도록 뺍니다.
DROP_ENV = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
            "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN")


class PollError(Exception):
    """조회 실패. permanent면 프록시로 바꿔도 소용없는 경우(구독 로그인이 아님)입니다."""

    def __init__(self, message: str, permanent: bool = False):
        super().__init__(message)
        self.permanent = permanent


def _version_key(path: Path):
    match = re.search(r"claude-code-(\d+)\.(\d+)\.(\d+)", str(path))
    return tuple(int(x) for x in match.groups()) if match else (0, 0, 0)


def find_claude(cfg: dict) -> str | None:
    """Claude 실행 파일. 설정 > 지금 세션이 쓰는 것 > PATH > VS Code 확장에 든 것 순서."""
    home = Path.home()
    name = "claude.exe" if os.name == "nt" else "claude"
    # npm으로 설치한 Claude에서는 이 값이 claude가 아니라 node일 수 있습니다.
    current = os.environ.get("CLAUDE_CODE_EXECPATH")
    if current and not Path(current).name.lower().startswith("claude"):
        current = None
    candidates = [os.environ.get("CLAUDE_USAGE_GUARD_CLAUDE"), cfg.get("claude_path"),
                  current, shutil.which("claude"),
                  str(home / ".local" / "bin" / name), str(home / ".claude" / "local" / name)]
    if os.name != "nt":
        # 앱에서 실행된 세션은 PATH가 짧을 수 있습니다.
        candidates += ["/opt/homebrew/bin/claude", "/usr/local/bin/claude"]
    for root in (".vscode", ".vscode-insiders", ".vscode-server", ".cursor", ".cursor-server", ".windsurf"):
        found = (home / root / "extensions").glob(f"anthropic.claude-code-*/resources/native-binary/{name}")
        candidates += [str(p) for p in sorted(found, key=_version_key, reverse=True)]
    return next((c for c in candidates if c and Path(c).is_file()), None)


def _kill(proc: subprocess.Popen) -> None:
    """자식까지 끝냅니다. npm의 claude.cmd는 실제 프로그램을 자식으로 띄우므로 그것만 끄면 남습니다."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    if proc.poll() is None:
        proc.kill()


def query(cfg: dict, timeout: float) -> dict:
    """get_usage 응답을 그대로 돌려줍니다. 실패하면 PollError."""
    exe = find_claude(cfg)
    if not exe:
        raise PollError("Claude 실행 파일을 찾지 못했습니다. config.json의 claude_path에 경로를 적어 주세요.")
    cmd = ([sys.executable] if exe.endswith(".py") else []) + [
        exe, "-p", "--output-format", "stream-json", "--verbose", "--input-format", "stream-json",
        "--no-session-persistence", "--setting-sources", "", "--strict-mcp-config"]
    env = {k: v for k, v in os.environ.items() if k not in DROP_ENV}
    env[CHILD_FLAG] = "1"
    paths.guard_dir().mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                cwd=str(paths.guard_dir()), env=env, start_new_session=os.name != "nt",
                                creationflags=0x08000000 if os.name == "nt" else 0)  # CREATE_NO_WINDOW
    except OSError as exc:
        raise PollError(f"Claude를 실행하지 못했습니다: {exc}")

    timed_out = threading.Event()

    def give_up() -> None:
        timed_out.set()
        _kill(proc)

    timer = threading.Timer(timeout, give_up)
    timer.daemon = True
    timer.start()
    try:
        for request_id, subtype in (("init", "initialize"), ("usage", "get_usage")):
            line = {"type": "control_request", "request_id": request_id, "request": {"subtype": subtype}}
            proc.stdin.write((json.dumps(line) + "\n").encode("utf-8"))
        proc.stdin.flush()
        for raw in proc.stdout:
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(message, dict) or message.get("type") != "control_response":
                continue
            response = message.get("response") or {}
            if response.get("request_id") != "usage":
                continue
            if response.get("subtype") != "success" or not isinstance(response.get("response"), dict):
                raise PollError(f"get_usage 요청이 거절됐습니다: {str(response.get('error'))[:200]}")
            return response["response"]
    except OSError as exc:
        raise PollError(f"조회 중 연결이 끊겼습니다: {exc}")
    finally:
        timer.cancel()
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(2)
        except subprocess.TimeoutExpired:
            _kill(proc)
            proc.wait()
        proc.stdout.close()
    raise PollError(f"{timeout:.0f}초 안에 응답이 없었습니다." if timed_out.is_set() else "응답 없이 종료됐습니다.")


def _epoch(value) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def to_snapshot(response: dict) -> dict:
    if response.get("rate_limits_available") is False:
        raise PollError("이 로그인에는 요금제 사용량 정보가 없습니다 (API 키 로그인 등).", permanent=True)
    limits = response.get("rate_limits")
    if not isinstance(limits, dict):
        raise PollError("응답에 사용량이 없습니다.")
    windows = {}
    for key, _ in usage.WINDOWS:
        window = limits.get(key)
        if not isinstance(window, dict):
            continue
        percent = usage._float(window.get("utilization_precise"))
        if percent is None:
            percent = usage._float(window.get("utilization"))
        if percent is not None:
            windows[key] = {"used_percentage": round(percent, 1), "resets_at": _epoch(window.get("resets_at")),
                            "status": None}
    if not windows:
        raise PollError("응답 형식이 예상과 다릅니다 (five_hour/seven_day 없음).")
    return {
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "updated_epoch": time.time(),
        "source": "get_usage",
        "status": None,
        "windows": windows,
    }


def poll(cfg: dict, timeout: float) -> dict:
    """조회해서 usage.json에 기록합니다."""
    snap = usage.merge(usage.read_snapshot(), to_snapshot(query(cfg, timeout)))
    usage.write_snapshot(snap)
    return snap
