"""跨平台共用的数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

#: Candidate.field 的两个取值：补游戏版本标签，或改发布类型（渠道）。
#:
#: 用常量而不是散落的字符串：``--undo``、读回校验和 --json 都靠这个字段分派，拼错一次
#: 就会走到另一条写入路径上。
TAG_FIELD = "game_versions"
CHANNEL_FIELD = "version_type"


@dataclass(frozen=True)
class Project:
    """一个平台上的项目（模组/整合包/资源包……）。"""

    platform: str
    id: str
    slug: str
    title: str
    url: str
    kind: str
    #: 项目指标，供 ``--min-downloads`` / ``--updated-*`` 使用。平台不提供时保持 None
    #: （命令行会在筛不到之前指出哪个平台给不出这个指标）。
    downloads: int | None = None
    updated: datetime | None = None


@dataclass(frozen=True)
class Release:
    """一个可发布的文件/版本。"""

    platform: str
    project_id: str
    id: str
    label: str
    status: str
    current: tuple[str, ...]
    #: 当前发布类型（release / beta / alpha）。改发布类型时它是“写入前的值”，
    #: 也是 --undo 要还原的目标。
    channel: str = ""
    #: 归一化后的 loader 集合（见 ``util.normalize_loaders``）；选择“每个 loader 的
    #: 最新发布”时用。
    loaders: frozenset[str] = frozenset()
    #: 发布时间；没有它就证明不了“最新”，不会被选为候选。
    published: datetime | None = None


@dataclass(frozen=True)
class Candidate:
    """一条待执行的修改。"""

    project: Project
    release: Release
    #: ``field`` 为 ``game_versions`` 时是写入后的标签，为 ``version_type`` 时是写入后
    #: 应有的标签（通常与当前相同；显式补 environment 时会多出它），读回校验用。
    planned: tuple[str, ...]
    payload: Mapping[str, Any]
    url: str = ""
    note: str = ""
    #: 把 release 还原到写入前状态的载荷（--undo 用）。空表示平台不记录。
    #: 改发布类型时它同时是“写入前的标签快照”（CurseForge 整表回写要原样带回）。
    revert: Mapping[str, Any] = field(default_factory=dict)
    #: 这条改动作用在哪个字段上：``TAG_FIELD`` 或 ``CHANNEL_FIELD``。
    field: str = TAG_FIELD
    #: 改发布类型时：这个发布是哪些 ``(游戏版本, loader)`` 的最新。
    latest_for: tuple[tuple[str, str], ...] = ()
    #: 改发布类型时读回校验要期望的标签 ID（CurseForge 补 environment 时会与写入前
    #: 不同）。空表示用 ``revert`` 里记录的那份快照。
    expected_tag_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class ChannelState:
    """一个发布当前的渠道与标签，读回校验用。"""

    channel: str
    tags: frozenset[str]
    #: 平台原生的标签 ID（CurseForge 才有）；比较它比比较名字更严格。
    tag_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class Query:
    """本次任务在平台之间通用的筛选条件。

    平台专属的筛选（版本状态、项目身份、environment……）由各适配器从命令行参数里
    自己读，共享层不需要知道它们。
    """

    targets: tuple[str, ...]
    sources: frozenset[str]
    #: 只处理这些发布类型（release / beta / alpha）；None 表示不过滤。
    version_types: frozenset[str] | None = None
    #: 改发布类型模式下的目标渠道；None 表示这是普通的补标签模式。
    target_channel: str | None = None
    #: 改发布类型模式下的发布年龄下限（``--min-age`` 解析成的截止时刻）：最新一次发布
    #: 必须发布在这一刻或更早。None 表示不按年龄筛。
    published_before: datetime | None = None
