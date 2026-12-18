"""国际化：消息目录与语言选择。

支持英文（默认）和简体中文，按本机语言自动选择。语言按以下顺序确定，
先命中者生效：

1. 命令行 ``--lang``；
2. 环境变量 ``VERSION_BACKFILL_LANG``、``LC_ALL``、``LC_MESSAGES``、``LANG``、
   ``LANGUAGE``（``LANGUAGE`` 可用冒号分隔多个候选；``C``/``POSIX`` 约定为
   “不翻译”，直接按英文处理）；
3. 本机语言（Windows 读 ``GetUserDefaultLocaleName``，其余平台读
   ``locale.getlocale()``）；
4. 识别不到或不受支持的语言，统一回退到英文。

约定：模块导入期不要调用 ``t()``。CLI 先确定语言（``set_language``），之后
所有面向用户的文案都用 ``t("命名空间.键", 参数=...)`` 生成；未知键原样返回，
缺少译文时退回英文，保证 i18n 自身不会让命令失败。
"""

from __future__ import annotations

import argparse
import ctypes
import locale
import os
from collections.abc import Iterable, Iterator
from typing import Any

DEFAULT_LANGUAGE = "en"
SUPPORTED_LANGUAGES = ("en", "zh")

#: 除 --lang 外还认这些环境变量；顺序即优先级。
LANGUAGE_ENV_VARS = ("VERSION_BACKFILL_LANG", "LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE")

#: Windows 的本地化语言名称（locale.getlocale() 返回 "Chinese (Simplified)_China"）。
_WINDOWS_LANGUAGE_NAMES = {"chinese": "zh", "english": "en"}

#: 拼接文本时用的分隔符类型。
_SEPARATOR_KINDS = ("list", "phrase", "stat")

