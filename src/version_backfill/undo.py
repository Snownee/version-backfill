"""从操作日志还原：找出确实尝试过写入的记录。

`--undo` 的输入是 apply 运行时写的 JSONL 日志。日志里有两类事件：
`candidate`（计划改动，包含写入前的标签和还原载荷）和 `apply_start` /
`apply_result`（真正发出去的写入）。只有真正尝试过的写入才值得还原——用户取消、
或者写入前就报错的记录，线上什么都没变。
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping


class UndoError(Exception):
    """日志读不出来，或者根本不是本工具写的。"""


def load_records(path: str) -> list[dict]:
    """读入 JSONL 日志；空行忽略，坏行报出行号。"""
    try:
        # utf-8-sig：日志被记事本或 PowerShell 重写过时可能带 BOM，别因此读不了。
        with open(path, encoding="utf-8-sig") as handle:
            lines = handle.readlines()
    except OSError as exc:
        raise UndoError(str(exc)) from None

    records: list[dict] = []
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise UndoError(f"line {number}: {exc}") from None
        if not isinstance(record, dict):
            raise UndoError(f"line {number}: not a JSON object")
        records.append(record)

    if not records:
        raise UndoError("the log is empty")
    return records


def _key(record: Mapping[str, Any]) -> tuple[str, str]:
    return str(record.get("platform") or ""), str(record.get("release_id") or "")


def undoable_events(records: Iterable[Mapping[str, Any]]) -> list[dict]:
    """返回需要还原的 ``candidate`` 事件，按日志顺序、每个 release 取第一条。

    只保留同时有 ``apply_start`` 的 release：日志在写之前取消或写前就失败的记录
    线上没有变化，还原它们只会白写一次。

    同一个 release 出现多次时保留第一条——那才是写入前的状态；正常情况下一个日
    志文件里不会重复。
    """
    planned: dict[tuple[str, str], dict] = {}
    attempted: set[tuple[str, str]] = set()
    results: dict[tuple[str, str], str] = {}

    for record in records:
        event = record.get("event")
        if event == "candidate":
            planned.setdefault(_key(record), dict(record))
        elif event == "apply_start":
            attempted.add(_key(record))
        elif event == "apply_result":
            results[_key(record)] = str(record.get("result") or "")

    events: list[dict] = []
    for key, record in planned.items():
        if key not in attempted:
            continue
        record = dict(record)
        record["apply_result"] = results.get(key, "")
        events.append(record)
    return events


def attempted_count(records: Iterable[Mapping[str, Any]]) -> int:
    """日志里实际尝试过的写入数量（用于提示“有 N 条记录无法还原”）。"""
    return len({_key(record) for record in records if record.get("event") == "apply_start"})
