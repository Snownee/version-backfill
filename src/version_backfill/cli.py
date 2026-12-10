"""共享命令行：列出、预览、确认、写入、校验，并记录操作日志。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, replace

from ._version import __version__
from .audit import AuditLog, default_log_path
from .http import ApiError
from .i18n import SUPPORTED_LANGUAGES, join, set_language, t
from .models import Candidate, Query
from .platforms import (
    PlatformAdapter,
    PlatformError,
    UsageError,
    available,
    get_platform,
)
from .undo import UndoError, attempted_count, load_records, undoable_events
from .util import split_values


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
        "--sources",
        help=t("cli.arg.sources"),
    )
    parser.add_argument(
        "--types",
        default="mod",
        help=t("cli.arg.types"),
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
    if args.undo:
        # --undo 走的是日志还原，不需要也不该混入版本筛选条件。
        if args.target or args.sources:
            parser.error(t("error.undo_exclusive"))
    elif args.target is None or args.sources is None:
        parser.error(t("error.missing_target_sources"))
    if args.limit is not None and args.limit < 1:
        parser.error(t("error.invalid_limit"))
    return args


def _selection(args: argparse.Namespace) -> list[str]:
    if args.platform == "all":
        return available()
    return [args.platform]


def _build_adapters(args: argparse.Namespace, audit: AuditLog) -> list[PlatformAdapter]:
    adapters: list[PlatformAdapter] = []
    for key in _selection(args):
        adapter = get_platform(key)(args)
        try:
            label = adapter.prepare()
        except Exception as exc:
            audit.event("platform_skip", platform=adapter.key, error=_describe_error(exc))
            if args.platform == key:
                print(
                    t("platform.init_failed", title=adapter.title, error=_describe_error(exc)),
                    file=sys.stderr,
                )
                return []
            print(
                t("platform.skip", title=adapter.title, error=_describe_error(exc)),
                file=sys.stderr,
            )
            continue
        adapter.account = label
        audit.event("platform_ready", platform=adapter.key, account=label)
        print(t("platform.account", title=adapter.title, account=label))
        adapters.append(adapter)
    return adapters


def _resolve_targets(
    adapter: PlatformAdapter, targets: tuple[str, ...], audit: AuditLog
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """按平台版本表区分存在/缺失的目标版本；缺失只提示，不当作失败。"""
    try:
        catalog = adapter.known_versions()
    except (PlatformError, ApiError) as exc:
        audit.event("target_check_skipped", platform=adapter.key, error=str(exc))
        print(
            t("platform.versions_unavailable", title=adapter.title, error=exc),
            file=sys.stderr,
        )
        return tuple(targets), ()

    if catalog is None:
        return tuple(targets), ()

    missing = tuple(target for target in targets if target not in catalog)
    available = tuple(target for target in targets if target in catalog)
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


def _collect(entries, query: Query, audit: AuditLog):
    plans = []
    for adapter, known in entries:
        scoped = replace(query, targets=tuple(known))
        try:
            projects = adapter.projects()
        except (PlatformError, ApiError) as exc:
            audit.event(
                "platform_error", platform=adapter.key, stage="projects", error=str(exc)
            )
            print(
                t("platform.projects_failed", title=adapter.title, error=exc),
                file=sys.stderr,
            )
            continue
        print(
            t("platform.projects_scanning", title=adapter.title, projects=len(projects))
        )
        candidates: list[Candidate] = []
        for project in projects:
            try:
                candidates.extend(adapter.candidates(project, scoped))
            except (PlatformError, ApiError) as exc:
                audit.event(
                    "project_error",
                    platform=adapter.key,
                    project_id=project.id,
                    project=project.title,
                    error=str(exc),
                )
                print(
                    t(
                        "project.skipped",
                        title=adapter.title,
                        project=project.title,
                        error=exc,
                    ),
                    file=sys.stderr,
                )
        audit.event(
            "platform_scan",
            platform=adapter.key,
            projects=len(projects),
            candidates=len(candidates),
        )
        plans.append((adapter, len(projects), candidates))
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


def _preview(plans) -> None:
    print(t("display.preview"))
    for adapter, _, candidates in plans:
        for candidate in candidates:
            payload = json.dumps(dict(candidate.payload), ensure_ascii=False)
            print(
                f"  [{adapter.title}] {adapter.request_summary(candidate)}  {payload}"
            )


def _describe_error(exc: BaseException) -> str:
    """把异常变成一条用户能读的短消息；意外类型带上类型名。"""
    if isinstance(exc, (PlatformError, ApiError)):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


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


def _apply(plans, audit: AuditLog) -> int:
    stats: list[tuple[str, int, int]] = []
    for adapter, _, candidates in plans:
        success = 0
        failed = 0
        for candidate in candidates:
            print(f"\n→ [{adapter.title}] {candidate.project.title} / {candidate.release.label}")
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
                failed += 1
                print(t("apply.failed", error=_describe_error(exc)))
                audit.event(
                    "apply_result",
                    platform=adapter.key,
                    project_id=candidate.project.id,
                    release_id=candidate.release.id,
                    result="error",
                    error=_describe_error(exc),
                )
                continue
            try:
                verified = adapter.verify(candidate)
            except Exception as exc:  # 读回失败不应掩盖写入结果
                print(t("apply.verify_error", error=_describe_error(exc)))
                verified = None
            if verified:
                success += 1
                print(t("apply.success", planned=", ".join(candidate.planned)))
                audit.event(
                    "apply_result",
                    platform=adapter.key,
                    project_id=candidate.project.id,
                    release_id=candidate.release.id,
                    result="success",
                    verified=True,
                    planned=list(candidate.planned),
                )
            elif verified is False:
                failed += 1
                print(t("apply.verify_pending"))
                audit.event(
                    "apply_result",
                    platform=adapter.key,
                    project_id=candidate.project.id,
                    release_id=candidate.release.id,
                    result="verification_failed",
                    verified=False,
                    planned=list(candidate.planned),
                )
            else:
                success += 1
                audit.event(
                    "apply_result",
                    platform=adapter.key,
                    project_id=candidate.project.id,
                    release_id=candidate.release.id,
                    result="submitted",
                    verified=None,
                    planned=list(candidate.planned),
                )
        stats.append((adapter.title, success, failed))
        audit.event(
            "platform_stats", platform=adapter.key, success=success, failed=failed
        )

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


def _apply_undo(plans: list[_UndoPlan], audit: AuditLog) -> int:
    order: list[PlatformAdapter] = []
    for plan in plans:
        if not any(plan.adapter is adapter for adapter in order):
            order.append(plan.adapter)

    stats: list[tuple[str, int, int]] = []
    for adapter in order:
        success = 0
        failed = 0
        for plan in [item for item in plans if item.adapter is adapter]:
            event = plan.event
            project_id = str(event.get("project_id") or "")
            release_id = str(event.get("release_id") or "")
            print(t("undo.applying", title=adapter.title, release=_release_label(event)))
            audit.event(
                "undo_start",
                platform=adapter.key,
                project_id=project_id,
                release_id=release_id,
                payload=dict(plan.restore),
            )
            try:
                adapter.write_versions(project_id, release_id, plan.restore)
            except Exception as exc:
                failed += 1
                print(t("apply.failed", error=_describe_error(exc)))
                audit.event(
                    "undo_result",
                    platform=adapter.key,
                    project_id=project_id,
                    release_id=release_id,
                    result="error",
                    error=_describe_error(exc),
                )
                continue
            try:
                verified = adapter.restored(
                    project_id, release_id, plan.expected, plan.hints
                )
            except Exception as exc:  # 读回失败不应掩盖写入结果
                print(t("apply.verify_error", error=_describe_error(exc)))
                verified = None
            if verified:
                success += 1
                print(t("undo.success", tags=join(plan.expected)))
                audit.event(
                    "undo_result",
                    platform=adapter.key,
                    project_id=project_id,
                    release_id=release_id,
                    result="success",
                    verified=True,
                    restored=list(plan.expected),
                )
            elif verified is False:
                failed += 1
                print(t("apply.verify_pending"))
                audit.event(
                    "undo_result",
                    platform=adapter.key,
                    project_id=project_id,
                    release_id=release_id,
                    result="verification_failed",
                    verified=False,
                    restored=list(plan.expected),
                )
            else:
                success += 1
                audit.event(
                    "undo_result",
                    platform=adapter.key,
                    project_id=project_id,
                    release_id=release_id,
                    result="submitted",
                    verified=None,
                    restored=list(plan.expected),
                )
        stats.append((adapter.title, success, failed))
        audit.event(
            "platform_stats", platform=adapter.key, success=success, failed=failed
        )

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


def _undo(args: argparse.Namespace, audit: AuditLog) -> int:
    try:
        records = load_records(args.undo)
    except UndoError as exc:
        print(
            t("undo.error.cannot_read", path=args.undo, error=exc),
            file=sys.stderr,
        )
        audit.event("undo_error", error=str(exc))
        return 2

    events = undoable_events(records)
    audit.event(
        "session_start",
        mode="undo",
        platforms=_selection(args),
        source=os.path.abspath(args.undo),
        attempted=attempted_count(records),
        undoable=len(events),
        dry_run=args.dry_run,
        force=args.force,
    )
    if not events:
        print(t("undo.nothing"))
        audit.event("result", candidates=0, mode="undo")
        return 0

    adapters = {adapter.key: adapter for adapter in _build_adapters(args, audit)}
    if not adapters:
        print(t("error.no_platform"), file=sys.stderr)
        return 1

    # --platform all 时不按平台过滤，这样日志里出现本版本不认识的平台也能提示出来。
    selection = None if args.platform == "all" else {args.platform}

    def skip(reason: str, platform: str, event, **fields) -> None:
        print(
            t(
                reason,
                platform=platform,
                release=_release_label(event),
                **fields,
            ),
            file=sys.stderr,
        )

    plans: list[_UndoPlan] = []
    for event in events:
        platform = str(event.get("platform") or "")
        if selection is not None and platform not in selection:
            continue
        adapter = adapters.get(platform)
        if adapter is None:
            skip("undo.skip_platform", platform, event)
            continue
        try:
            restore = dict(adapter.restore_payload(event))
        except Exception as exc:
            skip("undo.skip_payload", platform, event, error=_describe_error(exc))
            continue

        expected = tuple(event.get("current") or ())
        planned = tuple(event.get("planned") or ())
        hints = _hint_ids(event.get("payload"), restore)
        if not args.force:
            # 安全网：只有“写入之后没有任何变化”的 release 才自动还原。少了一个
            # 标签说明有人手动改过，多了一个说明后来加过别的版本；两种情况下直接
            # 还原都会盖掉别人的改动，所以默认跳过，--force 才动手。
            try:
                labels = adapter.read_versions(
                    str(event.get("project_id") or ""),
                    str(event.get("release_id") or ""),
                    hints,
                )
            except Exception as exc:
                skip("undo.skip_payload", platform, event, error=_describe_error(exc))
                continue
            if labels is None or labels != frozenset(planned):
                skip("undo.skip_changed", platform, event)
                continue
        plans.append(_UndoPlan(adapter, event, restore, expected, hints))

    if not plans:
        print(t("undo.nothing_selected"))
        audit.event("result", candidates=0, mode="undo")
        return 0

    if args.limit and len(plans) > args.limit:
        dropped = len(plans) - args.limit
        plans = plans[: args.limit]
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
    print(t("undo.notice", counts=counts))
    if not args.yes:
        try:
            answer = input(t("undo.question", total=len(plans)))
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
            plan.adapter.ensure_write(interactive=not args.yes)
        except PlatformError as exc:
            audit.event("write_skip", platform=plan.adapter.key, error=str(exc))
            print(
                t("write.skipped", title=plan.adapter.title, error=exc),
                file=sys.stderr,
            )
            continue
        active.append(plan)

    if not active:
        print(t("error.no_writable_platform"), file=sys.stderr)
        return 1
    return _apply_undo(active, audit)


def _run(args: argparse.Namespace, audit: AuditLog) -> int:
    # 平台专属参数的校验由各适配器负责，共享层不需要认识它们。
    for key in _selection(args):
        try:
            get_platform(key).validate_args(args)
        except UsageError as exc:
            print(exc, file=sys.stderr)
            return 2

    if args.undo:
        return _undo(args, audit)

    targets = _parse_targets(args.target)
    if not targets:
        print(t("error.empty_target"), file=sys.stderr)
        return 2
    sources = frozenset(split_values(args.sources))
    if not sources:
        print(t("error.empty_sources"), file=sys.stderr)
        return 2

    args.targets = tuple(targets)
    query = Query(targets=args.targets, sources=sources)

    audit.event(
        "session_start",
        mode="dry-run" if args.dry_run else "apply",
        platforms=_selection(args),
        targets=list(args.targets),
        sources=sorted(sources),
        types=args.types,
        limit=args.limit,
    )

    adapters = _build_adapters(args, audit)
    if not adapters:
        print(t("error.no_platform"), file=sys.stderr)
        return 1

    audit.event(
        "session_accounts",
        accounts={adapter.key: getattr(adapter, "account", "") for adapter in adapters},
    )

    resolved = []
    for adapter in adapters:
        known, missing = _resolve_targets(adapter, args.targets, audit)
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
        audit.event("result", candidates=0, error="no_target_version")
        return 1

    plans = _collect(
        [(adapter, known) for adapter, known, _ in resolved], query, audit
    )
    if args.limit:
        plans, dropped = _truncate(plans, args.limit)
        if dropped:
            print(
                t("plan.truncated", kept=args.limit, dropped=dropped),
                file=sys.stderr,
            )
            audit.event("truncated", limit=args.limit, dropped=dropped)
    _log_plan(plans, audit)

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
    print(t("confirm.notice", counts=counts))
    if not args.yes:
        try:
            answer = input(t("confirm.question", versions=join(args.targets)))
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
            adapter.ensure_write(interactive=not args.yes)
        except PlatformError as exc:
            audit.event("write_skip", platform=adapter.key, error=str(exc))
            print(
                t("write.skipped", title=adapter.title, error=exc), file=sys.stderr
            )
            continue
        active.append((adapter, project_count, candidates))

    if not active:
        print(t("error.no_writable_platform"), file=sys.stderr)
        return 1

    return _apply(active, audit)


def main(argv: list[str] | None = None) -> int:
    # stdio 由 parse_args 在解析前配置好（帮助与报错也在那时输出）。
    args = parse_args(argv)

    log_path = args.log_file or default_log_path()
    audit = AuditLog(log_path, enabled=args.log)
    if audit.enabled:
        print(t("log.path", path=os.path.abspath(audit.path)))

    try:
        code = _run(args, audit)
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
