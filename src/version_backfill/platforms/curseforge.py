"""CurseForge 适配器。

使用作者后台接口（X-Api-Token）列项目和候选文件，用 update-file 写入。
后台接口没有公开文档，字段可能变化；失败时会给出明确错误。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.parse
from typing import Any, Iterable, Mapping

from ..http import ApiError, post_multipart, request_json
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

AUTHORS_BASE = os.environ.get("CF_AUTHORS_BASE", "https://authors.curseforge.com").rstrip("/")
SITE_BASE = os.environ.get("CF_SITE_BASE", "https://minecraft.curseforge.com").rstrip("/")
MODRINTH_BASE = os.environ.get("MODRINTH_API_BASE", "https://api.modrinth.com/v2").rstrip("/")

MINECRAFT_GAME_ID = 432
ENVIRONMENT_TYPE_ID = 75208

CLASS_SLUGS = {
    "mod": "mc-mods",
    "modpack": "modpacks",
    "resourcepack": "texture-packs",
    "shader": "shaders",
    # 后台实际用的 slug 是 data-packs（实测），和 Modrinth 的 datapack 不是同一个拼法。
    "datapack": "data-packs",
}

STATUS_NAMES = {
    4: "Approved",
    10: "Released",
    1: "Processing",
    13: "Baking",
    16: "Published",
}

#: 发布类型（渠道）：后台用的是数字，和 Modrinth 的 release/beta/alpha 对应。
RELEASE_TYPES = {1: "release", 2: "beta", 3: "alpha"}

_FILE_PAGE_SIZE = 50


def _authors_url(path: str, params: dict) -> str:
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"{AUTHORS_BASE}{path}?{query}"


@register
class CurseForgePlatform(PlatformAdapter):
    key = "curseforge"
    title = "CurseForge"

    #: 后台索引有延迟，写完之后要等几秒才读得到。
    verify_attempts = 5
    verify_delay = 1.5

    def __init__(self, args) -> None:
        super().__init__(args)
        self.token = resolve_token(
            getattr(args, "curseforge_token_file", None), "CURSE_TOKEN"
        )
        self.statuses = tuple(
            sorted(int(item) for item in split_values(args.curseforge_statuses))
        )
        roles = split_values(args.curseforge_role)
        self.roles = frozenset() if "all" in roles else frozenset(roles)
        self.environment = args.curseforge_environment
        self.by_id: dict[int, dict] = {}
        self.by_name: dict[str, list[dict]] = {}
        self._env_cache: dict[str, list[str]] = {}

    @classmethod
    def add_arguments(cls, parser) -> None:
        group = parser.add_argument_group("CurseForge")
        group.add_argument(
            "--curseforge-role",
            default="owner",
            help=t("curseforge.arg.role"),
        )
        group.add_argument(
            "--curseforge-statuses",
            default="4",
            help=t("curseforge.arg.statuses"),
        )
        group.add_argument(
            "--curseforge-environment",
            choices=["auto", "preserve", "client", "server", "both"],
            default="auto",
            help=t("curseforge.arg.environment"),
        )
        group.add_argument(
            "--curseforge-token-file",
            metavar="PATH",
            help=t("curseforge.arg.token_file"),
        )

    @classmethod
    def validate_args(cls, args) -> None:
        raw = split_values(args.curseforge_statuses)
        if not raw:
            raise UsageError(t("error.empty_curseforge_statuses"))
        try:
            {int(item) for item in raw}
        except ValueError:
            raise UsageError(t("error.invalid_curseforge_statuses")) from None
        token_file = getattr(args, "curseforge_token_file", None)
        if token_file:
            try:
                read_token_file(token_file)
            except (OSError, ValueError) as exc:
                raise UsageError(
                    t("error.token_file", path=token_file, error=exc)
                ) from None

    def _headers(self) -> dict[str, str]:
        return {"X-Api-Token": self.token} if self.token else {}

    def prepare(self) -> str:
        if not self.token:
            raise PlatformError(t("curseforge.error.no_token"))
        # 用最小请求验证令牌；同时确认后台接口可用。
        probe = _authors_url(
            "/_api/projects",
            {"filter": json.dumps({"status": [4]}), "range": "[0,0]", "sort": json.dumps(["status", "ASC"])},
        )
        try:
            request_json("GET", probe, headers=self._headers())
        except ApiError as exc:
            if exc.status in (401, 403):
                raise PlatformError(t("curseforge.error.token_rejected")) from None
            raise PlatformError(
                t("curseforge.error.api_unavailable", error=exc)
            ) from None

        versions = request_json("GET", f"{SITE_BASE}/api/game/versions", headers=self._headers()) or []
        self.by_id = {int(item["id"]): item for item in versions}
        for item in versions:
            self.by_name.setdefault(item["name"], []).append(item)
        # 后台接口没有“我是谁”的端点，用令牌指纹让审计日志能区分不同账号。
        return t("curseforge.account", fingerprint=self.token_fingerprint())

    def token_fingerprint(self) -> str:
        """令牌的短指纹：不可逆，只用于在日志里区分“同一把令牌”。"""
        return hashlib.sha256((self.token or "").encode("utf-8")).hexdigest()[:8]

    def projects(self) -> list[Project]:
        class_slugs = (
            None if self.types is None else {CLASS_SLUGS.get(item, item) for item in self.types}
        )
        roles = self.roles

        result: list[Project] = []
        start = 0
        while True:
            params = {
                "filter": json.dumps({"status": [4]}),
                "range": f"[{start},{start + _FILE_PAGE_SIZE - 1}]",
                "sort": json.dumps(["status", "ASC"]),
            }
            page = request_json("GET", _authors_url("/_api/projects", params), headers=self._headers()) or []
            for item in page:
                if item.get("gameId") != MINECRAFT_GAME_ID:
                    continue
                class_slug = item.get("classSlug") or ""
                if class_slugs is not None and class_slug not in class_slugs:
                    continue
                if roles and item.get("role") not in roles:
                    continue
                slug = item.get("slug") or str(item["id"])
                result.append(
                    Project(
                        platform=self.key,
                        id=str(item["id"]),
                        slug=slug,
                        title=item.get("name") or item.get("projectTitle") or slug,
                        url=f"https://www.curseforge.com/minecraft/{class_slug}/{slug}",
                        kind=class_slug,
                        downloads=as_int(item.get("totalDownloads")),
                        # ``lastUpdated`` 是后台记录的项目最近变动；实测字段名如此。
                        updated=parse_timestamp(item.get("lastUpdated")),
                    )
                )
            if len(page) < _FILE_PAGE_SIZE:
                break
            start += _FILE_PAGE_SIZE
            time.sleep(0.4)
        result.sort(key=lambda item: item.title.lower())
        return result

    def known_versions(self) -> frozenset[str]:
        """prepare() 已拉取全站版本列表，直接按名字判断。"""
        return frozenset(self.by_name)

    def candidates(self, project: Project, query: Query) -> list[Candidate]:
        source_ids = sorted(
            {int(item["id"]) for name in query.sources for item in self.by_name.get(name, [])}
        )
        if not source_ids:
            return []

        rows = self._project_files(int(project.id), {"gameVersions": source_ids})
        found: list[Candidate] = []
        for row in rows:
            if (
                query.version_types is not None
                and RELEASE_TYPES.get(row.get("releaseType"))
                not in query.version_types
            ):
                continue
            entries = row.get("gameVersions") or []
            labels = [entry["Label"] for entry in entries]
            if not (set(labels) & query.sources):
                continue
            missing_targets = [target for target in query.targets if target not in labels]
            if not missing_targets:
                continue

            current_ids = [int(entry["ID"]) for entry in entries]
            target_ids: list[int] = []
            for target in missing_targets:
                target_ids.append(self._pick_target_id(target, entries, query.sources))
            environment_ids, environment_names = self._environment_ids(project, entries)

            planned_ids = dedupe(current_ids + target_ids + environment_ids)
            planned_names = dedupe(
                labels
                + [self.by_id[target_id]["name"] for target_id in target_ids]
                + [self.by_id[environment_id]["name"] for environment_id in environment_ids]
            )
            note = ""
            if environment_names:
                note = f"environment: {'+'.join(environment_names)}"
            found.append(
                Candidate(
                    project=project,
                    release=Release(
                        platform=self.key,
                        project_id=project.id,
                        id=str(row["id"]),
                        label=str(row.get("displayName") or row["id"]),
                        status=STATUS_NAMES.get(row.get("status"), str(row.get("status"))),
                        current=tuple(labels),
                    ),
                    planned=tuple(planned_names),
                    payload={"fileID": int(row["id"]), "gameVersions": planned_ids},
                    # 还原 = 把 gameVersions 换回写入前的那组 ID（含原 environment）。
                    revert={"fileID": int(row["id"]), "gameVersions": list(current_ids)},
                    url=f"https://www.curseforge.com/minecraft/{project.kind}/{project.slug}/files/{row['id']}",
                    note=note,
                )
            )
        found.sort(key=lambda candidate: (candidate.release.label.lower(), candidate.release.id))
        return found

    def _project_files(self, project_id: int, extra_filter: dict) -> list[dict]:
        statuses = sorted(self.statuses)
        rows: list[dict] = []
        start = 0
        while True:
            filters = {"status": statuses, "projectId": str(project_id)}
            filters.update(extra_filter)
            params = {
                "filter": json.dumps(filters),
                "range": f"[{start},{start + _FILE_PAGE_SIZE - 1}]",
                "sort": json.dumps(["DateCreated", "DESC"]),
            }
            page = request_json(
                "GET", _authors_url("/_api/project-files", params), headers=self._headers()
            ) or []
            rows.extend(page)
            if len(page) < _FILE_PAGE_SIZE:
                break
            start += _FILE_PAGE_SIZE
            time.sleep(0.3)
        # 同一个文件可能重复出现（多平台行），按 id 去重。
        dedup: dict[int, dict] = {}
        for row in rows:
            dedup[int(row["id"])] = row
        return list(dedup.values())

    def _pick_target_id(self, target: str, entries: list[dict], sources: frozenset[str]) -> int:
        candidates = self.by_name.get(target) or []
        if not candidates:
            raise PlatformError(t("curseforge.error.version_missing", version=target))
        source_types = {
            int(self.by_id[int(entry["ID"])]["gameVersionTypeID"])
            for entry in entries
            if entry["Label"] in sources and int(entry["ID"]) in self.by_id
        }
        for item in candidates:
            if int(item["gameVersionTypeID"]) in source_types:
                return int(item["id"])
        return int(candidates[0]["id"])

    def _environment_ids(self, project: Project, entries: list[dict]) -> tuple[list[int], list[str]]:
        existing = [
            int(entry["ID"])
            for entry in entries
            if int(entry["ID"]) in self.by_id
            and int(self.by_id[int(entry["ID"])]["gameVersionTypeID"]) == ENVIRONMENT_TYPE_ID
        ]
        mode = self.environment
        if mode == "preserve":
            names = [self.by_id[item]["name"] for item in existing]
            return existing, names
        if mode == "auto":
            if existing:
                names = sorted({self.by_id[item]["name"] for item in existing})
                return existing, names
            names = self._infer_environment(project.slug)
        elif mode == "both":
            names = ["Client", "Server"]
        else:
            names = [mode.capitalize()]
        ids = [self._environment_id(name) for name in names]
        return ids, names

    def _environment_id(self, name: str) -> int:
        for item in self.by_name.get(name, []):
            if int(item["gameVersionTypeID"]) == ENVIRONMENT_TYPE_ID:
                return int(item["id"])
        raise PlatformError(t("curseforge.error.environment_missing", name=name))

    def _infer_environment(self, slug: str) -> list[str]:
        """按 Modrinth 项目设置推断 Client/Server；找不到时回退为双端。"""
        if slug in self._env_cache:
            return self._env_cache[slug]
        candidates = [slug]
        for suffix in ("-fabric", "-forge", "-neoforge", "-quilt"):
            if slug.endswith(suffix):
                candidates.append(slug[: -len(suffix)])
        names = ["Client", "Server"]
        for candidate in candidates:
            try:
                data = request_json("GET", f"{MODRINTH_BASE}/project/{candidate}")
            except ApiError:
                continue
            environment = data.get("environment") or []
            if "server_only" in environment or "dedicated_server_only" in environment:
                names = ["Server"]
            elif "client_only" in environment or "singleplayer_only" in environment:
                names = ["Client"]
            elif any(
                value in environment
                for value in ("client_and_server", "client_or_server", "client_or_server_prefers_both")
            ):
                names = ["Client", "Server"]
            break
        self._env_cache[slug] = names
        return names

    def write_versions(
        self, project_id: str, release_id: str, payload: Mapping[str, Any]
    ) -> None:
        """POST update-file：gameVersions 是全量替换，必须带上 environment。"""
        try:
            post_multipart(
                f"{SITE_BASE}/api/projects/{project_id}/update-file",
                "metadata",
                dict(payload),
                headers=self._headers(),
            )
        except ApiError as exc:
            if exc.status == 400 and "1021" in exc.body:
                raise PlatformError(
                    t("curseforge.error.environment_required")
                ) from None
            raise

    def read_versions(
        self, project_id: str, release_id: str, hint_ids: Iterable[int] = ()
    ) -> frozenset[str] | None:
        """读回一个文件的 gameVersions 标签。

        ``hint_ids`` 会变成后台的 gameVersions 过滤条件（any-match），只是省请求；
        无论怎么过滤，最后都按文件 ID 定位。
        """
        hints = sorted({int(item) for item in hint_ids})
        filters = {"gameVersions": hints} if hints else {}
        for row in self._project_files(int(project_id), filters):
            if int(row["id"]) == int(release_id):
                return frozenset(entry["Label"] for entry in row.get("gameVersions") or [])
        return None

    def verify(self, candidate: Candidate) -> bool:
        """读回校验：``gameVersions`` 是全量替换语义，所以要求计划值全部出现。

        与 Modrinth 同理：只验证“目标版本在不在”会漏掉一种回归——旧标签被覆盖
        掉了但目标标签写进去了。``planned`` 已经包含 ``current``，因此
        ``planned ⊆ 读回`` 同时覆盖“目标补上了”和“旧标签没丢”。
        """
        return self.matches(
            candidate.project.id,
            candidate.release.id,
            candidate.planned,
            self.version_ids(self.targets),
        )

    def version_ids(self, names: Iterable[str]) -> list[int]:
        """把版本名换成本平台的版本 ID（同一名字可能对应多个类型）。"""
        return sorted(
            {int(item["id"]) for name in names for item in self.by_name.get(name, [])}
        )

    def request_summary(self, candidate: Candidate) -> str:
        return f"POST project {candidate.project.id} update-file"

    def reconstruct_restore(self, event: Mapping[str, Any]) -> Mapping[str, Any]:
        """旧日志没有 ``revert``：按名字反推 ID，类型优先沿用当时写入的类型。"""
        labels = list(event.get("current") or ())
        reference = {
            int(item)
            for item in (event.get("payload") or {}).get("gameVersions") or ()
            if isinstance(item, int)
        }
        types = {
            int(self.by_id[item]["gameVersionTypeID"])
            for item in reference
            if item in self.by_id
        }
        ids: list[int] = []
        for label in labels:
            options = self.by_name.get(label) or []
            chosen = next(
                (
                    item
                    for item in options
                    if int(item["gameVersionTypeID"]) in types
                ),
                options[0] if options else None,
            )
            if chosen is None:
                raise PlatformError(
                    t("curseforge.error.version_missing", version=label)
                )
            ids.append(int(chosen["id"]))
        return {
            "fileID": int(event.get("release_id") or 0),
            "gameVersions": dedupe(ids),
        }
