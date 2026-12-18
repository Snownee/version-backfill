"""CurseForge 适配器。

使用作者后台接口（X-Api-Token）列项目和候选文件，用 update-file 写入。
后台接口没有公开文档，字段可能变化；失败时会给出明确错误。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.parse
from typing import Any, Iterable, Mapping

from ..browser import BrowserSessionError, open_challenge_session
from ..http import ApiError, post_multipart, request_json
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

#: 发布类型（渠道）：**读取**时后台给的是数字，和 Modrinth 的 release/beta/alpha 对应。
RELEASE_TYPES = {1: "release", 2: "beta", 3: "alpha"}
#: 写入时 ``update-file`` 的 schema 只认字符串（``alpha`` / ``beta`` / ``release``）。
#: 读和写的形状不一致：把读取用的数字 1 发回去会被 400 拒绝——"Value 1 is not defined
#: in enum. Path 'releaseType'"。所以写入直接用渠道名，不从这里取。
CHANNEL_NAMES = frozenset(RELEASE_TYPES.values())

_FILE_PAGE_SIZE = 50


def _authors_url(path: str, params: dict) -> str:
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"{AUTHORS_BASE}{path}?{query}"


def _normalize_cookie(raw: str | None) -> str | None:
    """把从浏览器复制的 Cookie 头归一成单行值；允许带 ``Cookie:`` 前缀。"""
    if not raw:
        return None
    text = raw.strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    text = " ".join(line.strip() for line in text.splitlines() if line.strip())
    return text or None


def _browser_timeout() -> float:
    raw = (os.environ.get("CURSEFORGE_BROWSER_TIMEOUT") or "").strip()
    try:
        value = float(raw) if raw else 180.0
    except ValueError:
        return 180.0
    return value if value > 0 else 180.0


@register
class CurseForgePlatform(PlatformAdapter):
    key = "curseforge"
    title = "CurseForge"
    supports_channels = True

    #: 后台索引有延迟，写完之后要等几秒才读得到。
    verify_attempts = 5
    verify_delay = 1.5

    def __init__(self, args) -> None:
        super().__init__(args)
        self.token = resolve_token(
            getattr(args, "curseforge_token_file", None), "CURSE_TOKEN"
        )
        #: 浏览器通过 Cloudflare 验证后的 Cookie 与 User-Agent。两者要匹配，
        #: 否则 cf_clearance 不会生效；没有配置时退回普通请求。
        self.cookie = _normalize_cookie(
            resolve_token(getattr(args, "curseforge_cookie_file", None), "CURSE_COOKIE")
        )
        user_agent = (
            getattr(args, "curseforge_user_agent", None)
            or os.environ.get("CURSE_USER_AGENT")
            or ""
        )
        self.user_agent = user_agent.strip() or None
        self.open_browser = bool(getattr(args, "curseforge_browser", False))
        self.statuses = tuple(
            sorted(int(item) for item in split_values(args.curseforge_statuses))
        )
        roles = split_values(args.curseforge_role)
        self.roles = frozenset() if "all" in roles else frozenset(roles)
        self.environment = args.curseforge_environment
        self.by_id: dict[int, dict] = {}
        self.by_name: dict[str, list[dict]] = {}
        self._env_cache: dict[str, list[str]] = {}
        #: project_id -> 归一化后的发布列表；改发布类型的扫描与写前复查共用。
        self._channel_cache: dict[str, list[Entry]] = {}
        #: release_id -> 后台返回的文件行（整表回写时要原样带回 gameVersions 的 ID）。
        self._channel_rows: dict[str, dict] = {}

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
        group.add_argument(
            "--curseforge-cookie-file",
            metavar="PATH",
            help=t("curseforge.arg.cookie_file"),
        )
        group.add_argument(
            "--curseforge-user-agent",
            metavar="UA",
            help=t("curseforge.arg.user_agent"),
        )
        group.add_argument(
            "--curseforge-browser",
            action="store_true",
            help=t("curseforge.arg.browser"),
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
        cookie_file = getattr(args, "curseforge_cookie_file", None)
        if cookie_file:
            try:
                read_token_file(cookie_file)
            except (OSError, ValueError) as exc:
                raise UsageError(
                    t("curseforge.error.cookie_file", path=cookie_file, error=exc)
                ) from None

    def _headers(self) -> dict[str, str]:
        headers = {"X-Api-Token": self.token} if self.token else {}
        if self.cookie:
            headers["Cookie"] = self.cookie
        if self.user_agent:
            headers["User-Agent"] = self.user_agent
        return headers

    def _session_works(self, cookie: str, user_agent: str) -> bool:
        """浏览器会话是否已经能通过 Cloudflare；用于轮询验证结果。"""
        headers = {"Cookie": cookie, "User-Agent": user_agent}
        if self.token:
            headers["X-Api-Token"] = self.token
        try:
            # 不在这里做挑战重试：轮询本身就是重试，单次请求失败就继续等。
            request_json(
                "GET",
                f"{SITE_BASE}/api/game/versions",
                headers=headers,
                challenge_retries=0,
            )
            return True
        except ApiError as exc:
            if exc.challenge or exc.status in (401, 403):
                return False
            raise

    def prepare(self) -> str:
        if not self.token:
            raise PlatformError(t("curseforge.error.no_token"))
        if self.open_browser:
            print(t("curseforge.browser.opening"), file=sys.stderr, flush=True)
            try:
                session = open_challenge_session(
                    f"{SITE_BASE}/api/game/versions",
                    self._session_works,
                    timeout=_browser_timeout(),
                    on_waiting=lambda: print(
                        t("curseforge.browser.waiting"),
                        file=sys.stderr,
                        flush=True,
                    ),
                )
            except BrowserSessionError as exc:
                raise PlatformError(
                    t("curseforge.error.browser_session", error=exc)
                ) from None
            self.cookie = session.cookie
            self.user_agent = session.user_agent
            print(t("curseforge.browser.ready"), file=sys.stderr, flush=True)
        # 用最小请求验证令牌；同时确认后台接口可用。
        probe = _authors_url(
            "/_api/projects",
            {"filter": json.dumps({"status": [4]}), "range": "[0,0]", "sort": json.dumps(["status", "ASC"])},
        )
        try:
            request_json("GET", probe, headers=self._headers())
            versions = request_json(
                "GET", f"{SITE_BASE}/api/game/versions", headers=self._headers()
            ) or []
        except ApiError as exc:
            if exc.challenge:
                raise PlatformError(
                    t("curseforge.error.cloudflare_challenge")
                ) from None
            if exc.status in (401, 403):
                raise PlatformError(t("curseforge.error.token_rejected")) from None
            raise PlatformError(
                t("curseforge.error.api_unavailable", error=exc)
            ) from None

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
            current_id_set = set(current_ids)
            added_environment_ids = [
                item
                for item in dedupe(environment_ids)
                if item not in current_id_set
            ]
            if added_environment_ids:
                added_names = [
                    self.by_id[item]["name"] for item in added_environment_ids
                ]
                note = f"environment: {'+'.join(added_names)}"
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
            # 数据包没有 Client/Server 之分；补上会被 CurseForge 以“invalid game
            # version ID”拒绝。其它类型仍然按 Modrinth 的 environment 推断。
            if project.kind == CLASS_SLUGS["datapack"]:
                return [], []
            names = self._infer_environment(project.slug)
        elif mode == "both":
            names = ["Client", "Server"]
        else:
            names = [mode.capitalize()]
        ids = [self._environment_id(name) for name in names]
        return ids, names

    def _added_environment(self, entries: list[dict]) -> tuple[list[int], list[str]]:
        """改发布类型时额外补的 environment（默认一个都不补）。

        只有文件一个 environment 都没有、且用户显式选了 ``client`` / ``server`` /
        ``both`` 时才补。补标签确实会改变文件的标签集合，所以必须由命令行明确要求，
        并在候选的 ``note`` 里写出来——默认的 ``auto`` / ``preserve`` 保持原样，
        那种文件会在写入时被 CurseForge 拒绝，错误信息会说明冲突。
        """
        has_environment = any(
            int(entry["ID"]) in self.by_id
            and int(self.by_id[int(entry["ID"])]["gameVersionTypeID"])
            == ENVIRONMENT_TYPE_ID
            for entry in entries
        )
        if has_environment or self.environment in ("auto", "preserve"):
            return [], []
        if self.environment == "both":
            names = ["Client", "Server"]
        else:
            names = [self.environment.capitalize()]
        return [self._environment_id(name) for name in names], names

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

    # -- 改发布类型 ---------------------------------------------------------
    #
    # 后台的 update-file 没有部分更新：``gameVersions`` 是整表替换。所以“只改渠道”
    # 只能把写入前读到的 ID 原样带回，并在写前复查、写后等值校验。这里刻意不调用
    # ``_pick_target_id`` / ``_environment_ids``——它们是整条链路里唯一会重新推导标签
    # 的地方，也是唯一可能悄悄改动 Minecraft 版本的地方。
    #
    # 唯一的例外是 environment：CurseForge 现在要求文件至少带一个 environment 才能
    # 写入，而有些老文件没有。这时只有用户在命令行显式指定 ``--curseforge-environment
    # client|server|both`` 才会补上（``_added_environment``），并且列表和日志里会写明；
    # 默认绝不替用户改标签，那种文件会带着解释被跳过。

    def channel_entries(self, project: Project, refresh: bool = False) -> list[Entry]:
        cached = self._channel_cache.get(project.id)
        if cached is not None and not refresh:
            return cached
        # 这里不按 gameVersions 过滤：要判断“哪个最新”，必须看到该版本的全部发布，
        # 包括那些渠道比来源更低的（它们同样可能占据“最新”这个位置）。
        rows = self._project_files(int(project.id), {})
        entries: list[Entry] = []
        for row in rows:
            release_id = str(row["id"])
            self._channel_rows[release_id] = row
            raw = row.get("gameVersions") or []
            entries.append(
                Entry(
                    release_id=release_id,
                    label=str(row.get("displayName") or row["id"]),
                    channel=RELEASE_TYPES.get(as_int(row.get("releaseType"))) or "",
                    tags=frozenset(str(item["Label"]) for item in raw),
                    loaders=normalize_loaders(item["Label"] for item in raw),
                    published=parse_timestamp(
                        row.get("dateCreated") or row.get("fileDate")
                    ),
                    tag_ids=tuple(
                        int(item["ID"]) for item in raw if "ID" in item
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
            row = self._channel_rows.get(entry.release_id) or {}
            raw = row.get("gameVersions") or []
            current = tuple(str(item["Label"]) for item in raw)
            tag_ids = [int(item["ID"]) for item in raw if "ID" in item]
            # 只有显式选 environment 时才补；补了就在 note 里写明，列表要能看见。
            added_ids, added_names = self._added_environment(raw)
            planned_ids = [*tag_ids, *added_ids]
            note = (
                t("curseforge.note.environment_added", names="+".join(added_names))
                if added_names
                else ""
            )
            found.append(
                Candidate(
                    project=project,
                    release=Release(
                        platform=self.key,
                        project_id=project.id,
                        id=entry.release_id,
                        label=entry.label,
                        status=STATUS_NAMES.get(
                            row.get("status"), str(row.get("status"))
                        ),
                        current=current,
                        channel=entry.channel,
                        loaders=entry.loaders,
                        published=entry.published,
                    ),
                    planned=current + tuple(added_names),
                    payload={CHANNEL_FIELD: target},
                    # 还原 = 渠道回旧值 + 写入前的标签 ID 原样回传（整表回写必须带）。
                    revert={
                        "fileID": int(entry.release_id),
                        CHANNEL_FIELD: entry.channel,
                        "gameVersions": tag_ids,
                    },
                    url=(
                        f"https://www.curseforge.com/minecraft/{project.kind}"
                        f"/{project.slug}/files/{entry.release_id}"
                    ),
                    field=CHANNEL_FIELD,
                    latest_for=pick.latest_for,
                    expected_tag_ids=tuple(planned_ids),
                    note=note,
                )
            )
        found.sort(key=lambda item: (item.release.label.lower(), item.release.id))
        return found, scan

    def write_channel(
        self,
        project_id: str,
        release_id: str,
        channel: str,
        tag_ids: Iterable[int] = (),
    ) -> None:
        """update-file 整表回写：渠道换掉，gameVersions 原样带回。

        ``tag_ids`` 是这次要写回的完整标签列表：通常就是写入前的快照，只有在显式
        要求补 environment 时才多了那几个 ID。
        """
        ids = [int(item) for item in tag_ids]
        if not ids:
            # 没有标签快照就整表回写，等于把该文件的版本标签清空——宁可不写。
            raise PlatformError(
                t("curseforge.error.no_tag_snapshot", release=release_id)
            )
        if channel not in CHANNEL_NAMES:
            # 不把不认识的渠道名发给平台：那只会换来一条难懂的 400。
            raise PlatformError(
                t("error.unknown_version_types", values=channel, kinds="release, beta, alpha")
            )
        self._update_file(
            project_id,
            {
                "fileID": int(release_id),
                # 字符串枚举，见 CHANNEL_NAMES 的说明。
                "releaseType": channel,
                "gameVersions": ids,
            },
            promote=True,
        )

    def read_release(self, project_id: str, release_id: str) -> ChannelState | None:
        for row in self._project_files(int(project_id), {}):
            if int(row["id"]) == int(release_id):
                raw = row.get("gameVersions") or []
                return ChannelState(
                    channel=RELEASE_TYPES.get(as_int(row.get("releaseType"))) or "",
                    tags=frozenset(str(item["Label"]) for item in raw),
                    tag_ids=tuple(int(item["ID"]) for item in raw if "ID" in item),
                )
        return None

    def channel_request_summary(self, candidate: Candidate) -> str:
        return f"POST project {candidate.project.id} update-file"

    def _update_file(
        self, project_id: str, metadata: Mapping[str, Any], *, promote: bool = False
    ) -> None:
        try:
            post_multipart(
                f"{SITE_BASE}/api/projects/{project_id}/update-file",
                "metadata",
                dict(metadata),
                headers=self._headers(),
            )
        except ApiError as exc:
            if exc.status == 400 and "1021" in exc.body:
                # 补标签模式可以自己挑一个 environment；改发布类型模式承诺不动标签，
                # 所以只能把冲突讲清楚，不能替用户改。
                key = (
                    "curseforge.error.environment_required_promote"
                    if promote
                    else "curseforge.error.environment_required"
                )
                raise PlatformError(t(key)) from None
            raise

    def write_versions(
        self, project_id: str, release_id: str, payload: Mapping[str, Any]
    ) -> None:
        """POST update-file：gameVersions 是全量替换，必须带上 environment。"""
        self._update_file(project_id, payload)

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
