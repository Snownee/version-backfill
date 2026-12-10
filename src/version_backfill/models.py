"""跨平台共用的数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping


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


@dataclass(frozen=True)
class Candidate:
    """一条待执行的修改。"""

    project: Project
    release: Release
    planned: tuple[str, ...]
    payload: Mapping[str, Any]
    url: str = ""
    note: str = ""
    #: 把 release 还原到写入前状态的载荷（--undo 用）。空表示平台不记录。
    revert: Mapping[str, Any] = field(default_factory=dict)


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
