"""跨平台共用的数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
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
    status: str = ""
    role: str = ""


@dataclass(frozen=True)
class Release:
    """一个可发布的文件/版本。"""

    platform: str
    project_id: str
    id: str
    label: str
    status: str
    current: tuple[str, ...]
    url: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)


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
    """本次任务的筛选条件。"""

    targets: tuple[str, ...]
    sources: frozenset[str]
    types: frozenset[str] | None
    modrinth_statuses: frozenset[str]
    curseforge_statuses: frozenset[int]
    curseforge_roles: frozenset[str]
    curseforge_environment: str
