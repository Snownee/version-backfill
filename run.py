#!/usr/bin/env python
"""Run the CLI straight from a checkout, without installing.

Usage: ``python run.py --target 1.21.4 --sources 1.21.3 --dry-run``

等价于 ``python -m version_backfill ...``（安装后）。本脚本只负责把 ``src`` 放进
``sys.path``，实现都在包里。
"""

import os
import sys

if __name__ == "__main__":
    root = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.join(root, "src"))

    from version_backfill.cli import main  # noqa: E402

    sys.exit(main())
