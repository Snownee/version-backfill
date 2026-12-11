"""版本号的唯一来源。

``pyproject.toml`` 通过 ``[tool.setuptools.dynamic]`` 读这里的 ``__version__``，
CLI 的 ``--version`` 也从这里取，避免两处各写一个数字。
"""

from __future__ import annotations

__version__ = "0.11.0"
