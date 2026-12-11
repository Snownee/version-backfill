"""共享层与适配器共用的解析小工具。

放在这里而不是 `cli.py`，是为了让适配器不必反向 import 命令行模块。
"""

from __future__ import annotations

import calendar
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Iterable, TypeVar

T = TypeVar("T")

#: 跨平台统一的项目类型词表。
#:
#: 命令行的 ``--types`` 只认这套名字（外加 ``all``）；各适配器负责翻译成自己平台的
#: 取值（CurseForge 用 ``classSlug``，见 ``CLASS_SLUGS``）。统一词表是为了让
#: ``--types datapack`` 在两个平台上是同一个意思，而不是在一个平台静默筛出 0 个。
PROJECT_KINDS = frozenset({"mod", "modpack", "resourcepack", "shader", "datapack"})

#: 发布类型（渠道）词表；两个平台的数值/字符串取值由各适配器翻译。
VERSION_TYPES = frozenset({"release", "beta", "alpha"})

#: 渠道的高低次序：只允许往上调（alpha → beta → release）。
#:
#: 单列一张表而不是比较字符串：``release`` 与 ``alpha`` 的字典序毫无意义，而“只允许
#: 升级”这条策略必须在参数解析阶段就失败，不能等到写了一半才发现方向反了。
CHANNEL_RANK = {"alpha": 0, "beta": 1, "release": 2}

#: loader 词表（统一小写，精确匹配）。
#:
#: 精确匹配是刻意的：``forge`` 与 ``neoforge`` 必须分开，前缀匹配会把它们并成一条流。
#: 两个平台给的写法不同（Modrinth 是小写列表，CurseForge 是 ``Forge``/``NeoForge``
#: 这样的标签），归一化在这里做一次，promotion 只认归一化后的名字。
LOADERS = frozenset({"forge", "fabric", "neoforge", "quilt", "rift", "liteloader"})

#: 认不出 loader 的发布（数据包、资源包之类）归到这条流；空串是有意的哨兵。
NO_LOADER = ""


def normalize_loaders(values) -> frozenset[str]:
    """把平台给的 loader 取值归一成词表内的名字；认不出时归入“无 loader”流。

    返回集合永远非空：否则一个没有 loader 概念的发布会从所有流里消失，而且不会有
    任何提示——那是这个工具最不想要的失败方式。
    """
    names = {
        str(value).strip().lower()
        for value in values or ()
        if str(value).strip()
    }
    known = frozenset(name for name in names if name in LOADERS)
    return known or frozenset({NO_LOADER})

#: 相对时间：``7d`` / ``2w`` / ``3mo`` / ``1y``，一律从“现在”往前数。
_RELATIVE_TIME = re.compile(r"^(\d+)(d|w|mo|y)$")
#: 只写日期（按 UTC 的一天处理）。
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
#: 小数秒：Python 3.9 的 ``fromisoformat`` 只吃 3 位或 6 位，先补齐成 6 位。
_FRACTION = re.compile(r"\.(\d+)")


def split_values(value: str | None) -> set[str]:
    """把 ``"a, b ,, c"`` 切成 ``{"a", "b", "c"}``；空白项和空串丢掉。"""
    if not value:
        return set()
    return {item.strip() for item in value.split(",") if item.strip()}


def parse_types(value: str | None) -> frozenset[str] | None:
    """项目类型；``all``（或空值）表示不过滤，返回 None。

    统一转小写：Modrinth 的 ``project_type`` 和 CurseForge 的 ``classSlug`` 都是小写，
    用户写 ``MOD`` 不该筛出 0 个项目。
    """
    if not value:
        return None
    if value.strip().lower() == "all":
        return None
    return frozenset(item.lower() for item in split_values(value)) or None



def dedupe(values: Iterable[T]) -> list[T]:
    """保序去重。"""
    result: list[T] = []
    for value in values:
        if value not in result:
            result.append(value)
    return result


def as_int(value) -> int | None:
    """尽力把平台返回值转成整数；转不了返回 None（当作“没有这个指标”）。"""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_timestamp(value) -> datetime | None:
    """把平台返回的时间戳解析成 UTC 时间；解析不了返回 None。

    两个平台的格式并不完全统一（``...Z``、3 位或 6 位小数，实测 CurseForge 甚至给过
    2 位），而 Python 3.9 的 ``fromisoformat`` 只接受 3 位或 6 位小数，所以先把小数
    位补齐。缺少时区的时间按 UTC 解释。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    text = _FRACTION.sub(
        lambda match: "." + (match.group(1) + "000000")[:6], text, count=1
    )
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_time_bound(
    value: str | None, now: datetime, *, end: bool = False
) -> datetime | None:
    """解析 ``--updated-since`` / ``--updated-until`` 的一个边界；解析不了返回 None。

    接受三种写法：

    * 相对现在：``7d``、``2w``、``3mo``、``1y``（都往前数；作为上界时表示“X 之前”）；
    * 只写日期：``2026-06-30``。作下界取当天 00:00，作上界取当天最后一刻（含这一天）；
    * 完整 ISO 时间：``2026-06-30T12:00:00Z``。

    一律按 UTC 解释：平台上存的就是 UTC，本地时区只影响显示。
    """
    text = (value or "").strip()
    if not text:
        return None
    relative = _RELATIVE_TIME.fullmatch(text.lower())
    if relative:
        return _shift_back(now, int(relative.group(1)), relative.group(2))
    if _DATE_ONLY.fullmatch(text):
        try:
            day = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        return day + timedelta(days=1) - timedelta(microseconds=1) if end else day
    return parse_timestamp(text)


def _shift_back(now: datetime, count: int, unit: str) -> datetime:
    if unit == "d":
        return now - timedelta(days=count)
    if unit == "w":
        return now - timedelta(weeks=count)
    if unit == "y":
        return _shift_months(now, 12 * count)
    return _shift_months(now, count)  # "mo"


def _shift_months(moment: datetime, months: int) -> datetime:
    """往前推 N 个日历月；日超出目标月长度时取月末（1/31 往前一个月是 12/31）。"""
    total = moment.year * 12 + moment.month - 1 - months
    year, month = divmod(total, 12)
    month += 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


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
