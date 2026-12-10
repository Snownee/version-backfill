"""Modrinth 适配器：PAT 读写，PATCH /version/{id}。"""

from __future__ import annotations

import os
import urllib.parse
from typing import Any, Iterable, Mapping

from ..http import ApiError, request_json
from ..i18n import t
from ..models import Candidate, Project, Query, Release
from ..util import (
    as_int,
    dedupe,
    parse_timestamp,
    read_token_file,
    resolve_token,
    split_values,
)
from .base import PlatformAdapter, PlatformError, UsageError
from .registry import register

API_BASE = os.environ.get("MODRINTH_API_BASE", "https://api.modrinth.com/v2").rstrip("/")


@register
class ModrinthPlatform(PlatformAdapter):
    key = "modrinth"
    title = "Modrinth"

    def __init__(self, args) -> None:
        super().__init__(args)
        self.token = resolve_token(
            getattr(args, "modrinth_token_file", None), "MODRINTH_TOKEN"
        )
        self.user_ref = (args.modrinth_user or "").strip() or None
        self.statuses = frozenset(split_values(args.modrinth_statuses))
        self.me: dict | None = None
        self._catalog: frozenset[str] | None = None

    @classmethod
    def add_arguments(cls, parser) -> None:
        group = parser.add_argument_group("Modrinth")
        group.add_argument("--modrinth-user", help=t("modrinth.arg.user"))
        group.add_argument(
            "--modrinth-statuses",
            default="listed",
            help=t("modrinth.arg.statuses"),
        )
        group.add_argument(
            "--modrinth-token-file",
            metavar="PATH",
            help=t("modrinth.arg.token_file"),
        )

    @classmethod
    def validate_args(cls, args) -> None:
        if not split_values(args.modrinth_statuses):
            raise UsageError(t("error.empty_modrinth_statuses"))
        token_file = getattr(args, "modrinth_token_file", None)
        if token_file:
            try:
                read_token_file(token_file)
            except (OSError, ValueError) as exc:
                raise UsageError(
                    t("error.token_file", path=token_file, error=exc)
                ) from None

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
        result: list[Project] = []
        for project in data:
            if self.types is not None and project.get("project_type") not in self.types:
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
                    downloads=as_int(project.get("downloads")),
                    # ``updated`` 是项目对象最近一次变动，不是“最近发版”；帮助里写的就是
                    # “项目最近活动”，两边口径一致。
                    updated=parse_timestamp(project.get("updated")),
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
            if version.get("status") not in self.statuses:
                continue
            if (
                query.version_types is not None
                and version.get("version_type") not in query.version_types
            ):
                continue
            current = list(version.get("game_versions") or [])
            if not (set(current) & query.sources):
                continue
            missing = [target for target in query.targets if target not in current]
            if not missing:
                continue
            planned = dedupe(current + missing)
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

    def request_summary(self, candidate: Candidate) -> str:
        return f"PATCH /version/{candidate.release.id}"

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

    def ensure_write(self) -> None:
        """写入必须具备真实令牌；这里不做交互式补问。

        隐藏输入看起来无害，但它让“这条命令需要什么凭据”变成运行时才暴露的问题，
        而且提示本身会占住 stdin（脚本、CI、管道里都是坑）。缺令牌就直接报错，让人
        用 MODRINTH_TOKEN 或 --modrinth-token-file 给。
        """
        if not self.token:
            raise PlatformError(t("modrinth.error.no_write_token"))
