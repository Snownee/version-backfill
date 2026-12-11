"""`--undo` 的端到端流程：用一个只存在于测试里的平台跑完整条路径。

这里测的是“读到日志 → 安全检查 → 确认 → 写入 → 读回校验”这一整条链路，
不是某个函数；所以注册一个内存版适配器，让 main() 真的跑一遍。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from tests.fakes import MemoryAdapter

from version_backfill import i18n
from version_backfill.cli import main
from version_backfill.platforms import registry


class UndoCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._snapshot = dict(registry._REGISTRY)
        registry.register(MemoryAdapter)
        self.addCleanup(self._restore)
        MemoryAdapter.reset()
        MemoryAdapter.server = {("p1", "r1"): ["1.21.3", "1.21.4"]}
        i18n.set_language("en")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _restore(self) -> None:
        registry._REGISTRY.clear()
        registry._REGISTRY.update(self._snapshot)
        i18n.set_language("en")

    # -- helpers ---------------------------------------------------------

    def _log(self, records: list[dict]) -> str:
        path = os.path.join(self._tmp.name, "run.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")
        return path

    def _apply_log(self, current=("1.21.3",), planned=("1.21.3", "1.21.4")) -> str:
        return self._log(
            [
                {"time": "t", "event": "session_start", "mode": "apply"},
                {
                    "time": "t",
                    "event": "candidate",
                    "platform": "memory",
                    "project_id": "p1",
                    "project": "Demo",
                    "release_id": "r1",
                    "release": "1.0",
                    "status": "listed",
                    "current": list(current),
                    "planned": list(planned),
                    "payload": {"game_versions": list(planned)},
                    "revert": {"game_versions": list(current)},
                    "url": "https://example.test/p1/r1",
                },
                {"time": "t", "event": "apply_start", "platform": "memory", "release_id": "r1"},
                {
                    "time": "t",
                    "event": "apply_result",
                    "platform": "memory",
                    "release_id": "r1",
                    "result": "success",
                },
                {"time": "t", "event": "session_end", "exit_code": 0},
            ]
        )

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main(argv)
            except SystemExit as exc:  # argparse 的错误路径
                code = exc.code if isinstance(exc.code, int) else 1
        return code, stdout.getvalue(), stderr.getvalue()

    # -- tests -----------------------------------------------------------

    def test_restores_the_recorded_tags(self) -> None:
        path = self._apply_log()
        code, out, err = self._run(
            ["--undo", path, "--platform", "memory", "--yes", "--no-log", "--lang", "en"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(MemoryAdapter.server[("p1", "r1")], ["1.21.3"])
        self.assertEqual(
            MemoryAdapter.writes,
            [("p1", "r1", {"game_versions": ["1.21.3"]})],
        )
        self.assertIn("Restore done", out)

    def test_dry_run_sends_nothing(self) -> None:
        path = self._apply_log()
        code, out, _ = self._run(
            [
                "--undo",
                path,
                "--platform",
                "memory",
                "--dry-run",
                "--no-log",
                "--lang",
                "en",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(MemoryAdapter.writes, [])
        self.assertIn("dry-run", out)

    def test_skips_when_tags_were_added_afterwards(self) -> None:
        # 写入之后又多了个 1.21.5：直接还原会把那一个也抹掉，默认不动它。
        MemoryAdapter.server = {("p1", "r1"): ["1.21.3", "1.21.4", "1.21.5"]}
        path = self._apply_log()
        code, _, err = self._run(
            ["--undo", path, "--platform", "memory", "--yes", "--no-log", "--lang", "en"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(MemoryAdapter.writes, [])
        self.assertIn("changed after the original write", err)

    def test_skips_when_the_recorded_write_is_gone(self) -> None:
        MemoryAdapter.server = {("p1", "r1"): ["1.21.3"]}  # 目标标签被人去掉了
        path = self._apply_log()
        code, _, err = self._run(
            ["--undo", path, "--platform", "memory", "--yes", "--no-log", "--lang", "en"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(MemoryAdapter.writes, [])
        self.assertIn("changed after the original write", err)

    def test_force_restores_anyway(self) -> None:
        MemoryAdapter.server = {("p1", "r1"): ["1.21.3"]}
        path = self._apply_log()
        code, _, err = self._run(
            [
                "--undo",
                path,
                "--platform",
                "memory",
                "--yes",
                "--force",
                "--no-log",
                "--lang",
                "en",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(MemoryAdapter.server[("p1", "r1")], ["1.21.3"])

    def test_log_without_attempts_reports_nothing(self) -> None:
        path = self._log([{"time": "t", "event": "session_start", "mode": "apply"}])
        code, out, _ = self._run(
            ["--undo", path, "--platform", "memory", "--yes", "--no-log", "--lang", "en"]
        )
        self.assertEqual(code, 0)
        self.assertIn("Nothing to undo", out)
        self.assertEqual(MemoryAdapter.writes, [])

    def test_missing_log_exits_2(self) -> None:
        code, _, err = self._run(
            [
                "--undo",
                os.path.join(self._tmp.name, "nope.jsonl"),
                "--platform",
                "memory",
                "--yes",
                "--no-log",
                "--lang",
                "en",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("cannot read the operation log", err)

    def test_undo_rejects_target_and_source(self) -> None:
        path = self._apply_log()
        code, _, err = self._run(
            ["--undo", path, "--target", "1.21.4", "--lang", "en"]
        )
        self.assertEqual(code, 2)
        self.assertIn("--undo cannot be combined", err)

    def test_verification_failure_exits_non_zero(self) -> None:
        # 写入被吞掉（读回看不到还原结果）：还原失败，退出码非零。
        path = self._apply_log()

        def ignore_writes(adapter, project_id, release_id, payload) -> None:
            MemoryAdapter.writes.append((project_id, release_id, dict(payload)))

        with mock.patch.object(MemoryAdapter, "write_versions", ignore_writes):
            code, out, _ = self._run(
                [
                    "--undo",
                    path,
                    "--platform",
                    "memory",
                    "--yes",
                    "--no-log",
                    "--lang",
                    "en",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("not visible on read-back", out)

    def test_json_document_describes_the_restore(self) -> None:
        path = self._apply_log()
        code, stdout, stderr = self._run(
            [
                "--undo",
                path,
                "--platform",
                "memory",
                "--yes",
                "--json",
                "--no-log",
                "--lang",
                "en",
            ]
        )
        self.assertEqual(code, 0, stderr)
        document = json.loads(stdout)
        self.assertEqual(document["mode"], "undo")
        self.assertEqual(document["source"], os.path.abspath(path))
        self.assertTrue(document["ok"])
        release = document["platforms"][0]["releases"][0]
        self.assertEqual(release["result"], "success")
        self.assertEqual(release["from"], ["1.21.3", "1.21.4"])
        self.assertEqual(release["to"], ["1.21.3"])

    def test_json_document_marks_skipped_releases_with_a_reason(self) -> None:
        MemoryAdapter.server = {("p1", "r1"): ["1.21.3", "1.21.4", "1.21.5"]}
        path = self._apply_log()
        code, stdout, _ = self._run(
            [
                "--undo",
                path,
                "--platform",
                "memory",
                "--yes",
                "--json",
                "--no-log",
                "--lang",
                "en",
            ]
        )
        self.assertEqual(code, 0)
        document = json.loads(stdout)
        release = document["platforms"][0]["releases"][0]
        self.assertEqual(release["result"], "skipped")
        self.assertEqual(release["reason"], "changed_since_write")
        self.assertEqual(document["totals"]["skipped"], 1)
        self.assertEqual(MemoryAdapter.writes, [])


    def _channel_log(self, written: str = "release", revert: str = "beta") -> str:
        return self._log(
            [
                {"time": "t", "event": "session_start", "mode": "apply"},
                {
                    "time": "t",
                    "event": "candidate",
                    "platform": "memory",
                    "project_id": "p1",
                    "project": "Demo",
                    "release_id": "r1",
                    "release": "1.0",
                    "status": "listed",
                    "current": ["1.19.2"],
                    "planned": ["1.19.2"],
                    "payload": {"version_type": written},
                    "revert": {"version_type": revert},
                    "field": "version_type",
                    "latest_for": [["1.19.2", "fabric"]],
                    "url": "https://example.test/p1/r1",
                },
                {"time": "t", "event": "apply_start", "platform": "memory", "release_id": "r1"},
                {
                    "time": "t",
                    "event": "apply_result",
                    "platform": "memory",
                    "release_id": "r1",
                    "result": "success",
                },
                {"time": "t", "event": "session_end", "exit_code": 0},
            ]
        )

    def test_restores_the_release_type(self) -> None:
        MemoryAdapter.server = {("p1", "r1"): ["1.19.2"]}
        MemoryAdapter.channels = {("p1", "r1"): "release"}
        path = self._channel_log()
        code, out, err = self._run(
            ["--undo", path, "--platform", "memory", "--yes", "--no-log", "--lang", "en"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            MemoryAdapter.writes, [("p1", "r1", {"version_type": "beta"})]
        )
        self.assertEqual(MemoryAdapter.channels[("p1", "r1")], "beta")
        # 标签一位没动。
        self.assertEqual(MemoryAdapter.server[("p1", "r1")], ["1.19.2"])
        self.assertIn("release type", out)

    def test_channel_undo_json_describes_the_restore(self) -> None:
        MemoryAdapter.server = {("p1", "r1"): ["1.19.2"]}
        MemoryAdapter.channels = {("p1", "r1"): "release"}
        path = self._channel_log()
        code, stdout, err = self._run(
            [
                "--undo",
                path,
                "--platform",
                "memory",
                "--yes",
                "--json",
                "--no-log",
                "--lang",
                "en",
            ]
        )
        self.assertEqual(code, 0, err)
        document = json.loads(stdout)
        self.assertEqual(document["operation"], "version_type")
        release = document["platforms"][0]["releases"][0]
        self.assertEqual(release["field"], "version_type")
        self.assertEqual(release["from"], ["release"])
        self.assertEqual(release["to"], ["beta"])

    def test_channel_undo_skips_when_the_type_was_changed_again(self) -> None:
        # 有人在我们之后又改过渠道：直接还原会盖掉他的改动。
        MemoryAdapter.server = {("p1", "r1"): ["1.19.2"]}
        MemoryAdapter.channels = {("p1", "r1"): "alpha"}
        path = self._channel_log()
        code, _, err = self._run(
            ["--undo", path, "--platform", "memory", "--yes", "--no-log", "--lang", "en"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(MemoryAdapter.writes, [])
        self.assertIn("changed after the original write", err)

    def test_channel_undo_dry_run_shows_the_restore(self) -> None:
        MemoryAdapter.server = {("p1", "r1"): ["1.19.2"]}
        MemoryAdapter.channels = {("p1", "r1"): "release"}
        path = self._channel_log()
        code, out, _ = self._run(
            [
                "--undo",
                path,
                "--platform",
                "memory",
                "--dry-run",
                "--no-log",
                "--lang",
                "en",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(MemoryAdapter.writes, [])
        self.assertIn("restore to: beta", out)


if __name__ == "__main__":
    unittest.main()
