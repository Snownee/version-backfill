"""平台适配器接口。

新增平台时实现本模块的 PlatformAdapter 子类，并用 platforms.registry.register
注册即可；共享的命令行、展示、确认、汇总逻辑不需要改动。

适配器自己负责三件事，共享层不再替它猜：

* 声明并校验自己的命令行参数（``add_arguments`` / ``validate_args``）；
* 从参数里读出自己的筛选条件（版本状态、身份、environment……），``Query`` 只带
  跨平台通用的目标/源版本；
* 提供两个写入原语 ``write_versions`` / ``read_versions``，apply、读回校验和
  ``--undo`` 都搭在它们之上。

改发布类型（beta → release）是第二类修改，原语是 ``write_channel`` /
``read_release``：它必须**只**改发布类型，把游戏版本标签原样留下。两个平台能做到的
粒度不同——Modrinth 的部分 PATCH 天然满足，CurseForge 只能整表回写——所以这层差异
必须留在适配器里，共享层只认“改前快照 + 读回等值”。
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Any, Iterable, Mapping

from ..i18n import t
from ..models import CHANNEL_FIELD, Candidate, ChannelState, Project, Query
from ..promotion import Entry, Scan, still_latest
from ..util import parse_types


class PlatformError(Exception):
    """平台无法继续（缺少凭据、接口变更、权限不足等）。"""


class UsageError(Exception):
    """命令行参数不合法；消息已经本地化，共享层只负责打印并以退出码 2 结束。"""


class PlatformAdapter(ABC):
    key: str = ""
    title: str = ""

    #: 是否支持改发布类型。不支持时命令要明确报错，而不是静默地什么都不做。
    supports_channels: bool = False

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
        #: 写前复查已经刷新过发布列表的项目；每个项目只重读一次。
        self._preflight_refreshed: set[str] = set()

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

    # -- 改发布类型（渠道）--------------------------------------------------
    #
    # 这些原语默认不可用：只有声明了 ``supports_channels`` 的适配器才实现它们。

    def channel_candidates(
        self, project: Project, query: Query
    ) -> tuple[list[Candidate], Scan]:
        """找出该项目里需要升级发布类型的候选（按 (版本, loader) 取最新）。

        返回 ``(候选, 扫描明细)``：明细里有跳过原因计数，命令行要把它汇总起来，否则
        “扫了 40 个项目却 0 条候选”没法解释。
        """
        return [], Scan()

    def channel_entries(self, project: Project, refresh: bool = False) -> list[Entry]:
        """读出一个项目的全部发布，供选最新和写入前复查使用。

        ``refresh=True`` 表示这次要的是线上最新状态（写入前复查用），不能拿缓存。
        """
        raise PlatformError(t("error.no_channel_support", title=self.title))

    def write_channel(
        self,
        project_id: str,
        release_id: str,
        channel: str,
        tag_ids: Iterable[int] = (),
    ) -> None:
        """只改发布类型，游戏版本标签必须原样不动。

        ``tag_ids`` 是写入前读到的标签快照：能整表回写的平台（CurseForge）必须原样
        带回，做不到的平台（Modrinth 部分 PATCH）忽略它。
        """
        raise PlatformError(t("error.no_channel_support", title=self.title))

    def read_release(self, project_id: str, release_id: str) -> ChannelState | None:
        """读回一个发布的渠道与标签；查不到返回 None。"""
        return None

    def channel_request_summary(self, candidate: Candidate) -> str:
        return f"PATCH /release/{candidate.release.id}"

    def apply(self, candidate: Candidate) -> None:
        """执行修改。"""
        if candidate.field == CHANNEL_FIELD:
            self.write_channel(
                candidate.project.id,
                candidate.release.id,
                str(candidate.payload.get(CHANNEL_FIELD) or ""),
                candidate.expected_tag_ids
                or tuple(candidate.revert.get("gameVersions") or ()),
            )
            return
        self.write_versions(candidate.project.id, candidate.release.id, candidate.payload)

    def verify(self, candidate: Candidate) -> bool:
        """读回校验修改是否生效。"""
        if candidate.field == CHANNEL_FIELD:
            return self.verify_channel(candidate)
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

    def verify_channel(self, candidate: Candidate) -> bool:
        """改发布类型的读回校验：渠道是目标值，**并且**标签与计划完全一致。

        这里不能用“包含”语义：改渠道时的 ``planned`` 通常就是 ``current``，子集检查
        会无条件通过，等于没校验。标签必须与计划**相等**——那正是“不修改 Minecraft
        版本”这条承诺的验收标准。``planned`` 只有在显式要求补 environment 时才会多出
        那几个标签，所以期望值取 ``planned``，而不是写入前的快照。
        """
        channel = str(candidate.payload.get(CHANNEL_FIELD) or "")
        wanted = frozenset(candidate.planned or candidate.release.current)
        wanted_ids = tuple(
            candidate.expected_tag_ids or candidate.revert.get("gameVersions") or ()
        )

        def predicate(state: ChannelState) -> bool:
            if state.channel != channel or state.tags != wanted:
                return False
            if wanted_ids and state.tag_ids:
                # 按集合比：标签 ID 的排列不是语义，平台回写时可能重排（补 environment
                # 尤其如此），逐个位置比较会制造假的校验失败。
                return frozenset(state.tag_ids) == frozenset(wanted_ids)
            return True

        return self._poll_channel(candidate.project.id, candidate.release.id, predicate)

    def preflight(self, candidate: Candidate) -> str | None:
        """写入前的复查；返回要跳过的原因，None 表示可以写。

        扫描和写入之间可能有人发了新文件、改了标签。Contract：每个项目**第一次**复查
        必须重新读线上状态，之后的候选复用那一次的结果——不能命中扫描缓存，否则这道
        闸门形同虚设；也不能每个候选各读一遍，那会把一次写入放大成 N 次分页请求。
        """
        if candidate.field != CHANNEL_FIELD or not candidate.latest_for:
            return None
        project_id = candidate.project.id
        entries = self.channel_entries(
            candidate.project, refresh=project_id not in self._preflight_refreshed
        )
        self._preflight_refreshed.add(project_id)
        return still_latest(
            entries,
            candidate.latest_for,
            candidate.release.id,
            candidate.release.current,
            tuple(candidate.revert.get("gameVersions") or ()),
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

    def restored_channel(
        self,
        project_id: str,
        release_id: str,
        expected_channel: str,
        expected_tags: Iterable[str],
        hint_ids: Iterable[int] = (),
    ) -> bool:
        """还原改发布类型的那次写入：渠道回到旧值，标签保持不变。"""
        wanted = frozenset(expected_tags)
        return self._poll_channel(
            project_id,
            release_id,
            lambda state: state.channel == expected_channel and state.tags == wanted,
        )

    def apply_restore(
        self, project_id: str, release_id: str, field: str, restore: Mapping[str, Any]
    ) -> None:
        """``--undo`` 发送一次还原；按记录里的字段分派到对应原语。"""
        if field == CHANNEL_FIELD:
            self.write_channel(
                project_id,
                release_id,
                str(restore.get(CHANNEL_FIELD) or ""),
                tuple(restore.get("gameVersions") or ()),
            )
            return
        self.write_versions(project_id, release_id, restore)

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

    def _poll_channel(self, project_id: str, release_id: str, predicate) -> bool:
        """``_poll`` 的渠道版本：读回的是 (渠道, 标签) 而不是标签集合。"""
        for attempt in range(max(1, self.verify_attempts)):
            state = self.read_release(project_id, release_id)
            if state is not None and predicate(state):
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
