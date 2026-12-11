"""共享命令行：列出、预览、确认、写入、校验，并记录操作日志。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from ._version import __version__
from .audit import AuditLog, default_log_path
from .http import ApiError
from .i18n import SUPPORTED_LANGUAGES, join, set_language, t
from .models import CHANNEL_FIELD, TAG_FIELD, Candidate, Query
from .platforms import (
    PlatformAdapter,
    PlatformError,
    UsageError,
    available,
    get_platform,
)
from .progress import ProgressBoard
from .promotion import (
    SKIP_ALREADY_TARGET,
    SKIP_OTHER_CHANNEL,
    SKIP_TOO_RECENT,
    SKIP_UNDATED,
    Scan,
)
from .report import ReleaseReport, Report
from .selection import Selection, TimeWindow, parse_specs
from .undo import UndoError, attempted_count, load_records, undoable_events
from .util import (
    CHANNEL_RANK,
    PROJECT_KINDS,
    VERSION_TYPES,
    parse_time_bound,
    split_values,
)


def _parse_targets(values: list[str] | None) -> list[str]:
    result: list[str] = []
    for chunk in values or []:
        for item in chunk.split(","):
            item = item.strip()
            if item and item not in result:
                result.append(item)
    return result


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def _per_platform(tasks):
    """每个平台一个线程跑自己的活儿，按输入顺序收回 ``(结果, 异常)``。

    单平台时原地执行：多一个线程只会给测试和实际运行增加调度噪音，结果完全一样。
    线程里不打印、不写日志——共享状态（``report``、``audit``、stdout）留给主线程按
    固定顺序处理，输出才不会随线程赛跑而变；写入阶段是例外，那里整块加锁打印。
    """

    def run(task):
        try:
            return task(), None
        except Exception as exc:  # 收集起来交给主线程报，线程里不打印
            return None, exc

    if len(tasks) <= 1:
        return [run(task) for task in tasks]
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        return list(pool.map(run, tasks))


def _prescan_language(argv: list[str]) -> str | None:
    """在 argparse 之前先找出 --lang，让帮助和报错本身也用对语言。"""
    value = None
    for index, arg in enumerate(argv):
        if arg == "--":
            break
        if arg == "--lang" and index + 1 < len(argv):
            value = argv[index + 1]
        elif arg.startswith("--lang="):
            value = arg.split("=", 1)[1]
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    # 必须在 argparse 输出任何东西之前配好 stdio：--help/--version/参数报错都在
    # 解析阶段直接写出。Windows 上把输出重定向到非 UTF-8 句柄时（CI 就是这种），
    # 中文文案会撞 UnicodeEncodeError，而不是降级成替换字符。
    _configure_stdio()
    argv = list(sys.argv[1:] if argv is None else argv)
    # 先定语言，再构造解析器：--help、分组标题和报错文案才会是正确的语言。
    set_language(_prescan_language(argv))
    parser = argparse.ArgumentParser(
        prog="version_backfill",
        description=t("cli.description"),
        epilog=t("cli.epilog"),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help=t("cli.arg.version"),
    )
    parser.add_argument(
        "--platform",
        choices=["all", *available()],
        default="all",
        help=t("cli.arg.platform"),
    )
    parser.add_argument(
        "--target",
        action="append",
        metavar="VERSION",
        help=t("cli.arg.target"),
    )
    parser.add_argument(
        "--source",
        help=t("cli.arg.source"),
    )
    parser.add_argument(
        "--types",
        default="mod",
        help=t("cli.arg.types"),
    )
    parser.add_argument(
        "--project",
        action="append",
        metavar="ID|SLUG|TITLE",
        help=t("cli.arg.project"),
    )
    parser.add_argument(
        "--exclude-project",
        action="append",
        metavar="ID|SLUG|TITLE",
        help=t("cli.arg.exclude_project"),
    )
    parser.add_argument(
        "--min-downloads",
        type=int,
        metavar="N",
        help=t("cli.arg.min_downloads"),
    )
    parser.add_argument(
        "--updated-since",
        metavar="WHEN",
        help=t("cli.arg.updated_since"),
    )
    parser.add_argument(
        "--updated-until",
        metavar="WHEN",
        help=t("cli.arg.updated_until"),
    )
    parser.add_argument(
        "--version-types",
        metavar="TYPES",
        help=t("cli.arg.version_types"),
    )
    parser.add_argument(
        "--set-version-type",
        choices=["release", "beta", "alpha"],
        metavar="TYPE",
        help=t("cli.arg.set_version_type"),
    )
    parser.add_argument(
        "--min-age",
        metavar="WHEN",
        help=t("cli.arg.min_age"),
    )
    parser.add_argument("--dry-run", action="store_true", help=t("cli.arg.dry_run"))
    parser.add_argument("--yes", action="store_true", help=t("cli.arg.yes"))
    parser.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help=t("cli.arg.limit"),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help=t("cli.arg.json"),
    )
    parser.add_argument(
        "--log",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=t("cli.arg.log"),
    )
    parser.add_argument(
        "--log-file",
        help=t("cli.arg.log_file"),
    )
    parser.add_argument(
        "--undo",
        metavar="LOG",
        help=t("cli.arg.undo"),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=t("cli.arg.force"),
    )
    parser.add_argument(
        "--lang",
        choices=["auto", *SUPPORTED_LANGUAGES],
        default="auto",
        help=t("cli.arg.lang"),
    )

    for key in available():
        get_platform(key).add_arguments(parser)
    args = parser.parse_args(argv)
    # 命令行上的 --lang 优先于预扫描结果（正常情况下两者一致）。
    set_language(args.lang)
    _validate_type_vocabulary(args, parser)
    # --version-types 要在模式校验之前归一：改发布类型模式把它当作“来源渠道”，
    # 空集合和拼错的值必须在这里就失败。
    args.version_types = _version_types(args.version_types, parser)
    if args.undo:
        # --undo 走的是日志还原，不需要也不该混入任何筛选或动作参数。
        if args.target or args.source or args.set_version_type:
            parser.error(t("error.undo_exclusive"))
        if _has_filters(args):
            parser.error(t("error.undo_filter"))
    elif args.set_version_type:
        # 改发布类型模式：不补标签，所以 --target 没有意义；--source 决定范围，
        # --version-types 决定从哪些渠道升级。三者缺一都会导致“范围不明”，而范围
        # 不明的批量写入正是这个工具最怕的事。
        if args.target:
            parser.error(t("error.promote_no_target"))
        if not args.source:
            parser.error(t("error.promote_needs_source"))
        if not args.version_types:
            parser.error(t("error.promote_needs_channels"))
        for channel in sorted(args.version_types):
            if CHANNEL_RANK[channel] >= CHANNEL_RANK[args.set_version_type]:
                parser.error(
                    t(
                        "error.promote_direction",
                        source=channel,
                        target=args.set_version_type,
                    )
                )
    elif args.target is None or args.source is None:
        parser.error(t("error.missing_target_source"))
    # --min-age 说的是“最新那次发布要放多久”，只有改发布类型模式有这个概念；补标签
    # 模式里静默忽略它就等于让用户以为筛过了，所以直接拒绝。
    if args.min_age is not None and not args.set_version_type:
        parser.error(t("error.min_age_needs_promotion"))
    args.published_before = _published_before(args.min_age, parser)
    if args.limit is not None and args.limit < 1:
        parser.error(t("error.invalid_limit"))
    if args.min_downloads is not None and args.min_downloads < 0:
        parser.error(t("error.invalid_min_downloads"))
    args.time_window = _time_window(args.updated_since, args.updated_until, parser)
    return args


def _validate_type_vocabulary(args, parser) -> None:
    """类型词表是跨平台统一的；拼错的类型过去只会静默筛出 0 个项目，现在直接报错。"""
    unknown = sorted(
        item
        for item in split_values(args.types)
        if item.lower() != "all" and item.lower() not in PROJECT_KINDS
    )
    if unknown:
        parser.error(
            t(
                "error.unknown_types",
                values=join(unknown),
                kinds=join(sorted(PROJECT_KINDS)),
            )
        )


def _has_filters(args) -> bool:
    """这次运行有没有带项目/发布级别的筛选（--undo 不能和它们同用）。"""
    return bool(
        args.project
        or args.exclude_project
        or args.min_downloads is not None
        or args.updated_since
        or args.updated_until
        or args.version_types
        or args.min_age is not None
    )


def _version_types(value, parser):
    """把 ``--version-types`` 归一成小写集合；None 表示不过滤。"""
    names = {item.lower() for item in split_values(value)}
    unknown = sorted(names - VERSION_TYPES)
    if unknown:
        parser.error(
            t(
                "error.unknown_version_types",
                values=join(unknown),
                kinds=join(sorted(VERSION_TYPES)),
            )
        )
    return frozenset(names) or None


def _time_window(since, until, parser):
    """解析 ``--updated-since`` / ``--updated-until``；两者一起构成闭区间。"""
    if not since and not until:
        return None
    now = datetime.now(timezone.utc)
    start = parse_time_bound(since, now, end=False)
    end = parse_time_bound(until, now, end=True)
    if since and start is None:
        parser.error(t("error.invalid_time", option="--updated-since", value=since))
    if until and end is None:
        parser.error(t("error.invalid_time", option="--updated-until", value=until))
    if start is not None and end is not None and start > end:
        parser.error(
            t(
                "error.empty_time_range",
                since=start.replace(microsecond=0).isoformat(),
                until=end.replace(microsecond=0).isoformat(),
            )
        )
    return TimeWindow(start=start, end=end)


def _published_before(value, parser):
    """把 ``--min-age`` 解析成截止时刻：最新一次发布必须发布在这一刻或更早。

    相对写法（``2mo``）按运行时刻往前数，日期写法取当天最后一刻（含当天）；两种都
    在这里落成绝对时间，方便写进日志和 --json 复现。
    """
    if not value:
        return None
    cutoff = parse_time_bound(value, datetime.now(timezone.utc), end=True)
    if cutoff is None:
        parser.error(t("error.invalid_time", option="--min-age", value=value))
    return cutoff


def _selection(args: argparse.Namespace) -> list[str]:
    if args.platform == "all":
        return available()
    return [args.platform]


def _build_adapters(
    args: argparse.Namespace, audit: AuditLog, report: Report
) -> list[PlatformAdapter]:
    adapters = [get_platform(key)(args) for key in _selection(args)]
    # prepare() 也要发请求（Modrinth 的 /user、CurseForge 的版本表），平台之间互不依赖，
    # 所以各自在自己的线程里做；结果仍按平台顺序汇报。
    results = _per_platform([lambda adapter=adapter: adapter.prepare() for adapter in adapters])
    built: list[PlatformAdapter] = []
    for adapter, (label, error) in zip(adapters, results):
        entry = report.platform(adapter.key, adapter.title)
        if error is not None:
            message = _describe_error(error)
            entry.status = "unavailable" if args.platform == adapter.key else "skipped"
            entry.error = message
            report.warn(f"{adapter.title}: {message}")
            audit.event("platform_skip", platform=adapter.key, error=message)
            if args.platform == adapter.key:
                print(
                    t("platform.init_failed", title=adapter.title, error=message),
                    file=sys.stderr,
                )
                return []
            print(
                t("platform.skip", title=adapter.title, error=message),
                file=sys.stderr,
            )
            continue
        adapter.account = label
        entry.status = "ready"
        entry.account = label
        audit.event("platform_ready", platform=adapter.key, account=label)
        print(t("platform.account", title=adapter.title, account=label))
        built.append(adapter)
    return built


def _channel_capable(
    adapters: list[PlatformAdapter], audit: AuditLog, report: Report
) -> list[PlatformAdapter]:
    """改发布类型只支持声明了 ``supports_channels`` 的平台。

    不支持的平台要明说并跳过：静默地什么都不做，对一个会写线上数据的工具是最坏的
    失败方式——看上去一切正常。
    """
    capable: list[PlatformAdapter] = []
    for adapter in adapters:
        if adapter.supports_channels:
            capable.append(adapter)
            continue
        message = t("error.no_channel_support", title=adapter.title)
        report.warn(message)
        print(message, file=sys.stderr)
        audit.event("platform_skip", platform=adapter.key, error=message)
    return capable


def _resolve_targets(
    adapter: PlatformAdapter,
    targets: tuple[str, ...],
    audit: AuditLog,
    report: Report,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """按平台版本表区分存在/缺失的目标版本；缺失只提示，不当作失败。"""
    entry = report.platform(adapter.key, adapter.title)
    try:
        catalog = adapter.known_versions()
    except (PlatformError, ApiError) as exc:
        audit.event("target_check_skipped", platform=adapter.key, error=str(exc))
        print(
            t("platform.versions_unavailable", title=adapter.title, error=exc),
            file=sys.stderr,
        )
        entry.targets_available = list(targets)
        return tuple(targets), ()

    if catalog is None:
        entry.targets_available = list(targets)
        return tuple(targets), ()

    missing = tuple(target for target in targets if target not in catalog)
    available = tuple(target for target in targets if target in catalog)
    entry.targets_available = list(available)
    entry.targets_missing = list(missing)
    if missing:
        audit.event("target_missing", platform=adapter.key, missing=list(missing))
        print(
            t(
                "platform.versions_missing",
                title=adapter.title,
                versions=join(missing),
            ),
            file=sys.stderr,
        )
    return available, missing


def _check_selection(
    selection: Selection,
    listed,
    attempted: set[str],
    report: Report,
) -> None:
    """筛选条件对不上时在这里失败，而不是静默地少处理项目。

    打错一个 slug 就会被当成“没有需要处理的”，对一个会写线上数据的工具来说是最坏的
    失败方式：看上去一切正常。所以四种情况分开处置——平台不在本次范围、完全没匹配
    到、平台给不出要用的指标（否则等于把整台平台筛成 0 个）、以及平台的项目列表没
    读出来（只能警告，因为它可能真的存在）。
    """
    if not selection:
        return
    available_projects = {adapter.key: projects for adapter, _, projects in listed}
    unmatched, unverified, unscanned = selection.missing(
        available_projects, attempted
    )
    if unscanned:
        platforms = sorted(
            {spec.platform for spec in unscanned if spec.platform is not None}
        )
        message = t(
            "error.filter_platform",
            values=join([spec.display for spec in unscanned]),
            platforms=join(platforms),
        )
        print(message, file=sys.stderr)
        report.warn(message)
        raise UsageError(message)
    if unmatched:
        message = t(
            "error.filter_no_match",
            values=join([spec.display for spec in unmatched]),
        )
        print(message, file=sys.stderr)
        report.warn(message)
        raise UsageError(message)
    for adapter, _, projects in listed:
        missing = selection.missing_metrics(projects)
        if missing:
            # 整台平台都给不出这个指标：不能当成“筛掉全部”，那是另一种静默空转。
            message = t(
                "error.filter_metric_unsupported",
                title=adapter.title,
                metrics=join(missing),
            )
            print(message, file=sys.stderr)
            report.warn(message)
            raise UsageError(message)
    if unverified:
        message = t(
            "project.filter_unverified",
            values=join([spec.display for spec in unverified]),
        )
        print(message, file=sys.stderr)
        report.warn(message)


def _scan_platform(adapter, query: Query, projects, progress: ProgressBoard | None = None):
    """在一个平台上逐个被选中的项目找候选；单条失败只记录，不中断整台平台。

    ``progress`` 在读取每个项目之前更新这台平台的那一行：几十个项目的扫描是整条命令
    里最安静的一段，没有项目名就跟卡住了一样。
    """
    candidates: list[Candidate] = []
    scans: list[Scan] = []
    errors: list[tuple[str, str, str]] = []
    total = len(projects)
    for index, project in enumerate(projects, 1):
        if progress is not None:
            progress.update(
                adapter.key,
                t(
                    "progress.scan",
                    title=adapter.title,
                    done=index,
                    total=total,
                    project=project.title,
                    candidates=len(candidates),
                ),
            )
        try:
            if query.target_channel:
                found, scan = adapter.channel_candidates(project, query)
                candidates.extend(found)
                scans.append(scan)
            else:
                candidates.extend(adapter.candidates(project, query))
        except Exception as exc:
            errors.append((project.id, project.title, _describe_error(exc)))
    return candidates, scans, errors


def _collect(
    entries,
    query: Query,
    audit: AuditLog,
    report: Report,
    selection: Selection,
):
    """先列出各平台的项目并按选择过滤，再逐个项目找候选。

    分两步是必要的：``--project`` 打错字必须在写任何东西之前报错，而“有没有匹配到”
    要等所有平台的项目列表都回来才知道。每一步都在各平台自己的线程里跑：请求是延迟
    瓶颈，并行之后一次双平台扫描只等“较慢的那一台”，而不是两台相加。
    """
    pairs = [
        (adapter, replace(query, targets=tuple(known))) for adapter, known in entries
    ]

    listed = []
    results = _per_platform(
        [lambda adapter=adapter: adapter.projects() for adapter, _ in pairs]
    )
    for (adapter, scoped), (projects, error) in zip(pairs, results):
        entry = report.platform(adapter.key, adapter.title)
        if error is not None:
            message = _describe_error(error)
            audit.event(
                "platform_error", platform=adapter.key, stage="projects", error=message
            )
            report.warn(f"{adapter.title}: {message}")
            entry.error = message
            print(
                t("platform.projects_failed", title=adapter.title, error=message),
                file=sys.stderr,
            )
            continue
        print(
            t("platform.projects_scanning", title=adapter.title, projects=len(projects))
        )
        listed.append((adapter, scoped, projects))

    _check_selection(selection, listed, {adapter.key for adapter, _ in entries}, report)

    work = []
    for adapter, scoped, projects in listed:
        selected = selection.apply(projects)
        if selection:
            print(
                t(
                    "platform.projects_selected",
                    title=adapter.title,
                    selected=len(selected),
                    total=len(projects),
                )
            )
        work.append((adapter, scoped, projects, selected))

    # 扫描是最安静的一段：每台平台一行原地刷新的进度，让“还在跑”看得见。
    progress = ProgressBoard()
    try:
        scanned = _per_platform(
            [
                lambda adapter=adapter, scoped=scoped, selected=selected: _scan_platform(
                    adapter, scoped, selected, progress
                )
                for adapter, scoped, _, selected in work
            ]
        )
    finally:
        progress.close()

    plans = []
    for (adapter, scoped, projects, selected), (found, error) in zip(work, scanned):
        if error is not None:
            # 单条项目的失败已经收进 errors；走到这里说明是更外面的意外，同样只影响
            # 这一台平台：记下来、照样给它一条空计划，后面的统计才不会错位。
            message = _describe_error(error)
            audit.event(
                "platform_error", platform=adapter.key, stage="scan", error=message
            )
            report.warn(f"{adapter.title}: {message}")
            print(
                t("platform.projects_failed", title=adapter.title, error=message),
                file=sys.stderr,
            )
            plans.append((adapter, len(selected), []))
            continue
        candidates, scans, errors = found
        for project_id, project_title, message in errors:
            audit.event(
                "project_error",
                platform=adapter.key,
                project_id=project_id,
                project=project_title,
                error=message,
            )
            report.warn(message)
            print(
                t(
                    "project.skipped",
                    title=adapter.title,
                    project=project_title,
                    error=message,
                ),
                file=sys.stderr,
            )
        if scans:
            # 扫描明细要汇总并打出来：0 条候选时，“扫了 40 个项目”和“扫了 40 个
            # 项目但全是 release”是完全不同的两件事，用户必须能分清。
            merged = Scan()
            for scan in scans:
                merged.merge(scan)
            report.platform(adapter.key, adapter.title).scan = merged.as_dict()
            _print_scan(
                adapter,
                merged,
                str(scoped.target_channel or ""),
                scoped.published_before,
            )
        for candidate in candidates:
            item = report.release(adapter.key, candidate.release.id)
            item.project_id = candidate.project.id
            item.project = candidate.project.title
            item.release = candidate.release.label
            item.url = candidate.url
            item.field = candidate.field
            item.latest_for = candidate.latest_for
            item.published = _iso(candidate.release.published)
            item.note = candidate.note
            if candidate.field == CHANNEL_FIELD:
                # from/to 描述的是“被改的那个字段”，改渠道时就是渠道本身。
                item.before = (candidate.release.channel,)
                item.after = (str(candidate.payload.get(CHANNEL_FIELD) or ""),)
            else:
                item.before = tuple(candidate.release.current)
                item.after = tuple(candidate.planned)
        audit.event(
            "platform_scan",
            platform=adapter.key,
            projects=len(projects),
            selected=len(selected),
            candidates=len(candidates),
        )
        plans.append((adapter, len(selected), candidates))
    return plans


def _log_plan(plans, audit: AuditLog) -> None:
    for adapter, _, candidates in plans:
        for candidate in candidates:
            audit.event(
                "candidate",
                platform=adapter.key,
                project_id=candidate.project.id,
                project=candidate.project.title,
                release_id=candidate.release.id,
                release=candidate.release.label,
                status=candidate.release.status,
                current=list(candidate.release.current),
                planned=list(candidate.planned),
                payload=dict(candidate.payload),
                revert=dict(candidate.revert),
                field=candidate.field,
                latest_for=[list(pair) for pair in candidate.latest_for],
                published=_iso(candidate.release.published),
                note=candidate.note,
                url=candidate.url,
            )


def _display(plans, targets: tuple[str, ...]) -> int:
    total = sum(len(candidates) for _, _, candidates in plans)
    if total == 0:
        print(t("display.nothing"))
        return 0

    print(t("display.summary", total=total, versions=join(targets)))
    for adapter, project_count, candidates in plans:
        print(
            t(
                "display.platform",
                title=adapter.title,
                projects=project_count,
                pending=len(candidates),
            )
        )
        groups: dict = {}
        for candidate in candidates:
            groups.setdefault(candidate.project, []).append(candidate)
        index = 0
        for project, items in groups.items():
            index += 1
            print(f"  {index}. {project.title} — {project.url}")
            for candidate in items:
                note = t("display.note", note=candidate.note) if candidate.note else ""
                print(
                    t(
                        "display.candidate",
                        release=candidate.release.label,
                        status=candidate.release.status,
                        current=", ".join(candidate.release.current),
                        planned=", ".join(candidate.planned),
                        note=note,
                    )
                )
    return total


def _skip_label(reason: str, target: str = "", cutoff: str = "") -> str:
    """跳过原因的本地化短标签；未知原因原样返回（i18n 不该让命令失败）。"""
    if reason == SKIP_ALREADY_TARGET:
        return t("promotion.skip.latest_already_target", target=target)
    if reason == SKIP_TOO_RECENT:
        return t("promotion.skip.published_too_recent", cutoff=cutoff)
    return t(f"promotion.skip.{reason}")


def _day(moment) -> str:
    """UTC 日期，用来展示“截止到哪一天”；时间是 UTC 存的，本地时区只影响显示。"""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d")


def _loader_label(loader: str) -> str:
    return loader or t("display.no_loader")


def _latest_label(pairs) -> str:
    items = [f"{version} · {_loader_label(loader)}" for version, loader in pairs]
    return t("display.latest_for", list=join(items))


def _promote_note(candidate) -> str:
    """候选的附注：它赢下了哪些 (版本, loader)、发布时间，以及会不会补标签。

    发布时间要打出来：``--min-age`` 就是拿它判断的，用户得能自己复核“放够久了”。
    补 environment 会真的改动标签，所以必须出现在列表里。
    """
    parts: list[str] = []
    if candidate.latest_for:
        latest = _latest_label(candidate.latest_for)
        published = candidate.release.published
        parts.append(
            t("display.promote_note", latest=latest, date=_day(published))
            if published is not None
            else latest
        )
    if candidate.note:
        parts.append(candidate.note)
    return join(parts)


def _print_scan(adapter, scan: Scan, target: str, published_before=None) -> None:
    """按 (游戏版本 × loader) 打出扫描明细，让“为什么只有这么几条”可解释。"""
    if not scan.streams:
        return
    cutoff = _day(published_before) if published_before is not None else ""
    print(t("display.scan_header", title=adapter.title))
    for version in sorted(scan.streams):
        for loader in sorted(scan.streams[version]):
            counts = scan.streams[version][loader]
            details = []
            for reason in (
                SKIP_ALREADY_TARGET,
                SKIP_OTHER_CHANNEL,
                SKIP_TOO_RECENT,
                SKIP_UNDATED,
            ):
                count = counts.get(reason, 0)
                if count:
                    details.append(
                        t(
                            "display.scan_detail",
                            count=count,
                            label=_skip_label(reason, target, cutoff),
                        )
                    )
            print(
                t(
                    "display.scan_line",
                    version=version,
                    loader=_loader_label(loader),
                    published=counts.get("published", 0),
                    candidates=counts.get("candidates", 0),
                    details=("  (" + join(details) + ")") if details else "",
                )
            )


def _display_promote(plans, target: str, sources) -> int:
    total = sum(len(candidates) for _, _, candidates in plans)
    if total == 0:
        print(t("display.promote_nothing"))
        return 0
    print(
        t(
            "display.promote_summary",
            total=total,
            sources=join(sorted(sources)),
            target=target,
        )
    )
    for adapter, project_count, candidates in plans:
        print(
            t(
                "display.platform",
                title=adapter.title,
                projects=project_count,
                pending=len(candidates),
            )
        )
        groups: dict = {}
        for candidate in candidates:
            groups.setdefault(candidate.project, []).append(candidate)
        index = 0
        for project, items in groups.items():
            index += 1
            print(f"  {index}. {project.title} — {project.url}")
            for candidate in items:
                note = _promote_note(candidate)
                print(
                    t(
                        "display.promote_candidate",
                        release=candidate.release.label,
                        status=candidate.release.status,
                        current=candidate.release.channel,
                        planned=target,
                        note=t("display.note", note=note) if note else "",
                    )
                )
    return total


def _preview(plans) -> None:
    print(t("display.preview"))
    for adapter, _, candidates in plans:
        for candidate in candidates:
            payload = json.dumps(dict(candidate.payload), ensure_ascii=False)
            summary = (
                adapter.channel_request_summary(candidate)
                if candidate.field == CHANNEL_FIELD
                else adapter.request_summary(candidate)
            )
            print(f"  [{adapter.title}] {summary}  {payload}")


def _describe_error(exc: BaseException) -> str:
    """把异常变成一条用户能读的短消息；意外类型带上类型名。"""
    if isinstance(exc, (PlatformError, ApiError)):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def _iso(moment) -> str | None:
    """时间点写成 UTC ISO 字符串；None 原样传下去。"""
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _truncate(plans, limit: int):
    """只保留前 ``limit`` 条改动；返回 (新 plans, 被丢弃的数量)。

    逐条推进顺序处理时，截断必须发生在写日志之前，否则 --undo 会看到没执行的条目。
    """
    if limit <= 0:
        return plans, 0
    kept = []
    remaining = limit
    dropped = 0
    for adapter, project_count, candidates in plans:
        if remaining <= 0:
            dropped += len(candidates)
            kept.append((adapter, project_count, []))
            continue
        head = candidates[:remaining]
        dropped += len(candidates) - len(head)
        remaining -= len(head)
        kept.append((adapter, project_count, head))
    return kept, dropped


def _apply_release(adapter, candidate, item, audit: AuditLog, lines: list[str]) -> str:
    """写一条并读回校验；结果写进 ``item``，要打印的内容追加到 ``lines``。

    返回 ``success`` / ``submitted`` / ``skipped`` / ``error`` / ``verification_failed``。
    ``lines`` 由调用方整块打印：两个平台在各自线程里写，逐行打印会互相插进去。
    """
    # 写入前复查：扫描到开始写之间可能有人发了新文件或改了标签。复查失败
    # 时不写——拿旧快照回写正是会把别人改动盖掉的那种事故。
    try:
        reason = adapter.preflight(candidate)
    except Exception as exc:
        message = _describe_error(exc)
        item.result = "error"
        item.error = message
        lines.append(t("apply.failed", error=message))
        audit.event(
            "apply_result",
            platform=adapter.key,
            project_id=candidate.project.id,
            release_id=candidate.release.id,
            result="error",
            error=message,
        )
        return "error"
    if reason:
        item.result = "skipped"
        item.reason = reason
        audit.event(
            "apply_result",
            platform=adapter.key,
            project_id=candidate.project.id,
            release_id=candidate.release.id,
            result="skipped",
            reason=reason,
        )
        lines.append(
            t(
                "apply.skipped_before_write",
                reason=_skip_label(
                    reason, str(candidate.payload.get(CHANNEL_FIELD) or "")
                ),
            )
        )
        return "skipped"
    audit.event(
        "apply_start",
        platform=adapter.key,
        project_id=candidate.project.id,
        release_id=candidate.release.id,
        payload=dict(candidate.payload),
    )
    try:
        adapter.apply(candidate)
    except Exception as exc:
        # 单个 release 的意外错误（例如上游返回的结构变了）不应中断整批；
        # 记下来、继续处理下一条，最后统一汇报。
        message = _describe_error(exc)
        item.result = "error"
        item.error = message
        lines.append(t("apply.failed", error=message))
        audit.event(
            "apply_result",
            platform=adapter.key,
            project_id=candidate.project.id,
            release_id=candidate.release.id,
            result="error",
            error=message,
        )
        return "error"
    try:
        verified = adapter.verify(candidate)
    except Exception as exc:  # 读回失败不应掩盖写入结果
        message = _describe_error(exc)
        lines.append(t("apply.verify_error", error=message))
        item.error = message
        verified = None
    if verified:
        item.result = "success"
        item.verified = True
        if candidate.field == CHANNEL_FIELD:
            lines.append(
                t(
                    "apply.success_channel",
                    channel=str(candidate.payload.get(CHANNEL_FIELD) or ""),
                )
            )
        else:
            lines.append(t("apply.success", planned=", ".join(candidate.planned)))
        audit.event(
            "apply_result",
            platform=adapter.key,
            project_id=candidate.project.id,
            release_id=candidate.release.id,
            result="success",
            verified=True,
            planned=list(candidate.planned),
        )
        return "success"
    if verified is False:
        item.result = "verification_failed"
        item.verified = False
        lines.append(t("apply.verify_pending"))
        audit.event(
            "apply_result",
            platform=adapter.key,
            project_id=candidate.project.id,
            release_id=candidate.release.id,
            result="verification_failed",
            verified=False,
            planned=list(candidate.planned),
        )
        return "verification_failed"
    item.result = "submitted"
    audit.event(
        "apply_result",
        platform=adapter.key,
        project_id=candidate.project.id,
        release_id=candidate.release.id,
        result="submitted",
        verified=None,
        planned=list(candidate.planned),
    )
    return "submitted"


def _apply_platform(
    adapter: PlatformAdapter,
    candidates,
    audit: AuditLog,
    report: Report,
    progress: ProgressBoard,
) -> tuple[int, int]:
    """一台平台上的全部写入；每条的结果整块打印，两个线程的输出才不会混行。"""
    success = 0
    failed = 0
    total = len(candidates)
    for index, candidate in enumerate(candidates, 1):
        # 先把“正在写哪一条”放进进度行：CurseForge 的校验要等好几秒，结果行是事后才有的。
        progress.update(
            adapter.key,
            t(
                "progress.write",
                title=adapter.title,
                done=index,
                total=total,
                label=f"{candidate.project.title} / {candidate.release.label}",
            ),
        )
        item = report.release(adapter.key, candidate.release.id)
        lines = [
            f"\n→ [{adapter.title}] {candidate.project.title} / {candidate.release.label}"
        ]
        result = _apply_release(adapter, candidate, item, audit, lines)
        # 结果行写在进度块下面；板会先收起来、写完再画回来。
        progress.write("\n".join(lines))
        if result in ("success", "submitted"):
            success += 1
        elif result in ("error", "verification_failed"):
            failed += 1
    audit.event("platform_stats", platform=adapter.key, success=success, failed=failed)
    return success, failed


def _apply(plans, audit: AuditLog, report: Report) -> int:
    """逐条写入并读回校验；每个平台在自己的线程里推进。"""
    progress = ProgressBoard()
    try:
        results = _per_platform(
            [
                lambda adapter=adapter, candidates=candidates: _apply_platform(
                    adapter, candidates, audit, report, progress
                )
                for adapter, _, candidates in plans
            ]
        )
    finally:
        progress.close()
    stats: list[tuple[str, int, int]] = []
    for (adapter, _, _), (value, error) in zip(plans, results):
        if error is not None:
            message = _describe_error(error)
            audit.event("error", platform=adapter.key, error=message)
            print(f"[{adapter.title}] {message}", file=sys.stderr)
            stats.append((adapter.title, 0, 1))
            continue
        success, failed = value
        stats.append((adapter.title, success, failed))

    print(
        t(
            "apply.done",
            stats=join(
                [
                    t("apply.stats", title=title, ok=ok, failed=bad)
                    for title, ok, bad in stats
                ],
                "stat",
            ),
        )
    )
    return 0 if all(bad == 0 for _, _, bad in stats) else 1


@dataclass(frozen=True)
class _UndoPlan:
    """一条待还原的日志记录，加上已经解析好的还原载荷。"""

    adapter: PlatformAdapter
    event: dict
    restore: dict
    expected: tuple[str, ...]
    hints: tuple[int, ...]
    #: 这次写入改的是哪个字段；旧日志没有记，默认当作补标签。
    field: str = TAG_FIELD


def _release_label(event) -> str:
    project = event.get("project") or ""
    release = event.get("release") or event.get("release_id") or ""
    return f"{project} / {release}" if project else str(release)


def _hint_ids(*payloads) -> tuple[int, ...]:
    """收集 payload 里的版本 ID（供按 ID 过滤的平台省请求）。"""
    ids: set[int] = set()
    for payload in payloads:
        for item in (payload or {}).get("gameVersions") or ():
            if isinstance(item, int):
                ids.add(item)
    return tuple(sorted(ids))


def _display_undo(plans: list[_UndoPlan], path: str) -> None:
    print(t("undo.summary", total=len(plans), path=os.path.abspath(path)))
    groups: dict[str, list[_UndoPlan]] = {}
    for plan in plans:
        groups.setdefault(plan.adapter.title, []).append(plan)
    index = 0
    for title, items in groups.items():
        print(
            t(
                "display.platform",
                title=title,
                projects=len({item.event.get("project_id") for item in items}),
                pending=len(items),
            )
        )
        for plan in items:
            index += 1
            event = plan.event
            if plan.field == CHANNEL_FIELD:
                print(
                    t(
                        "undo.line_channel",
                        index=index,
                        project=event.get("project") or "",
                        release=event.get("release") or event.get("release_id") or "",
                        current=str(
                            (event.get("payload") or {}).get(CHANNEL_FIELD) or ""
                        ),
                        target=str(plan.restore.get(CHANNEL_FIELD) or ""),
                    )
                )
                continue
            print(
                t(
                    "undo.line",
                    index=index,
                    project=event.get("project") or "",
                    release=event.get("release") or event.get("release_id") or "",
                    current=join(event.get("planned") or ()) or "-",
                    target=join(plan.expected) or "-",
                )
            )


def _preview_undo(plans: list[_UndoPlan]) -> None:
    print(t("undo.preview"))
    for plan in plans:
        payload = json.dumps(dict(plan.restore), ensure_ascii=False)
        release = plan.event.get("release_id") or ""
        print(f"  [{plan.adapter.title}] {release}  {payload}")


def _undo_release(adapter, plan: "_UndoPlan", item, audit: AuditLog, lines: list[str]) -> str:
    """还原一条并读回校验；结果写进 ``item``，要打印的内容追加到 ``lines``。

    返回 ``success`` / ``submitted`` / ``verification_failed`` / ``error``。
    """
    event = plan.event
    project_id = str(event.get("project_id") or "")
    release_id = str(event.get("release_id") or "")
    audit.event(
        "undo_start",
        platform=adapter.key,
        project_id=project_id,
        release_id=release_id,
        payload=dict(plan.restore),
    )
    try:
        adapter.apply_restore(project_id, release_id, plan.field, plan.restore)
    except Exception as exc:
        message = _describe_error(exc)
        item.result = "error"
        item.error = message
        lines.append(t("apply.failed", error=message))
        audit.event(
            "undo_result",
            platform=adapter.key,
            project_id=project_id,
            release_id=release_id,
            result="error",
            error=message,
        )
        return "error"
    try:
        if plan.field == CHANNEL_FIELD:
            verified = adapter.restored_channel(
                project_id,
                release_id,
                str(plan.restore.get(CHANNEL_FIELD) or ""),
                plan.expected,
                plan.hints,
            )
        else:
            verified = adapter.restored(
                project_id, release_id, plan.expected, plan.hints
            )
    except Exception as exc:  # 读回失败不应掩盖写入结果
        message = _describe_error(exc)
        lines.append(t("apply.verify_error", error=message))
        item.error = message
        verified = None
    if verified:
        item.result = "success"
        item.verified = True
        if plan.field == CHANNEL_FIELD:
            lines.append(
                t(
                    "undo.success_channel",
                    channel=str(plan.restore.get(CHANNEL_FIELD) or ""),
                )
            )
        else:
            lines.append(t("undo.success", tags=join(plan.expected)))
        audit.event(
            "undo_result",
            platform=adapter.key,
            project_id=project_id,
            release_id=release_id,
            result="success",
            verified=True,
            restored=list(plan.expected),
        )
        return "success"
    if verified is False:
        item.result = "verification_failed"
        item.verified = False
        lines.append(t("apply.verify_pending"))
        audit.event(
            "undo_result",
            platform=adapter.key,
            project_id=project_id,
            release_id=release_id,
            result="verification_failed",
            verified=False,
            restored=list(plan.expected),
        )
        return "verification_failed"
    item.result = "submitted"
    audit.event(
        "undo_result",
        platform=adapter.key,
        project_id=project_id,
        release_id=release_id,
        result="submitted",
        verified=None,
        restored=list(plan.expected),
    )
    return "submitted"


def _apply_undo_platform(
    adapter: PlatformAdapter,
    plans: list["_UndoPlan"],
    audit: AuditLog,
    report: Report,
    progress: ProgressBoard,
) -> tuple[int, int]:
    """一台平台上的全部还原；每条的结果整块打印，两个线程的输出才不会混行。"""
    success = 0
    failed = 0
    total = len(plans)
    for index, plan in enumerate(plans, 1):
        event = plan.event
        release_id = str(event.get("release_id") or "")
        # 和写入一样：先把“正在还原哪一条”放进进度行，再去做要等几秒的读回校验。
        progress.update(
            adapter.key,
            t(
                "progress.undo",
                title=adapter.title,
                done=index,
                total=total,
                label=_release_label(event),
            ),
        )
        item = report.release(adapter.key, release_id)
        item.field = plan.field
        lines = [t("undo.applying", title=adapter.title, release=_release_label(event))]
        result = _undo_release(adapter, plan, item, audit, lines)
        progress.write("\n".join(lines))
        if result in ("success", "submitted"):
            success += 1
        elif result in ("error", "verification_failed"):
            failed += 1
    audit.event("platform_stats", platform=adapter.key, success=success, failed=failed)
    return success, failed


def _apply_undo(plans: list[_UndoPlan], audit: AuditLog, report: Report) -> int:
    """逐条还原并读回校验；每个平台在自己的线程里推进。"""
    order: list[PlatformAdapter] = []
    grouped: dict[str, list[_UndoPlan]] = {}
    for plan in plans:
        if plan.adapter.key not in grouped:
            order.append(plan.adapter)
            grouped[plan.adapter.key] = []
        grouped[plan.adapter.key].append(plan)

    progress = ProgressBoard()
    try:
        results = _per_platform(
            [
                lambda adapter=adapter: _apply_undo_platform(
                    adapter, grouped[adapter.key], audit, report, progress
                )
                for adapter in order
            ]
        )
    finally:
        progress.close()

    stats: list[tuple[str, int, int]] = []
    for adapter, (value, error) in zip(order, results):
        if error is not None:
            message = _describe_error(error)
            audit.event("error", platform=adapter.key, error=message)
            print(f"[{adapter.title}] {message}", file=sys.stderr)
            stats.append((adapter.title, 0, 1))
            continue
        success, failed = value
        stats.append((adapter.title, success, failed))

    print(
        t(
            "undo.done",
            stats=join(
                [
                    t("apply.stats", title=title, ok=ok, failed=bad)
                    for title, ok, bad in stats
                ],
                "stat",
            ),
        )
    )
    return 0 if all(bad == 0 for _, _, bad in stats) else 1


def _undo(args: argparse.Namespace, audit: AuditLog, report: Report) -> int:
    report.source = os.path.abspath(args.undo)
    try:
        records = load_records(args.undo)
    except UndoError as exc:
        print(
            t("undo.error.cannot_read", path=args.undo, error=exc),
            file=sys.stderr,
        )
        report.warn(str(exc))
        audit.event("undo_error", error=str(exc))
        return 2

    events = undoable_events(records)
    audit.event(
        "session_start",
        mode="undo",
        platforms=_selection(args),
        source=report.source,
        attempted=attempted_count(records),
        undoable=len(events),
        dry_run=args.dry_run,
        force=args.force,
    )
    if not events:
        print(t("undo.nothing"))
        audit.event("result", candidates=0, mode="undo")
        return 0

    adapters = {
        adapter.key: adapter for adapter in _build_adapters(args, audit, report)
    }
    if not adapters:
        report.warn(t("error.no_platform"))
        print(t("error.no_platform"), file=sys.stderr)
        return 1

    # --platform all 时不按平台过滤，这样日志里出现本版本不认识的平台也能提示出来。
    selection = None if args.platform == "all" else {args.platform}

    def record(platform: str, event) -> ReleaseReport:
        item = report.release(platform, str(event.get("release_id") or ""))
        item.project_id = str(event.get("project_id") or "")
        item.project = str(event.get("project") or "")
        item.release = str(event.get("release") or "")
        item.url = str(event.get("url") or "")
        item.field = str(event.get("field") or TAG_FIELD)
        if item.field == CHANNEL_FIELD:
            item.before = (
                str((event.get("payload") or {}).get(CHANNEL_FIELD) or ""),
            )
            item.after = (
                str((event.get("revert") or {}).get(CHANNEL_FIELD) or ""),
            )
        else:
            item.before = tuple(event.get("planned") or ())
            item.after = tuple(event.get("current") or ())
        return item

    def skip(reason: str, platform: str, event, why: str = "", **fields) -> None:
        message = t(
            reason,
            platform=platform,
            release=_release_label(event),
            **fields,
        )
        print(message, file=sys.stderr)
        item = record(platform, event)
        item.result = "skipped"
        item.reason = why or reason
        report.warn(message)

    plans: list[_UndoPlan] = []
    for event in events:
        platform = str(event.get("platform") or "")
        if selection is not None and platform not in selection:
            continue
        adapter = adapters.get(platform)
        if adapter is None:
            skip("undo.skip_platform", platform, event, why="no_adapter")
            continue
        try:
            restore = dict(adapter.restore_payload(event))
        except Exception as exc:
            skip(
                "undo.skip_payload",
                platform,
                event,
                why="no_restore_payload",
                error=_describe_error(exc),
            )
            continue

        expected = tuple(event.get("current") or ())
        planned = tuple(event.get("planned") or ())
        field = str(event.get("field") or TAG_FIELD)
        hints = _hint_ids(event.get("payload"), restore)
        if not args.force:
            # 安全网：只有“写入之后没有任何变化”的 release 才自动还原。少了一个
            # 标签说明有人手动改过，多了一个说明后来加过别的版本；两种情况下直接
            # 还原都会盖掉别人的改动，所以默认跳过，--force 才动手。
            #
            # 改发布类型的记录不能只比标签：那里的 planned 与 current 本来就相等，
            # 标签比较会无条件通过。必须再确认**渠道仍是当时写进去的那个**。
            try:
                if field == CHANNEL_FIELD:
                    state = adapter.read_release(
                        str(event.get("project_id") or ""),
                        str(event.get("release_id") or ""),
                    )
                    written = str(
                        (event.get("payload") or {}).get(CHANNEL_FIELD) or ""
                    )
                    if (
                        state is None
                        or state.channel != written
                        or state.tags != frozenset(planned)
                    ):
                        skip(
                            "undo.skip_changed",
                            platform,
                            event,
                            why="changed_since_write",
                        )
                        continue
                else:
                    labels = adapter.read_versions(
                        str(event.get("project_id") or ""),
                        str(event.get("release_id") or ""),
                        hints,
                    )
                    if labels is None or labels != frozenset(planned):
                        skip(
                            "undo.skip_changed",
                            platform,
                            event,
                            why="changed_since_write",
                        )
                        continue
            except Exception as exc:
                skip(
                    "undo.skip_payload",
                    platform,
                    event,
                    why="read_failed",
                    error=_describe_error(exc),
                )
                continue
        record(platform, event)
        plans.append(_UndoPlan(adapter, event, restore, expected, hints, field))

    if not plans:
        print(t("undo.nothing_selected"))
        audit.event("result", candidates=0, mode="undo")
        return 0

    if args.limit and len(plans) > args.limit:
        dropped = len(plans) - args.limit
        plans = plans[: args.limit]
        report.truncated = {"kept": args.limit, "dropped": dropped}
        report.mark_skipped(
            {(plan.adapter.key, str(plan.event.get("release_id") or "")) for plan in plans},
            "truncated",
        )
        print(t("plan.truncated", kept=args.limit, dropped=dropped), file=sys.stderr)
        audit.event("truncated", limit=args.limit, dropped=dropped, mode="undo")

    _display_undo(plans, args.undo)
    if args.dry_run:
        _preview_undo(plans)
        audit.event("preview", candidates=len(plans), mode="undo")
        return 0

    per_platform: dict[str, int] = {}
    for plan in plans:
        per_platform[plan.adapter.title] = per_platform.get(plan.adapter.title, 0) + 1
    counts = join([f"{title} {count}" for title, count in per_platform.items()], "phrase")
    # 一份日志通常只来自一种操作；只有改发布类型的日志用另一套措辞，免得说“还原
    # 标签”而实际还原的是渠道。
    channel_only = all(plan.field == CHANNEL_FIELD for plan in plans)
    if channel_only:
        report.operation = CHANNEL_FIELD
    print(
        t(
            "undo.notice_channel" if channel_only else "undo.notice",
            counts=counts,
        )
    )
    if not args.yes:
        try:
            answer = input(
                t(
                    "undo.question_channel" if channel_only else "undo.question",
                    total=len(plans),
                )
            )
        except (EOFError, KeyboardInterrupt):
            print("\n" + t("confirm.cancelled"))
            audit.event("cancelled", mode="undo")
            return 0
        if answer.strip().lower() not in ("y", "yes"):
            print(t("confirm.cancelled"))
            audit.event("cancelled", mode="undo")
            return 0

    active: list[_UndoPlan] = []
    for plan in plans:
        try:
            plan.adapter.ensure_write()
        except PlatformError as exc:
            audit.event("write_skip", platform=plan.adapter.key, error=str(exc))
            print(
                t("write.skipped", title=plan.adapter.title, error=exc),
                file=sys.stderr,
            )
            continue
        active.append(plan)

    if not active:
        report.warn(t("error.no_writable_platform"))
        print(t("error.no_writable_platform"), file=sys.stderr)
        return 1
    return _apply_undo(active, audit, report)


def _run(args: argparse.Namespace, audit: AuditLog, report: Report) -> int:
    # 平台专属参数的校验由各适配器负责，共享层不需要认识它们。
    for key in _selection(args):
        try:
            get_platform(key).validate_args(args)
        except UsageError as exc:
            print(exc, file=sys.stderr)
            report.warn(str(exc))
            return 2

    if args.undo:
        return _undo(args, audit, report)

    promote = bool(args.set_version_type)
    sources = frozenset(split_values(args.source))
    if not sources:
        print(t("error.empty_source"), file=sys.stderr)
        report.warn(t("error.empty_source"))
        return 2

    # 改发布类型模式没有“要补的版本”，所以完全不解析 target，也不做平台版本表
    # 预校验——那一步是为了防“平台不认识这个标签”，而这里不写标签。
    if promote:
        targets: tuple[str, ...] = ()
    else:
        targets = tuple(_parse_targets(args.target))
        if not targets:
            print(t("error.empty_target"), file=sys.stderr)
            report.warn(t("error.empty_target"))
            return 2

    args.targets = targets
    report.operation = CHANNEL_FIELD if promote else TAG_FIELD
    report.channel = args.set_version_type or ""
    report.targets = list(targets)
    report.sources = sorted(sources)
    query = Query(
        targets=targets,
        sources=sources,
        version_types=args.version_types,
        target_channel=args.set_version_type,
        published_before=args.published_before,
    )
    selection = Selection(
        include=parse_specs(args.project, available()),
        exclude=parse_specs(args.exclude_project, available()),
        min_downloads=args.min_downloads,
        window=args.time_window,
    )
    # 筛选条件必须进 --json：它决定了这次跑动了哪些项目，事后要能解释；时间窗存成
    # 解析后的绝对时间，否则“7d”这种写法下周就复现不出来了。
    report.filters = {
        "project": [spec.display for spec in selection.include],
        "exclude_project": [spec.display for spec in selection.exclude],
        "min_downloads": args.min_downloads,
        "updated_since": _iso(args.time_window.start if args.time_window else None),
        "updated_until": _iso(args.time_window.end if args.time_window else None),
        "version_types": sorted(args.version_types) if args.version_types else [],
        "min_age": _iso(args.published_before),
    }

    audit.event(
        "session_start",
        mode="dry-run" if args.dry_run else "apply",
        operation=report.operation,
        channel=report.channel or None,
        platforms=_selection(args),
        targets=list(args.targets),
        sources=sorted(sources),
        types=args.types,
        project=list(report.filters["project"]),
        exclude_project=list(report.filters["exclude_project"]),
        min_downloads=args.min_downloads,
        updated_since=report.filters["updated_since"],
        updated_until=report.filters["updated_until"],
        version_types=list(report.filters["version_types"]),
        min_age=report.filters["min_age"],
        limit=args.limit,
    )

    adapters = _build_adapters(args, audit, report)
    if not adapters:
        report.warn(t("error.no_platform"))
        print(t("error.no_platform"), file=sys.stderr)
        return 1

    audit.event(
        "session_accounts",
        accounts={adapter.key: getattr(adapter, "account", "") for adapter in adapters},
    )

    if promote:
        adapters = _channel_capable(adapters, audit, report)
        if not adapters:
            report.warn(t("error.no_channel_platform"))
            print(t("error.no_channel_platform"), file=sys.stderr)
            audit.event("result", candidates=0, error="no_channel_platform")
            return 1
        entries = [(adapter, ()) for adapter in adapters]
    else:
        resolved = []
        for adapter in adapters:
            known, missing = _resolve_targets(adapter, args.targets, audit, report)
            adapter.targets = list(known)
            resolved.append((adapter, known, missing))

        audit.event(
            "targets_resolved",
            platforms={
                adapter.key: {"available": list(known), "missing": list(missing)}
                for adapter, known, missing in resolved
            },
        )

        if not any(known for _, known, _ in resolved):
            print(
                t("error.target_missing_everywhere", versions=join(args.targets)),
                file=sys.stderr,
            )
            report.warn(
                t("error.target_missing_everywhere", versions=join(args.targets))
            )
            audit.event("result", candidates=0, error="no_target_version")
            return 1
        entries = [(adapter, known) for adapter, known, _ in resolved]

    try:
        plans = _collect(entries, query, audit, report, selection)
    except UsageError as exc:
        # 筛选条件没匹配到任何项目：还没扫候选、更没写任何东西，按用法错误收场。
        audit.event("result", candidates=0, error=str(exc))
        return 2
    if args.limit:
        plans, dropped = _truncate(plans, args.limit)
        if dropped:
            report.truncated = {"kept": args.limit, "dropped": dropped}
            report.mark_skipped(
                {
                    (adapter.key, candidate.release.id)
                    for adapter, _, candidates in plans
                    for candidate in candidates
                },
                "truncated",
            )
            print(
                t("plan.truncated", kept=args.limit, dropped=dropped),
                file=sys.stderr,
            )
            audit.event("truncated", limit=args.limit, dropped=dropped)
    _log_plan(plans, audit)

    if promote:
        total = _display_promote(plans, str(args.set_version_type), sources)
    else:
        effective = tuple(
            target
            for target in args.targets
            if any(target in known for _, known, _ in resolved)
        )
        total = _display(plans, effective)
    if total == 0:
        audit.event("result", candidates=0)
        return 0

    if args.dry_run:
        _preview(plans)
        audit.event("preview", candidates=total)
        return 0

    counts = join(
        [
            f"{adapter.title} {len(candidates)}"
            for adapter, _, candidates in plans
            if candidates
        ],
        "phrase",
    )
    print(
        t(
            "confirm.notice_channel" if promote else "confirm.notice",
            counts=counts,
        )
    )
    adding = sum(
        1 for _, _, candidates in plans for candidate in candidates if candidate.note
    )
    if adding:
        # 只有显式要求补 environment 时才有；它确实会改动标签，确认前必须说清楚。
        print(t("confirm.notice_environment", count=adding))
    if not args.yes:
        try:
            question = (
                t(
                    "confirm.question_channel",
                    total=total,
                    sources=join(sorted(sources)),
                    target=args.set_version_type,
                )
                if promote
                else t("confirm.question", versions=join(args.targets))
            )
            answer = input(question)
        except (EOFError, KeyboardInterrupt):
            print("\n" + t("confirm.cancelled"))
            audit.event("cancelled")
            return 0
        if answer.strip().lower() not in ("y", "yes"):
            print(t("confirm.cancelled"))
            audit.event("cancelled")
            return 0

    active = []
    for adapter, project_count, candidates in plans:
        if not candidates:
            continue
        try:
            adapter.ensure_write()
        except PlatformError as exc:
            audit.event("write_skip", platform=adapter.key, error=str(exc))
            print(
                t("write.skipped", title=adapter.title, error=exc), file=sys.stderr
            )
            continue
        active.append((adapter, project_count, candidates))

    if not active:
        report.warn(t("error.no_writable_platform"))
        print(t("error.no_writable_platform"), file=sys.stderr)
        return 1

    return _apply(active, audit, report)


def _emit_json(report: Report, exit_code: int, stream) -> None:
    """把结果写成一份 JSON 文档；stdout 上只出现这一份东西。

    ``ensure_ascii=True`` 是有意的：机器的输入通道不该被终端编码左右。中文文案会以
    ``\\uXXXX`` 转义写出，任何 JSON 解析器都会还原成原字符；如果直接写 UTF-8，在
    cp1252 之类的句柄上会被 ``errors="replace"`` 静默换成 ``?``，把数据弄坏。
    """
    document = json.dumps(report.as_dict(exit_code), ensure_ascii=True, indent=2)
    print(document, file=stream)


def main(argv: list[str] | None = None) -> int:
    # stdio 由 parse_args 在解析前配置好（帮助与报错也在那时输出）。
    args = parse_args(argv)

    # --json 的约定：stdout 上只有最后那一份 JSON 文档。人类可读的进度（以及交互
    # 提问，input() 写的就是 sys.stdout）全部改道 stderr，这样 `| jq` 永远拿到合法
    # 的输入。真正的 stdout 留到最后再写。
    real_stdout = sys.stdout
    if args.json:
        sys.stdout = sys.stderr

    log_path = args.log_file or default_log_path()
    audit = AuditLog(log_path, enabled=args.log)
    report = Report(
        mode="undo" if args.undo else "apply",
        dry_run=bool(args.dry_run),
        log_path=os.path.abspath(audit.path) if audit.enabled else "",
        source=args.undo or "",
    )
    if audit.enabled:
        print(t("log.path", path=os.path.abspath(audit.path)))

    code = 1
    try:
        code = _run(args, audit, report)
    except KeyboardInterrupt:
        audit.event("interrupted")
        raise
    except Exception as exc:
        audit.event("error", error=f"{type(exc).__name__}: {exc}")
        raise
    else:
        audit.event("session_end", exit_code=code)
        return code
    finally:
        audit.close()
        if args.json:
            sys.stdout = real_stdout
            _emit_json(report, code, real_stdout)