_MESSAGES: dict[str, dict[str, str]] = {
    # 分隔符：中文用顿号/全角逗号/全角分号，英文用半角符号加空格。
    "common.separator.list": {"en": ", ", "zh": "、"},
    "common.separator.phrase": {"en": ", ", "zh": "，"},
    "common.separator.stat": {"en": "; ", "zh": "；"},
    # 命令说明
    "cli.description": {
        "en": (
            "Bulk-add Minecraft game version tags across platforms (Modrinth and "
            "CurseForge are built in; more can be added through adapters). All "
            "platforms are processed by default, and platforms without credentials "
            "are skipped automatically."
        ),
        "zh": (
            "跨平台批量补充 Minecraft 游戏版本标签（内置 Modrinth、CurseForge，"
            "可通过适配器扩展）。默认处理所有平台，找不到凭据的平台会自动跳过。"
        ),
    },
    "cli.epilog": {
        "en": (
            "Modrinth needs MODRINTH_TOKEN; CurseForge needs CURSE_TOKEN (author token). "
            "Both can also be read from a file with --*-token-file; the token itself is "
            "never accepted as an argument."
        ),
        "zh": (
            "Modrinth 需要 MODRINTH_TOKEN；CurseForge 需要 CURSE_TOKEN（作者令牌）。"
            "也可以用 --*-token-file 从文件读取；令牌本身不接受命令行参数。"
        ),
    },
    "cli.arg.platform": {
        "en": "Platform to process (default: all)",
        "zh": "要处理的平台（默认 all）",
    },
    "cli.arg.version": {
        "en": "Show the version and exit",
        "zh": "显示版本号并退出",
    },
    "cli.arg.target": {
        "en": "Game version to add (required unless --undo); repeat the option or "
        "separate values with commas",
        "zh": "要补上的游戏版本（--undo 之外必填）；可重复或用逗号分隔",
    },
    "cli.arg.source": {
        "en": "Source version treated as already supported (required unless --undo), "
        "comma separated; only releases already tagged with one of these are touched",
        "zh": "视为“已支持”的源版本（--undo 之外必填），逗号分隔；只处理已经带有这些版本的发布",
    },
    "cli.arg.undo": {
        "en": "Restore the version tags recorded in an operation log, instead of "
        "backfilling; takes the path to a .jsonl log",
        "zh": "不补版本，改为按操作日志把版本标签还原回写入前；参数是 .jsonl 日志路径",
    },
    "cli.arg.force": {
        "en": "With --undo: restore even when the release no longer looks like it did "
        "right after the original write",
        "zh": "配合 --undo：即使该发布在写入之后又被改动过，也照样还原",
    },
    "cli.arg.types": {
        "en": "Project type: mod / modpack / resourcepack / shader / datapack, comma "
        "separated; all means every type (default: mod)",
        "zh": "项目类型：mod / modpack / resourcepack / shader / datapack，逗号分隔；"
        "all 表示全部（默认 mod）",
    },
    "cli.arg.project": {
        "en": "Only handle these projects: ID, slug or title; prefix with modrinth: or "
        "curseforge: to pin a platform; repeatable or comma separated",
        "zh": "只处理这些项目：ID、slug 或标题；加 modrinth: 或 curseforge: 前缀可限定平台；"
        "可重复或用逗号分隔",
    },
    "cli.arg.exclude_project": {
        "en": "Leave these projects alone (same syntax as --project)",
        "zh": "不处理这些项目（语法同 --project）",
    },
    "cli.arg.min_downloads": {
        "en": "Only handle projects with at least this many downloads (the platform's "
        "project total)",
        "zh": "只处理下载量不低于这个数的项目（平台统计的项目总下载量）",
    },
    "cli.arg.updated_since": {
        "en": "Only handle projects active since this time: 7d / 2w / 3mo / 1y, a date "
        "like 2026-06-30, or an ISO timestamp",
        "zh": "只处理在这之后有活动的项目：7d / 2w / 3mo / 1y、日期 2026-06-30，或 ISO 时间",
    },
    "cli.arg.updated_until": {
        "en": "Only handle projects active at or before this time (same formats); "
        "combine with --updated-since for a range",
        "zh": "只处理在这之前（含）有活动的项目（写法同上）；与 --updated-since 合用即时间范围",
    },
    "cli.arg.version_types": {
        "en": "Only handle releases of these types: release / beta / alpha, comma "
        "separated (default: all)",
        "zh": "只处理这些发布类型：release / beta / alpha，逗号分隔（默认全部）",
    },
    "cli.arg.set_version_type": {
        "en": "Change the release type instead of adding version tags: upgrade the "
        "newest publish of every (game version, loader) from --version-types to this "
        "type, without touching game version tags; --target is not allowed",
        "zh": "不补版本标签，改为修改发布类型：把每个（游戏版本、loader）最新一次发布从 "
        "--version-types 升级成这个类型，游戏版本标签原样不动；此时不能用 --target",
    },
    "cli.arg.min_age": {
        "en": "With --set-version-type: only upgrade a publish once it is at least this "
        "old: 2mo / 3w / 1y, or a date like 2026-10-11 (published on or before it). A "
        "newer publish skips the whole (game version, loader) stream",
        "zh": "配合 --set-version-type：最新一次发布要放了至少这么久才升级：2mo / 3w / "
        "1y，或日期 2026-10-11（发布时间不晚于当天）。更新的发布会跳过整条"
        "（游戏版本、loader）流",
    },
    "cli.arg.dry_run": {
        "en": "Only list the requests that would be sent",
        "zh": "只列出并打印将发送的请求",
    },
    "cli.arg.yes": {
        "en": "Skip the confirmation prompt (for scripts and CI)",
        "zh": "跳过确认提示（脚本和 CI 用）",
    },
    "cli.arg.limit": {
        "en": "Only process the first N releases (default: no limit); useful for a "
        "cautious first run",
        "zh": "只处理前 N 个版本/文件（默认不限）；适合第一次小步试",
    },
    "cli.arg.json": {
        "en": "Print one JSON document on stdout (progress moves to stderr) for "
        "scripts and CI",
        "zh": "在 stdout 上输出一份 JSON（进度改走 stderr），便于脚本和 CI 消费",
    },
    "cli.arg.log": {
        "en": "Write a JSONL operation log (enabled by default)",
        "zh": "写入 JSONL 操作日志（默认开启）",
    },
    "cli.arg.log_file": {
        "en": "Log file to use; defaults to logs/version_backfill/<time>-<pid>.jsonl",
        "zh": "指定日志文件；默认 logs/version_backfill/<时间>-<pid>.jsonl",
    },
    "cli.arg.lang": {
        "en": "Message language: auto follows the system locale, an unsupported "
        "language falls back to English (default: auto; env VERSION_BACKFILL_LANG)",
        "zh": "消息语言：auto 按本机语言选择，不支持的语言回退到英文"
        "（默认 auto；环境变量 VERSION_BACKFILL_LANG）",
    },
    # 平台参数
    "modrinth.arg.user": {
        "en": "Username or ID; defaults to the token account (needs USER_READ)",
        "zh": "用户名或 ID；省略时用令牌账号（需要 USER_READ）",
    },
    "modrinth.arg.token_file": {
        "en": "Read the PAT from this file; takes precedence over MODRINTH_TOKEN. "
        "The token itself is never accepted as an argument",
        "zh": "从这个文件读 PAT，优先于 MODRINTH_TOKEN。令牌本身不接受命令行参数",
    },
    "modrinth.arg.statuses": {
        "en": "Version statuses to modify, comma separated (default: listed)",
        "zh": "要修改的版本状态，逗号分隔（默认 listed）",
    },
    "curseforge.arg.role": {
        "en": "Only handle projects with these roles, comma separated: "
        "owner / member / all (default: owner)",
        "zh": "只处理这些身份的项目，逗号分隔：owner / member / all（默认 owner）",
    },
    "curseforge.arg.token_file": {
        "en": "Read the author token from this file; takes precedence over "
        "CURSE_TOKEN. The token itself is never accepted as an argument",
        "zh": "从这个文件读作者令牌，优先于 CURSE_TOKEN。令牌本身不接受命令行参数",
    },
    "curseforge.arg.cookie_file": {
        "en": "Read a browser's Cookie header (for example cf_clearance=...) from this "
        "file after passing the Cloudflare challenge; takes precedence over CURSE_COOKIE",
        "zh": "从这个文件读浏览器通过 Cloudflare 验证后的 Cookie 头（例如 cf_clearance=...），"
        "优先于 CURSE_COOKIE",
    },
    "curseforge.arg.user_agent": {
        "en": "User-Agent of the browser that produced the cookie; falls back to "
        "CURSE_USER_AGENT, then the tool's own User-Agent",
        "zh": "产生该 Cookie 的浏览器的 User-Agent；未指定时用 CURSE_USER_AGENT，再退回"
        "工具自己的 User-Agent",
    },
    "curseforge.arg.browser": {
        "en": "Open a Chromium-based browser window, wait for you to pass the Cloudflare "
        "challenge there, and use that session (takes precedence over cookie files)",
        "zh": "打开一个基于 Chromium 的浏览器窗口，等你在窗口中通过 Cloudflare 验证后使用"
        "该会话（优先于 Cookie 文件）",
    },
    "curseforge.arg.statuses": {
        "en": "File status IDs to modify, comma separated (default: 4=Approved)",
        "zh": "要修改的文件状态 ID，逗号分隔（默认 4=Approved）",
    },
    "curseforge.arg.environment": {
        "en": "Environment policy: auto infers it from the Modrinth project "
        "(default); preserve keeps only the existing values; client / server / both "
        "force one, and with --set-version-type they are the only values that add an "
        "environment to a file that has none",
        "zh": "Environment 处理方式：auto 按 Modrinth 项目设置推断（默认）；preserve 只保留"
        "现有；client / server / both 强制指定，配合 --set-version-type 时也只有这几个值"
        "会给没有 environment 的文件补上",
    },
    # 运行期提示
    "platform.init_failed": {
        "en": "[{title}] cannot initialize: {error}",
        "zh": "[{title}] 无法初始化：{error}",
    },
    "platform.skip": {
        "en": "[{title}] skipped: {error}",
        "zh": "[{title}] 跳过：{error}",
    },
    "platform.account": {
        "en": "[{title}] account: {account}",
        "zh": "[{title}] 账号：{account}",
    },
    "platform.versions_unavailable": {
        "en": "[{title}] cannot verify the version list ({error}); continuing as given.",
        "zh": "[{title}] 无法校验版本列表（{error}），按原样继续。",
    },
    "platform.versions_missing": {
        "en": "[{title}] versions unknown to the platform: {versions}; reported only, "
        "they will be skipped.",
        "zh": "[{title}] 平台没有版本：{versions}；仅提示，这些版本会被跳过。",
    },
    "platform.projects_failed": {
        "en": "[{title}] failed to read projects: {error}",
        "zh": "[{title}] 读取项目失败：{error}",
    },
    "platform.projects_scanning": {
        "en": "[{title}] {projects} project(s) found, filtering…",
        "zh": "[{title}] 共 {projects} 个项目，开始筛选…",
    },
    "platform.projects_selected": {
        "en": "[{title}] {selected} of {total} project(s) selected",
        "zh": "[{title}] 选中 {selected}/{total} 个项目",
    },
    "progress.scan": {
        "en": "[{title}] {done}/{total} · {project} · {candidates} candidate(s)",
        "zh": "[{title}] {done}/{total} · {project} · 候选 {candidates}",
    },
    "progress.write": {
        "en": "[{title}] writing {done}/{total} · {label}",
        "zh": "[{title}] 写入 {done}/{total} · {label}",
    },
    "progress.undo": {
        "en": "[{title}] restoring {done}/{total} · {label}",
        "zh": "[{title}] 还原 {done}/{total} · {label}",
    },
    "project.skipped": {
        "en": "[{title}] {project} skipped: {error}",
        "zh": "[{title}] {project} 跳过：{error}",
    },
    "project.filter_unverified": {
        "en": "Warning: cannot verify the project filter ({values}): a project list "
        "failed to load, so these values may match nothing.",
        "zh": "警告：无法校验项目筛选（{values}）：有平台的项目列表没取到，"
        "这些值可能一个都匹配不到。",
    },
    # 列表展示
    "display.nothing": {
        "en": "\nNothing needs changing.",
        "zh": "\n没有找到需要处理的内容。",
    },
    "display.summary": {
        "en": "\n{total} version(s)/file(s) still need {versions}:",
        "zh": "\n共 {total} 个版本/文件需要补充 {versions}：",
    },
    "display.platform": {
        "en": "\n[{title}] {projects} project(s), {pending} pending",
        "zh": "\n[{title}] {projects} 个项目，{pending} 个待处理",
    },
    "display.candidate": {
        "en": "     - {release}  [{status}]  current: {current}  →  {planned}{note}",
        "zh": "     - {release}  [{status}]  当前：{current}  →  {planned}{note}",
    },
    "display.note": {
        "en": " ({note})",
        "zh": " （{note}）",
    },
    "display.preview": {
        "en": "\n[dry-run] nothing was sent; these requests would be made:",
        "zh": "\n[dry-run] 未发送任何修改。实际执行时将发送：",
    },
    # 改发布类型：候选、扫描明细
    "display.promote_nothing": {
        "en": "\nNothing needs upgrading.",
        "zh": "\n没有需要升级的发布类型。",
    },
    "display.promote_summary": {
        "en": "\n{total} release(s) for {sources} will be upgraded to {target}:",
        "zh": "\n共 {total} 个版本/文件（{sources}）将升级为 {target}：",
    },
    "display.promote_candidate": {
        "en": "     - {release}  [{status}]  {current} → {planned}{note}",
        "zh": "     - {release}  [{status}]  {current} → {planned}{note}",
    },
    "display.scan_header": {
        "en": "\n[{title}] latest publish per (game version, loader):",
        "zh": "\n[{title}] 每个（游戏版本、loader）最新一次发布：",
    },
    "display.scan_line": {
        "en": "  {version} · {loader}: {published} published → {candidates} candidate(s){details}",
        "zh": "  {version} · {loader}：{published} 个发布 → 候选 {candidates}{details}",
    },
    "display.scan_detail": {
        "en": "{count} {label}",
        "zh": "{label} {count} 个",
    },
    "display.no_loader": {
        "en": "no loader",
        "zh": "无 loader",
    },
    "display.latest_for": {
        "en": "latest for {list}",
        "zh": "最新：{list}",
    },
    "display.promote_note": {
        "en": "{latest}, published {date}",
        "zh": "{latest}，发布于 {date}",
    },
    # 写入与校验
    "apply.failed": {
        "en": "   failed: {error}",
        "zh": "   失败：{error}",
    },
    "apply.verify_error": {
        "en": "   submitted, but the verification request failed: {error}",
        "zh": "   已提交，但校验请求出错：{error}",
    },
    "apply.success": {
        "en": "   succeeded: {planned}",
        "zh": "   成功：{planned}",
    },
    "apply.verify_pending": {
        "en": "   submitted, but the target version is not visible on read-back "
        "(the index may lag; check again later)",
        "zh": "   已提交，但读回未看到目标版本（可能索引延迟，请稍后复查）",
    },
    "apply.success_channel": {
        "en": "   succeeded: release type → {channel}",
        "zh": "   成功：发布类型 → {channel}",
    },
    "apply.skipped_before_write": {
        "en": "   skipped before writing: {reason}",
        "zh": "   写入前跳过：{reason}",
    },
    "apply.done": {
        "en": "\nDone: {stats}",
        "zh": "\n完成：{stats}",
    },
    "apply.stats": {
        "en": "{title}: {ok} succeeded / {failed} failed",
        "zh": "{title} 成功 {ok} / 失败 {failed}",
    },
    # 还原（--undo）
    "undo.summary": {
        "en": "\n{total} release(s) to restore from {path}:",
        "zh": "\n将从日志还原 {total} 个版本/文件（{path}）：",
    },
    "undo.line": {
        "en": "  {index}. {project} — {release}\n     now: {current}  →  restore to: {target}",
        "zh": "  {index}. {project} — {release}\n     当前：{current}  →  还原为：{target}",
    },
    "undo.preview": {
        "en": "\n[dry-run] nothing was sent; these restore requests would be made:",
        "zh": "\n[dry-run] 未发送任何修改。实际还原时将发送：",
    },
    "undo.notice": {
        "en": "\nThis restores the tag list recorded right before the original write; "
        "no files are touched ({counts}).",
        "zh": "\n将把版本标签还原成原始写入前记录的那一份，不会重新上传或改动文件（{counts}）。",
    },
    "undo.question": {
        "en": "Restore these {total} release(s) to their previous tags? [y/N] ",
        "zh": "是否把这 {total} 个版本/文件还原为原来的标签？[y/N] ",
    },
    "undo.applying": {
        "en": "\n→ [{title}] restore {release}",
        "zh": "\n→ [{title}] 还原 {release}",
    },
    "undo.success": {
        "en": "   restored: {tags}",
        "zh": "   已还原：{tags}",
    },
    "undo.done": {
        "en": "\nRestore done: {stats}",
        "zh": "\n还原完成：{stats}",
    },
    "undo.nothing": {
        "en": "\nNothing to undo in that log.",
        "zh": "\n该日志里没有需要还原的写入。",
    },
    "undo.nothing_selected": {
        "en": "\nNothing left to restore.",
        "zh": "\n没有可还原的内容。",
    },
    "undo.skip_platform": {
        "en": "[{platform}] no usable adapter for this platform; {release} skipped.",
        "zh": "[{platform}] 该平台不可用；{release} 已跳过。",
    },
    "undo.skip_payload": {
        "en": "[{platform}] {release} skipped: {error}",
        "zh": "[{platform}] {release} 跳过：{error}",
    },
    "undo.skip_changed": {
        "en": "[{platform}] {release} was changed after the original write; skipped "
        "(use --force to restore anyway).",
        "zh": "[{platform}] {release} 在原始写入之后又被改动过，已跳过（确需还原请加 --force）。",
    },
    "undo.error.cannot_read": {
        "en": "Error: cannot read the operation log {path}: {error}",
        "zh": "错误：无法读取操作日志 {path}：{error}",
    },
    "undo.error.no_revert": {
        "en": "the log has no restore payload for {release}; it was written by a "
        "version that did not record one",
        "zh": "日志里没有 {release} 的还原载荷；写入它的版本还没有记录这个字段",
    },
    "undo.line_channel": {
        "en": "  {index}. {project} — {release}\n     now: {current}  →  restore to: {target}",
        "zh": "  {index}. {project} — {release}\n     当前：{current}  →  还原为：{target}",
    },
    "undo.notice_channel": {
        "en": "\nThis restores the release type recorded right before the original "
        "write; game version tags are written back unchanged ({counts}).",
        "zh": "\n将把发布类型还原成原始写入前记录的那个；游戏版本标签原样写回，不会改动（{counts}）。",
    },
    "undo.question_channel": {
        "en": "Restore the release type of these {total} release(s)? [y/N] ",
        "zh": "是否把这 {total} 个版本/文件还原为原来的发布类型？[y/N] ",
    },
    "undo.success_channel": {
        "en": "   restored: release type → {channel}",
        "zh": "   已还原：发布类型 → {channel}",
    },
    # 参数错误
    "error.empty_target": {
        "en": "Error: --target cannot be empty.",
        "zh": "错误：--target 不能为空。",
    },
    "error.missing_target_source": {
        "en": "--target and --source are required (or use --undo LOG).",
        "zh": "--target 与 --source 必填（或改用 --undo LOG）。",
    },
    "error.undo_exclusive": {
        "en": "--undo cannot be combined with --target/--source.",
        "zh": "--undo 不能与 --target/--source 一起使用。",
    },
    "error.undo_filter": {
        "en": "--undo cannot be combined with project or release filters (--project, "
        "--exclude-project, --min-downloads, --updated-*, --version-types, --min-age); "
        "it restores whatever the log recorded.",
        "zh": "--undo 不能与项目/发布筛选（--project、--exclude-project、--min-downloads、"
        "--updated-*、--version-types、--min-age）一起使用；它还原日志里记录的内容。",
    },
    "error.invalid_limit": {
        "en": "--limit must be a positive integer.",
        "zh": "--limit 必须是正整数。",
    },
    "error.unknown_types": {
        "en": "unknown project type(s): {values}; use {kinds}, or all.",
        "zh": "未知的项目类型：{values}；可用 {kinds}，或 all。",
    },
    "error.filter_no_match": {
        "en": "Error: no project matches {values}. Check the spelling; slugs and "
        "titles are matched across platforms, IDs only on their own platform "
        "(prefix with modrinth: or curseforge:).",
        "zh": "错误：没有项目匹配 {values}。请检查拼写；slug 和标题可以跨平台匹配，"
        "ID 只属于它自己的平台（需要时加 modrinth: 或 curseforge: 前缀）。",
    },
    "error.filter_platform": {
        "en": "Error: {values} names a platform this run does not process ({platforms}).",
        "zh": "错误：{values} 指定了本次不处理的平台（{platforms}）。",
    },
    "error.filter_metric_unsupported": {
        "en": "Error: [{title}] cannot filter by {metrics}: this platform does not "
        "provide it.",
        "zh": "错误：[{title}] 无法按 {metrics} 筛选：该平台不提供这个指标。",
    },
    "error.invalid_min_downloads": {
        "en": "--min-downloads cannot be negative.",
        "zh": "--min-downloads 不能是负数。",
    },
    "error.invalid_time": {
        "en": "cannot parse the value {value} for {option}; use 7d / 2w / 3mo / 1y, a "
        "date like 2026-06-30, or an ISO timestamp.",
        "zh": "无法解析 {option} 的取值 {value}；可用 7d / 2w / 3mo / 1y、日期 "
        "2026-06-30，或 ISO 时间。",
    },
    "error.empty_time_range": {
        "en": "the time range is empty: --updated-since {since} is after "
        "--updated-until {until}.",
        "zh": "时间范围为空：--updated-since {since} 晚于 --updated-until {until}。",
    },
    "error.unknown_version_types": {
        "en": "unknown release type(s): {values}; use {kinds}.",
        "zh": "未知的发布类型：{values}；可用 {kinds}。",
    },
    "error.promote_no_target": {
        "en": "--set-version-type changes only the release type, so --target does not "
        "apply; use --source to choose the game versions.",
        "zh": "--set-version-type 只改发布类型，所以不能用 --target；用 --source 指定游戏版本。",
    },
    "error.promote_needs_source": {
        "en": "--source is required with --set-version-type: it selects the game "
        "versions whose newest publish may be upgraded.",
        "zh": "--set-version-type 必须配合 --source：它决定哪些游戏版本的最新发布可以被升级。",
    },
    "error.promote_needs_channels": {
        "en": "--version-types is required with --set-version-type: name the channel(s) "
        "to upgrade from, for example beta.",
        "zh": "--set-version-type 必须配合 --version-types：说明从哪种发布类型升级，例如 beta。",
    },
    "error.promote_direction": {
        "en": "only upgrades are allowed: cannot change {source} to {target}; the "
        "order is alpha < beta < release.",
        "zh": "只允许升级：不能把 {source} 改成 {target}；顺序是 alpha < beta < release。",
    },
    "error.min_age_needs_promotion": {
        "en": "--min-age only applies with --set-version-type: it decides how long the "
        "newest publish must have settled before it is upgraded.",
        "zh": "--min-age 只能配合 --set-version-type 使用：它决定最新一次发布要放多久才升级。",
    },
    "error.no_channel_support": {
        "en": "[{title}] cannot change the release type.",
        "zh": "[{title}] 不支持修改发布类型。",
    },
    "error.no_channel_platform": {
        "en": "Error: none of the selected platforms can change the release type.",
        "zh": "错误：本次选中的平台都不支持修改发布类型。",
    },
    "error.undo_exclusive": {
        "en": "--undo cannot be combined with --target/--source/--set-version-type.",
        "zh": "--undo 不能与 --target/--source/--set-version-type 一起使用。",
    },
    # 改发布类型时被跳过的原因（扫描阶段和写前复查阶段）
    "promotion.skip.latest_already_target": {
        "en": "already {target}",
        "zh": "已是 {target}",
    },
    "promotion.skip.latest_other_channel": {
        "en": "newest is another type",
        "zh": "最新是其他类型",
    },
    "promotion.skip.undated": {
        "en": "no publish date",
        "zh": "没有发布时间",
    },
    "promotion.skip.published_too_recent": {
        "en": "newest is newer than {cutoff}",
        "zh": "最新发布晚于 {cutoff}",
    },
    "promotion.skip.no_longer_latest": {
        "en": "a newer publish appeared",
        "zh": "期间出现了更新的发布",
    },
    "promotion.skip.changed_since_scan": {
        "en": "tags changed after the scan",
        "zh": "扫描之后标签被改动过",
    },
    "plan.truncated": {
        "en": "\nNote: --limit kept the first {kept} release(s); {dropped} were left "
        "untouched in this run.",
        "zh": "\n注意：--limit 只处理了前 {kept} 个版本/文件，本次另有 {dropped} 个保持原样。",
    },
    "error.empty_source": {
        "en": "Error: --source cannot be empty.",
        "zh": "错误：--source 不能为空。",
    },
    "error.token_file": {
        "en": "Error: cannot use the token file {path}: {error}",
        "zh": "错误：无法使用令牌文件 {path}：{error}",
    },
    "error.empty_modrinth_statuses": {
        "en": "Error: --modrinth-statuses cannot be empty.",
        "zh": "错误：--modrinth-statuses 不能为空。",
    },
    "error.invalid_curseforge_statuses": {
        "en": "Error: --curseforge-statuses must be numeric IDs, comma separated.",
        "zh": "错误：--curseforge-statuses 必须是数字 ID，逗号分隔。",
    },
    "error.empty_curseforge_statuses": {
        "en": "Error: --curseforge-statuses cannot be empty.",
        "zh": "错误：--curseforge-statuses 不能为空。",
    },
    "error.no_platform": {
        "en": "Error: no platform available.",
        "zh": "错误：没有可用的平台。",
    },
    "error.target_missing_everywhere": {
        "en": "Error: no platform has any of the target versions ({versions}); "
        "there is nothing to write.",
        "zh": "错误：所有平台都没有目标版本（{versions}），没有可写入的内容。",
    },
    "error.no_writable_platform": {
        "en": "No platform left to write to.",
        "zh": "没有可执行的平台。",
    },
    # 确认与取消
    "confirm.notice": {
        "en": "\nOnly version tags change: nothing is re-uploaded and no files are "
        "touched ({counts}).",
        "zh": "\n只会修改版本标签，不会重新上传或改动文件（{counts}）。",
    },
    "confirm.question": {
        "en": "Add {versions} support to the versions above? [y/N] ",
        "zh": "是否同意为上述版本补上 {versions} 支持？[y/N] ",
    },
    "confirm.notice_channel": {
        "en": "\nOnly the release type changes: game version tags stay exactly as they "
        "are, nothing is re-uploaded ({counts}).",
        "zh": "\n只会修改发布类型，游戏版本标签原样不动，不会重新上传或改动文件（{counts}）。",
    },
    "confirm.notice_environment": {
        "en": "\nNote: {count} file(s) have no environment on CurseForge, so this write "
        "also adds the environment named above; CurseForge will not let a later --undo "
        "take it away.",
        "zh": "\n注意：其中 {count} 个文件在 CurseForge 上没有 environment，本次写入会同时补上"
        "上面写明的 environment；之后 CurseForge 不允许再用 --undo 把它去掉。",
    },
    "confirm.question_channel": {
        "en": "Upgrade the release type of these {total} release(s) ({sources}) to "
        "{target}? [y/N] ",
        "zh": "是否把这 {total} 个版本/文件的发布类型（{sources}）升级为 {target}？[y/N] ",
    },
    "confirm.cancelled": {
        "en": "Cancelled; nothing was changed.",
        "zh": "已取消，未做任何修改。",
    },
    "write.skipped": {
        "en": "[{title}] write skipped: {error}",
        "zh": "[{title}] 跳过写入：{error}",
    },
    # 日志与网络
    "log.path": {
        "en": "[log] {path}",
        "zh": "[日志] {path}",
    },
    "audit.open_failed": {
        "en": "Warning: cannot write the operation log {path}: {error}",
        "zh": "警告：无法写入操作日志 {path}：{error}",
    },
    "audit.write_failed": {
        "en": "Warning: writing the operation log failed, nothing further is recorded: {error}",
        "zh": "警告：写操作日志失败，后续不再记录：{error}",
    },
    "http.network_error": {
        "en": "Network error: {error}",
        "zh": "网络错误：{error}",
    },
    "http.request_failed": {
        "en": "Request failed",
        "zh": "请求失败",
    },
    "http.network_error_unknown": {
        "en": "Network error (outcome unknown; check the dashboard first): {error}",
        "zh": "网络错误（结果未知，请先到后台确认）：{error}",
    },
    # Modrinth
    "modrinth.warn_token_user": {
        "en": "[Modrinth] Warning: the token cannot read the account info (USER_READ "
        "may be missing); add --modrinth-user to name the account.",
        "zh": "[Modrinth] 警告：令牌无法读取账号信息（可能缺少 USER_READ），"
        "可加 --modrinth-user 指定账号。",
    },
    "modrinth.error.no_token": {
        "en": "MODRINTH_TOKEN is required, or name the account with --modrinth-user",
        "zh": "需要 MODRINTH_TOKEN，或用 --modrinth-user 指定账号",
    },
    "modrinth.error.no_write_token": {
        "en": "Writing requires a Modrinth token: set MODRINTH_TOKEN or pass "
        "--modrinth-token-file PATH",
        "zh": "写入需要 Modrinth 令牌：设置 MODRINTH_TOKEN，或传 --modrinth-token-file PATH",
    },
    # CurseForge
    "curseforge.error.no_token": {
        "en": "CURSE_TOKEN is required (the author token used for the author API and "
        "update-file)",
        "zh": "需要 CURSE_TOKEN（作者令牌，用于后台接口和 update-file）",
    },
    "curseforge.error.token_rejected": {
        "en": "CURSE_TOKEN was rejected (401/403); check the author token",
        "zh": "CURSE_TOKEN 被拒绝（401/403），请检查作者令牌",
    },
    "curseforge.error.api_unavailable": {
        "en": "The author API is unavailable: {error}",
        "zh": "作者后台接口不可用：{error}",
    },
    "curseforge.error.cloudflare_challenge": {
        "en": "CurseForge is behind a Cloudflare challenge (HTTP 403); this is not a "
        "token problem. Retry later, change networks, or pass --curseforge-cookie-file "
        "and --curseforge-user-agent from a browser that passed the challenge",
        "zh": "CurseForge 被 Cloudflare 人机验证拦截（HTTP 403），这不是令牌问题；可以稍后重试、"
        "更换网络，或用 --curseforge-cookie-file 与 --curseforge-user-agent 传入已在浏览器中"
        "通过验证的会话",
    },
    "curseforge.error.cookie_file": {
        "en": "Error: cannot use the cookie file {path}: {error}",
        "zh": "错误：无法使用 Cookie 文件 {path}：{error}",
    },
    "curseforge.error.browser_session": {
        "en": "Could not obtain a browser session: {error}",
        "zh": "无法通过浏览器取得会话：{error}",
    },
    "curseforge.browser.opening": {
        "en": "Opening a browser window for CurseForge's Cloudflare check...",
        "zh": "正在打开浏览器窗口，请完成 CurseForge 的 Cloudflare 验证…",
    },
    "curseforge.browser.waiting": {
        "en": "Waiting for the check in the browser window (it closes automatically "
        "once passed)...",
        "zh": "正在等待浏览器窗口中的验证（通过后窗口会自动关闭）…",
    },
    "curseforge.browser.ready": {
        "en": "Cloudflare check passed; browser session captured.",
        "zh": "Cloudflare 验证已通过，已取得浏览器会话。",
    },
    "curseforge.account": {
        "en": "author token (fingerprint {fingerprint})",
        "zh": "作者令牌（指纹 {fingerprint}）",
    },
    "curseforge.error.version_missing": {
        "en": "CurseForge's version list has no {version}",
        "zh": "CurseForge 版本列表里没有 {version}",
    },
    "curseforge.error.environment_missing": {
        "en": "CurseForge's version list has no environment entry {name}",
        "zh": "CurseForge 版本列表里没有 environment 条目 {name}",
    },
    "curseforge.error.environment_required": {
        "en": "CurseForge requires at least one environment (Client/Server); pass "
        "--curseforge-environment to choose",
        "zh": "CurseForge 要求至少选择一个 environment（Client/Server）；"
        "可用 --curseforge-environment 指定",
    },
    "curseforge.error.environment_required_promote": {
        "en": "CurseForge now requires at least one environment (Client/Server) to "
        "update a file, and this file has none; adding it would change its tags, which "
        "a release-type change must not do — set the environment on CurseForge first",
        "zh": "CurseForge 现在要求文件至少带一个 environment（Client/Server），而这个文件"
        "没有；补上它会改动标签，而改发布类型承诺不动标签——请先在 CurseForge 上补好再重跑",
    },
    "curseforge.error.no_tag_snapshot": {
        "en": "no game-version snapshot for {release}; refusing to rewrite its tags",
        "zh": "没有 {release} 的游戏版本快照；拒绝整表回写它的标签",
    },
    "curseforge.note.environment_added": {
        "en": "adds environment: {names}",
        "zh": "补 environment：{names}",
    },
}

