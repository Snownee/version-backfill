"""共享层与适配器共用的解析小工具。

放在这里而不是 `cli.py`，是为了让适配器不必反向 import 命令行模块。
"""

from __future__ import annotations

import os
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


def read_token_file(path: str) -> str:
    """读令牌文件，去掉首尾空白（含换行）；读不了或内容为空就抛异常。

    抛 ``OSError``（文件不可读）或 ``ValueError``（内容为空），由调用方翻译成
    ``UsageError``——util 不能 import platforms，那会绕成循环导入。

    ``utf-8-sig``：Windows 上的编辑器常给文件加 BOM，别因此把令牌读坏。
    """
    with open(path, encoding="utf-8-sig") as handle:
        token = handle.read().strip()
    if not token:
        raise ValueError("the file is empty")
    return token


def resolve_token(path: str | None, env_name: str) -> str | None:
    """令牌来源：显式指定的文件优先，其次环境变量。

    命令行只传路径，令牌本身永远不经过 argv——它会被 shell 历史、进程列表和 CI
    日志同时记住。
    """
    if path:
        return read_token_file(path)
    return (os.environ.get(env_name) or "").strip() or None
