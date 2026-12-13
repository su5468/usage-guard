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
WINDOW_SECONDS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}
# 최근 속도를 재는 기간. 7일 창은 쉬는 시간까지 포함하도록 하루로 봅니다.
# 짧게 재면 지금 작업 중인 속도가 며칠 내내 이어진다고 예상하게 됩니다.
RECENT_SECONDS = {"five_hour": 30 * 60, "seven_day": 24 * 3600}
RECENT_MIN_SECONDS = {"five_hour": 4 * 60, "seven_day": 6 * 3600}  # 이보다 짧은 간격으로는 속도를 재지 않음
HISTORY_STEP = {"five_hour": 60, "seven_day": 30 * 60}             # 기록 간격 (자주 기록해도 솎아 냄)
# 초기화까지 버틸 수 있을 때 낮출 단계. 7일 창은 예상이 틀리면 몇 시간씩 막히므로 한 단계만 낮춥니다.
RELAXED = {
    "five_hour": {"warn": "ok", "wrapup": "warn", "stop": "warn"},
    "seven_day": {"warn": "ok", "wrapup": "warn", "stop": "wrapup"},
}
GRACE_SECONDS = 10 * 60       # 5시간 창의 초기화가 이만큼 남으면 막지 않음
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
    new["history"] = _history(previous, new)
    return new


def _same_window(a, b) -> bool:
    """초기화 시각이 같은 창인지. 조회와 헤더의 시각은 조금 다를 수 있습니다."""
    a, b = _float(a), _float(b)
    return a is not None and b is not None and abs(a - b) < 120


def _points(snap: dict | None, key: str) -> list[list[float]]:
    """한 창의 [시각, 사용률] 기록. 형식이 이상한 값은 버립니다."""
    history = (snap or {}).get("history")
    entry = history.get(key) if isinstance(history, dict) else None
    points = entry.get("points") if isinstance(entry, dict) else None
    if not isinstance(points, list):
        return []
    parsed = [(_float(p[0]), _float(p[1])) for p in points if isinstance(p, list) and len(p) == 2]
    return [[t, v] for t, v in parsed if t is not None and v is not None]


def _history(previous: dict | None, new: dict) -> dict:
    """최근 속도를 재기 위해 창마다 최근 사용률을 남깁니다. 초기화되면 새로 시작합니다."""
    now = _float(new.get("updated_epoch")) or time.time()
    old = (previous or {}).get("history")
    out = {}
    for key, window in new["windows"].items():
        if key not in RECENT_SECONDS:
            continue
        entry = old.get(key) if isinstance(old, dict) else None
        points = []
        if isinstance(entry, dict) and _same_window(entry.get("resets_at"), window.get("resets_at")):
            points = [p for p in _points(previous, key) if 0 <= now - p[0] <= RECENT_SECONDS[key]]
        pct = _float(window.get("used_percentage"))
        if pct is not None and (not points or now - points[-1][0] >= HISTORY_STEP[key]):
            points.append([round(now, 1), pct])
        out[key] = {"resets_at": window.get("resets_at"), "points": points}
    return out


def _pace(snap: dict, key: str, pct: float, resets_at, now: float) -> dict | None:
    """지금 속도로 초기화 때 몇 %가 될지 예상합니다. 잴 수 없으면 None.

    속도는 이번 창의 평균과 최근(RECENT_SECONDS) 중 빠른 쪽입니다. 평균만 보면 방금 급증한 상황을 놓칩니다.
    """
    length, resets_at = WINDOW_SECONDS.get(key), _float(resets_at)
    measured = min(_float(snap.get("updated_epoch")) or now, now)
    if length is None or resets_at is None:
        return None
    left = resets_at - measured
    elapsed = length - left
    if left <= 0 or elapsed <= 0:
        return None
    rate = pct / elapsed
    recent = [p for p in _points(snap, key) if RECENT_MIN_SECONDS[key] <= measured - p[0] <= RECENT_SECONDS[key]]
    if recent:
        rate = max(rate, (pct - recent[0][1]) / (measured - recent[0][0]))
    projected = pct + rate * left
    return {
        "projected": projected,
        "limit_at": measured + (100 - pct) / rate if pct < 100 <= projected else None,
        # 창 초반에는 조금만 써도 예상치가 크게 튀므로 보여 주지 않습니다.
        "reliable": elapsed >= length * 0.1,
    }


