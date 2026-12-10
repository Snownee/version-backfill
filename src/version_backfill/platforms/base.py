"""平台适配器接口。

新增平台时实现本模块的 PlatformAdapter 子类，并用 platforms.registry.register
注册即可；共享的命令行、展示、确认、汇总逻辑不需要改动。

适配器自己负责三件事，共享层不再替它猜：

* 声明并校验自己的命令行参数（``add_arguments`` / ``validate_args``）；
* 从参数里读出自己的筛选条件（版本状态、身份、environment……），``Query`` 只带
  跨平台通用的目标/源版本；
* 提供两个写入原语 ``write_versions`` / ``read_versions``，apply、读回校验和
  ``--undo`` 都搭在它们之上。
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Any, Iterable, Mapping

from ..i18n import t
from ..models import Candidate, Project, Query
from ..util import parse_types


class PlatformError(Exception):
    """平台无法继续（缺少凭据、接口变更、权限不足等）。"""


class UsageError(Exception):
    """命令行参数不合法；消息已经本地化，共享层只负责打印并以退出码 2 结束。"""


class PlatformAdapter(ABC):
    key: str = ""
    title: str = ""

    #: 读回校验的重试次数与间隔。有的平台索引有延迟（CurseForge 要等几秒），
    #: Modrinth 写完后立刻可读，保持 1 次即可。
    verify_attempts: int = 1
    verify_delay: float = 1.5

    def __init__(self, args) -> None:
        self.args = args
        self.account = ""
        #: 本项目要处理的类型；None 表示不过滤。
        self.types = parse_types(getattr(args, "types", None))
        # 本次任务中该平台实际要处理的版本；默认取命令行传入的全部目标。
        self.targets: list[str] = list(getattr(args, "targets", ()) or ())

    @classmethod
    def add_arguments(cls, parser) -> None:
        """在共享 CLI 中注册平台专属参数（可选）。"""

    @classmethod
    def validate_args(cls, args) -> None:
        """校验平台专属参数；不合法时抛 UsageError（可选）。"""

    @abstractmethod
    def prepare(self) -> str:
        """校验凭据并返回账号描述；失败时抛 PlatformError。"""

    @abstractmethod
    def projects(self) -> list[Project]:
        """列出当前账号下的项目。"""

    @abstractmethod
    def candidates(self, project: Project, query: Query) -> list[Candidate]:
        """找出该项目下需要补标签的版本/文件。"""

    @abstractmethod
    def write_versions(
        self, project_id: str, release_id: str, payload: Mapping[str, Any]
    ) -> None:
        """发送一次版本标签写入。

        ``payload`` 是该平台这次要提交的完整标签列表，apply 与 --undo 共用。
        """

    @abstractmethod
    def read_versions(
        self, project_id: str, release_id: str, hint_ids: Iterable[int] = ()
    ) -> frozenset[str] | None:
        """读回一个 release 当前的标签；平台查不到这个 release 时返回 None。

        ``hint_ids`` 只是给能按版本 ID 过滤的平台一个抓取提示（省请求），
        不影响返回值语义。
        """

    @abstractmethod
    def request_summary(self, candidate: Candidate) -> str:
        """dry-run 预览里这一条会发出的请求（例如 ``PATCH /version/{id}``）。"""

    def apply(self, candidate: Candidate) -> None:
        """执行修改。"""
        self.write_versions(candidate.project.id, candidate.release.id, candidate.payload)

    def verify(self, candidate: Candidate) -> bool:
        """读回校验修改是否生效。"""
        return self.matches(candidate.project.id, candidate.release.id, candidate.planned)

    def matches(
        self,
        project_id: str,
        release_id: str,
        expected: Iterable[str],
        hint_ids: Iterable[int] = (),
    ) -> bool:
        """读回校验：``expected`` 里的每个标签都必须出现在读回结果里。

        ``game_versions`` / ``gameVersions`` 都是全量替换语义，所以只检查“新加的
        标签在不在”是不够的——那样会放过“旧标签被覆盖掉”的回归。调用方把“写入前
        已有的 + 这次加的”一起传进来。
        """
        wanted = set(expected)
        return self._poll(
            project_id, release_id, hint_ids, lambda labels: wanted <= labels
        )

    def restored(
        self,
        project_id: str,
        release_id: str,
        expected: Iterable[str],
        hint_ids: Iterable[int] = (),
    ) -> bool:
        """``--undo`` 的读回校验：标签集合必须与记录的写入前状态**完全一致**。

        不能用子集：还原目标通常是现有标签的子集，那样即使写入被吞掉也会“校验通过”。
        """
        wanted = frozenset(expected)
        return self._poll(
            project_id, release_id, hint_ids, lambda labels: labels == wanted
        )

    def _poll(
        self,
        project_id: str,
        release_id: str,
        hint_ids: Iterable[int],
        predicate,
    ) -> bool:
        """反复读回直到 ``predicate`` 成立；读不到（None）一律算不成立。"""
        for attempt in range(max(1, self.verify_attempts)):
            labels = self.read_versions(project_id, release_id, hint_ids)
            if labels is not None and predicate(labels):
                return True
            if attempt + 1 < self.verify_attempts:
                time.sleep(self.verify_delay)
        return False

    def restore_payload(self, event: Mapping[str, Any]) -> Mapping[str, Any]:
        """``--undo``：把该 release 还原到写入前的标签时应该发送的载荷。

        新日志在 ``candidate`` 事件里直接记了 ``revert``，直接拿来用；旧日志没有
        这个字段，交给平台按 ``current`` 反推。
        """
        revert = event.get("revert")
        if revert:
            return dict(revert)
        return self.reconstruct_restore(event)

    def reconstruct_restore(self, event: Mapping[str, Any]) -> Mapping[str, Any]:
        """旧日志（没有 ``revert`` 字段）的兜底，平台必须实现才能还原。"""
        raise PlatformError(
            t(
                "undo.error.no_revert",
                release=event.get("release") or event.get("release_id"),
            )
        )

    def ensure_write(self) -> None:
        """确认具备写入能力；缺少凭据时抛 PlatformError。

        刻意不带 ``interactive`` 参数：没有哪个适配器应该在这里向用户索要凭据，
        凭据只在启动前从环境变量或 --*-token-file 来。
        """

    def known_versions(self) -> frozenset[str] | None:
        """平台上当前可写的版本标签；None 表示无法预校验，交给写入阶段判断。"""
        return None