#: argparse 自带的固定文案（usage、分组标题、报错）。只放中文：查不到时原样
#: 返回英文原文，因此 Python 版本升级引入新文案也不会出错。
_ARGPARSE_MESSAGES: dict[str, str] = {
    "usage: ": "用法：",
    "%(heading)s:": "%(heading)s：",
    " (default: %(default)s)": "（默认：%(default)s）",
    "positional arguments": "位置参数",
    "optional arguments": "可选参数",  # Python 3.9 的分组标题叫这个名字
    "options": "选项",
    "show this help message and exit": "显示帮助并退出",
    "argument %(argument_name)s: %(message)s": "参数 %(argument_name)s：%(message)s",
    "unrecognized arguments: %s": "无法识别的参数：%s",
    "the following arguments are required: %s": "缺少必需的参数：%s",
    "one of the arguments %s is required": "以下参数必须提供其一：%s",
    "invalid choice: %(value)r (choose from %(choices)s)": "无效选择：%(value)r（可选值：%(choices)s）",
    "invalid %(type)s value: %(value)r": "%(type)s 值无效：%(value)r",
    "expected one argument": "需要一个参数",
    "expected at most one argument": "最多只能有一个参数",
    "expected at least one argument": "至少需要一个参数",
    "not allowed with argument %s": "不能与参数 %s 同时使用",
    "ambiguous option: %(option)s could match %(matches)s": "选项有歧义：%(option)s 可能匹配 %(matches)s",
    "ignored explicit argument %r": "忽略了显式给出的参数 %r",
    "expected %s argument": "需要 %s 个参数",
    "expected %s arguments": "需要 %s 个参数",
    "%(prog)s: error: %(message)s\n": "%(prog)s：错误：%(message)s\n",
}