def _relax(base: str, key: str, pct: float, pace: dict | None, resets_at, now: float) -> tuple[str, str | None]:
    """초기화까지 버틸 수 있거나 초기화가 코앞이면 단계를 낮춥니다. (단계, 낮춘 이유)"""
    if base == "ok":
        return base, None
    if pace and pace["projected"] < 100:
        return RELAXED[key][base], "pace"
    left = (_float(resets_at) or 0.0) - now
    # 100%를 넘으면 추가 요금이 나가는 계정도 있으므로 그 전까지만 봐줍니다.
    if key == "five_hour" and pct < 100 and 0 < left <= GRACE_SECONDS and base != "warn":
        return "warn", "reset_soon"
    return base, None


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
    """기록된 사용량을 기준과 비교해 단계를 정합니다.

    base_level은 사용률만 본 단계이고, level은 초기화까지 버틸 수 있는지를 반영한 최종 단계입니다.
    """
    now = time.time() if now is None else now
    result: dict = {"level": "unknown", "base_level": "unknown", "windows": {}, "age_seconds": None, "status": None}
    if not snap:
        return result
    rejected = _still_rejected(snap, now)
    if not snap.get("windows") and not rejected:
        return result

    result["status"] = snap.get("status")
    if snap.get("updated_epoch"):
        result["age_seconds"] = int(now - float(snap["updated_epoch"]))

    overall = overall_base = "ok"
    pace_aware = cfg.get("pace_aware", True)
    for key, window in (snap.get("windows") or {}).items():
        pct = float(window.get("used_percentage") or 0.0)
        resets_at = window.get("resets_at")
        reset_passed = bool(resets_at and now >= float(resets_at))
        if reset_passed:
            # 초기화 시각이 지났으면 그 창은 새로 시작된 것으로 봅니다.
            pct = 0.0
        thresholds = cfg.get("thresholds", {}).get(key, {})
        base = level = _level_for(pct, thresholds)
        pace = relaxed = None
        if pace_aware and not reset_passed:
            pace = _pace(snap, key, pct, resets_at, now)
            level, relaxed = _relax(base, key, pct, pace, resets_at, now)
        shown = pace if pace and pace["reliable"] else None
        result["windows"][key] = {
            "used_percentage": pct,
            "resets_at": resets_at,
            "reset_passed": reset_passed,
            "level": level,
            "base_level": base,
            "relaxed_by": relaxed,
            "projected_percentage": round(shown["projected"], 1) if shown else None,
            "limit_at": int(shown["limit_at"]) if shown and shown["limit_at"] else None,
        }
        if RANK[base] > RANK[overall_base]:
            overall_base = base
        if RANK[level] > RANK[overall]:
            overall = level

    # 서버가 이미 막았다고 알려 주면 초기화될 때까지 그대로 따릅니다.
    if rejected:
        overall = overall_base = "stop"
    result["level"], result["base_level"] = overall, overall_base
    return result


def _fmt_left(seconds: float) -> str:
    hours, rem = divmod(int(seconds) // 60, 60)
    return f"{hours}시간 {rem}분" if hours else f"{rem}분"


def _fmt_pace(w: dict, now: float) -> str:
    """예상과, 단계를 낮췄다면 그 이유."""
    text = ""
    if w.get("limit_at"):
        text = f" · 이 속도면 약 {_fmt_left(max(0, w['limit_at'] - now))} 뒤 한도 도달"
    elif w.get("projected_percentage") is not None and w["projected_percentage"] < 100:
        text = f" · 이 속도면 초기화 때 약 {w['projected_percentage']:.0f}%"
    reason = {"pace": "초기화까지 버틸 수 있어", "reset_soon": "곧 초기화되어"}.get(w.get("relaxed_by"))
    if reason:
        text += f" ({LEVEL_LABEL[w['base_level']]} 기준을 넘었지만 {reason} 단계를 낮춤)"
    return text


def _fmt_reset(resets_at, now: float) -> str:
    if not resets_at:
        return "초기화 시각 모름"
    remain = int(float(resets_at) - now)
    when = datetime.fromtimestamp(float(resets_at)).strftime("%m/%d %H:%M")
    if remain <= 0:
        return f"초기화됨({when})"
    return f"초기화 {when} ({_fmt_left(remain)} 남음)"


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
            f"{_fmt_reset(w['resets_at'], now)} · {LEVEL_LABEL[w['level']]}{_fmt_pace(w, now)}"
        )
    age = ev.get("age_seconds")
    age_txt = f" (마지막 기록 {age // 60}분 전)" if age is not None else ""
    lines.append(f"전체 단계: {ev['level']} ({LEVEL_LABEL[ev['level']]}){age_txt}")
    return lines
