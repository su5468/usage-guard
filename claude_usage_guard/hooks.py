"""Claude Code 훅 처리.

- session-start : 세션 시작 때 현재 사용량을 Claude에게 알려 줍니다.
- user-prompt   : 메시지를 보내기 직전, 꺼진 프록시로 요청이 가지 않게 연결 경로를 점검합니다.
- post-tool     : 도구를 쓴 뒤, 단계가 올라갔을 때만 한 번 지시를 끼워 넣습니다.
- pre-tool      : 중단 단계면 도구 실행을 막습니다 (hard_stop 설정 시).

원칙: 훅에서 오류가 나도 Claude Code 작업을 방해하지 않도록 항상 조용히 통과합니다.
stdout에는 Claude Code가 읽을 JSON 하나만 씁니다.
"""

from __future__ import annotations

import json
import os
import sys
import time

from . import config, paths, route, usage
from .fsutil import atomic_write_json, read_json

STALE_SECONDS = 30 * 60
REPEAT_SECONDS = 15 * 60  # 예상치가 기준선에서 오르내릴 때 같은 단계를 다시 알리지 않는 시간

INSTRUCTIONS = {
    "warn": (
        "무거운 작업을 줄이세요. 동시에 띄우는 하위 에이전트 수를 줄이고, 큰 파일 전체 읽기와 "
        "불필요한 재시도를 피하고, 새로 큰 작업을 시작하기 전에 사용자에게 확인하세요."
    ),
    "wrapup": (
        "새 작업은 시작하지 말고 지금 단계만 마무리하세요. 1) 코드를 동작하는 상태로 정리 "
        "2) 사용자가 허용한 경우 변경 사항 커밋 3) 진행 상황과 다음 할 일을 메모(예: HANDOFF.md)로 남기기 "
        "4) 사용자에게 짧게 보고하고 멈추기."
    ),
    "stop": (
        "곧 도구 실행이 막힙니다. 더 이상 작업하지 말고 지금까지 한 일과 남은 일을 짧게 보고한 뒤 멈추세요."
    ),
}


def _read_input() -> dict:
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        data = json.loads(raw) if raw.strip() else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _emit(payload: dict) -> None:
    # ensure_ascii=True: Windows 콘솔 인코딩과 상관없이 안전하게 전달됩니다.
    sys.stdout.write(json.dumps(payload, ensure_ascii=True))
    sys.stdout.flush()


def _context(event: str, text: str) -> None:
    _emit({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})


def _paused(now: float) -> bool:
    data = read_json(paths.pause_file())
    try:
        return bool(data) and float(data.get("until", 0)) > now
    except (TypeError, ValueError, AttributeError):
        return False


def _state_path(session_id: str):
    safe = "".join(c for c in session_id if c.isalnum() or c in "-_")[:80] or "default"
    return paths.state_dir() / f"{safe}.json"


def _current(now: float) -> tuple[dict, dict]:
    cfg = config.load()
    return cfg, usage.evaluate(usage.read_snapshot(), cfg, now)


def _limit_text(ev: dict) -> str:
    return " / ".join(usage.summary_lines(ev)[:-1]) or "사용량 정보 없음"


def _repair() -> bool:
    """지워진 Python이나 uv를 가리키는 훅을 고칩니다. 실패해도 나머지 처리는 계속합니다."""
    from . import installer
    try:
        return bool(installer.repair())
    except Exception as exc:
        from .logutil import get_logger
        get_logger("hooks").warning("훅 경로 점검 오류: %r", exc)
        return False


def session_start(data: dict, now: float) -> None:
    repaired = _repair()
    cfg, problems = config.load_checked()
    route.ensure_route(cfg)
    route.restore_proxy_if_wanted(cfg)
    cfg, ev = _current(now)
    if route.poll_due(cfg, ev["base_level"], now):
        route.refresh(cfg, timeout=min(6, cfg["poll"]["timeout_seconds"]))
        now = time.time()
        cfg, ev = _current(now)
    lines = ["[usage-guard] 현재 Claude 요금제 사용량"] + usage.summary_lines(ev, now)
    age = ev.get("age_seconds")
    if age is not None and age > STALE_SECONDS:
        lines.append("주의: 기록이 오래되어 실제와 다를 수 있습니다. 곧 갱신됩니다.")
    lines += [f"주의: {p}" for p in problems]
    if repaired:
        lines.append("참고: 훅이 쓰던 Python이나 uv가 없어져서 새 경로로 고쳤습니다. 사용자에게도 알려 주세요.")
    if ev["level"] in INSTRUCTIONS:
        lines.append(f"지시: {INSTRUCTIONS[ev['level']]}")
    lines.append("긴 작업 계획이나 하위 에이전트 사용 전에는 usage-guard 스킬의 기준을 따르세요.")
    _context("SessionStart", "\n".join(lines))
    _cleanup_old_state(now)


