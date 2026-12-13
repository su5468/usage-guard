"""명령줄 진입점.

  python ug.py install [--project DIR] [--no-env] [--no-autostart] [--no-start] [--port N]
  python ug.py uninstall [--project DIR] [--purge]
  python ug.py start | stop | run
  python ug.py status [--json]
  python ug.py doctor
  python ug.py pause [분] | resume
  python ug.py env on|off [--project DIR]
  python ug.py hook session-start|pre-tool|post-tool   (Claude Code가 호출)
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


def _setup_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _print_lines(lines) -> None:
    for line in lines:
        print(line)


def cmd_install(a) -> int:
    from . import installer
    project = Path(a.project).resolve() if a.project else None
    _print_lines(installer.install(project=project, set_env=not a.no_env, autostart=not a.no_autostart,
                                   start=not a.no_start, port=a.port))
    print()
    print("완료. 지금부터 새로 여는 Claude Code 세션에 적용됩니다. 확인: python ug.py doctor")
    return 0


def cmd_uninstall(a) -> int:
    from . import installer
    project = Path(a.project).resolve() if a.project else None
    _print_lines(installer.uninstall(project=project, purge=a.purge))
    return 0


def cmd_start(a) -> int:
    from . import config, process
    ok, text = process.start_background(config.load())
    print(text)
    return 0 if ok else 1


def cmd_stop(a) -> int:
    from . import config, process
    ok, text = process.stop(config.load())
    print(text)
    return 0 if ok else 1


def cmd_run(a) -> int:
    from . import config, proxy
    cfg = config.load()
    if a.port:
        cfg["port"] = a.port
    return proxy.serve_forever(cfg)


def cmd_status(a) -> int:
    from . import config, paths, usage
    cfg = config.load()
    now = time.time()
    ev = usage.evaluate(usage.read_snapshot(), cfg, now)
    if a.json:
        print(json.dumps(ev, ensure_ascii=False))
        return 0
    from . import process
    info = process.health(cfg, timeout=1.0)
    if info:
        print(f"프록시: 실행 중 (pid {info.get('pid')}, {config.proxy_url(cfg)} -> {info.get('upstream')})")
    else:
        print(f"프록시: 꺼져 있음 ({config.proxy_url(cfg)})")
    _print_lines(usage.summary_lines(ev, now))
    pause = paths.pause_file()
    from .fsutil import read_json
    data = read_json(pause)
    if isinstance(data, dict) and float(data.get("until", 0) or 0) > now:
        left = int((float(data["until"]) - now) // 60)
        print(f"일시 해제 중: {left}분 남음 (중단 단계에서도 도구를 막지 않음)")
    return 0


def cmd_pause(a) -> int:
    from . import paths
    from .fsutil import atomic_write_json
    until = time.time() + a.minutes * 60
    atomic_write_json(paths.pause_file(), {"until": until})
    print(f"{a.minutes}분 동안 중단 단계에서도 도구 실행을 막지 않습니다. 다시 켜려면: python ug.py resume")
    return 0


def cmd_resume(a) -> int:
    from . import paths
    try:
        paths.pause_file().unlink()
    except OSError:
        pass
    print("일시 해제를 끝냈습니다.")
    return 0


def cmd_env(a) -> int:
    from . import installer
    project = Path(a.project).resolve() if a.project else None
    _print_lines(installer.set_env(a.state == "on", project=project))
    return 0


def cmd_doctor(a) -> int:
    from . import doctor
    return doctor.run()


def cmd_hook(a) -> int:
    from . import hooks
    return hooks.run(a.event)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ug.py", description="Claude Code 요금제 사용량 프록시와 훅")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("install", help="설치 (프록시, 훅, 스킬, 자동 시작)")
    s.add_argument("--project", help="이 프로젝트에만 적용 (.claude/settings.local.json)")
    s.add_argument("--no-env", action="store_true", help="ANTHROPIC_BASE_URL은 넣지 않음 (먼저 시험할 때)")
    s.add_argument("--no-autostart", action="store_true", help="로그인 시 자동 시작 등록 안 함")
    s.add_argument("--no-start", action="store_true", help="설치 후 프록시를 켜지 않음")
    s.add_argument("--port", type=int, help="프록시 포트 (기본 8787)")
    s.set_defaults(func=cmd_install)

    s = sub.add_parser("uninstall", help="제거하고 원래 설정으로 되돌림")
    s.add_argument("--project")
    s.add_argument("--purge", action="store_true", help="기록과 설정 파일까지 삭제")
    s.set_defaults(func=cmd_uninstall)

    sub.add_parser("start", help="프록시를 백그라운드로 켬").set_defaults(func=cmd_start)
    sub.add_parser("stop", help="프록시를 끔").set_defaults(func=cmd_stop)
    s = sub.add_parser("run", help="프록시를 이 창에서 실행 (Ctrl+C로 종료)")
    s.add_argument("--port", type=int)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("status", help="현재 사용량")
    s.add_argument("--json", action="store_true", help="Claude가 읽기 좋은 JSON으로 출력")
    s.set_defaults(func=cmd_status)

    sub.add_parser("doctor", help="설치 상태 점검").set_defaults(func=cmd_doctor)

    s = sub.add_parser("pause", help="중단 단계 차단을 잠시 해제")
    s.add_argument("minutes", type=int, nargs="?", default=30)
    s.set_defaults(func=cmd_pause)
    sub.add_parser("resume", help="일시 해제를 끝냄").set_defaults(func=cmd_resume)

    s = sub.add_parser("env", help="ANTHROPIC_BASE_URL 켜기/끄기 (프록시 경유 여부)")
    s.add_argument("state", choices=["on", "off"])
    s.add_argument("--project")
    s.set_defaults(func=cmd_env)

    s = sub.add_parser("hook", help="Claude Code 훅 (직접 실행할 일 없음)")
    s.add_argument("event", choices=["session-start", "pre-tool", "post-tool"])
    s.set_defaults(func=cmd_hook)
    return p


def main(argv: list[str] | None = None) -> int:
    _setup_stdio()
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)
