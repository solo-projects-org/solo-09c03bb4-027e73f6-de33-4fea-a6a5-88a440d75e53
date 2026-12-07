#!/usr/bin/env python3
"""重新生成仓库 samples/ 下的样例文件。

用法：python3 tools/generate_samples.py [--out DIR]
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.sample_data import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
