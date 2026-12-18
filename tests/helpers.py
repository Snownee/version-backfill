"""共享的测试辅助：构造假参数与假查询。"""

from __future__ import annotations

import argparse

from version_backfill.models import Query


def make_args(**overrides) -> argparse.Namespace:
    """模拟 ``cli.parse_args`` 之后的命名空间。

    适配器只依赖这些属性，所以测试不必真的走一遍 argparse 和网络；平台专属的筛选
    由各适配器自己从这里面读。
    """
    values = dict(
        platform="all",
        target=["1.21.4"],
        source="1.21.3",
        types="mod",
        dry_run=True,
        yes=False,
        log=False,
        log_file=None,
        limit=None,
        lang="en",
        undo=None,
        force=False,
        set_version_type=None,
        modrinth_user="someone",
        modrinth_statuses="listed",
        curseforge_role="owner",
        curseforge_statuses="4",
        curseforge_environment="auto",
        curseforge_cookie_file=None,
        curseforge_user_agent=None,
        curseforge_browser=False,
    )
    values.update(overrides)
    args = argparse.Namespace(**values)
    args.targets = tuple(values["target"])
    return args


def make_query(**overrides) -> Query:
    values = dict(
        targets=("1.21.4",),
        sources=frozenset({"1.21.3"}),
    )
    values.update(overrides)
    return Query(**values)
