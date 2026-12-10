"""内置平台注册。

新增平台步骤：
1. 在本目录新建 <platform>.py，继承 base.PlatformAdapter；
2. 用 registry.register 装饰类（或手动调用）；
3. 在下面 import 该模块，使其被加载。
"""

from __future__ import annotations

from .base import PlatformAdapter, PlatformError, UsageError
from .registry import available, get_platform, register

# 导入即注册
from . import modrinth as _modrinth  # noqa: E402,F401
from . import curseforge as _curseforge  # noqa: E402,F401

__all__ = [
    "PlatformAdapter",
    "PlatformError",
    "UsageError",
    "available",
    "get_platform",
    "register",
]
