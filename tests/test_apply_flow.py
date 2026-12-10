"""apply 流程的端到端行为：参数校验、--limit、单条失败不中断整批、dry-run 预览。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest

from tests.fakes import MemoryAdapter

from version_backfill import i18n
from version_backfill.audit import AuditLog
from version_backfill.cli import _apply, _truncate, main
from version_backfill.models import Candidate, Project, Release
from version_backfill.platforms import registry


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
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = _apply([(adapter, 1, candidates)], audit)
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
                "--sources",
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

    def test_limit_must_be_positive(self) -> None:
        code, _, err = self._run(
            ["--target", "1.21.4", "--sources", "1.21.3", "--limit", "0", "--lang", "en"]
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
                "--sources",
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
                "--sources",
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


if __name__ == "__main__":
    unittest.main()