_current: str = DEFAULT_LANGUAGE

# argparse 通过模块级 ``_`` 取文案；这里只换函数本身，未收录的字符串原样返回。
_ARGPARSE_GETTEXT = getattr(argparse, "_", None)
_ARGPARSE_NGETTEXT = getattr(argparse, "ngettext", None)


def _windows_locale_name() -> str:
    """Windows 用户默认区域名（如 ``zh-CN``）；取不到时返回空串。"""
    try:
        buffer = ctypes.create_unicode_buffer(85)  # LOCALE_NAME_MAX_LENGTH
        length = ctypes.windll.kernel32.GetUserDefaultLocaleName(buffer, len(buffer))
    except (AttributeError, OSError):
        return ""
    return buffer.value if length else ""


def _system_tags() -> Iterator[str]:
    """本机语言候选值（Windows 区域名、locale 名称等），按可信度排序。"""
    if os.name == "nt":
        name = _windows_locale_name()
        if name:
            yield name
    # POSIX 有 LC_MESSAGES 分类，Windows 没有；存在时优先看它。
    message_category = getattr(locale, "LC_MESSAGES", None)
    if message_category is not None:
        try:
            tag = locale.getlocale(message_category)[0]
        except (TypeError, ValueError):
            tag = ""
        if tag:
            yield tag
    try:
        tag = locale.getlocale()[0]
    except (TypeError, ValueError):
        tag = ""
    if tag:
        yield tag


