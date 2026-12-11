"""apply 流程的端到端行为：参数校验、--limit、单条失败不中断整批、dry-run 预览。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone

from tests.fakes import MemoryAdapter

from version_backfill import i18n
from version_backfill.audit import AuditLog
from version_backfill.cli import _apply, _truncate, main
from version_backfill.models import Candidate, Project, Release
from version_backfill.platforms import registry
from version_backfill.report import Report


def _candidate(release_id: str, project_id: str = "p1") -> Candidate:
    return Candidate(
        project=Project(
            platform="memory",
            id=project_id,
            slug="demo",
            title="Demo",
            url="https://example.test/p1",
            kind="mod",
        ),
        release=Release(
            platform="memory",
            project_id=project_id,
            id=release_id,
            label=f"1.0-{release_id}",
            status="listed",
            current=("1.21.3",),
        ),
        planned=("1.21.3", "1.21.4"),
        payload={"game_versions": ["1.21.3", "1.21.4"]},
        revert={"game_versions": ["1.21.3"]},
    )


def _project(
    project_id: str,
    slug: str,
    title: str,
    downloads: int | None = None,
    updated=None,
) -> Project:
    return Project(
        platform="memory",
        id=project_id,
        slug=slug,
        title=title,
        url=f"https://example.test/{slug}",
        kind="mod",
        downloads=downloads,
        updated=updated,
    )


class TruncateTests(unittest.TestCase):
    def _plans(self, *sizes):
        plans = []
        for index, size in enumerate(sizes):
            adapter = MemoryAdapter.__new__(MemoryAdapter)
            adapter.key = f"p{index}"
            plans.append(
                (adapter, 1, [_candidate(f"{index}-{n}") for n in range(size)])
            )
        return plans

    def test_keeps_the_first_n_across_platforms(self) -> None:
        plans, dropped = _truncate(self._plans(2, 3), 4)
        self.assertEqual([len(item[2]) for item in plans], [2, 2])
        self.assertEqual(dropped, 1)

    def test_no_limit_keeps_everything(self) -> None:
        plans, dropped = _truncate(self._plans(2, 3), 0)
        self.assertEqual(dropped, 0)
        self.assertEqual([len(item[2]) for item in plans], [2, 3])


class ApplyIsolationTests(unittest.TestCase):
    """单条 release 的意外异常不能中断整批。"""

    def setUp(self) -> None:
        MemoryAdapter.reset()
        MemoryAdapter.server = {
            ("p1", "ok1"): ["1.21.3"],
            ("p1", "ok2"): ["1.21.3"],
        }
        MemoryAdapter.failures = {"boom": KeyError("game_versions")}
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _run(self, candidates, adapter_cls=MemoryAdapter):
        adapter = adapter_cls.__new__(adapter_cls)
        adapter.key = "memory"
        adapter.title = "Memory"
        adapter.account = ""
        adapter.verify_attempts = 1
        adapter.verify_delay = 0.0
        log_path = os.path.join(self._tmp.name, "apply.jsonl")
        audit = AuditLog(log_path)
        report = Report()
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = _apply([(adapter, 1, candidates)], audit, report)
        audit.close()
        with open(log_path, encoding="utf-8") as handle:
            records = [json.loads(line) for line in handle if line.strip()]
        return code, stdout.getvalue(), records

    def test_unexpected_error_is_isolated(self) -> None:
        code, out, records = self._run(
            [_candidate("ok1"), _candidate("boom"), _candidate("ok2")]
        )
        self.assertEqual(code, 1)
        # 后面的条目照常写入，不会因为前一条炸了就整批停住。
        self.assertEqual(MemoryAdapter.writes, [
            ("p1", "ok1", {"game_versions": ["1.21.3", "1.21.4"]}),
            ("p1", "ok2", {"game_versions": ["1.21.3", "1.21.4"]}),
        ])
        self.assertIn("KeyError", out)
        errors = [item for item in records if item.get("result") == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("game_versions", errors[0]["error"])


class CommandValidationsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._snapshot = dict(registry._REGISTRY)
        registry.register(MemoryAdapter)
        self.addCleanup(self._restore)
        MemoryAdapter.reset()
        i18n.set_language("en")

    def _restore(self) -> None:
        registry._REGISTRY.clear()
        registry._REGISTRY.update(self._snapshot)
        i18n.set_language("en")

    def _run(self, argv) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, stdout.getvalue(), stderr.getvalue()

    def test_invalid_platform_argument_exits_2(self) -> None:
        # 校验在建立连接之前完成，所以这里不需要任何凭据或网络。
        code, _, err = self._run(
            [
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--platform",
                "curseforge",
                "--curseforge-statuses",
                "approved",
                "--lang",
                "en",
                "--no-log",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("numeric", err)

    def test_missing_token_file_is_a_usage_error(self) -> None:
        # 路径写错要在发请求之前就报错，而不是把平台悄悄跳过。
        code, _, err = self._run(
            [
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--platform",
                "modrinth",
                "--modrinth-token-file",
                os.path.join("nope", "token.txt"),
                "--lang",
                "en",
                "--no-log",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("token file", err)

    def test_limit_must_be_positive(self) -> None:
        code, _, err = self._run(
            ["--target", "1.21.4", "--source", "1.21.3", "--limit", "0", "--lang", "en"]
        )
        self.assertEqual(code, 2)
        self.assertIn("--limit", err)

    def test_limit_truncates_and_says_so(self) -> None:
        project = _candidate("r1").project
        MemoryAdapter.projects_data = [project]
        MemoryAdapter.candidates_data = {
            "p1": [_candidate("r1"), _candidate("r2"), _candidate("r3")]
        }
        MemoryAdapter.server = {
            ("p1", "r1"): ["1.21.3"],
            ("p1", "r2"): ["1.21.3"],
            ("p1", "r3"): ["1.21.3"],
        }
        code, out, err = self._run(
            [
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--platform",
                "memory",
                "--dry-run",
                "--limit",
                "2",
                "--lang",
                "en",
                "--no-log",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("--limit kept the first 2", err)
        # dry-run 预览里只应出现前两条。
        self.assertIn("r1", out)
        self.assertIn("r2", out)
        self.assertNotIn("r3", out)

    def test_dry_run_preview_uses_the_adapter_summary(self) -> None:
        project = _candidate("r1").project
        MemoryAdapter.projects_data = [project]
        MemoryAdapter.candidates_data = {"p1": [_candidate("r1")]}
        code, out, err = self._run(
            [
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--platform",
                "memory",
                "--dry-run",
                "--lang",
                "en",
                "--no-log",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("[Memory] PUT /release/r1", out)
        self.assertEqual(MemoryAdapter.writes, [])


class ProjectFilterTests(unittest.TestCase):
    """--project / --exclude-project 走完整条链路：过滤、计数、打错字。"""

    def setUp(self) -> None:
        self._snapshot = dict(registry._REGISTRY)
        registry.register(MemoryAdapter)
        self.addCleanup(self._restore)
        MemoryAdapter.reset()
        i18n.set_language("en")
        MemoryAdapter.projects_data = [
            _project("p1", "demo", "Demo"),
            _project("p2", "other", "Other"),
        ]
        MemoryAdapter.candidates_data = {
            "p1": [_candidate("r1", "p1")],
            "p2": [_candidate("r2", "p2")],
        }
        MemoryAdapter.server = {
            ("p1", "r1"): ["1.21.3"],
            ("p2", "r2"): ["1.21.3"],
        }

    def _restore(self) -> None:
        registry._REGISTRY.clear()
        registry._REGISTRY.update(self._snapshot)
        i18n.set_language("en")

    def _run(self, argv) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, stdout.getvalue(), stderr.getvalue()

    def _argv(self, *extra) -> list[str]:
        return [
            "--target",
            "1.21.4",
            "--source",
            "1.21.3",
            "--platform",
            "memory",
            "--dry-run",
            "--lang",
            "en",
            "--no-log",
            *extra,
        ]

    def test_only_the_named_project_is_scanned(self) -> None:
        code, out, err = self._run(self._argv("--project", "other"))
        self.assertEqual(code, 0, err)
        self.assertIn("r2", out)
        self.assertNotIn("r1", out)
        # 过滤后的数量要打出来，否则用户会以为项目丢了。
        self.assertIn("1 of 2 project(s) selected", out)

    def test_excluded_projects_are_not_scanned(self) -> None:
        code, out, err = self._run(self._argv("--exclude-project", "demo"))
        self.assertEqual(code, 0, err)
        self.assertIn("r2", out)
        self.assertNotIn("r1", out)

    def test_titles_match_case_insensitively(self) -> None:
        code, out, err = self._run(self._argv("--project", "OTHER"))
        self.assertEqual(code, 0, err)
        self.assertIn("r2", out)
        self.assertNotIn("r1", out)

    def test_a_typo_exits_2_before_anything_is_written(self) -> None:
        # 不加 --dry-run，这样如果筛选没拦住，写入就会真的发生。
        code, _, err = self._run(
            [
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--platform",
                "memory",
                "--lang",
                "en",
                "--no-log",
                "--yes",
                "--project",
                "nope",
            ]
        )
        self.assertEqual(code, 2, err)
        self.assertIn("no project matches", err)
        self.assertEqual(MemoryAdapter.writes, [])

    def test_a_filter_for_an_unprocessed_platform_exits_2(self) -> None:
        code, _, err = self._run(self._argv("--project", "curseforge:demo"))
        self.assertEqual(code, 2, err)
        self.assertIn("does not process", err)

    def test_min_downloads_filters_projects(self) -> None:
        MemoryAdapter.projects_data = [
            _project("p1", "demo", "Demo", downloads=10),
            _project("p2", "other", "Other", downloads=5_000),
        ]
        code, out, err = self._run(self._argv("--min-downloads", "1000"))
        self.assertEqual(code, 0, err)
        self.assertIn("r2", out)
        self.assertNotIn("r1", out)
        self.assertIn("1 of 2 project(s) selected", out)

    def test_the_updated_window_filters_projects(self) -> None:
        MemoryAdapter.projects_data = [
            _project(
                "p1", "demo", "Demo", updated=datetime(2026, 1, 1, tzinfo=timezone.utc)
            ),
            _project(
                "p2",
                "other",
                "Other",
                updated=datetime(2026, 9, 1, tzinfo=timezone.utc),
            ),
        ]
        code, out, err = self._run(
            self._argv("--updated-since", "2026-06-01", "--updated-until", "2026-12-01")
        )
        self.assertEqual(code, 0, err)
        self.assertIn("r2", out)
        self.assertNotIn("r1", out)

    def test_a_platform_that_cannot_provide_a_metric_is_a_usage_error(self) -> None:
        # setUp 里的项目都没填下载量：整台平台给不出，不能当成“筛掉全部”。
        code, _, err = self._run(self._argv("--min-downloads", "1000"))
        self.assertEqual(code, 2, err)
        self.assertIn("cannot filter by downloads", err)
        self.assertEqual(MemoryAdapter.writes, [])


class JsonOutputTests(unittest.TestCase):
    """--json 的契约：stdout 上只有一份 JSON，人类可读的东西全在 stderr。"""

    def setUp(self) -> None:
        self._snapshot = dict(registry._REGISTRY)
        registry.register(MemoryAdapter)
        self.addCleanup(self._restore)
        MemoryAdapter.reset()
        i18n.set_language("en")
        project = _candidate("r1").project
        MemoryAdapter.projects_data = [project]
        MemoryAdapter.candidates_data = {
            "p1": [_candidate("r1"), _candidate("r2")]
        }
        MemoryAdapter.server = {("p1", "r1"): ["1.21.3"], ("p1", "r2"): ["1.21.3"]}

    def _restore(self) -> None:
        registry._REGISTRY.clear()
        registry._REGISTRY.update(self._snapshot)
        i18n.set_language("en")

    def _run(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, stdout.getvalue(), stderr.getvalue()

    def _argv(self, *extra):
        return [
            "--target",
            "1.21.4",
            "--source",
            "1.21.3",
            "--platform",
            "memory",
            "--json",
            "--lang",
            "en",
            "--no-log",
            *extra,
        ]

    def test_stdout_is_only_json(self) -> None:
        code, stdout, stderr = self._run(self._argv("--dry-run"))
        document = json.loads(stdout)  # 整份 stdout 必须是一个合法文档
        self.assertEqual(code, 0)
        self.assertEqual(document["mode"], "apply")
        self.assertTrue(document["dry_run"])
        self.assertTrue(document["ok"])
        self.assertEqual(document["exit_code"], 0)
        # 人类可读的进度（带 → 的逐条输出）去了 stderr，不在 stdout 里。
        self.assertIn("→", stderr)
        self.assertNotIn("→", stdout)

    def test_dry_run_reports_planned_releases(self) -> None:
        _, stdout, _ = self._run(self._argv("--dry-run"))
        document = json.loads(stdout)
        releases = document["platforms"][0]["releases"]
        self.assertEqual([item["result"] for item in releases], ["planned", "planned"])
        self.assertEqual(releases[0]["from"], ["1.21.3"])
        self.assertEqual(releases[0]["to"], ["1.21.3", "1.21.4"])
        self.assertEqual(document["totals"]["planned"], 2)
        self.assertEqual(document["totals"]["releases"], 2)
        self.assertEqual(MemoryAdapter.writes, [])

    def test_apply_reports_results_and_totals(self) -> None:
        code, stdout, _ = self._run(self._argv("--yes"))
        document = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertFalse(document["dry_run"])
        self.assertEqual(document["totals"]["success"], 2)
        self.assertEqual(document["totals"]["failed"], 0)
        for item in document["platforms"][0]["releases"]:
            self.assertEqual(item["result"], "success")
            self.assertTrue(item["verified"])
        self.assertEqual(document["platforms"][0]["account"], "memory-account")
        self.assertEqual(document["platforms"][0]["status"], "ready")

    def test_failures_are_visible_in_the_document(self) -> None:
        MemoryAdapter.failures = {"r2": KeyError("game_versions")}
        code, stdout, _ = self._run(self._argv("--yes"))
        document = json.loads(stdout)
        self.assertEqual(code, 1)
        self.assertFalse(document["ok"])
        self.assertEqual(document["exit_code"], 1)
        results = {
            item["release_id"]: item["result"]
            for item in document["platforms"][0]["releases"]
        }
        self.assertEqual(results, {"r1": "success", "r2": "error"})
        failed = next(
            item
            for item in document["platforms"][0]["releases"]
            if item["release_id"] == "r2"
        )
        self.assertIn("game_versions", failed["error"])

    def test_targets_and_sources_are_echoed(self) -> None:
        _, stdout, _ = self._run(self._argv("--dry-run"))
        document = json.loads(stdout)
        self.assertEqual(document["targets"], ["1.21.4"])
        # 命令行参数是 --source，但文档里是列表，所以键名保持复数 sources。
        self.assertEqual(document["sources"], ["1.21.3"])

    def test_project_filters_are_echoed(self) -> None:
        # 指标类筛选会随时间变化；条件本身必须进文档，事后才解释得清这一跑动了谁。
        _, stdout, _ = self._run(self._argv("--dry-run", "--project", "demo"))
        document = json.loads(stdout)
        self.assertEqual(
            document["filters"],
            {
                "project": ["demo"],
                "exclude_project": [],
                "min_downloads": None,
                "updated_since": None,
                "updated_until": None,
                "version_types": [],
                "min_age": None,
            },
        )

    def test_truncation_is_reported(self) -> None:
        _, stdout, stderr = self._run(self._argv("--dry-run", "--limit", "1"))
        document = json.loads(stdout)
        self.assertEqual(document["truncated"], {"kept": 1, "dropped": 1})
        self.assertIn("--limit", stderr)
        # 两个都还在文档里：执行的那个是 planned，被截掉的那个明确标成 skipped。
        results = {
            item["release_id"]: item["result"]
            for item in document["platforms"][0]["releases"]
        }
        self.assertEqual(results, {"r1": "planned", "r2": "skipped"})
        dropped = next(
            item
            for item in document["platforms"][0]["releases"]
            if item["release_id"] == "r2"
        )
        self.assertEqual(dropped["reason"], "truncated")
        self.assertEqual(document["totals"]["planned"], 1)
        self.assertEqual(document["totals"]["skipped"], 1)

    def test_document_is_pure_ascii_even_in_chinese(self) -> None:
        # 机器的输入通道不该被终端编码左右：非 ASCII 一律转义成 \uXXXX。
        code, stdout, stderr = self._run(
            [
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--platform",
                "curseforge",
                "--curseforge-statuses",
                "approved",
                "--json",
                "--lang",
                "zh",
                "--no-log",
            ]
        )
        self.assertEqual(code, 2)
        self.assertTrue(stdout.isascii(), stdout)
        document = json.loads(stdout)
        # 解析回来仍是中文，说明转义没丢信息。
        self.assertIn("数字", document["warnings"][0])
        self.assertIn("数字", stderr)  # 人类可读的那份照旧是中文

    def test_without_json_stdout_is_human_text(self) -> None:
        code, stdout, _ = self._run(
            [
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--platform",
                "memory",
                "--dry-run",
                "--lang",
                "en",
                "--no-log",
            ]
        )
        self.assertEqual(code, 0)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(stdout)


if __name__ == "__main__":
    unittest.main()
