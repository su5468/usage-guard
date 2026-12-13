"""설치와 제거.

설치가 하는 일:
  1. 이 패키지를 ~/.claude/usage-guard/lib 로 복사하고 런처(ug.py)를 만듭니다.
  2. Claude Code 설정 파일에 훅 4개를 넣습니다 (바꾸기 전에 백업).
  3. usage-guard 스킬을 설치합니다.
  4. 사용량을 한 번 조회해 봅니다.
source가 proxy일 때는 4 대신 ANTHROPIC_BASE_URL을 넣고, Windows면 시작프로그램에 등록하고, 프록시를 켭니다.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from . import config, paths, process
from .fsutil import atomic_write_json

PKG_DIR = Path(__file__).resolve().parent
SKILL_NAME = "usage-guard"
HOOK_EVENTS = (
    ("SessionStart", "session-start", None),
    ("UserPromptSubmit", "user-prompt", None),
    ("PreToolUse", "pre-tool", "*"),
    ("PostToolUse", "post-tool", "*"),
)

LAUNCHER_SOURCE = '''\
# claude-usage-guard 런처 (설치 스크립트가 자동 생성)
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))

if len(sys.argv) == 3 and sys.argv[1] == "hook":
    # 훅은 도구를 쓸 때마다 실행되므로 명령줄 해석을 건너뛰어 빨리 끝냅니다.
    from claude_usage_guard.hooks import run  # noqa: E402
    sys.exit(run(sys.argv[2]))

from claude_usage_guard.cli import main  # noqa: E402

sys.exit(main())
'''


# ---------------------------------------------------------------- 공통 도구

def _fwd(p: Path | str) -> str:
    """Windows 경로를 슬래시로 바꿉니다 (bash·PowerShell 모두에서 안전)."""
    return str(p).replace("\\", "/")


def _is_ours(hook: dict) -> bool:
    parts = [str(hook.get("command", ""))] + [str(a) for a in hook.get("args", []) or []]
    joined = " ".join(_fwd(x) for x in parts)
    return _fwd(paths.launcher_file()) in joined or "usage-guard/ug.py" in joined or "claude_usage_guard" in joined


def load_settings(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8-sig")
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SystemExit(f"설정 파일이 올바른 JSON이 아니라서 건드리지 않았습니다: {path}\n  ({exc})")
    if not isinstance(data, dict):
        raise SystemExit(f"설정 파일 형식이 예상과 다릅니다: {path}")
    return data


def save_settings(path: Path, data: dict) -> None:
    if path.exists():
        paths.backup_dir().mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, paths.backup_dir() / f"{path.name}.{stamp}.bak")
    atomic_write_json(path, data)


def strip_our_hooks(settings: dict) -> dict:
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return settings
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept = []
        for group in groups:
            if not isinstance(group, dict):
                kept.append(group)
                continue
            inner = [h for h in group.get("hooks", []) if not (isinstance(h, dict) and _is_ours(h))]
            if inner:
                kept.append({**group, "hooks": inner})
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if not hooks:
        settings.pop("hooks", None)
    return settings


def _hook_command(arg: str, python: str, launcher: Path, uv: str | None) -> dict:
    """훅 하나를 실행할 명령.

    자주 도는 훅은 Python을 직접 불러 빠르게 끝냅니다. 세션 시작 훅만 uv를 거칩니다.
    그래서 적어 둔 Python이 지워져도 이 훅은 실행되고, 나머지 훅의 경로를 고칩니다 (repair).
    """
    tail = [str(launcher), "hook", arg]
    if uv and arg == "session-start":
        # --directory: 프로젝트의 .venv를 쓰지 않게 합니다. 같은 Python으로 만든 .venv는 함께 깨집니다.
        # --python: 프로젝트의 .python-version을 따르지 않게 합니다.
        # --no-python-downloads: 이미 있는 Python만 씁니다. 훅이 몰래 내려받지 않습니다.
        return {"command": uv, "args": ["run", "--quiet", "--no-project", "--directory", str(launcher.parent),
                                        "--python", ">=3.8", "--no-python-downloads", *tail],
                "timeout": 20}
    return {"command": python, "args": tail, "timeout": 20}  # 프록시 재시작이나 주소 복원을 기다릴 수 있게


def broken_hooks(settings: dict) -> list[dict]:
    """실행 파일(Python이나 uv)이 없어져서 돌지 못하는 우리 훅."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return []
    return [h for event, _, _ in HOOK_EVENTS for g in hooks.get(event) or [] if isinstance(g, dict)
            for h in g.get("hooks") or []
            if isinstance(h, dict) and _is_ours(h) and not Path(str(h.get("command"))).is_file()]


