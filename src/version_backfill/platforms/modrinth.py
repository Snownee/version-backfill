"""Modrinth 适配器：PAT 读写，PATCH /version/{id}。"""

from __future__ import annotations

import getpass
import os
import urllib.parse
from typing import Any, Iterable, Mapping

from ..http import ApiError, request_json
from ..i18n import t
from ..models import Candidate, Project, Query, Release
from .base import PlatformAdapter, PlatformError
from .registry import register

API_BASE = os.environ.get("MODRINTH_API_BASE", "https://api.modrinth.com/v2").rstrip("/")


def _merge(current: list[str], extra: list[str]) -> list[str]:
    result: list[str] = []
    for value in current + extra:
        if value not in result:
            result.append(value)
    return result


@register
class ModrinthPlatform(PlatformAdapter):
    key = "modrinth"
    title = "Modrinth"

    def __init__(self, args) -> None:
        super().__init__(args)
        self.token = (args.modrinth_token or os.environ.get("MODRINTH_TOKEN") or "").strip() or None
        self.user_ref = (args.modrinth_user or "").strip() or None
        self.me: dict | None = None
        self._catalog: frozenset[str] | None = None

    @classmethod
    def add_arguments(cls, parser) -> None:
        group = parser.add_argument_group("Modrinth")
        group.add_argument("--modrinth-token", help=t("modrinth.arg.token"))
        group.add_argument("--modrinth-user", help=t("modrinth.arg.user"))
        group.add_argument(
            "--modrinth-statuses",
            default="listed",
            help=t("modrinth.arg.statuses"),
        )

    def _headers(self) -> dict[str, str]:
        return {"Authorization": self.token} if self.token else {}

    def prepare(self) -> str:
        if self.token:
            try:
                self.me = request_json("GET", f"{API_BASE}/user", headers=self._headers())
            except ApiError as exc:
                if exc.status == 401:
                    print(t("modrinth.warn_token_user"))
                else:
                    raise
        if not self.user_ref:
            if not self.me:
                raise PlatformError(t("modrinth.error.no_token"))
            self.user_ref = self.me["id"]
        if self.me and self.me.get("username"):
            return f"{self.me['username']} ({self.me.get('id')})"
        return self.user_ref

    def projects(self) -> list[Project]:
        data = (
            request_json(
                "GET",
                f"{API_BASE}/user/{urllib.parse.quote(self.user_ref, safe='')}/projects",
                headers=self._headers(),
            )
            or []
        )
        types = self.args.types_set
        result: list[Project] = []
        for project in data:
            if types is not None and project.get("project_type") not in types:
                continue
            kind = project.get("project_type") or "mod"
            slug = project.get("slug") or str(project["id"])
            result.append(
                Project(
                    platform=self.key,
                    id=str(project["id"]),
                    slug=slug,
                    title=project.get("title") or slug,
                    url=f"https://modrinth.com/{kind}/{slug}",
                    kind=kind,
                    status=project.get("status") or "",
                )
            )
        result.sort(key=lambda item: item.title.lower())
        return result

    def candidates(self, project: Project, query: Query) -> list[Candidate]:
        versions = (
            request_json(
                "GET",
                f"{API_BASE}/project/{project.id}/version",
                headers=self._headers(),
            )
            or []
        )
        found: list[Candidate] = []
        for version in versions:
            if version.get("status") not in query.modrinth_statuses:
                continue
            current = list(version.get("game_versions") or [])
            if not (set(current) & query.sources):
                continue
            missing = [target for target in query.targets if target not in current]
            if not missing:
                continue
            planned = _merge(current, missing)
            number = version.get("version_number") or version["id"]
            found.append(
                Candidate(
                    project=project,
                    release=Release(
                        platform=self.key,
                        project_id=project.id,
                        id=str(version["id"]),
                        label=str(number),
                        status=version.get("status") or "",
                        current=tuple(current),
                    ),
                    planned=tuple(planned),
                    payload={"game_versions": planned},
                    # 还原 = 把 game_versions 换回写入前的那一份。
                    revert={"game_versions": list(current)},
                    url=f"https://modrinth.com/{project.kind}/{project.slug}/version/{number}",
                )
            )
        found.sort(key=lambda candidate: candidate.release.label)
        return found

    def write_versions(
        self, project_id: str, release_id: str, payload: Mapping[str, Any]
    ) -> None:
        """PATCH /version/{id}：game_versions 是全量替换。"""
        request_json(
            "PATCH",
            f"{API_BASE}/version/{release_id}",
            headers=self._headers(),
            payload=dict(payload),
        )

    def read_versions(
        self, project_id: str, release_id: str, hint_ids: Iterable[int] = ()
    ) -> frozenset[str] | None:
        data = request_json(
            "GET",
            f"{API_BASE}/version/{release_id}",
            headers=self._headers(),
        )
        if not data:
            return None
        return frozenset(data.get("game_versions") or [])

    def reconstruct_restore(self, event: Mapping[str, Any]) -> Mapping[str, Any]:
        return {"game_versions": list(event.get("current") or ())}

    def known_versions(self) -> frozenset[str] | None:
        """拉取全站游戏版本标签；Modrinth 会拒绝标签表里不存在的版本。"""
        if self._catalog is None:
            data = (
                request_json(
                    "GET", f"{API_BASE}/tag/game_version", headers=self._headers()
                )
                or []
            )
            self._catalog = frozenset(
                str(item["version"]) for item in data if item.get("version")
            )
        return self._catalog

    def verify(self, candidate: Candidate) -> bool:
        """读回校验：``game_versions`` 是全量替换语义，所以要求计划值全部出现。

        只检查“目标版本在不在”是不够的：一旦服务器返回的旧标签列表不完整，写入会
        静默丢掉用户原有的其它版本，而“目标存在”依然成立。``planned`` 已经包含
        ``current``，因此 ``planned ⊆ 读回`` 同时覆盖了“目标补上了”和“旧标签没丢”。
        """
        return super().verify(candidate)

    def ensure_write(self, interactive: bool) -> None:
        if self.token:
            return
        if not interactive:
            raise PlatformError(t("modrinth.error.no_write_token"))
        token = getpass.getpass(t("modrinth.prompt.token")).strip()
        if not token:
            raise PlatformError(t("modrinth.error.no_token_given"))
        self.token = token
