"""项目筛选：``--project`` / ``--exclude-project`` 的解析与匹配。

匹配规则很简单，但三条都值得写下来：

* 每个值可以是 ``平台:值``，也可以是不带平台的裸值。只有前缀是已注册平台的 key 时
  才按平台解析——标题里本来就可能带冒号（``Create: Above and Beyond``），不能一律
  当成分隔符。
* 值按 **平台 ID、slug、标题** 匹配，大小写不敏感。同一个模组在两个平台的 slug 通常
  相同，所以裸值天然跨平台；ID 不是（``abc12345`` 只存在于 Modrinth）。
* 排除列表的拼写错误同样危险：以为排除了的项目其实还在跑。所以两个列表都做
  “有没有匹配到”的校验，由调用方决定怎么报错。

除了名字，还能按项目指标筛：下载量下限、以及“项目最近活动”时间窗（平台字段不同，
但语义都是项目最近一次变动，见各适配器的 ``projects()``）。指标由适配器填在
``Project`` 上；整台平台都给不出时不能当成“筛掉全部”，要报错——见 ``missing_metrics``。

本模块只做纯粹的匹配，不认识 i18n、不认识退出码；把判定结果交给命令行去喊。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from .models import Project


@dataclass(frozen=True)
class Spec:
    """一条筛选条件。``text`` 是用户原样输入（报错时照抄回去），``key`` 用来匹配。"""

    platform: str | None
    text: str
    key: str

    @property
    def display(self) -> str:
        return self.text


def parse_specs(
    values: Iterable[str] | None, platforms: Iterable[str]
) -> tuple[Spec, ...]:
    """把 ``--project`` / ``--exclude-project`` 的原始值解析成条件列表。

    可重复、可逗号分隔；重复项按（平台, 归一化值）去重。``platforms`` 是「哪些前缀
    算平台名」，通常是已注册的平台 key。
    """
    known = {item.lower() for item in platforms}
    specs: list[Spec] = []
    seen: set[tuple[str | None, str]] = set()
    for chunk in values or ():
        for raw in str(chunk).split(","):
            text = raw.strip()
            if not text:
                continue
            platform = None
            body = text
            if ":" in text:
                head, tail = text.split(":", 1)
                if head.strip().lower() in known and tail.strip():
                    platform = head.strip().lower()
                    body = tail.strip()
            key = body.casefold()
            marker = (platform, key)
            if marker in seen:
                continue
            seen.add(marker)
            specs.append(Spec(platform=platform, text=text, key=key))
    return tuple(specs)


def _matches(spec: Spec, project: Project) -> bool:
    if spec.platform is not None and project.platform != spec.platform:
        return False
    return spec.key in {
        project.id.casefold(),
        project.slug.casefold(),
        project.title.casefold(),
    }


@dataclass(frozen=True)
class TimeWindow:
    """项目最近活动时间的闭区间；端点为 None 表示该侧不设限。"""

    start: datetime | None = None
    end: datetime | None = None

    def contains(self, moment: datetime | None) -> bool:
        if moment is None:
            return False
        if self.start is not None and moment < self.start:
            return False
        if self.end is not None and moment > self.end:
            return False
        return True


@dataclass(frozen=True)
class Selection:
    """一次运行的项目筛选条件：白/黑名单，加上可选的项目指标门槛。"""

    include: tuple[Spec, ...] = ()
    exclude: tuple[Spec, ...] = ()
    min_downloads: int | None = None
    window: TimeWindow | None = None

    def __bool__(self) -> bool:
        return bool(
            self.include
            or self.exclude
            or self.min_downloads is not None
            or self.window is not None
        )

    def apply(self, projects: Sequence[Project]) -> list[Project]:
        kept: list[Project] = []
        for project in projects:
            if self.include and not any(
                _matches(spec, project) for spec in self.include
            ):
                continue
            if any(_matches(spec, project) for spec in self.exclude):
                continue
            if self.min_downloads is not None:
                # 没有指标就证明不了它达标；宁可当成不匹配，也不要默认放行。
                if project.downloads is None or project.downloads < self.min_downloads:
                    continue
            if self.window is not None and not self.window.contains(project.updated):
                continue
            kept.append(project)
        return kept

    def missing_metrics(self, projects: Sequence[Project]) -> tuple[str, ...]:
        """这台平台是否真的给得出本次要用的指标。

        全都没有才算给不出：单个项目缺一个值可能只是数据问题，整批都没有说明适配器
        根本没填。给不出时命令行要报错，而不是把整台平台筛成 0 个项目。
        """
        if not projects:
            return ()
        missing: list[str] = []
        if self.min_downloads is not None and all(
            project.downloads is None for project in projects
        ):
            missing.append("downloads")
        if self.window is not None and all(
            project.updated is None for project in projects
        ):
            missing.append("updated")
        return tuple(missing)

    def missing(
        self,
        available: Mapping[str, Sequence[Project]],
        attempted: set[str],
    ) -> tuple[tuple[Spec, ...], tuple[Spec, ...], tuple[Spec, ...]]:
        """返回 ``(没匹配到的, 无法确认的, 平台不在本次范围的)``。

        三种情况分开，是因为处置不同：没匹配到要说错别字，无法确认只能警告（平台的
        项目列表没读出来，不代表它不存在），平台不在范围内则是用错了命令。
        """
        unmatched: list[Spec] = []
        unverified: list[Spec] = []
        unscanned: list[Spec] = []
        everything = [project for items in available.values() for project in items]
        any_failed = any(key not in available for key in attempted)

        for spec in (*self.include, *self.exclude):
            if spec.platform is not None:
                if spec.platform not in attempted:
                    unscanned.append(spec)
                elif spec.platform not in available:
                    unverified.append(spec)
                elif not any(
                    _matches(spec, project)
                    for project in available[spec.platform]
                ):
                    unmatched.append(spec)
            elif any_failed:
                # 有平台整个没列出来，裸值可能正好住在那儿，不能判它不存在。
                unverified.append(spec)
            elif not any(_matches(spec, project) for project in everything):
                unmatched.append(spec)

        return tuple(unmatched), tuple(unverified), tuple(unscanned)