def add_our_hooks(settings: dict, python: str, launcher: Path, uv: str | None = None) -> dict:
    strip_our_hooks(settings)
    hooks = settings.setdefault("hooks", {})
    for event, arg, matcher in HOOK_EVENTS:
        entry = {"type": "command", **_hook_command(arg, python, launcher, uv)}
        group: dict = {"hooks": [entry]}
        if matcher is not None:
            group = {"matcher": matcher, **group}
        hooks.setdefault(event, []).append(group)
    return settings


def set_base_url(settings: dict, url: str | None) -> dict:
    env = settings.setdefault("env", {})
    if url is None:
        env.pop("ANTHROPIC_BASE_URL", None)
        if not env:
            settings.pop("env", None)
    else:
        env["ANTHROPIC_BASE_URL"] = url
    return settings


def render_skill(cfg: dict, python: str, launcher: Path) -> str:
    template = (PKG_DIR / "skill" / "SKILL.md").read_text(encoding="utf-8")
    fh = cfg["thresholds"]["five_hour"]
    sd = cfg["thresholds"]["seven_day"]
    values = {
        "{{UG}}": f'"{_fwd(python)}" "{_fwd(launcher)}"',
        "{{USAGE_FILE}}": _fwd(paths.usage_file()),
        "{{FH_WARN}}": fh["warn"], "{{FH_WRAPUP}}": fh["wrapup"], "{{FH_STOP}}": fh["stop"],
        "{{SD_WARN}}": sd["warn"], "{{SD_WRAPUP}}": sd["wrapup"], "{{SD_STOP}}": sd["stop"],
    }
    for key, value in values.items():
        template = template.replace(key, str(value))
    return template


def write_autostart(launcher: Path) -> Path | None:
    target = paths.autostart_file()
    if target is None:
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    pyw = process.pythonw_executable()
    body = (
        "@echo off\r\n"
        "rem claude-usage-guard: start the usage proxy at login\r\n"
        f'start "" "{pyw}" "{launcher}" run\r\n'
    )
    # cmd.exe는 배치 파일을 시스템 코드 페이지(한국어 Windows는 cp949)로 읽습니다.
    # 사용자 폴더 이름에 한글이 있어도 동작하도록 그 인코딩으로 저장합니다.
    try:
        data = body.encode("oem") if os.name == "nt" else body.encode("utf-8")
    except (LookupError, UnicodeEncodeError):
        data = ("@chcp 65001 >nul\r\n" + body).encode("utf-8")
    target.write_bytes(data)
    return target


# ---------------------------------------------------------------- 설치

