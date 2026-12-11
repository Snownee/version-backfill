"""真实 Modrinth 适配器走完整条命令行：扫描、预览、写入、读回、--json。

和 ``test_promote_flow`` 的区别：那边用内存假平台验证命令行编排，这里让真正的
Modrinth 适配器发（被拦下的）请求，覆盖“只发 version_type”这条最关键的契约。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import unittest
from unittest import mock

from version_backfill import i18n
from version_backfill.cli import main
from version_backfill.platforms import registry

PROJECT_JSON = {
    "id": "proj-1",
    "slug": "demo",
    "title": "Demo",
    "project_type": "mod",
    "downloads": 10,
    "updated": "2026-01-01T00:00:00Z",
}

VERSIONS = [
    {
        "id": "forge-old",
        "version_number": "0.1",
        "status": "listed",
        "version_type": "beta",
        "game_versions": ["1.19.2"],
        "loaders": ["forge"],
        "date_published": "2026-01-01T00:00:00Z",
    },
    {
        "id": "forge-new",
        "version_number": "0.2",
        "status": "listed",
        "version_type": "beta",
        "game_versions": ["1.19.2"],
        "loaders": ["forge"],
        "date_published": "2026-02-01T00:00:00Z",
    },
    {
        "id": "fabric-new",
        "version_number": "0.2",
        "status": "listed",
        "version_type": "beta",
        "game_versions": ["1.19.2"],
        "loaders": ["fabric"],
        "date_published": "2026-02-02T00:00:00Z",
    },
]


class PromoteThroughModrinthTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_language("en")
        self.addCleanup(i18n.set_language, "en")
        self.patches: list = []
        self.patch_env()

    def patch_env(self) -> None:
        patcher = mock.patch.dict(
            os.environ, {"MODRINTH_TOKEN": "test-token"}, clear=False
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fake_request(self, method: str, url: str, **kwargs):
        if url.endswith("/user"):
            return {"id": "u1", "username": "alice"}
        if url.endswith("/projects"):
            return [PROJECT_JSON]
        if "/project/proj-1/version" in url:
            return list(VERSIONS)
        if method == "PATCH":
            self.patches.append(kwargs.get("payload"))
            return {}
        if "/version/" in url:  # 单版本读回：模拟已经改成 release
            return {"version_type": "release", "game_versions": ["1.19.2"]}
        raise AssertionError(f"unexpected request: {method} {url}")

    def _run(self, argv) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json",
            side_effect=self._fake_request,
        ):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
                stderr
            ):
                try:
                    code = main(argv)
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) else 1
        return code, stdout.getvalue(), stderr.getvalue()

    def _argv(self, *extra) -> list[str]:
        return [
            "--platform",
            "modrinth",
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

    def test_dry_run_lists_the_two_streams_and_sends_nothing(self) -> None:
        code, out, err = self._run(self._argv("--dry-run"))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.patches, [])
        self.assertIn("forge", out)
        self.assertIn("fabric", out)
        self.assertIn("beta → release", out)

    def test_apply_patches_only_the_release_type(self) -> None:
        code, out, err = self._run(self._argv("--yes"))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.patches, [{"version_type": "release"}] * 2)
        self.assertIn("release type", out)

    def test_json_document_reports_the_scan(self) -> None:
        _, stdout, _ = self._run(self._argv("--dry-run", "--json"))
        document = json.loads(stdout)
        self.assertEqual(document["operation"], "version_type")
        scan = document["platforms"][0]["scan"]
        self.assertEqual(scan["1.19.2"]["forge"]["published"], 2)
        self.assertEqual(scan["1.19.2"]["forge"]["candidates"], 1)
        self.assertEqual(scan["1.19.2"]["fabric"]["candidates"], 1)
        self.assertEqual(
            sorted(
                (item["release_id"], item["result"])
                for item in document["platforms"][0]["releases"]
            ),
            [("fabric-new", "planned"), ("forge-new", "planned")],
        )

    def test_platform_registry_is_untouched(self) -> None:
        # 这条断言只是提醒：上面用的是真的 Modrinth 适配器，不是假的。
        self.assertIn("modrinth", registry.available())


if __name__ == "__main__":
    unittest.main()
