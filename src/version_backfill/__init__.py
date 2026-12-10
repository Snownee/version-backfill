"""跨平台 Minecraft 版本标签补齐工具。"""

from __future__ import annotations

from ._version import __version__
from .cli import main

__all__ = ["main", "__version__"]
