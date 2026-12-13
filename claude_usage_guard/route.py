"""사용량을 어디서 얻을지 정하고, Claude Code의 연결 경로를 안전하게 바꿉니다.

source 설정:
  auto      : 평소에는 get_usage로 조회. 연속으로 실패하면 프록시로 전환하고, 조회가 되살아나면 복귀.
  get_usage : 조회만 사용. 프록시는 쓰지 않음.
  proxy     : 항상 프록시 사용.

프록시를 거치는 중인데 프록시가 꺼져 있으면 다시 켜 보고, 안 되면 원래 주소로 되돌립니다.
실행 중인 Claude Code는 설정의 환경 변수 '변경'은 다음 요청부터 반영하지만 '삭제'는 반영하지
않습니다. 그래서 되돌릴 때 ANTHROPIC_BASE_URL을 지우지 않고 원래 주소를 적어 넣습니다.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path

from . import config, paths, usage
from .fsutil import atomic_write_json, read_json

SETTLE_SECONDS = 2.0  # 실행 중인 세션이 바뀐 설정 파일을 알아챌 때까지 기다리는 시간 (0.5초는 부족)
LOCK_STALE_SECONDS = 60


def state_file() -> Path:
    return paths.guard_dir() / "source.json"


def read_state() -> dict:
    data = read_json(state_file())
    return data if isinstance(data, dict) else {}


def update_state(**changes) -> dict:
    state = {**read_state(), **changes}
    atomic_write_json(state_file(), state)
    return state


def _notice(text: str) -> dict:
    return {"id": str(time.time()), "text": text}


@contextmanager
def _lock(name: str):
    """여러 세션의 훅이 동시에 같은 일을 하지 않게 합니다. 얻었으면 True."""
    path = paths.guard_dir() / f"{name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if time.time() - path.stat().st_mtime > LOCK_STALE_SECONDS:
            path.unlink()
    except OSError:
        pass
    try:
        os.close(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except OSError:
        yield False
        return
    try:
        yield True
    finally:
        try:
            path.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- 연결 주소

def direct_url(cfg: dict) -> str:
    """프록시를 거치지 않을 때의 주소 (원래 쓰던 게이트웨이가 있으면 그 주소)."""
    return cfg.get("previous_base_url") or cfg.get("upstream_from_env") or config.DEFAULTS["upstream"]


def base_url_in(settings: dict) -> str | None:
    return (settings.get("env") or {}).get("ANTHROPIC_BASE_URL")


def to_direct(cfg: dict) -> bool:
    """프록시 주소가 적힌 설정 파일을 원래 주소로 바꿉니다. 바꾼 것이 있으면 True."""
    from . import installer

    changed = False
    for path in installer._settings_targets(None):
        try:
            settings = installer.load_settings(path)
        except SystemExit:
            continue
        if config.is_own_url(cfg, base_url_in(settings)):
            installer.save_settings(path, installer.set_base_url(settings, direct_url(cfg)))
            changed = True
    if changed:
        update_state(direct_written=True)
    return changed


def to_proxy(cfg: dict) -> str | None:
    """설정 파일이 프록시를 가리키게 합니다. 할 수 없으면 이유를 돌려줍니다."""
    from . import installer

    known = {url.rstrip("/") for url in (cfg["upstream"], direct_url(cfg), config.DEFAULTS["upstream"])}
    pending = []
    for path in installer._settings_targets(None):
        try:
            settings = installer.load_settings(path)
        except SystemExit as exc:
            return str(exc)
        current = base_url_in(settings)
        if current and not config.is_own_url(cfg, current) and current.rstrip("/") not in known:
            return f"다른 게이트웨이({current})를 쓰고 있어 바꾸지 않았습니다. ug install을 다시 실행하세요."
        pending.append((path, settings))
    for path, settings in pending:
        installer.save_settings(path, installer.set_base_url(settings, config.proxy_url(cfg)))
    return None


def _proxy_alive(cfg: dict) -> bool:
    import socket

    try:
        socket.create_connection((cfg["host"], cfg["port"]), timeout=0.3).close()
        return True
    except OSError:
        return False


def ensure_route(cfg: dict) -> None:
    """이 세션이 꺼진 프록시로 요청을 보내지 않게 합니다 (훅에서 호출)."""
    session_url = os.environ.get("ANTHROPIC_BASE_URL")
    if not config.is_own_url(cfg, session_url):
        return
    from urllib.parse import urlsplit

    target = {**cfg, "port": urlsplit(session_url).port}
    if _proxy_alive(target):
        return
    from . import process

    with _lock("route") as mine:
        if not mine:
            # 다른 세션의 훅이 처리 중입니다. 끝나면 같은 설정이 이 세션에도 적용됩니다.
            time.sleep(SETTLE_SECONDS)
            return
        if target["port"] == cfg["port"] and process.start_background(cfg, wait_seconds=4.0)[0]:
            return
        if to_direct(cfg):
            update_state(active="poll", reverted=True, notice=_notice(
                f"프록시가 꺼져 있고 다시 켜지지 않아 원래 주소({direct_url(cfg)})로 되돌렸습니다. 지금은 프록시를 거치지 않습니다."))
        time.sleep(SETTLE_SECONDS)


def restore_proxy_if_wanted(cfg: dict) -> None:
    """source가 proxy인데 비상 복귀한 상태라면, 새 세션을 열 때 프록시를 다시 시도합니다."""
    if cfg["source"] != "proxy" or not read_state().get("reverted"):
        return
    from . import process

    if process.start_background(cfg, wait_seconds=3.0)[0] and to_proxy(cfg) is None:
        update_state(reverted=False, direct_written=False)


# ---------------------------------------------------------------- 조회와 전환

def poll_due(cfg: dict, level: str, now: float) -> bool:
    if cfg["source"] == "proxy":
        return False
    state = read_state()
    options = cfg["poll"]
    if state.get("active") == "proxy":
        wait = options["retry_seconds"]  # 프록시로 버티는 동안 가끔 조회가 되살아났는지 확인
    elif state.get("failures"):
        wait = min(60 * state["failures"], options["interval_seconds"])
    elif usage.RANK.get(level, -1) >= usage.RANK["warn"]:
        wait = options["busy_interval_seconds"]
    else:
        wait = options["interval_seconds"]
    elapsed = now - float(state.get("last_attempt") or 0)
    return elapsed >= wait or elapsed < 0


def refresh(cfg: dict, timeout: float | None = None) -> tuple[bool, str]:
    """지금 조회합니다. 연속 실패하면 프록시로 전환하고, 성공하면 조회로 복귀합니다."""
    from . import poller

    with _lock("refresh") as mine:
        if not mine:
            return False, "다른 조회가 진행 중입니다."
        state = update_state(last_attempt=time.time())
        try:
            poller.poll(cfg, timeout or cfg["poll"]["timeout_seconds"])
        except (poller.PollError, OSError) as exc:
            failures = int(state.get("failures") or 0) + 1
            update_state(failures=failures, last_error=str(exc))
            if (cfg["source"] == "auto" and state.get("active") != "proxy"
                    and not getattr(exc, "permanent", False) and failures >= cfg["poll"]["max_failures"]):
                return False, f"{exc} {_activate_fallback(cfg)}"
            return False, str(exc)
        update_state(failures=0, last_error=None)
        if state.get("active") == "proxy":
            # 프록시는 바로 끄지 않습니다. 아직 옛 주소로 요청 중인 세션이 있을 수 있습니다.
            to_direct(cfg)
            update_state(active="poll", notice=_notice("사용량 조회가 다시 동작해 프록시를 거치지 않게 되돌렸습니다."))
        return True, "조회했습니다."


def _activate_fallback(cfg: dict) -> str:
    from . import process

    ok, text = process.start_background(cfg)
    problem = to_proxy(cfg) if ok else text
    if problem:
        return f"프록시로 전환하지 못했습니다: {problem}"
    message = "사용량 조회가 계속 실패해 프록시로 전환했습니다. 조회가 되살아날 때까지 Remote Control을 쓸 수 없습니다."
    update_state(active="proxy", direct_written=False, notice=_notice(message))
    return message


def spawn_refresh() -> None:
    """훅이 기다리지 않도록 조회를 백그라운드로 실행합니다."""
    from . import process

    process.spawn(process.self_command(process.pythonw_executable()) + ["refresh", "--if-due"])
