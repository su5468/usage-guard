"""기록 파일. 프록시는 proxy.log, 훅은 hooks.log에 남깁니다 (각각 최대 1MB × 3개).

여러 프로세스가 같은 파일을 쓰다 순환(rotate)이 실패해도 Claude Code 작업에는
영향이 없도록 로그 오류는 조용히 무시합니다.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from . import paths

logging.raiseExceptions = False


def get_logger(kind: str = "proxy") -> logging.Logger:
    logger = logging.getLogger(f"claude_usage_guard.{kind}")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        path = paths.guard_dir() / f"{kind}.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = RotatingFileHandler(
            str(path), maxBytes=1_000_000, backupCount=2, encoding="utf-8", delay=True
        )
    except OSError:
        handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(process)d] %(message)s"))
    logger.addHandler(handler)
    return logger
