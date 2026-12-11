"""平台并行：每个平台在自己的线程里跑，结果与顺序仍然可预期。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests.fakes import MemoryAdapter

from version_backfill import i18n
from version_backfill.cli import _per_platform, main
from version_backfill.models import Candidate, Project, Release
from version_backfill.platforms import registry


class PerPlatformTests(unittest.TestCase):
    def test_tasks_run_at_the_same_time(self) -> None:
        # 顺序执行时两边都会等满超时：这条断言就是“确实并行”的证据。
        barrier = threading.Barrier(2, timeout=1)

        def wait_for_the_other_side():
            barrier.wait()
            return "done"

        results = _per_platform([wait_for_the_other_side, wait_for_the_other_side])
        self.assertEqual(results, [("done", None), ("done", None)])

    def test_results_keep_the_input_order(self) -> None:
        def slow():
            time.sleep(0.05)
            return "slow"

        def fast():
            return "fast"

        self.assertEqual(
            _per_platform([slow, fast]), [("slow", None), ("fast", None)]
        )

    def test_a_single_task_stays_on_the_calling_thread(self) -> None:
        # 单平台不引入线程：行为与并行之前逐字一致。
        seen: list[str] = []
        _per_platform([lambda: seen.append(threading.current_thread().name)])
        self.assertEqual(seen, [threading.current_thread().name])

    def test_an_error_is_returned_instead_of_raised(self) -> None:
        def boom():
            raise RuntimeError("nope")

        value, error = _per_platform([boom])[0]
        self.assertIsNone(value)
        self.assertIsInstance(error, RuntimeError)


class SecondPlatform(MemoryAdapter):
    key = "memory2"
    title = "Memory Two"


def _project(key: str) -> Project:
    return Project(
        platform=key,
        id=f"{key}-p1",
        slug="demo",
        title=f"Demo ({key})",
        url=f"https://example.test/{key}",
        kind="mod",
    )


def _candidate(project: Project) -> Candidate:
    return Candidate(
        project=project,
        release=Release(
            platform=project.platform,
            project_id=project.id,
            id="r1",
            label="1.0",
            status="listed",
            current=("1.21.3",),
        ),
        planned=("1.21.3", "1.21.4"),
        payload={"game_versions": ["1.21.3", "1.21.4"]},
        revert={"game_versions": ["1.21.3"]},
        url="https://example.test/r1",
    )


class TwoPlatformsTests(unittest.TestCase):
    """整条链路跑两台假平台：扫描、预览、写入都在各自线程里，结果一份不少。"""

    def setUp(self) -> None:
        self._snapshot = dict(registry._REGISTRY)
        registry._REGISTRY.clear()
        registry.register(MemoryAdapter)
        registry.register(SecondPlatform)
        self.addCleanup(self._restore)
        i18n.set_language("en")
        self.addCleanup(i18n.set_language, "en")
        for adapter in (MemoryAdapter, SecondPlatform):
            adapter.reset()
            project = _project(adapter.key)
            adapter.projects_data = [project]
            adapter.candidates_data = {project.id: [_candidate(project)]}
            adapter.server = {(project.id, "r1"): ["1.21.3"]}

    def _restore(self) -> None:
        registry._REGISTRY.clear()
        registry._REGISTRY.update(self._snapshot)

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
            "--lang",
            "en",
            "--no-log",
            *extra,
        ]

    def test_every_platform_is_scanned_and_written(self) -> None:
        code, _, stderr = self._run(self._argv("--yes"))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(
            MemoryAdapter.writes, [("memory-p1", "r1", {"game_versions": ["1.21.3", "1.21.4"]})]
        )
        self.assertEqual(
            SecondPlatform.writes,
            [("memory2-p1", "r1", {"game_versions": ["1.21.3", "1.21.4"]})],
        )

    def test_json_lists_both_platforms(self) -> None:
        code, stdout, _ = self._run(self._argv("--dry-run", "--json"))
        self.assertEqual(code, 0)
        document = json.loads(stdout)
        self.assertEqual(
            [platform["key"] for platform in document["platforms"]],
            ["memory", "memory2"],
        )
        self.assertEqual(
            sorted(item["project"] for platform in document["platforms"] for item in platform["releases"]),
            ["Demo (memory)", "Demo (memory2)"],
        )

    def test_scan_progress_names_the_project_being_read(self) -> None:
        updates: list[tuple[str, str]] = []

        class Board:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def update(self, key: str, text: str) -> None:
                updates.append((key, text))

            def write(self, text: str) -> None:
                pass

            def close(self) -> None:
                updates.append(("closed", ""))

        with mock.patch("version_backfill.cli.ProgressBoard", Board):
            code, _, stderr = self._run(self._argv("--dry-run"))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(
            sorted({key for key, _ in updates if key != "closed"}),
            ["memory", "memory2"],
        )
        self.assertIn(("closed", ""), updates)
        # 每台平台各有一个项目：进度行里点名当前项目，并停在 1/1。
        named = [text for _, text in updates if "1/1" in text]
        self.assertEqual(len(named), 2)
        self.assertTrue(any("Demo (memory)" in text for text in named))
        self.assertTrue(any("Demo (memory2)" in text for text in named))

    def test_write_progress_names_the_release_being_written(self) -> None:
        updates: list[tuple[str, str]] = []
        blocks: list[str] = []

        class Board:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def update(self, key: str, text: str) -> None:
                updates.append((key, text))

            def write(self, text: str) -> None:
                blocks.append(text)

            def close(self) -> None:
                pass

        with mock.patch("version_backfill.cli.ProgressBoard", Board):
            code, _, stderr = self._run(self._argv("--yes"))
        self.assertEqual(code, 0, stderr)
        written = " ".join(text for _, text in updates)
        self.assertIn("Demo (memory)", written)
        self.assertIn("1.0", written)
        # 结果块也是经这块板写出去的，项目名和版本名都在里面。
        self.assertTrue(any("→ [Memory]" in text and "1.0" in text for text in blocks))

    def test_undo_restores_every_platform(self) -> None:
        # 先真正写两台，再用那次日志 --undo：两条还原各自在自己的线程里跑完。
        log = os.path.join(tempfile.mkdtemp(), "run.jsonl")
        code, _, stderr = self._run(
            [
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--lang",
                "en",
                "--log-file",
                log,
                "--yes",
            ]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(
            MemoryAdapter.server[("memory-p1", "r1")], ["1.21.3", "1.21.4"]
        )
        self.assertEqual(
            SecondPlatform.server[("memory2-p1", "r1")], ["1.21.3", "1.21.4"]
        )

        code, _, stderr = self._run(
            ["--undo", log, "--yes", "--lang", "en", "--no-log"]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(MemoryAdapter.server[("memory-p1", "r1")], ["1.21.3"])
        self.assertEqual(SecondPlatform.server[("memory2-p1", "r1")], ["1.21.3"])

    def test_one_platform_failing_does_not_take_the_other_down(self) -> None:
        class Broken(SecondPlatform):
            key = "memory3"
            title = "Memory Three"

            def projects(self):  # type: ignore[override]
                raise RuntimeError("boom")

        registry.register(Broken)
        code, _, stderr = self._run(self._argv("--yes"))
        self.assertEqual(code, 0, stderr)
        self.assertIn("boom", stderr)
        # 另外两台照常写完。
        self.assertEqual(len(MemoryAdapter.writes), 1)
        self.assertEqual(len(SecondPlatform.writes), 1)


if __name__ == "__main__":
    unittest.main()
