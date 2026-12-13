"""파일 관련 작은 도구들."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


def atomic_write_json(path: Path, data: Any) -> None:
    """임시 파일에 쓴 뒤 교체해서, 읽는 쪽이 반쯤 쓰인 파일을 보지 않게 합니다."""
    import shutil  # 훅은 대부분 쓰기 없이 끝나므로 필요할 때만 불러옵니다.
    import tempfile

    # 설정 파일을 dotfiles 저장소 등에 심볼릭 링크로 걸어 둔 경우, 링크를 지우지 않고 원본을 고칩니다.
    path = Path(os.path.realpath(str(path)))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        if path.exists():
            shutil.copymode(str(path), tmp)
        # Windows에서는 다른 프로세스가 파일을 읽는 순간 교체가 실패할 수 있어 몇 번 재시도합니다.
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def read_json(path: Path) -> Any:
    """파일이 없거나 깨져 있으면 None."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def code_fingerprint() -> str:
    """이 패키지 코드의 지문. 실행 중인 프록시가 예전 코드인지 가려내는 데 씁니다."""
    import hashlib

    digest = hashlib.sha256()
    for path in sorted(Path(__file__).resolve().parent.glob("*.py")):
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]