def install(project: Path | None = None, set_env: bool = True, autostart: bool = True,
            start: bool = True, port: int | None = None, source: str | None = None) -> list[str]:
    from . import route

    msgs: list[str] = []
    had_config = paths.config_file().exists()
    cfg = config.load_for_update()  # 문제가 있으면 아무것도 바꾸기 전에 멈춥니다.
    gdir = paths.guard_dir()
    gdir.mkdir(parents=True, exist_ok=True)

    # 1) 패키지 복사와 런처
    dest_pkg = paths.lib_dir() / "claude_usage_guard"
    if dest_pkg.resolve() != PKG_DIR:
        # 다른 세션의 훅이나 프록시가 이 폴더를 쓰는 중일 수 있으므로 지우지 않고 덮어씁니다.
        shutil.copytree(PKG_DIR, dest_pkg, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                        dirs_exist_ok=True)
        for old in dest_pkg.glob("*.py"):
            if not (PKG_DIR / old.name).exists():
                old.unlink()
    launcher = paths.launcher_file()
    launcher.write_text(LAUNCHER_SOURCE, encoding="utf-8")
    msgs.append(f"프로그램 설치: {gdir}")

    # 2) 설정
    settings_path = paths.project_settings_file(project) if project else paths.user_settings_file()
    own_ports = set(cfg.get("own_ports") or [])
    if had_config:
        own_ports.add(cfg["port"])
    old_port = cfg["port"]
    if port:
        cfg["port"] = port
    if source:
        cfg["source"] = source
    use_proxy = cfg["source"] == "proxy"
    ours = config.proxy_url(cfg)
    cfg["own_ports"] = sorted(own_ports)
    # 예전 버전에서 포트를 바꾸며 자기 자신(옛 주소)을 가리키게 된 설정을 바로잡습니다.
    if config.is_own_url(cfg, cfg["upstream"]):
        cfg["upstream"] = config.DEFAULTS["upstream"]
        msgs.append("프록시의 예전 주소를 가리키던 upstream을 기본값으로 바로잡았습니다.")
    if config.is_own_url(cfg, cfg.get("previous_base_url")):
        cfg["previous_base_url"] = None
    settings = load_settings(settings_path)
    existing = (settings.get("env") or {}).get("ANTHROPIC_BASE_URL")
    from_os = os.environ.get("ANTHROPIC_BASE_URL")
    default_upstream = config.DEFAULTS["upstream"]
    for candidate in (existing, from_os):
        if candidate and candidate.rstrip("/") != default_upstream and not config.is_own_url(cfg, candidate):
            # 이미 다른 게이트웨이를 쓰고 있었다면 그 뒤에 이어 붙입니다.
            cfg["upstream"] = cfg["upstream_from_env"] = candidate.rstrip("/")
            cfg["previous_base_url"] = candidate if candidate == existing else cfg.get("previous_base_url")
            msgs.append(f"기존 ANTHROPIC_BASE_URL({candidate})을 프록시의 다음 단계로 연결했습니다.")
            break
    scopes = set(cfg.get("settings_files") or [])
    scopes.add(str(settings_path))
    cfg["settings_files"] = sorted(scopes)
    cfg["own_ports"] = sorted(own_ports | {cfg["port"]})
    config.save(cfg)

    python = process.stable_python()
    add_our_hooks(settings, python, launcher, process.find_uv())
    if use_proxy and set_env:
        set_base_url(settings, ours)
    save_settings(settings_path, settings)
    if not use_proxy:
        route.to_direct(cfg)  # 예전에 프록시를 쓰던 설정이면 원래 주소로 되돌립니다.
    route.update_state(active="poll", failures=0, last_attempt=0, last_error=None, reverted=False, notice=None)
    msgs.append(f"Claude Code 설정 수정: {settings_path}"
                + (" (훅, ANTHROPIC_BASE_URL)" if use_proxy and set_env else " (훅만)"))

    if use_proxy and cfg["port"] != old_port:
        # 다른 범위(프로젝트별 설치 등)에 남은 옛 주소도 새 포트로 맞춥니다.
        for other in (Path(p) for p in scopes if p != str(settings_path)):
            if not other.exists():
                continue
            try:
                data = load_settings(other)
            except SystemExit as exc:
                msgs.append(f"경고: 옛 포트 주소를 확인하지 못했습니다. {exc}")
                continue
            if config.is_own_url(cfg, (data.get("env") or {}).get("ANTHROPIC_BASE_URL")):
                save_settings(other, set_base_url(data, ours))
                msgs.append(f"옛 포트 주소를 새 포트로 변경: {other}")
        if had_config:
            msgs.append(f"이미 열려 있던 세션은 옛 포트({old_port})를 쓰므로 다시 여세요. "
                        "옛 프록시가 켜져 있다면 로그아웃하거나 제거할 때 꺼집니다.")

    # 3) 스킬
    skill_dir = _skill_dir(settings_path)
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(render_skill(cfg, python, launcher), encoding="utf-8")
    msgs.append(f"스킬 설치: {skill_dir}")

    if not use_proxy:
        auto = paths.autostart_file()
        if autostart and auto and auto.exists():
            auto.unlink()
            msgs.append(f"자동 시작 해제 (평소에는 프록시를 쓰지 않음): {auto}")
        if start:
            ok, text = route.refresh(cfg)
            msgs.append("사용량 조회: " + ("성공" if ok else f"실패 - {text}"))
        return msgs

    # 4) 자동 시작
    if autostart:
        target = write_autostart(launcher)
        msgs.append(f"자동 시작 등록: {target}" if target else "자동 시작: 등록하지 않음 (세션을 열 때 훅이 프록시를 켭니다)")

    # 5) 프록시 시작
    if start:
        ok, text = process.start_background(cfg)
        msgs.append(f"프록시: {text}")
        if not ok and set_env:
            msgs.append("경고: 프록시가 꺼져 있으면 Claude Code가 API에 연결하지 못합니다. "
                        f"임시 해제: {process.user_command('env off')}")
    return msgs


# ---------------------------------------------------------------- 제거와 전환

def _settings_targets(project: Path | None) -> list[Path]:
    if project:
        return [paths.project_settings_file(project)]
    cfg = config.load()
    files = [Path(p) for p in cfg.get("settings_files") or []]
    return files or [paths.user_settings_file()]


def _skill_dir(settings_path: Path) -> Path:
    if settings_path.name == "settings.local.json":
        return paths.project_skills_dir(settings_path.parent.parent) / SKILL_NAME
    return paths.user_skills_dir() / SKILL_NAME


