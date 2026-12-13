"""파일 위치를 한곳에서 관리합니다.

기본 위치:
  %USERPROFILE%\\.claude\\usage-guard\\   (CLAUDE_CONFIG_DIR가 있으면 그 아래)
테스트나 다른 위치가 필요하면 CLAUDE_USAGE_GUARD_HOME 환경 변수로 바꿀 수 있습니다.
"""

from __future__ import annotations

import os
from pathlib import Path


def claude_dir() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(env).expanduser() if env else Path.home() / ".claude"


def guard_dir() -> Path:
    env = os.environ.get("CLAUDE_USAGE_GUARD_HOME")
    return Path(env).expanduser() if env else claude_dir() / "usage-guard"


def usage_file() -> Path:
    return guard_dir() / "usage.json"


def config_file() -> Path:
    return guard_dir() / "config.json"


def pid_file() -> Path:
    return guard_dir() / "proxy.pid"


def log_file(kind: str = "proxy") -> Path:
    return guard_dir() / f"{kind}.log"


def pause_file() -> Path:
    return guard_dir() / "pause.json"


def state_dir() -> Path:
    return guard_dir() / "state"


def backup_dir() -> Path:
    return guard_dir() / "backups"


def lib_dir() -> Path:
    return guard_dir() / "lib"


def launcher_file() -> Path:
    return guard_dir() / "ug.py"


def user_settings_file() -> Path:
    return claude_dir() / "settings.json"


def user_skills_dir() -> Path:
    return claude_dir() / "skills"


def project_settings_file(project: Path) -> Path:
    # settings.local.json은 보통 git에 올리지 않는 개인 설정 파일입니다.
    return project / ".claude" / "settings.local.json"


def project_skills_dir(project: Path) -> Path:
    return project / ".claude" / "skills"


def startup_dir() -> Path | None:
    """Windows 시작프로그램 폴더. Windows가 아니면 None."""
    if os.name != "nt":
        return None
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def autostart_file() -> Path | None:
    d = startup_dir()
    return d / "claude-usage-guard.cmd" if d else None
