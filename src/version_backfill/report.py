"""结构化运行结果。

人类可读的输出是逐行打印的，脚本要的是一份稳定的文档。两边记录的是同一件事，所以
让命令行在跑的过程中把结果填进这里，结束时一次性渲染成 JSON——而不是再回头去解析
日志行。

字段含义（``as_dict``）：

* ``mode`` / ``dry_run``：这次是 apply 还是 undo，有没有真的发请求；
* ``exit_code`` / ``ok``：进程退出码，以及它是不是 0；
* ``platforms[].status``：``ready``（拿到凭据）、``skipped``（没平台可用）、
  ``unavailable``（初始化失败）；
* ``releases[].from`` / ``to``：这次写入前记录的标签、这次要写的标签；
* ``releases[].result``：``planned``（只预览）、``success``、``submitted``
  （写了但读回不可用）、``verification_failed``、``error``、``skipped``（附 ``reason``）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ._version import __version__
from .models import TAG_FIELD

#: 写入结果里算作“成功”/“失败”的取值；其余（planned/pending/skipped）单独计数。
SUCCESS_RESULTS = frozenset({"success", "submitted"})
FAILED_RESULTS = frozenset({"error", "verification_failed"})


@dataclass
class ReleaseReport:
    """一个 release 的结果。"""

    project_id: str = ""
    project: str = ""
    release_id: str = ""
    release: str = ""
    url: str = ""
    before: tuple[str, ...] = ()
    after: tuple[str, ...] = ()
    result: str = "pending"
    verified: bool | None = None
    error: str = ""
    reason: str = ""
    #: 这条改动作用的字段；``from``/``to`` 描述的是这个字段的新旧值。
    field: str = TAG_FIELD
    #: 改发布类型时：这个发布是哪些 (游戏版本, loader) 的最新。
    latest_for: tuple[tuple[str, str], ...] = ()
    #: 发布时间（UTC ISO）；改发布类型时 ``--min-age`` 就是拿它判断的，所以要写出来。
    published: str = ""
    #: 需要人注意的附注（例如“这次写入会补 environment”）；没有时为空。
    note: str = ""

    def effective_result(self, dry_run: bool) -> str:
        if dry_run and self.result == "pending":
            return "planned"
        return self.result

    def as_dict(self, dry_run: bool) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "project": self.project,
            "release_id": self.release_id,
            "release": self.release,
            "url": self.url or None,
            "field": self.field,
            "from": list(self.before),
            "to": list(self.after),
            "latest_for": [
                {"game_version": version, "loader": loader}
                for version, loader in self.latest_for
            ],
            "published": self.published or None,
            "note": self.note or None,
            "result": self.effective_result(dry_run),
            "verified": self.verified,
            "error": self.error or None,
            "reason": self.reason or None,
        }


@dataclass
class PlatformReport:
    """一个平台的结果。"""

    key: str
    title: str
    account: str = ""
    status: str = "pending"  # pending | ready | skipped | unavailable
    targets_available: list[str] = field(default_factory=list)
    targets_missing: list[str] = field(default_factory=list)
    #: 改发布类型模式的扫描明细：version -> loader -> 计数。
    scan: dict[str, dict[str, dict[str, int]]] | None = None
    releases: list[ReleaseReport] = field(default_factory=list)

    def counts(self, dry_run: bool) -> dict[str, int]:
        counts = {
            "success": 0,
            "failed": 0,
            "skipped": 0,
            "planned": 0,
            "pending": 0,
        }
        for item in self.releases:
            result = item.effective_result(dry_run)
            if result in SUCCESS_RESULTS:
                counts["success"] += 1
            elif result in FAILED_RESULTS:
                counts["failed"] += 1
            elif result in counts:
                counts[result] += 1
            else:
                counts["pending"] += 1
        return counts

    def as_dict(self, dry_run: bool) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "account": self.account or None,
            "status": self.status,
            "targets": {
                "available": list(self.targets_available),
                "missing": list(self.targets_missing),
            },
            "scan": self.scan or None,
            "counts": self.counts(dry_run),
            "releases": [item.as_dict(dry_run) for item in self.releases],
        }


@dataclass
class Report:
    """一次运行的全部结果。"""

    mode: str = "apply"  # apply | undo
    #: 本次运行改的是哪个字段：补标签（game_versions）还是发布类型（version_type）。
    operation: str = TAG_FIELD
    #: 改发布类型模式下的目标渠道；补标签模式为空。
    channel: str = ""
    dry_run: bool = False
    version: str = __version__
    log_path: str = ""
    source: str = ""
    targets: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    #: 项目/发布筛选条件；`--undo` 不筛项目，所以那里是 None。
    filters: dict[str, Any] | None = None
    truncated: dict[str, int] | None = None
    warnings: list[str] = field(default_factory=list)
    platforms: list[PlatformReport] = field(default_factory=list)
    _index: dict[tuple[str, str], ReleaseReport] = field(default_factory=dict, repr=False)

    def platform(self, key: str, title: str = "") -> PlatformReport:
        for item in self.platforms:
            if item.key == key:
                return item
        created = PlatformReport(key=key, title=title or key)
        self.platforms.append(created)
        return created

    def release(self, platform: str, release_id: str) -> ReleaseReport:
        """取（或新建）某个 release 的记录；同一个 release 只会出现一次。"""
        index_key = (platform, release_id)
        existing = self._index.get(index_key)
        if existing is not None:
            return existing
        created = ReleaseReport(release_id=release_id)
        self._index[index_key] = created
        self.platform(platform).releases.append(created)
        return created

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def mark_skipped(self, kept: set[tuple[str, str]], reason: str) -> None:
        """把不在 ``kept`` 里的 release 标记为跳过（例如被 --limit 截掉）。

        不这么做的话，被截掉的条目会以“待处理”出现在文档里，看起来像是漏执行了。
        """
        for platform in self.platforms:
            for item in platform.releases:
                if (platform.key, item.release_id) not in kept:
                    item.result = "skipped"
                    item.reason = reason

    def as_dict(self, exit_code: int) -> dict[str, Any]:
        totals = {
            "releases": 0,
            "success": 0,
            "failed": 0,
            "skipped": 0,
            "planned": 0,
            "pending": 0,
        }
        for platform in self.platforms:
            totals["releases"] += len(platform.releases)
            for name, value in platform.counts(self.dry_run).items():
                totals[name] += value
        return {
            "version": self.version,
            "mode": self.mode,
            "operation": self.operation,
            "channel": self.channel or None,
            "dry_run": self.dry_run,
            "ok": exit_code == 0,
            "exit_code": exit_code,
            "log": self.log_path or None,
            "source": self.source or None,
            "targets": list(self.targets),
            "sources": list(self.sources),
            "filters": dict(self.filters) if self.filters is not None else None,
            "truncated": dict(self.truncated) if self.truncated else None,
            "warnings": list(self.warnings),
            "totals": totals,
            "platforms": [item.as_dict(self.dry_run) for item in self.platforms],
        }
