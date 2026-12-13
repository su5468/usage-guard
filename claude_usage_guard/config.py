"""설정 파일(config.json) 읽기/쓰기. 없는 값은 기본값으로 채웁니다."""

from __future__ import annotations

import copy
import json
from typing import Any

from . import paths
from .fsutil import atomic_write_json

DEFAULTS: dict[str, Any] = {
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
    # stop 단계에서 도구 실행을 실제로 막을지 여부.
    "hard_stop": True,
    # stop 단계에서도 허용할 도구 이름 목록 (예: ["TodoWrite"]).
    "stop_allow_tools": [],
    # 설치 전에 settings.json에 있던 ANTHROPIC_BASE_URL (제거할 때 되돌림).
    "previous_base_url": None,
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load() -> dict:
    path = paths.config_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    return _deep_merge(DEFAULTS, data)


def save(cfg: dict) -> None:
    atomic_write_json(paths.config_file(), cfg)


def proxy_url(cfg: dict) -> str:
    return f"http://{cfg['host']}:{cfg['port']}"
