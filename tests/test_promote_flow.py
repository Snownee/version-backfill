"""改发布类型的端到端行为：范围校验、dry-run、写入只带 version_type、写前复查。"""

from __future__ import annotations

import contextlib
import io
import json
import unittest

from tests.fakes import MemoryAdapter

from version_backfill import i18n
from version_backfill.cli import main
from version_backfill.models import CHANNEL_FIELD, Candidate, Project, Release
from version_backfill.platforms import registry


def _project(project_id: str = "p1") -> Project:
    return Project(
        platform="memory",
        id=project_id,
        slug="demo",
        title="Demo",
        url="https://example.test/p1",
        kind="mod",
    )


def _candidate(
    release_id: str,
    *,
    channel: str = "beta",
    project_id: str = "p1",
    latest_for=(("1.19.2", "fabric"),),
) -> Candidate:
    project = _project(project_id)
    return Candidate(
        project=project,
        release=Release(
            platform="memory",
            project_id=project_id,
            id=release_id,
            label=f"1.0-{release_id}",
            status="listed",
            current=("1.19.2",),
            channel=channel,
        ),
        planned=("1.19.2",),
        payload={CHANNEL_FIELD: "release"},
        revert={CHANNEL_FIELD: channel},
        url="https://example.test/p1/r",
        field=CHANNEL_FIELD,
        latest_for=tuple(latest_for),
    )


def _tag_candidate(release_id: str, project_id: str = "p1") -> Candidate:
    return Candidate(
        project=_project(project_id),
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
        url="https://example.test/p1/r",
    )


class PromoteFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._snapshot = dict(registry._REGISTRY)
        registry.register(MemoryAdapter)
        self.addCleanup(self._restore)
        MemoryAdapter.reset()
        i18n.set_language("en")
        project = _candidate("r1").project
        MemoryAdapter.projects_data = [project]
        MemoryAdapter.channel_candidates_data = {"p1": [_candidate("r1")]}
        MemoryAdapter.server = {("p1", "r1"): ["1.19.2"]}
        MemoryAdapter.channels = {("p1", "r1"): "beta"}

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
            "--platform",
            "memory",
            "--source",
            "1.19.2",
            "--version-types",
            "beta",
            "--set-version-type",
            "release",
            "--lang",
            "en",
            "--no-log",
            *extra,
        ]

    def test_dry_run_sends_nothing(self) -> None:
        code, out, err = self._run(self._argv("--dry-run"))
        self.assertEqual(code, 0, err)
        self.assertEqual(MemoryAdapter.writes, [])
        self.assertIn("beta → release", out)
        self.assertIn("latest for 1.19.2 · fabric", out)

    def test_apply_writes_only_the_release_type(self) -> None:
        code, out, err = self._run(self._argv("--yes"))
        self.assertEqual(code, 0, err)
        self.assertEqual(
            MemoryAdapter.writes,
            [("p1", "r1", {CHANNEL_FIELD: "release"})],
        )
        self.assertEqual(MemoryAdapter.channels[("p1", "r1")], "release")
        # 游戏版本标签必须一位没变。
        self.assertEqual(MemoryAdapter.server[("p1", "r1")], ["1.19.2"])
        self.assertIn("release type", out)

    def test_preflight_skip_writes_nothing(self) -> None:
        MemoryAdapter.preflight_reasons = {"r1": "no_longer_latest"}
        code, out, err = self._run(self._argv("--yes"))
        self.assertEqual(code, 0, err)
        self.assertEqual(MemoryAdapter.writes, [])
        self.assertIn("skipped", out)
        self.assertIn("newer publish", out)

    def test_json_document_describes_the_channel_change(self) -> None:
        _, stdout, _ = self._run(self._argv("--dry-run", "--json"))
        document = json.loads(stdout)
        self.assertEqual(document["operation"], "version_type")
        self.assertEqual(document["channel"], "release")
        self.assertEqual(document["targets"], [])
        release = document["platforms"][0]["releases"][0]
        self.assertEqual(release["field"], "version_type")
        self.assertEqual(release["from"], ["beta"])
        self.assertEqual(release["to"], ["release"])
        self.assertEqual(
            release["latest_for"],
            [{"game_version": "1.19.2", "loader": "fabric"}],
        )
        self.assertEqual(release["result"], "planned")

    def test_limit_truncates(self) -> None:
        MemoryAdapter.channel_candidates_data = {
            "p1": [_candidate("r1"), _candidate("r2")]
        }
        MemoryAdapter.channels[("p1", "r2")] = "beta"
        MemoryAdapter.server[("p1", "r2")] = ["1.19.2"]
        code, _, err = self._run(self._argv("--dry-run", "--limit", "1"))
        self.assertEqual(code, 0, err)
        self.assertIn("--limit", err)

    def test_an_adapter_without_channel_support_is_reported(self) -> None:
        class LegacyAdapter(MemoryAdapter):
            key = "legacy"
            title = "Legacy"
            supports_channels = False

        registry.register(LegacyAdapter)
        code, _, err = self._run(
            [
                "--platform",
                "legacy",
                "--source",
                "1.19.2",
                "--version-types",
                "beta",
                "--set-version-type",
                "release",
                "--lang",
                "en",
                "--no-log",
                "--dry-run",
            ]
        )
        self.assertEqual(code, 1)
        self.assertIn("cannot change the release type", err)


