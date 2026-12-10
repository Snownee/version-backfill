"""共享层与适配器共用的解析小工具。

放在这里而不是 `cli.py`，是为了让适配器不必反向 import 命令行模块。
"""

from __future__ import annotations

from typing import Iterable, TypeVar

T = TypeVar("T")


def split_values(value: str | None) -> set[str]:
    """把 ``"a, b ,, c"`` 切成 ``{"a", "b", "c"}``；空白项和空串丢掉。"""
    if not value:
        return set()
    return {item.strip() for item in value.split(",") if item.strip()}


def parse_types(value: str | None) -> frozenset[str] | None:
    """项目类型；``all``（或空值）表示不过滤，返回 None。"""
    if not value:
        return None
    if value.strip().lower() == "all":
        return None
    return frozenset(split_values(value)) or None


def dedupe(values: Iterable[T]) -> list[T]:
    """保序去重。"""
    result: list[T] = []
    for value in values:
        if value not in result:
            result.append(value)
    return result
