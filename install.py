"""claude-usage-guard 설치 스크립트.

사용법 (압축을 푼 폴더에서):
    python install.py              # 전체 설치 (권장 순서는 README 참고)
    python install.py --no-env     # 프록시·훅·스킬만 설치하고 Claude Code 연결은 나중에
    python install.py --help
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from claude_usage_guard.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(["install"] + sys.argv[1:]))