def _candidate_tags() -> Iterator[str]:
    """环境变量与本机语言的全部候选值，按优先级排列。"""
    for name in LANGUAGE_ENV_VARS:
        raw = os.environ.get(name)
        if not raw:
            continue
        for part in raw.split(":"):
            yield part
    yield from _system_tags()


def normalize_language(value: str | None) -> str | None:
    """把各种语言标识归一成受支持的语言代码，识别不了返回 None。

    接受 ``zh_CN.UTF-8``、``en-US``、``LANGUAGE`` 的冒号列表中的单项，以及
    Windows 的 ``Chinese (Simplified)_China`` 这类名称。
    """
    if not value:
        return None
    text = value.strip().split("@", 1)[0].split(".", 1)[0].lower()
    if not text or text in ("c", "posix"):
        return None
    if "(" in text:  # Windows 本地化名称："Chinese (Simplified)_China"
        text = text.split("(", 1)[0].strip()
    primary = text.replace("-", "_").split("_", 1)[0].strip()
    if primary in _WINDOWS_LANGUAGE_NAMES:
        return _WINDOWS_LANGUAGE_NAMES[primary]
    if primary in SUPPORTED_LANGUAGES:
        return primary
    return None


def _is_c_locale(value: str) -> bool:
    """``C``/``POSIX``（含 ``C.UTF-8``）表示“不翻译”，按英文处理。"""
    text = value.strip().split("@", 1)[0].split(".", 1)[0].lower()
    return text in ("c", "posix")