class PromoteArgumentTests(unittest.TestCase):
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

    def _run(self, argv) -> tuple[int, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, stderr.getvalue()

    def _argv(self, *extra) -> list[str]:
        return [
            "--platform",
            "memory",
            "--source",
            "1.19.2",
            "--version-types",
            "beta",
            "--set-version-type",
            "release",
            "--lang",
            "en",
            "--no-log",
            "--dry-run",
            *extra,
        ]

    def test_target_is_rejected(self) -> None:
        code, err = self._run(self._argv("--target", "1.19.3"))
        self.assertEqual(code, 2)
        self.assertIn("--target does not apply", err)

    def test_source_is_required(self) -> None:
        code, err = self._run(
            [
                "--platform",
                "memory",
                "--version-types",
                "beta",
                "--set-version-type",
                "release",
                "--lang",
                "en",
                "--no-log",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("--source is required", err)

    def test_source_channels_are_required(self) -> None:
        code, err = self._run(
            [
                "--platform",
                "memory",
                "--source",
                "1.19.2",
                "--set-version-type",
                "release",
                "--lang",
                "en",
                "--no-log",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("--version-types is required", err)

    def test_only_upgrades_are_allowed(self) -> None:
        code, err = self._run(
            [
                "--platform",
                "memory",
                "--source",
                "1.19.2",
                "--version-types",
                "release",
                "--set-version-type",
                "beta",
                "--lang",
                "en",
                "--no-log",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("only upgrades are allowed", err)

    def test_min_age_requires_the_release_type_mode(self) -> None:
        # 补标签模式没有“最新发布”的概念，静默忽略等于让用户以为筛过了。
        code, err = self._run(
            [
                "--platform",
                "memory",
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--min-age",
                "2mo",
                "--lang",
                "en",
                "--no-log",
                "--dry-run",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("--min-age only applies", err)

    def test_unparsable_min_age_exits_2(self) -> None:
        code, err = self._run(self._argv("--min-age", "soon"))
        self.assertEqual(code, 2)
        self.assertIn("cannot parse", err)

    def test_undo_rejects_min_age(self) -> None:
        code, err = self._run(
            ["--undo", "whatever.jsonl", "--min-age", "2mo", "--lang", "en"]
        )
        self.assertEqual(code, 2)
        self.assertIn("--undo cannot be combined", err)

    def test_undo_rejects_the_action_flag(self) -> None:
        code, err = self._run(
            ["--undo", "whatever.jsonl", "--set-version-type", "release", "--lang", "en"]
        )
        self.assertEqual(code, 2)
        self.assertIn("--undo cannot be combined", err)


class TagModeIsUnchangedTests(unittest.TestCase):
    """加了这个模式之后，原来的补标签路径必须一字不差地照旧工作。"""

    def setUp(self) -> None:
        self._snapshot = dict(registry._REGISTRY)
        registry.register(MemoryAdapter)
        self.addCleanup(self._restore)
        MemoryAdapter.reset()
        i18n.set_language("en")
        project = _candidate("r1").project
        MemoryAdapter.projects_data = [project]
        MemoryAdapter.candidates_data = {"p1": [_tag_candidate("r1")]}
        MemoryAdapter.server = {("p1", "r1"): ["1.21.3"]}

    def _restore(self) -> None:
        registry._REGISTRY.clear()
        registry._REGISTRY.update(self._snapshot)
        i18n.set_language("en")

    def test_tag_backfill_still_writes_game_versions(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(
                [
                    "--platform",
                    "memory",
                    "--target",
                    "1.21.4",
                    "--source",
                    "1.21.3",
                    "--lang",
                    "en",
                    "--no-log",
                    "--yes",
                ]
            )
        self.assertEqual(code, 0, stderr.getvalue())
        # 分派没错：走的是 write_versions，不是 write_channel。
        self.assertEqual(
            MemoryAdapter.writes,
            [("p1", "r1", {"game_versions": ["1.21.3", "1.21.4"]})],
        )


if __name__ == "__main__":
    unittest.main()
