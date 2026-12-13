"""사용량 헤더 해석, 기록, 단계 판정.

Claude 구독 로그인으로 보낸 요청의 응답에는 이런 헤더가 붙습니다 (공식 문서에는 없는 내부 사항):
  anthropic-ratelimit-unified-status: allowed
  anthropic-ratelimit-unified-5h-utilization: 0.4213   (0~1 비율)
  anthropic-ratelimit-unified-5h-reset: 1765944000      (유닉스 시각, 초)
  anthropic-ratelimit-unified-7d-utilization: 0.3068
  anthropic-ratelimit-unified-7d-reset: ...
헤더 이름이 바뀌어도 원본은 raw에 그대로 남겨서 나중에 확인할 수 있게 합니다.
"""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import Iterable, Mapping

from . import paths
from .fsutil import atomic_write_json, read_json

PREFIX = "anthropic-ratelimit-"
WINDOWS = (("five_hour", "5h"), ("seven_day", "7d"))
LEVELS = ("ok", "warn", "wrapup", "stop")
REJECTED = ("rejected", "rate_limited", "blocked")
REJECTED_MAX_AGE = 5 * 3600  # 초기화 시각을 모를 때 거부 상태를 믿는 최대 시간
RANK = {"unknown": -1, "ok": 0, "warn": 1, "wrapup": 2, "stop": 3}
WINDOW_LABEL = {"five_hour": "5시간", "seven_day": "7일"}
LEVEL_LABEL = {"unknown": "데이터 없음", "ok": "정상", "warn": "주의", "wrapup": "마무리", "stop": "중단"}


def _float(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _int(value) -> int | None:
    f = _float(value)
    return int(f) if f is not None else None


def extract(headers: Iterable[tuple[str, str]] | Mapping[str, str]) -> dict | None:
    """응답 헤더에서 사용량 정보를 뽑습니다. 구독 사용량 헤더가 없으면 None."""
    items = headers.items() if isinstance(headers, Mapping) else headers
    raw = {k.lower(): v for k, v in items if k.lower().startswith(PREFIX)}
    if not any(k.startswith(PREFIX + "unified-") for k in raw):
        return None

    snap: dict = {
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "updated_epoch": time.time(),
        "source": "proxy",
        "status": raw.get(PREFIX + "unified-status"),
        "representative_claim": raw.get(PREFIX + "unified-representative-claim"),
        "resets_at": _int(raw.get(PREFIX + "unified-reset")),
        "windows": {},
        "raw": raw,
    }
    for key, abbrev in WINDOWS:
        base = f"{PREFIX}unified-{abbrev}-"
        util = _float(raw.get(base + "utilization"))
        if util is None:
            remaining = _float(raw.get(base + "remaining"))
            if remaining is not None:
                util = 1.0 - remaining
        if util is None:
            continue
        snap["windows"][key] = {
            "used_percentage": round(util * 100, 1),
            "resets_at": _int(raw.get(base + "reset")),
            "status": raw.get(base + "status"),
        }
    return snap


def merge(previous: dict | None, new: dict) -> dict:
    """새 응답에 한쪽 창 정보가 빠져 있으면 이전 값을 유지합니다."""
    if previous and isinstance(previous.get("windows"), dict):
        for key, value in previous["windows"].items():
            new["windows"].setdefault(key, value)
    return new


def read_snapshot() -> dict | None:
    data = read_json(paths.usage_file())
    return data if isinstance(data, dict) else None


def write_snapshot(snap: dict) -> None:
    atomic_write_json(paths.usage_file(), snap)


def _level_for(pct: float, thresholds: Mapping[str, float]) -> str:
    level = "ok"
    for name in ("warn", "wrapup", "stop"):
        limit = thresholds.get(name)
        if limit is not None and pct >= float(limit):
            level = name
    return level


def _still_rejected(snap: dict, now: float) -> bool:
    """서버가 막았다고 알려 줬고, 그 한도가 아직 초기화되지 않았는지."""
    if str(snap.get("status") or "").lower() not in REJECTED:
        return False
    windows = snap.get("windows") or {}
    claimed = windows.get(snap.get("representative_claim")) or {}
    resets_at = _float(snap.get("resets_at")) or _float(claimed.get("resets_at"))
    if resets_at is None:
        resets_at = max((_float(w.get("resets_at")) or 0.0 for w in windows.values()), default=0.0)
    if resets_at:
        return now < resets_at
    return now - (_float(snap.get("updated_epoch")) or 0.0) < REJECTED_MAX_AGE


def evaluate(snap: dict | None, cfg: dict, now: float | None = None) -> dict:
    """기록된 사용량을 기준과 비교해 단계를 정합니다."""
    now = time.time() if now is None else now
    result: dict = {"level": "unknown", "windows": {}, "age_seconds": None, "status": None}
    if not snap:
        return result
    rejected = _still_rejected(snap, now)
    if not snap.get("windows") and not rejected:
        return result

    result["status"] = snap.get("status")
    if snap.get("updated_epoch"):
        result["age_seconds"] = int(now - float(snap["updated_epoch"]))

    overall = "ok"
    for key, window in (snap.get("windows") or {}).items():
        pct = float(window.get("used_percentage") or 0.0)
        resets_at = window.get("resets_at")
        reset_passed = bool(resets_at and now >= float(resets_at))
        if reset_passed:
            # 초기화 시각이 지났으면 그 창은 새로 시작된 것으로 봅니다.
            pct = 0.0
        thresholds = cfg.get("thresholds", {}).get(key, {})
        level = _level_for(pct, thresholds)
        result["windows"][key] = {
            "used_percentage": pct,
            "resets_at": resets_at,
            "reset_passed": reset_passed,
            "level": level,
        }
        if RANK[level] > RANK[overall]:
            overall = level

    # 서버가 이미 막았다고 알려 주면 초기화될 때까지 그대로 따릅니다.
    if rejected:
        overall = "stop"
    result["level"] = overall
    return result


def _fmt_reset(resets_at, now: float) -> str:
    if not resets_at:
        return "초기화 시각 모름"
    remain = int(float(resets_at) - now)
    when = datetime.fromtimestamp(float(resets_at)).strftime("%m/%d %H:%M")
    if remain <= 0:
        return f"초기화됨({when})"
    hours, rem = divmod(remain // 60, 60)
    left = f"{hours}시간 {rem}분" if hours else f"{rem}분"
    return f"초기화 {when} ({left} 남음)"


def summary_lines(ev: dict, now: float | None = None) -> list[str]:
    """사람과 Claude가 함께 읽을 짧은 요약."""
    now = time.time() if now is None else now
    if ev["level"] == "unknown":
        return ["사용량 데이터가 아직 없습니다 (프록시를 거친 응답이 오면 기록됩니다)."]
    lines = []
    for key, _ in WINDOWS:
        w = ev["windows"].get(key)
        if not w:
            continue
        lines.append(
            f"{WINDOW_LABEL[key]}: {w['used_percentage']:.1f}% 사용 · "
            f"{_fmt_reset(w['resets_at'], now)} · {LEVEL_LABEL[w['level']]}"
        )
    age = ev.get("age_seconds")
    age_txt = f" (마지막 기록 {age // 60}분 전)" if age is not None else ""
    lines.append(f"전체 단계: {ev['level']} ({LEVEL_LABEL[ev['level']]}){age_txt}")
    return lines