def detect_language() -> str:
    """按环境变量、本机语言推断语言；都识别不到时返回英文。"""
    for tag in _candidate_tags():
        if _is_c_locale(tag):
            return DEFAULT_LANGUAGE
        language = normalize_language(tag)
        if language:
            return language
    return DEFAULT_LANGUAGE


def resolve_language(value: str | None = None) -> str:
    """把 ``--lang`` 的取值换成实际语言：``auto``/空值表示自动判断。"""
    if value is None:
        return detect_language()
    text = value.strip().lower()
    if not text or text == "auto":
        return detect_language()
    return normalize_language(text) or DEFAULT_LANGUAGE


def get_language() -> str:
    """当前使用的语言代码。"""
    return _current


def _argparse_ngettext(singular: str, plural: str, n: int) -> str:
    return t(singular if n == 1 else plural)


def _install_argparse_translations() -> None:
    """让 argparse 的 usage、分组标题和报错跟随当前语言。

    argparse 内部用 ``_ = gettext.gettext`` 取文案；换成 ``t`` 即可覆盖。
    这是尽力而为：未收录的字符串会原样返回英文，不依赖私有 API。
    """
    if _ARGPARSE_GETTEXT is None:
        return
    if _current == DEFAULT_LANGUAGE:
        argparse._ = _ARGPARSE_GETTEXT
        if _ARGPARSE_NGETTEXT is not None:
            argparse.ngettext = _ARGPARSE_NGETTEXT
    else:
        argparse._ = t
        if _ARGPARSE_NGETTEXT is not None:
            argparse.ngettext = _argparse_ngettext