def repair() -> list[str]:
    """없어진 Python이나 uv를 가리키는 훅, 스킬, 자동 시작을 지금 실행 중인 Python으로 고칩니다.

    고친 설정 파일 목록을 돌려줍니다. 고칠 것이 없으면 아무것도 쓰지 않습니다.
    """
    cfg = config.load()
    python, launcher = process.stable_python(), paths.launcher_file()
    fixed = []
    for path in _settings_targets(None):
        try:
            settings = load_settings(path)
            broken = broken_hooks(settings)
            if not broken:
                continue
            for hook in broken:
                hook.update(_hook_command(str(hook["args"][-1]), python, launcher, process.find_uv()))
            # 스킬을 먼저 고칩니다. 중간에 실패하면 훅이 깨진 채로 남아 다음에 다시 시도합니다.
            skill = _skill_dir(path) / "SKILL.md"
            if skill.exists():
                skill.write_text(render_skill(cfg, python, launcher), encoding="utf-8")
            auto = paths.autostart_file()
            if auto and auto.exists():
                write_autostart(launcher)
            save_settings(path, settings)
        except (SystemExit, OSError, LookupError) as exc:
            from .logutil import get_logger
            get_logger("hooks").warning("훅 경로를 고치지 못함 (%s): %s", path, exc)
            continue
        fixed.append(str(path))
    return fixed


def set_env(enabled: bool, project: Path | None = None) -> list[str]:
    from . import route

    cfg = config.load_for_update()
    msgs = []
    for path in _settings_targets(project):
        settings = load_settings(path)
        if enabled:
            set_base_url(settings, config.proxy_url(cfg))
        elif config.is_own_url(cfg, route.base_url_in(settings)):
            # 지우면 이미 열린 세션에는 반영되지 않으므로 원래 주소를 적습니다.
            set_base_url(settings, route.direct_url(cfg))
        save_settings(path, settings)
        msgs.append(f"{'켬' if enabled else '끔'}: {path}")
    route.update_state(reverted=False, active="poll", direct_written=not enabled)
    if not enabled:
        msgs.append("프록시를 거치지 않습니다. 열려 있는 세션에도 다음 메시지부터 적용됩니다 (훅과 스킬은 그대로).")
    return msgs


def uninstall(project: Path | None = None, purge: bool = False) -> list[str]:
    from . import route

    cfg = config.load_for_update()
    msgs = []
    for path in _settings_targets(project):
        if not path.exists():
            continue
        settings = load_settings(path)
        strip_our_hooks(settings)
        current = (settings.get("env") or {}).get("ANTHROPIC_BASE_URL")
        via_proxy = config.is_own_url(cfg, current)
        if via_proxy:
            msgs.append("프록시를 거치던 Claude Code 세션은 연결이 끊기므로 다시 여세요.")
        if via_proxy or (route.read_state().get("direct_written") and current == route.direct_url(cfg)):
            set_base_url(settings, cfg.get("previous_base_url"))
        save_settings(path, settings)
        msgs.append(f"설정에서 제거: {path}")

        skill_dir = _skill_dir(path)
        if (skill_dir / "SKILL.md").exists():
            shutil.rmtree(skill_dir, ignore_errors=True)
            msgs.append(f"스킬 제거: {skill_dir}")

    if not project:
        target = paths.autostart_file()
        if target and target.exists():
            target.unlink()
            msgs.append(f"자동 시작 해제: {target}")
        ok, text = process.stop(cfg)
        msgs.append(f"프록시: {text}")
        for old in cfg.get("own_ports") or []:
            old_cfg = {**cfg, "port": old}
            if old != cfg["port"] and process.health(old_cfg, timeout=0.5):
                msgs.append(f"옛 포트({old}) 프록시: {process.stop(old_cfg)[1]}")
        if purge:
            shutil.rmtree(paths.guard_dir(), ignore_errors=True)
            msgs.append(f"데이터 삭제: {paths.guard_dir()}")
        else:
            route.update_state(direct_written=False, active="poll", notice=None)
            cfg["settings_files"] = []
            # 되돌려 준 게이트웨이 주소를 남겨 두면 다음 설치 때 되살아나므로 지웁니다.
            restored = (cfg.get("upstream_from_env"), (cfg.get("previous_base_url") or "").rstrip("/"))
            if cfg["upstream"] in restored:
                cfg["upstream"] = config.DEFAULTS["upstream"]
            cfg["upstream_from_env"] = cfg["previous_base_url"] = None
            config.save(cfg)
            msgs.append(f"기록과 설정은 남겨 두었습니다: {paths.guard_dir()} (지우려면 --purge)")
    else:
        files = [p for p in cfg.get("settings_files") or [] if Path(p) != paths.project_settings_file(project)]
        cfg["settings_files"] = files
        config.save(cfg)
    return msgs
