"""测试用的假平台：把“线上状态”放在类属性里，方便断言。"""

from __future__ import annotations

from version_backfill.models import ChannelState, Project
from version_backfill.promotion import Scan
from version_backfill.platforms.base import PlatformAdapter


class MemoryAdapter(PlatformAdapter):
    """一个只存在于内存里的平台，用来跑通命令行整条链路。"""

    key = "memory"
    title = "Memory"
    supports_channels = True

    #: (project_id, release_id) -> 当前标签
    server: dict[tuple[str, str], list[str]] = {}
    #: (project_id, release_id) -> 当前发布类型（改渠道用）
    channels: dict[tuple[str, str], str] = {}
    #: 收到的写入
    writes: list[tuple[str, str, dict]] = []
    #: projects() 返回什么
    projects_data: list[Project] = []
    #: project_id -> candidates()
    candidates_data: dict[str, list] = {}
    #: project_id -> channel_candidates()
    channel_candidates_data: dict[str, list] = {}
    #: project_id -> channel_entries()（写前复查用的“线上最新状态”）
    channel_entries_data: dict[str, list] = {}
    #: release_id -> 写前复查要返回的跳过原因
    preflight_reasons: dict[str, str] = {}
    #: release_id -> 写入时抛出的异常（模拟上游结构变化之类的意外）
    failures: dict[str, BaseException] = {}

    @classmethod
    def reset(cls) -> None:
        cls.server = {}
        cls.channels = {}
        cls.writes = []
        cls.projects_data = []
        cls.candidates_data = {}
        cls.channel_candidates_data = {}
        cls.channel_entries_data = {}
        cls.preflight_reasons = {}
        cls.failures = {}

    def prepare(self) -> str:
        return "memory-account"

    def projects(self) -> list[Project]:
        return list(type(self).projects_data)

    def candidates(self, project: Project, query) -> list:
        return list(type(self).candidates_data.get(project.id, []))

    def channel_candidates(self, project: Project, query) -> tuple[list, Scan]:
        return list(type(self).channel_candidates_data.get(project.id, [])), Scan()

    def channel_entries(self, project: Project, refresh: bool = False) -> list:
        return list(type(self).channel_entries_data.get(project.id, []))

    def preflight(self, candidate) -> str | None:
        return type(self).preflight_reasons.get(candidate.release.id)

    def write_versions(self, project_id: str, release_id: str, payload) -> None:
        failure = type(self).failures.get(release_id)
        if failure is not None:
            raise failure
        payload = dict(payload)
        type(self).writes.append((project_id, release_id, payload))
        type(self).server[(project_id, release_id)] = list(payload["game_versions"])

    def read_versions(self, project_id: str, release_id: str, hint_ids=()) -> frozenset[str] | None:
        labels = type(self).server.get((project_id, release_id))
        return None if labels is None else frozenset(labels)

    def write_channel(self, project_id: str, release_id: str, channel: str, tag_ids=()) -> None:
        failure = type(self).failures.get(release_id)
        if failure is not None:
            raise failure
        type(self).writes.append((project_id, release_id, {"version_type": channel}))
        type(self).channels[(project_id, release_id)] = channel

    def read_release(self, project_id: str, release_id: str) -> ChannelState | None:
        channel = type(self).channels.get((project_id, release_id))
        tags = type(self).server.get((project_id, release_id))
        if channel is None or tags is None:
            return None
        return ChannelState(channel=channel, tags=frozenset(tags))

    def request_summary(self, candidate) -> str:
        return f"PUT /release/{candidate.release.id}"

    def channel_request_summary(self, candidate) -> str:
        return f"PATCH /release/{candidate.release.id} (version_type)"
