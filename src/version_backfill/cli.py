"""共享命令行：列出、预览、确认、写入、校验，并记录操作日志。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace

from ._version import __version__
from .audit import AuditLog, default_log_path
from .http import ApiError
from .i18n import SUPPORTED_LANGUAGES, join, set_language, t
from .models import Candidate, Query
from .platforms import PlatformAdapter, PlatformError, available, get_platform


def _split(value: str) -> set[str]:
    return {item.strip() for item in value.split(",") if item.strip()}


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
        required=True,
        metavar="VERSION",
        help=t("cli.arg.target"),
    )
    parser.add_argument(
        "--sources",
        required=True,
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
        except (PlatformError, ApiError) as exc:
            audit.event("platform_skip", platform=adapter.key, error=str(exc))
            if args.platform == key:
                print(
                    t("platform.init_failed", title=adapter.title, error=exc),
                    file=sys.stderr,
                )
                return []
            print(t("platform.skip", title=adapter.title, error=exc), file=sys.stderr)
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
    for adapter, available in entries:
        scoped = replace(query, targets=tuple(available))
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
            target = (
                f"PATCH /version/{candidate.release.id}"
                if adapter.key == "modrinth"
                else f"POST project {candidate.project.id} update-file"
            )
            print(f"  [{adapter.title}] {target}  {payload}")


def _apply(plans, targets: tuple[str, ...], audit: AuditLog) -> int:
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
            except (PlatformError, ApiError) as exc:
                failed += 1
                print(t("apply.failed", error=exc))
                audit.event(
                    "apply_result",
                    platform=adapter.key,
                    project_id=candidate.project.id,
                    release_id=candidate.release.id,
                    result="error",
                    error=str(exc),
                )
                continue
            try:
                verified = adapter.verify(candidate)
            except Exception as exc:  # 读回失败不应掩盖写入结果
                print(t("apply.verify_error", error=exc))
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


def _run(args: argparse.Namespace, audit: AuditLog) -> int:
    targets = _parse_targets(args.target)
    if not targets:
        print(t("error.empty_target"), file=sys.stderr)
        return 2
    sources = frozenset(_split(args.sources))
    if not sources:
        print(t("error.empty_sources"), file=sys.stderr)
        return 2
    if args.types.strip().lower() == "all":
        types = None
    else:
        types = frozenset(_split(args.types))
    modrinth_statuses = frozenset(_split(args.modrinth_statuses))
    if not modrinth_statuses:
        print(t("error.empty_modrinth_statuses"), file=sys.stderr)
        return 2
    try:
        curseforge_statuses = frozenset(int(item) for item in _split(args.curseforge_statuses))
    except ValueError:
        print(t("error.invalid_curseforge_statuses"), file=sys.stderr)
        return 2
    if not curseforge_statuses:
        print(t("error.empty_curseforge_statuses"), file=sys.stderr)
        return 2
    roles = frozenset(_split(args.curseforge_role))
    if "all" in roles:
        roles = frozenset()

    args.targets = tuple(targets)
    args.types_set = types
    args.curseforge_status_set = curseforge_statuses
    args.curseforge_role_set = roles

    query = Query(
        targets=args.targets,
        sources=sources,
        types=types,
        modrinth_statuses=modrinth_statuses,
        curseforge_statuses=curseforge_statuses,
        curseforge_roles=roles,
        curseforge_environment=args.curseforge_environment,
    )

    audit.event(
        "session_start",
        mode="dry-run" if args.dry_run else "apply",
        platforms=_selection(args),
        targets=list(args.targets),
        sources=sorted(sources),
        types=sorted(types) if types else "all",
        environment=args.curseforge_environment,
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
        available, missing = _resolve_targets(adapter, args.targets, audit)
        adapter.targets = list(available)
        resolved.append((adapter, available, missing))

    audit.event(
        "targets_resolved",
        platforms={
            adapter.key: {"available": list(available), "missing": list(missing)}
            for adapter, available, missing in resolved
        },
    )

    if not any(available for _, available, _ in resolved):
        print(
            t("error.target_missing_everywhere", versions=join(args.targets)),
            file=sys.stderr,
        )
        audit.event("result", candidates=0, error="no_target_version")
        return 1

    plans = _collect(
        [(adapter, available) for adapter, available, _ in resolved], query, audit
    )
    _log_plan(plans, audit)

    effective = tuple(
        target
        for target in args.targets
        if any(target in available for _, available, _ in resolved)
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

    return _apply(active, args.targets, audit)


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
