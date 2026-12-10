"""测试用的假平台：把“线上状态”放在类属性里，方便断言。"""

from __future__ import annotations

from version_backfill.models import Candidate, Project
from version_backfill.platforms.base import PlatformAdapter


class MemoryAdapter(PlatformAdapter):
    """一个只存在于内存里的平台，用来跑通命令行整条链路。"""

    key = "memory"
    title = "Memory"

    #: (project_id, release_id) -> 当前标签
    server: dict[tuple[str, str], list[str]] = {}
    #: 收到的写入
    writes: list[tuple[str, str, dict]] = []
    #: projects() 返回什么
    projects_data: list[Project] = []
    #: project_id -> candidates()
    candidates_data: dict[str, list[Candidate]] = {}
    #: release_id -> 写入时抛出的异常（模拟上游结构变化之类的意外）
    failures: dict[str, BaseException] = {}

    @classmethod
    def reset(cls) -> None:
        cls.server = {}
        cls.writes = []
        cls.projects_data = []
        cls.candidates_data = {}
        cls.failures = {}

    def prepare(self) -> str:
        return "memory-account"

    def projects(self) -> list[Project]:
        return list(type(self).projects_data)

    def candidates(self, project: Project, query) -> list[Candidate]:
        return list(type(self).candidates_data.get(project.id, []))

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

    def request_summary(self, candidate: Candidate) -> str:
        return f"PUT /release/{candidate.release.id}"
