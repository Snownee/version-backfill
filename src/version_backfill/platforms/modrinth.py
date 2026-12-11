"""Modrinth 适配器：PAT 读写，PATCH /version/{id}。"""

from __future__ import annotations

import os
import urllib.parse
from typing import Any, Iterable, Mapping

from ..http import ApiError, request_json
from ..i18n import t
from ..models import CHANNEL_FIELD, Candidate, ChannelState, Project, Query, Release
from ..promotion import Entry, Scan, select
from ..util import (
    as_int,
    dedupe,
    normalize_loaders,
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
    supports_channels = True

    def __init__(self, args) -> None:
        super().__init__(args)
        self.token = resolve_token(
            getattr(args, "modrinth_token_file", None), "MODRINTH_TOKEN"
        )
        self.user_ref = (args.modrinth_user or "").strip() or None
        self.statuses = frozenset(split_values(args.modrinth_statuses))
        self.me: dict | None = None
        self._catalog: frozenset[str] | None = None
        #: project_id -> 归一化后的发布列表；改发布类型的扫描与写前复查共用。
        self._channel_cache: dict[str, list[Entry]] = {}
        #: release_id -> 原始 version 对象（保留 game_versions 原序，报告里照抄）。
        self._channel_raw: dict[str, dict] = {}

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

    # -- 改发布类型 ---------------------------------------------------------
    #
    # ``PATCH /version/{id}`` 是部分更新：只发 version_type，game_versions 根本不出现在
    # 请求体里。这是“不修改 Minecraft 版本”最理想的路径——不需要回写标签快照。

    def channel_entries(self, project: Project, refresh: bool = False) -> list[Entry]:
        cached = self._channel_cache.get(project.id)
        if cached is not None and not refresh:
            return cached
        versions = (
            request_json(
                "GET",
                f"{API_BASE}/project/{project.id}/version",
                headers=self._headers(),
            )
            or []
        )
        entries: list[Entry] = []
        for version in versions:
            if version.get("status") not in self.statuses:
                # 草稿、定时发布、已归档都不算“发布过”，不能被选成最新。
                continue
            release_id = str(version["id"])
            self._channel_raw[release_id] = version
            entries.append(
                Entry(
                    release_id=release_id,
                    label=str(version.get("version_number") or release_id),
                    channel=str(version.get("version_type") or ""),
                    tags=frozenset(version.get("game_versions") or ()),
                    loaders=normalize_loaders(version.get("loaders")),
                    published=parse_timestamp(
                        version.get("date_published") or version.get("date_created")
                    ),
                )
            )
        self._channel_cache[project.id] = entries
        return entries

    def channel_candidates(
        self, project: Project, query: Query
    ) -> tuple[list[Candidate], Scan]:
        entries = self.channel_entries(project)
        scan = select(
            entries,
            sorted(query.sources),
            query.version_types,
            str(query.target_channel or ""),
            query.published_before,
        )
        target = str(query.target_channel or "")
        found: list[Candidate] = []
        for pick in scan.picks:
            entry = pick.entry
            version = self._channel_raw.get(entry.release_id) or {}
            current = tuple(version.get("game_versions") or ())
            found.append(
                Candidate(
                    project=project,
                    release=Release(
                        platform=self.key,
                        project_id=project.id,
                        id=entry.release_id,
                        label=entry.label,
                        status=str(version.get("status") or ""),
                        current=current,
                        channel=entry.channel,
                        loaders=entry.loaders,
                        published=entry.published,
                    ),
                    # 标签不变；读回校验要求它与写前完全相等。
                    planned=current,
                    payload={CHANNEL_FIELD: target},
                    revert={CHANNEL_FIELD: entry.channel},
                    url=(
                        f"https://modrinth.com/{project.kind}/{project.slug}"
                        f"/version/{entry.label}"
                    ),
                    field=CHANNEL_FIELD,
                    latest_for=pick.latest_for,
                )
            )
        found.sort(key=lambda item: (item.release.label, item.release.id))
        return found, scan

    def write_channel(
        self,
        project_id: str,
        release_id: str,
        channel: str,
        tag_ids: Iterable[int] = (),
    ) -> None:
        """只发 version_type——请求体里没有 game_versions，平台不会动它。"""
        request_json(
            "PATCH",
            f"{API_BASE}/version/{release_id}",
            headers=self._headers(),
            payload={CHANNEL_FIELD: channel},
        )

    def read_release(self, project_id: str, release_id: str) -> ChannelState | None:
        data = request_json(
            "GET",
            f"{API_BASE}/version/{release_id}",
            headers=self._headers(),
        )
        if not data:
            return None
        return ChannelState(
            channel=str(data.get("version_type") or ""),
            tags=frozenset(data.get("game_versions") or ()),
        )

    def channel_request_summary(self, candidate: Candidate) -> str:
        return f"PATCH /version/{candidate.release.id}"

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
