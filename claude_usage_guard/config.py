"""설정 파일(config.json) 읽기/쓰기. 없는 값은 기본값으로 채웁니다."""

from __future__ import annotations

import copy
import json
import math
from typing import Any
from urllib.parse import urlsplit

from . import paths
from .fsutil import atomic_write_json

DEFAULTS: dict[str, Any] = {
    # 사용량을 얻는 방법: auto(조회, 실패하면 프록시) / get_usage(조회만) / proxy(프록시만).
    "source": "auto",
    "poll": {
        "interval_seconds": 300,       # 평소 조회 간격
        "busy_interval_seconds": 120,  # 주의 단계부터의 조회 간격
        "timeout_seconds": 20,
        "max_failures": 3,             # 이만큼 연속 실패하면 프록시로 전환
        "retry_seconds": 1800,         # 프록시로 전환한 뒤 조회를 다시 시도하는 간격
    },
    # Claude 실행 파일 경로. 비워 두면 자동으로 찾습니다.
    "claude_path": None,
    # 프록시가 열릴 주소. 보안상 127.0.0.1(내 컴퓨터) 외에는 허용하지 않습니다.
    "host": "127.0.0.1",
    "port": 8787,
    # 프록시가 요청을 넘겨줄 실제 API 주소.
    "upstream": "https://api.anthropic.com",
    "upstream_timeout_seconds": 600,
    # 단계별 기준(사용률 %). 5시간 창과 7일 창을 따로 둡니다.
    "thresholds": {
        "five_hour": {"warn": 60, "wrapup": 80, "stop": 95},
        "seven_day": {"warn": 70, "wrapup": 90, "stop": 98},
    },
    # 초기화까지 버틸 수 있으면 단계를 낮출지. false면 사용률만 봅니다.
    "pace_aware": True,
    # stop 단계에서 도구 실행을 실제로 막을지 여부.
    "hard_stop": True,
    # stop 단계에서도 허용할 도구 이름 목록 (예: ["TodoWrite"]).
    "stop_allow_tools": [],
    # 설치 전에 settings.json에 있던 ANTHROPIC_BASE_URL (제거할 때 되돌림).
    "previous_base_url": None,
    # 설치할 때 ANTHROPIC_BASE_URL에서 가져온 upstream (제거할 때 기본값으로 되돌리는 데 씀).
    "upstream_from_env": None,
    # 이 프록시가 지금까지 쓴 포트. 포트를 바꿀 때 옛 주소를 다른 게이트웨이로 오해하지 않게 합니다.
    "own_ports": [],
}

SOURCES = ("auto", "get_usage", "proxy")
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "::1")


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def load_checked() -> tuple[dict, list[str]]:
    """설정과 함께, 읽다가 발견한 문제 목록을 돌려줍니다. 문제가 있는 값은 기본값으로 대신합니다."""
    path = paths.config_file()
    try:
        # 메모장이나 PowerShell 5.1로 저장하면 앞에 BOM이 붙으므로 utf-8-sig로 읽습니다.
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return copy.deepcopy(DEFAULTS), []
    except (OSError, ValueError) as exc:
        return copy.deepcopy(DEFAULTS), [f"설정 파일을 읽을 수 없어 기본값을 씁니다: {path} ({exc})"]
    if not isinstance(data, dict):
        return copy.deepcopy(DEFAULTS), [f"설정 파일 형식이 예상과 달라 기본값을 씁니다: {path}"]

    cfg = _deep_merge(DEFAULTS, data)
    problems = []
    if not isinstance(cfg["port"], int) or isinstance(cfg["port"], bool) or not 0 < cfg["port"] < 65536:
        problems.append(f"port 값이 올바르지 않아 기본값을 씁니다: {cfg['port']!r}")
        cfg["port"] = DEFAULTS["port"]
    if cfg["source"] not in SOURCES:
        problems.append(f"source 값은 {', '.join(SOURCES)} 중 하나여야 합니다. auto로 봅니다: {cfg['source']!r}")
        cfg["source"] = "auto"
    if not isinstance(cfg["pace_aware"], bool):
        problems.append(f"pace_aware 값은 true나 false여야 합니다. 기본값을 씁니다: {cfg['pace_aware']!r}")
        cfg["pace_aware"] = DEFAULTS["pace_aware"]
    if not isinstance(cfg["poll"], dict):
        problems.append("poll 형식이 올바르지 않아 기본값을 씁니다.")
        cfg["poll"] = dict(DEFAULTS["poll"])
    for name, default in DEFAULTS["poll"].items():
        if not _is_number(cfg["poll"][name]) or cfg["poll"][name] <= 0:
            problems.append(f"poll.{name} 값이 0보다 큰 숫자가 아니라서 기본값을 씁니다: {cfg['poll'][name]!r}")
            cfg["poll"][name] = default
    if not isinstance(cfg["thresholds"], dict):
        problems.append("thresholds 형식이 올바르지 않아 기본값을 씁니다.")
        cfg["thresholds"] = copy.deepcopy(DEFAULTS["thresholds"])
    for window, defaults in DEFAULTS["thresholds"].items():
        values = cfg["thresholds"][window]
        if not isinstance(values, dict):
            problems.append(f"thresholds.{window} 형식이 올바르지 않아 기본값을 씁니다.")
            cfg["thresholds"][window] = dict(defaults)
            continue
        for level, default in defaults.items():
            if not _is_number(values[level]):
                problems.append(f"thresholds.{window}.{level} 값이 숫자가 아니라서 기본값을 씁니다: {values[level]!r}")
                values[level] = default
    return cfg, problems


def load() -> dict:
    return load_checked()[0]


def load_for_update() -> dict:
    """고쳐서 다시 저장할 설정을 읽습니다. 문제가 있으면 사용자 값을 덮어쓰지 않도록 멈춥니다."""
    cfg, problems = load_checked()
    if problems:
        raise SystemExit("config.json을 먼저 고쳐 주세요 (아무것도 바꾸지 않았습니다):\n  " + "\n  ".join(problems))
    return cfg


def save(cfg: dict) -> None:
    atomic_write_json(paths.config_file(), cfg)


def proxy_url(cfg: dict) -> str:
    return f"http://{cfg['host']}:{cfg['port']}"


def is_own_url(cfg: dict, url: str | None) -> bool:
    """이 프록시의 현재 또는 예전 주소인지."""
    if not url:
        return False
    if url.rstrip("/") == proxy_url(cfg):
        return True
    try:
        parts = urlsplit(url)
        return (parts.scheme == "http" and parts.hostname in LOOPBACK_NAMES
                and parts.port in (cfg.get("own_ports") or []))
    except ValueError:
        return False