def _refresh_if_due(cfg: dict, ev: dict, now: float) -> None:
    if route.poll_due(cfg, ev["base_level"], now):
        route.spawn_refresh()


def _new_notice(state: dict) -> str | None:
    """이 세션에 아직 알리지 않은 경로 전환 소식. 하루 지난 소식은 알리지 않습니다."""
    notice = route.read_state().get("notice")
    if not isinstance(notice, dict) or notice.get("id") == state.get("notice"):
        return None
    if time.time() - float(notice.get("id") or 0) > 86400:
        return None
    state["notice"] = notice.get("id")
    return f"[usage-guard] {notice.get('text')} 사용자에게도 알려 주세요."


def user_prompt(data: dict, now: float) -> None:
    _repair()  # uv가 없어지면 session-start가 돌지 못하므로 여기서도 고칩니다.
    cfg, ev = _current(now)
    route.ensure_route(cfg)
    _refresh_if_due(cfg, ev, now)
    state_path = _state_path(str(data.get("session_id") or "default"))
    state = read_json(state_path) or {}
    text = _new_notice(state)
    if text:
        atomic_write_json(state_path, {**state, "updated_epoch": now})
        _context("UserPromptSubmit", text)


def post_tool(data: dict, now: float) -> None:
    cfg, ev = _current(now)
    route.ensure_route(cfg)
    _refresh_if_due(cfg, ev, now)
    level = ev["level"]
    state_path = _state_path(str(data.get("session_id") or "default"))
    state = read_json(state_path) or {}
    last = state.get("notified", "ok")
    notice = _new_notice(state)
    texts = [notice] if notice else []
    # 단계마다 마지막으로 알린 시각. 사용률 자체가 내려갔으면(초기화) 지워서 다시 알릴 수 있게 합니다.
    old_told = state.get("told") if isinstance(state.get("told"), dict) else {}
    told = old_told if level == "unknown" else {
        k: t for k, t in old_told.items() if usage.RANK.get(k, 9) <= usage.RANK[ev["base_level"]]}
    if level == "unknown":
        level = last
    elif usage.RANK[level] > usage.RANK.get(last, 0) and not 0 <= now - told.get(level, 0) < REPEAT_SECONDS:
        told = {**told, level: now}
        texts.append(
            f"[usage-guard] 사용량 단계가 '{level}'({usage.LEVEL_LABEL[level]})로 올라갔습니다. "
            f"{_limit_text(ev)}\n지시: {INSTRUCTIONS[level]}"
        )
    if texts:
        _context("PostToolUse", "\n".join(texts))
    if level != last or notice or told != old_told:
        # 초기화로 단계가 내려가면 기록만 갱신해서, 다시 올라갈 때 또 알려 줍니다.
        atomic_write_json(state_path, {**state, "notified": level, "told": told, "updated_epoch": now})


def pre_tool(data: dict, now: float) -> None:
    cfg, ev = _current(now)
    if ev["level"] == "stop":
        _refresh_if_due(cfg, ev, now)  # 막힌 동안에는 post-tool이 돌지 않으므로 여기서 갱신합니다.
    if ev["level"] != "stop" or not cfg.get("hard_stop", True) or _paused(now):
        return
    if str(data.get("tool_name") or "") in set(cfg.get("stop_allow_tools") or []):
        return
    from . import process

    reason = (
        f"[usage-guard] 사용량이 중단 기준을 넘어 도구 실행을 막았습니다. {_limit_text(ev)}. "
        "작업을 멈추고 지금까지 한 일과 남은 일을 사용자에게 보고하세요. "
        f"사용자가 계속하려면 {process.TERMINAL}에서 {process.user_command('pause 30')} 을 실행하면 30분간 해제됩니다."
    )
    _emit({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }})


def _cleanup_old_state(now: float, max_age: float = 7 * 24 * 3600) -> None:
    try:
        for p in paths.state_dir().glob("*.json"):
            if now - p.stat().st_mtime > max_age:
                p.unlink()
    except OSError:
        pass


HANDLERS = {"session-start": session_start, "user-prompt": user_prompt, "post-tool": post_tool, "pre-tool": pre_tool}


def run(event: str) -> int:
    handler = HANDLERS.get(event)
    if handler is None or os.environ.get("CLAUDE_USAGE_GUARD_CHILD"):
        return 0
    try:
        handler(_read_input(), time.time())
    except Exception as exc:  # 어떤 경우에도 Claude Code를 막지 않습니다.
        from .logutil import get_logger  # logging은 느려서 오류가 났을 때만 불러옵니다.
        get_logger("hooks").warning("훅 %s 오류: %r", event, exc)
    return 0