def set_language(value: str | None = None) -> str:
    """切换语言并返回实际生效的语言代码；同时同步 argparse 的固定文案。"""
    global _current
    _current = resolve_language(value)
    _install_argparse_translations()
    return _current


def t(key: str, /, **params: Any) -> str:
    """取当前语言的消息文本。

    ``key`` 是目录里的命名键（例如 ``cli.arg.target``）；未知键原样返回，
    缺少译文时退回英文。带 ``params`` 时按 ``str.format`` 填空；参数不匹配
    就返回未填充的文本，避免 i18n 自身把命令打断。
    """
    entry = _MESSAGES.get(key)
    if entry is not None:
        text = entry.get(_current) or entry.get(DEFAULT_LANGUAGE) or key
    elif _current == DEFAULT_LANGUAGE:
        text = key
    else:
        text = _ARGPARSE_MESSAGES.get(key, key)
    if not params:
        return text
    try:
        return text.format(**params)
    except (KeyError, IndexError, ValueError):
        return text


def join(items: Iterable[str], kind: str = "list") -> str:
    """按当前语言的标点拼接若干片段。

    ``kind``：``list``（并列项）、``phrase``（分句）、``stat``（统计短语）。
    """
    if kind not in _SEPARATOR_KINDS:
        raise ValueError(f"unknown join kind: {kind!r}")
    return t(f"common.separator.{kind}").join(items)
