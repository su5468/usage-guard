"""설치 상태를 한 번에 점검합니다."""

from __future__ import annotations

import http.client
import sys
import time
from pathlib import Path

from . import config, installer, paths, poller, process, route, usage


def _line(ok: bool | None, text: str) -> None:
    mark = {True: "[OK]  ", False: "[문제]", None: "[참고]"}[ok]
    print(f"{mark} {text}")


def run() -> int:
    cfg, config_problems = config.load_checked()
    problems = 0

    _line(sys.version_info >= (3, 8), f"Python {sys.version.split()[0]} ({sys.executable})")
    _line(paths.launcher_file().exists(), f"런처: {paths.launcher_file()}")

    for text in config_problems:
        _line(False, text)
        problems += 1

    stable = process.stable_python()
    if stable != sys.executable:
        _line(None, f"훅에 쓰는 Python: {stable}")

    # 사용량 조회
    state = route.read_state()
    fallback = state.get("active") == "proxy"
    need_proxy = cfg["source"] == "proxy" or fallback
    _line(None, f"방식: {cfg['source']}" + (" (조회 실패로 프록시 사용 중)" if fallback else ""))
    if cfg["source"] != "proxy":
        try:
            poller.poll(cfg, cfg["poll"]["timeout_seconds"])
            _line(True, f"사용량 조회 성공 ({poller.find_claude(cfg)})")
        except (poller.PollError, OSError) as exc:
            _line(False, f"사용량 조회 실패: {exc}")
            problems += 1

    # 설정 파일
    targets = [p for p in (cfg.get("settings_files") or [])] or [str(paths.user_settings_file())]
    for target in targets:
        try:
            settings = installer.load_settings(Path(target))
        except SystemExit as exc:
            _line(False, str(exc))
            problems += 1
            continue
        hooks = settings.get("hooks") or {}
        found = [e for e, _, _ in installer.HOOK_EVENTS
                 if any(installer._is_ours(h) for g in hooks.get(e, []) for h in g.get("hooks", []))]
        ok = len(found) == len(installer.HOOK_EVENTS)
        problems += 0 if ok else 1
        _line(ok, f"훅 {len(found)}/{len(installer.HOOK_EVENTS)}개 등록: {target}")
        missing = {h["command"] for e, _, _ in installer.HOOK_EVENTS for g in hooks.get(e, [])
                   for h in g.get("hooks", []) if installer._is_ours(h) and not Path(str(h.get("command"))).is_file()}
        for command in sorted(missing):
            problems += 1
            _line(False, f"훅이 쓰는 Python이 없어졌습니다: {command}. install.py를 다시 실행하세요.")
        base = (settings.get("env") or {}).get("ANTHROPIC_BASE_URL")
        if base and base.rstrip("/") == config.proxy_url(cfg):
            _line(True, f"ANTHROPIC_BASE_URL = {base} (이 상태에서는 Remote Control을 쓸 수 없음)")
            need_proxy = True
        elif cfg["source"] != "proxy":
            _line(True, f"프록시를 거치지 않음 (ANTHROPIC_BASE_URL: {base or '없음'})")
        else:
            _line(None, f"ANTHROPIC_BASE_URL가 프록시가 아닙니다 ({base or '없음'}). 사용량이 기록되지 않습니다. 켜기: {process.user_command('env on')}")

    # 스킬
    skill = paths.user_skills_dir() / installer.SKILL_NAME / "SKILL.md"
    _line(skill.exists() or None, f"스킬: {skill}" + ("" if skill.exists() else " (프로젝트 범위로 설치했다면 정상)"))

    # 프록시
    info = process.health(cfg)
    if info:
        _line(True, f"프록시 실행 중 (pid {info.get('pid')}, {config.proxy_url(cfg)} -> {info.get('upstream')})")
        problems += 0 if _check_upstream(cfg) else 1
    elif not need_proxy:
        _line(None, "프록시: 꺼져 있음 (지금은 필요 없음)")
    else:
        _line(False, f"프록시가 꺼져 있습니다. 켜기: {process.user_command('start')}  (기록: {paths.log_file('proxy')})")
        problems += 1

    # 자동 시작
    auto = paths.autostart_file()
    if auto is not None and cfg["source"] == "proxy":
        _line(auto.exists() or None, f"자동 시작: {auto}" + ("" if auto.exists() else " (등록 안 됨)"))

    # 사용량 기록
    snap = usage.read_snapshot()
    if snap:
        age = int(time.time() - float(snap.get("updated_epoch", 0)))
        _line(True, f"사용량 기록 있음 (마지막 갱신 {age // 60}분 전)")
        if not snap.get("windows"):
            _line(None, "기록에 5시간/7일 사용률이 없습니다. 헤더 원본(raw)을 usage.json에서 확인하세요.")
    else:
        _line(None, "사용량 기록이 아직 없습니다. Claude Code에서 메시지를 한 번 보낸 뒤 다시 확인하세요. "
                    "계속 없다면 API 키 로그인(구독 아님)이거나 헤더 형식이 바뀐 것일 수 있습니다.")

    print()
    print("이상 없음." if problems == 0 else f"확인할 항목 {problems}개.")
    return 0 if problems == 0 else 1


def _check_upstream(cfg: dict) -> bool:
    """프록시를 거쳐 API까지 닿는지 확인합니다. 로그인 정보 없이 보내므로 401이 오면 정상입니다."""
    try:
        conn = http.client.HTTPConnection(cfg["host"], cfg["port"], timeout=15)
        conn.request("GET", "/v1/models", headers={"anthropic-version": "2023-06-01"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
    except OSError as exc:
        _line(False, f"프록시 접속 실패: {exc}")
        return False
    if resp.status == 502:
        _line(False, "프록시가 API에 연결하지 못했습니다 (방화벽, 회사 프록시 등을 확인). 기록: proxy.log")
        return False
    _line(True, f"프록시 → API 연결 확인 (응답 {resp.status}, 로그인 없이 보냈으므로 401이 정상)")
    return True
