"""共享的测试辅助：构造假参数与假查询。"""

from __future__ import annotations

import argparse

from version_backfill.models import Query


def make_args(**overrides) -> argparse.Namespace:
    """模拟 ``cli.parse_args`` 之后、``cli._run`` 加工过的命名空间。

    适配器只依赖这些属性，所以测试不必真的走一遍 argparse 和网络。
    """
    values = dict(
        platform="all",
        target=["1.21.4"],
        sources="1.21.3",
        types="mod",
        dry_run=True,
        yes=False,
        log=False,
        log_file=None,
        lang="en",
        modrinth_token="test-modrinth-token",
        modrinth_user="someone",
        modrinth_statuses="listed",
        curseforge_token="test-curseforge-token",
        curseforge_role="owner",
        curseforge_statuses="4",
        curseforge_environment="auto",
    )
    values.update(overrides)
    args = argparse.Namespace(**values)
    args.targets = tuple(values["target"])
    args.types_set = None if values["types"] == "all" else frozenset(
        item.strip() for item in values["types"].split(",") if item.strip()
    )
    args.curseforge_status_set = frozenset(
        int(item) for item in values["curseforge_statuses"].split(",") if item.strip()
    )
    roles = {item.strip() for item in values["curseforge_role"].split(",") if item.strip()}
    args.curseforge_role_set = frozenset() if "all" in roles else frozenset(roles)
    return args


def make_query(**overrides) -> Query:
    values = dict(
        targets=("1.21.4",),
        sources=frozenset({"1.21.3"}),
        types=frozenset({"mod"}),
        modrinth_statuses=frozenset({"listed"}),
        curseforge_statuses=frozenset({4}),
        curseforge_roles=frozenset({"owner"}),
        curseforge_environment="auto",
    )
    values.update(overrides)
    return Query(**values)
