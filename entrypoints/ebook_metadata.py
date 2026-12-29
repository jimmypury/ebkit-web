#!/usr/bin/env python3
"""从源码目录运行与 ebook-metadata 相同的命令。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ebkit.cli.metadata import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main())
