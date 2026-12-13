"""claude-usage-guard 설치 스크립트.

사용법 (압축을 푼 폴더에서):
    uv run --no-project install.py                  # 설치 (python install.py도 됩니다)
    uv run --no-project install.py --source proxy   # 항상 프록시로 사용량을 읽기
    uv run --no-project install.py --help
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from claude_usage_guard.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(["install"] + sys.argv[1:]))
