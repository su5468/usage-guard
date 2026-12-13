"""설치와 제거.

설치가 하는 일:
  1. 이 패키지를 %USERPROFILE%\\.claude\\usage-guard\\lib 로 복사하고 런처(ug.py)를 만듭니다.
  2. Claude Code 설정 파일에 훅 3개와 ANTHROPIC_BASE_URL을 넣습니다 (바꾸기 전에 백업).
  3. usage-guard 스킬을 설치합니다.
  4. Windows 로그인 때 프록시가 자동으로 켜지도록 시작프로그램에 등록합니다.
  5. 프록시를 백그라운드로 켭니다.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

from . import config, paths, process
from .fsutil import atomic_write_json

PKG_DIR = Path(__file__).resolve().parent
SKILL_NAME = "usage-guard"
HOOK_EVENTS = (
    ("SessionStart", "session-start", None),
    ("PreToolUse", "pre-tool", "*"),
    ("PostToolUse", "post-tool", "*"),
)

LAUNCHER_SOURCE = '''\
# claude-usage-guard 런처 (설치 스크립트가 자동 생성)
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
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
    return "usage-guard/ug.py" in joined or "claude_usage_guard" in joined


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


def add_our_hooks(settings: dict, python: str, launcher: Path) -> dict:
    strip_our_hooks(settings)
    hooks = settings.setdefault("hooks", {})
    for event, arg, matcher in HOOK_EVENTS:
        entry = {
            "type": "command",
            "command": python,
            "args": [str(launcher), "hook", arg],
            "timeout": 10,
        }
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
            start: bool = True, port: int | None = None) -> list[str]:
    msgs: list[str] = []
    gdir = paths.guard_dir()
    gdir.mkdir(parents=True, exist_ok=True)

    # 1) 패키지 복사와 런처
    dest_pkg = paths.lib_dir() / "claude_usage_guard"
    if dest_pkg.resolve() != PKG_DIR:
        if dest_pkg.exists():
            shutil.rmtree(dest_pkg)
        shutil.copytree(PKG_DIR, dest_pkg, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    launcher = paths.launcher_file()
    launcher.write_text(LAUNCHER_SOURCE, encoding="utf-8")
    msgs.append(f"프로그램 설치: {gdir}")

    # 2) 설정
    settings_path = paths.project_settings_file(project) if project else paths.user_settings_file()
    cfg = config.load()
    if port:
        cfg["port"] = port
    ours = config.proxy_url(cfg)
    settings = load_settings(settings_path)
    existing = (settings.get("env") or {}).get("ANTHROPIC_BASE_URL")
    from_os = os.environ.get("ANTHROPIC_BASE_URL")
    default_upstream = config.DEFAULTS["upstream"]
    for candidate in (existing, from_os):
        if candidate and candidate.rstrip("/") not in (ours, default_upstream):
            # 이미 다른 게이트웨이를 쓰고 있었다면 그 뒤에 이어 붙입니다.
            cfg["upstream"] = candidate.rstrip("/")
            cfg["previous_base_url"] = candidate if candidate == existing else cfg.get("previous_base_url")
            msgs.append(f"기존 ANTHROPIC_BASE_URL({candidate})을 프록시의 다음 단계로 연결했습니다.")
            break
    scopes = set(cfg.get("settings_files") or [])
    scopes.add(str(settings_path))
    cfg["settings_files"] = sorted(scopes)
    config.save(cfg)

    python = sys.executable
    add_our_hooks(settings, python, launcher)
    if set_env:
        set_base_url(settings, ours)
    save_settings(settings_path, settings)
    msgs.append(f"Claude Code 설정 수정: {settings_path}" + (" (ANTHROPIC_BASE_URL 포함)" if set_env else " (훅만, ANTHROPIC_BASE_URL 제외)"))

    # 3) 스킬
    skills_root = paths.project_skills_dir(project) if project else paths.user_skills_dir()
    skill_dir = skills_root / SKILL_NAME
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(render_skill(cfg, python, launcher), encoding="utf-8")
    msgs.append(f"스킬 설치: {skill_dir}")

    # 4) 자동 시작
    if autostart:
        target = write_autostart(launcher)
        msgs.append(f"자동 시작 등록: {target}" if target else "자동 시작: Windows가 아니라서 건너뜀")

    # 5) 프록시 시작
    if start:
        ok, text = process.start_background(cfg)
        msgs.append(f"프록시: {text}")
        if not ok and set_env:
            msgs.append("경고: 프록시가 꺼져 있으면 Claude Code가 API에 연결하지 못합니다. "
                        "'ug.py env off'로 임시 해제할 수 있습니다.")
    return msgs


# ---------------------------------------------------------------- 제거와 전환

def _settings_targets(project: Path | None) -> list[Path]:
    if project:
        return [paths.project_settings_file(project)]
    cfg = config.load()
    files = [Path(p) for p in cfg.get("settings_files") or []]
    return files or [paths.user_settings_file()]


def set_env(enabled: bool, project: Path | None = None) -> list[str]:
    cfg = config.load()
    msgs = []
    for path in _settings_targets(project):
        settings = load_settings(path)
        if enabled:
            set_base_url(settings, config.proxy_url(cfg))
        else:
            set_base_url(settings, cfg.get("previous_base_url"))
        save_settings(path, settings)
        msgs.append(f"{'켬' if enabled else '끔'}: {path}")
    if not enabled:
        msgs.append("새로 여는 Claude Code 세션부터 프록시를 거치지 않습니다 (훅과 스킬은 그대로).")
    return msgs


def uninstall(project: Path | None = None, purge: bool = False) -> list[str]:
    cfg = config.load()
    msgs = []
    for path in _settings_targets(project):
        if not path.exists():
            continue
        settings = load_settings(path)
        strip_our_hooks(settings)
        current = (settings.get("env") or {}).get("ANTHROPIC_BASE_URL")
        if current and current.rstrip("/") == config.proxy_url(cfg):
            set_base_url(settings, cfg.get("previous_base_url"))
        save_settings(path, settings)
        msgs.append(f"설정에서 제거: {path}")

        root = path.parent.parent if path.name == "settings.local.json" else None
        skills_root = paths.project_skills_dir(root) if root else paths.user_skills_dir()
        skill_dir = skills_root / SKILL_NAME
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
        if purge:
            shutil.rmtree(paths.guard_dir(), ignore_errors=True)
            msgs.append(f"데이터 삭제: {paths.guard_dir()}")
        else:
            cfg["settings_files"] = []
            config.save(cfg)
            msgs.append(f"기록과 설정은 남겨 두었습니다: {paths.guard_dir()} (지우려면 --purge)")
    else:
        files = [p for p in cfg.get("settings_files") or [] if Path(p) != paths.project_settings_file(project)]
        cfg["settings_files"] = files
        config.save(cfg)
    return msgs
