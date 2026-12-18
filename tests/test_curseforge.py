"""CurseForge 适配器：候选、environment 策略、写入、读回校验。

全部走假数据，不触碰网络。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from unittest import mock

from tests.helpers import make_args, make_query

from version_backfill import i18n
from version_backfill.browser import BrowserSession, BrowserSessionError
from version_backfill.http import ApiError
from version_backfill.models import Candidate, Project, Release
from version_backfill.platforms.base import PlatformError, UsageError
from version_backfill.platforms.curseforge import (
    ENVIRONMENT_TYPE_ID,
    CurseForgePlatform,
)

PROJECT = Project(
    platform="curseforge",
    id="4242",
    slug="demo",
    title="Demo",
    url="https://www.curseforge.com/minecraft/mc-mods/demo",
    kind="mc-mods",
)

VERSIONS = [
    {"id": 100, "name": "1.21.3", "gameVersionTypeID": 1},
    {"id": 101, "name": "1.21.3", "gameVersionTypeID": 2},
    {"id": 200, "name": "1.21.4", "gameVersionTypeID": 1},
    {"id": 201, "name": "1.21.4", "gameVersionTypeID": 2},
    {"id": 300, "name": "Client", "gameVersionTypeID": ENVIRONMENT_TYPE_ID},
    {"id": 301, "name": "Server", "gameVersionTypeID": ENVIRONMENT_TYPE_ID},
]

ROW = {
    "id": 5001,
    "displayName": "demo-1.0.jar",
    "status": 4,
    "releaseType": 1,
    "gameVersions": [{"ID": 100, "Label": "1.21.3", "gameVersionTypeID": 1}],
}


def _adapter(**overrides) -> CurseForgePlatform:
    # 令牌只从环境变量读；测试里显式给一份，避免受开发机上的真实令牌影响。
    with mock.patch.dict(
        os.environ,
        {"CURSE_TOKEN": "test-curseforge-token", "CURSE_COOKIE": "", "CURSE_USER_AGENT": ""},
        clear=False,
    ):
        adapter = CurseForgePlatform(make_args(**overrides))
    adapter.by_id = {item["id"]: item for item in VERSIONS}
    for item in VERSIONS:
        adapter.by_name.setdefault(item["name"], []).append(item)
    adapter.targets = ["1.21.4"]
    adapter.verify_delay = 0.0  # 别为了重试等 5 × 1.5 秒
    adapter._env_cache[PROJECT.slug] = ["Client", "Server"]
    return adapter


class ValidateArgsTests(unittest.TestCase):
    def test_statuses_must_be_numeric(self) -> None:
        with self.assertRaises(UsageError):
            CurseForgePlatform.validate_args(make_args(curseforge_statuses="approved"))

    def test_statuses_cannot_be_empty(self) -> None:
        with self.assertRaises(UsageError):
            CurseForgePlatform.validate_args(make_args(curseforge_statuses=" , "))

    def test_default_is_accepted(self) -> None:
        CurseForgePlatform.validate_args(make_args())

    def test_environment_is_accepted_in_promote_mode(self) -> None:
        # 显式指定 environment 现在有意义：给没有 environment 的老文件补上（见
        # CurseForgePlatform._added_environment）。默认的 auto/preserve 仍然一个都不补。
        CurseForgePlatform.validate_args(
            make_args(set_version_type="release", curseforge_environment="both")
        )

    def test_auto_environment_is_accepted_in_promote_mode(self) -> None:
        CurseForgePlatform.validate_args(make_args(set_version_type="release"))

    def test_unreadable_token_file_is_a_usage_error(self) -> None:
        with self.assertRaises(UsageError) as caught:
            CurseForgePlatform.validate_args(
                make_args(curseforge_token_file=os.path.join("nope", "token.txt"))
            )
        self.assertIn("token.txt", str(caught.exception))

    def test_unreadable_cookie_file_is_a_usage_error(self) -> None:
        with self.assertRaises(UsageError) as caught:
            CurseForgePlatform.validate_args(
                make_args(curseforge_cookie_file=os.path.join("nope", "cookie.txt"))
            )
        self.assertIn("cookie.txt", str(caught.exception))


class PrepareTests(unittest.TestCase):
    def test_missing_token_is_reported(self) -> None:
        with mock.patch.dict(os.environ, {"CURSE_TOKEN": ""}, clear=False):
            adapter = CurseForgePlatform(make_args())
            with self.assertRaises(PlatformError):
                adapter.prepare()

    def test_rejected_token_is_reported(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            side_effect=ApiError(403, "nope"),
        ):
            with self.assertRaises(PlatformError):
                adapter.prepare()

    def test_cloudflare_challenge_is_not_reported_as_a_token_problem(self) -> None:
        i18n.set_language("en")
        self.addCleanup(i18n.set_language, "en")
        adapter = _adapter()
        challenge = ApiError(
            403, "<title>Just a moment...</title>", challenge=True
        )
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            side_effect=challenge,
        ):
            with self.assertRaises(PlatformError) as caught:
                adapter.prepare()
        message = str(caught.exception)
        self.assertIn("Cloudflare", message)
        self.assertNotIn("CURSE_TOKEN", message)

    def test_cloudflare_challenge_on_the_version_catalog_is_reported(self) -> None:
        i18n.set_language("en")
        self.addCleanup(i18n.set_language, "en")
        adapter = _adapter()
        challenge = ApiError(
            403, "<title>Just a moment...</title>", challenge=True
        )
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            side_effect=[[], challenge],
        ):
            with self.assertRaises(PlatformError) as caught:
                adapter.prepare()
        self.assertIn("Cloudflare", str(caught.exception))

    def test_account_description_is_a_token_fingerprint(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            side_effect=[[], []],
        ):
            label = adapter.prepare()
        self.assertIn(adapter.token_fingerprint(), label)
        # 指纹必须是单向的：不能从里面反推出令牌本身。
        self.assertNotIn(adapter.token, label)
        self.assertEqual(len(adapter.token_fingerprint()), 8)

    def test_fingerprints_differ_per_token(self) -> None:
        first = _adapter()
        with mock.patch.dict(os.environ, {"CURSE_TOKEN": "another-token"}, clear=False):
            second = CurseForgePlatform(make_args())
        self.assertNotEqual(first.token_fingerprint(), second.token_fingerprint())

    def test_token_file_wins_over_the_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "token.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("from-file\n")
            with mock.patch.dict(os.environ, {"CURSE_TOKEN": "from-env"}, clear=False):
                adapter = CurseForgePlatform(make_args(curseforge_token_file=path))
        self.assertEqual(adapter.token, "from-file")


class CookieSessionTests(unittest.TestCase):
    def test_cookie_and_user_agent_are_sent_on_requests(self) -> None:
        adapter = _adapter(
            curseforge_cookie_file=None, curseforge_user_agent="Browser/1.0"
        )
        adapter.cookie = "cf_clearance=abc; __cf_bm=def"
        headers = adapter._headers()
        self.assertEqual(headers["Cookie"], "cf_clearance=abc; __cf_bm=def")
        self.assertEqual(headers["User-Agent"], "Browser/1.0")
        self.assertEqual(headers["X-Api-Token"], "test-curseforge-token")

    def test_cookie_file_is_read_and_the_cookie_prefix_is_stripped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cookie.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("Cookie: cf_clearance=from-file\n")
            adapter = _adapter(curseforge_cookie_file=path)
        self.assertEqual(adapter.cookie, "cf_clearance=from-file")

    def test_cookie_environment_variables_are_used_as_fallback(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "CURSE_TOKEN": "test-curseforge-token",
                "CURSE_COOKIE": "cf_clearance=from-env",
                "CURSE_USER_AGENT": "EnvBrowser/1.0",
            },
            clear=False,
        ):
            adapter = CurseForgePlatform(make_args())
        self.assertEqual(adapter.cookie, "cf_clearance=from-env")
        self.assertEqual(adapter.user_agent, "EnvBrowser/1.0")

    def test_cookie_file_wins_over_the_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cookie.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("cf_clearance=from-file\n")
            with mock.patch.dict(
                os.environ,
                {
                    "CURSE_TOKEN": "test-curseforge-token",
                    "CURSE_COOKIE": "cf_clearance=from-env",
                },
                clear=False,
            ):
                adapter = CurseForgePlatform(make_args(curseforge_cookie_file=path))
        self.assertEqual(adapter.cookie, "cf_clearance=from-file")


class BrowserSessionTests(unittest.TestCase):
    def test_browser_flag_acquires_and_uses_a_session(self) -> None:
        adapter = _adapter(curseforge_browser=True)
        session = BrowserSession(cookie="cf_clearance=abc", user_agent="Browser/1.0")
        with mock.patch(
            "version_backfill.platforms.curseforge.open_challenge_session",
            return_value=session,
        ) as opened, mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            side_effect=[[], []],
        ), mock.patch("builtins.print"):
            adapter.prepare()
        opened.assert_called_once()
        self.assertTrue(opened.call_args.args[0].endswith("/api/game/versions"))
        self.assertEqual(adapter.cookie, "cf_clearance=abc")
        self.assertEqual(adapter.user_agent, "Browser/1.0")

    def test_browser_session_failure_becomes_a_platform_error(self) -> None:
        i18n.set_language("en")
        self.addCleanup(i18n.set_language, "en")
        adapter = _adapter(curseforge_browser=True)
        with mock.patch(
            "version_backfill.platforms.curseforge.open_challenge_session",
            side_effect=BrowserSessionError("boom"),
        ), mock.patch("builtins.print"):
            with self.assertRaises(PlatformError) as caught:
                adapter.prepare()
        self.assertIn("browser session", str(caught.exception))
        self.assertIn("boom", str(caught.exception))

    def test_session_probe_does_not_retry_the_challenge(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            side_effect=ApiError(403, "Just a moment...", challenge=True),
        ) as probed:
            self.assertFalse(
                adapter._session_works("cf_clearance=abc", "Browser/1.0")
            )
        self.assertEqual(probed.call_args.kwargs["challenge_retries"], 0)


class ProjectsTests(unittest.TestCase):
    def _page(self, **overrides):
        project = {
            "id": 4242,
            "name": "Demo",
            "slug": "demo",
            "classSlug": "mc-mods",
            "gameId": 432,
            "role": "owner",
            "totalDownloads": 10245716,
            "lastUpdated": "2026-08-29T08:24:58.747Z",
        }
        project.update(overrides)
        return [project]

    def test_metrics_come_from_the_backend_row(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            return_value=self._page(),
        ):
            projects = adapter.projects()
        self.assertEqual(projects[0].downloads, 10245716)
        self.assertEqual(
            projects[0].updated,
            datetime(2026, 8, 29, 8, 24, 58, 747000, tzinfo=timezone.utc),
        )

    def test_missing_metrics_stay_none(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            return_value=self._page(totalDownloads=None, lastUpdated=None),
        ):
            projects = adapter.projects()
        self.assertIsNone(projects[0].downloads)
        self.assertIsNone(projects[0].updated)


class CandidatesTests(unittest.TestCase):
    def _candidates(self, adapter, query=None):
        with mock.patch.object(adapter, "_project_files", return_value=[dict(ROW)]):
            return adapter.candidates(PROJECT, query or make_query())

    def test_builds_planned_ids_and_names(self) -> None:
        adapter = _adapter()
        found = self._candidates(adapter)
        self.assertEqual(len(found), 1)
        candidate = found[0]

        # 保留原有 1.21.3，加上目标 1.21.4（同类型），再补 Client/Server。
        self.assertEqual(dict(candidate.payload), {"fileID": 5001, "gameVersions": [100, 200, 300, 301]})
        self.assertEqual(candidate.planned, ("1.21.3", "1.21.4", "Client", "Server"))
        self.assertEqual(candidate.note, "environment: Client+Server")
        self.assertIn("/files/5001", candidate.url)

    def test_target_uses_the_source_game_version_type(self) -> None:
        adapter = _adapter()
        with mock.patch.object(adapter, "_project_files", return_value=[dict(ROW)]):
            found = adapter.candidates(PROJECT, make_query())
        self.assertIn(200, dict(found[0].payload)["gameVersions"])
        self.assertNotIn(201, dict(found[0].payload)["gameVersions"])

    def test_existing_environment_is_not_reported_as_an_addition(self) -> None:
        adapter = _adapter()
        row = dict(
            ROW,
            gameVersions=[
                {"ID": 100, "Label": "1.21.3", "gameVersionTypeID": 1},
                {"ID": 300, "Label": "Client", "gameVersionTypeID": ENVIRONMENT_TYPE_ID},
                {"ID": 301, "Label": "Server", "gameVersionTypeID": ENVIRONMENT_TYPE_ID},
            ],
        )
        with mock.patch.object(adapter, "_project_files", return_value=[row]):
            found = adapter.candidates(PROJECT, make_query())
        candidate = found[0]
        self.assertEqual(
            dict(candidate.payload),
            {"fileID": 5001, "gameVersions": [100, 300, 301, 200]},
        )
        self.assertEqual(candidate.note, "")

    def test_datapack_does_not_get_an_environment_in_auto_mode(self) -> None:
        adapter = _adapter()
        project = replace(PROJECT, kind="data-packs", slug="demo-datapack")
        with mock.patch.object(adapter, "_project_files", return_value=[dict(ROW)]):
            found = adapter.candidates(project, make_query())
        candidate = found[0]
        self.assertEqual(
            dict(candidate.payload), {"fileID": 5001, "gameVersions": [100, 200]}
        )
        self.assertEqual(candidate.note, "")

    def test_records_the_restore_payload(self) -> None:
        adapter = _adapter()
        with mock.patch.object(adapter, "_project_files", return_value=[dict(ROW)]):
            found = adapter.candidates(PROJECT, make_query())
        # 还原是“写入前那组 ID”，必须精确到 ID 而不是名字。
        self.assertEqual(dict(found[0].revert), {"fileID": 5001, "gameVersions": [100]})

    def test_skips_rows_without_source_version(self) -> None:
        adapter = _adapter()
        row = dict(ROW, gameVersions=[{"ID": 200, "Label": "1.21.4", "gameVersionTypeID": 1}])
        with mock.patch.object(adapter, "_project_files", return_value=[row]):
            self.assertEqual(adapter.candidates(PROJECT, make_query()), [])

    def test_skips_when_target_already_present(self) -> None:
        adapter = _adapter()
        row = dict(
            ROW,
            gameVersions=[
                {"ID": 100, "Label": "1.21.3", "gameVersionTypeID": 1},
                {"ID": 200, "Label": "1.21.4", "gameVersionTypeID": 1},
                {"ID": 300, "Label": "Client", "gameVersionTypeID": ENVIRONMENT_TYPE_ID},
            ],
        )
        with mock.patch.object(adapter, "_project_files", return_value=[row]):
            self.assertEqual(adapter.candidates(PROJECT, make_query()), [])

    def test_filters_release_types(self) -> None:
        adapter = _adapter()
        beta = dict(ROW, id=5002, releaseType=2)
        with mock.patch.object(adapter, "_project_files", return_value=[ROW, beta]):
            everything = adapter.candidates(PROJECT, make_query())
        with mock.patch.object(adapter, "_project_files", return_value=[ROW, beta]):
            release_only = adapter.candidates(
                PROJECT, make_query(version_types=frozenset({"release"}))
            )
        self.assertEqual(len(everything), 2)
        self.assertEqual([item.release.id for item in release_only], ["5001"])

    def test_no_source_versions_means_no_candidates(self) -> None:
        adapter = _adapter()
        self.assertEqual(adapter.candidates(PROJECT, make_query(sources=frozenset({"9.9"}))), [])


class EnvironmentPolicyTests(unittest.TestCase):
    def test_preserve_keeps_existing(self) -> None:
        adapter = _adapter(curseforge_environment="preserve")
        entries = [{"ID": 300, "Label": "Client", "gameVersionTypeID": ENVIRONMENT_TYPE_ID}]
        ids, names = adapter._environment_ids(PROJECT, entries)
        self.assertEqual(ids, [300])
        self.assertEqual(names, ["Client"])

    def test_auto_keeps_existing(self) -> None:
        adapter = _adapter()
        entries = [{"ID": 301, "Label": "Server", "gameVersionTypeID": ENVIRONMENT_TYPE_ID}]
        ids, names = adapter._environment_ids(PROJECT, entries)
        self.assertEqual(ids, [301])
        self.assertEqual(names, ["Server"])

    def test_auto_infers_when_missing(self) -> None:
        adapter = _adapter()
        ids, names = adapter._environment_ids(PROJECT, [])
        self.assertEqual(ids, [300, 301])
        self.assertEqual(names, ["Client", "Server"])

    def test_explicit_client_and_both(self) -> None:
        self.assertEqual(
            _adapter(curseforge_environment="client")._environment_ids(PROJECT, [])[0], [300]
        )
        self.assertEqual(
            _adapter(curseforge_environment="both")._environment_ids(PROJECT, [])[0],
            [300, 301],
        )

    def test_unknown_environment_raises(self) -> None:
        adapter = _adapter()
        with self.assertRaises(PlatformError):
            adapter._environment_id("Nobody")


class InferEnvironmentTests(unittest.TestCase):
    def _infer(self, project_payload):
        adapter = _adapter()
        adapter._env_cache.clear()
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json", return_value=project_payload
        ):
            return adapter._infer_environment("demo")

    def test_server_only(self) -> None:
        self.assertEqual(self._infer({"environment": ["server_only"]}), ["Server"])

    def test_client_only(self) -> None:
        self.assertEqual(self._infer({"environment": ["client_only"]}), ["Client"])

    def test_both(self) -> None:
        self.assertEqual(self._infer({"environment": ["client_and_server"]}), ["Client", "Server"])

    def test_unknown_falls_back_to_both(self) -> None:
        self.assertEqual(self._infer({}), ["Client", "Server"])

    def test_api_error_falls_back_to_both(self) -> None:
        adapter = _adapter()
        adapter._env_cache.clear()
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            side_effect=ApiError(404, "missing"),
        ):
            self.assertEqual(adapter._infer_environment("demo"), ["Client", "Server"])

    def test_strips_loader_suffix(self) -> None:
        adapter = _adapter()
        adapter._env_cache.clear()
        seen = []

        def fake_request(_method, url, **_kwargs):
            seen.append(url)
            if url.endswith("/demo-fabric"):
                raise ApiError(404, "missing")
            return {"environment": ["client_only"]}

        with mock.patch("version_backfill.platforms.curseforge.request_json", fake_request):
            self.assertEqual(adapter._infer_environment("demo-fabric"), ["Client"])
        self.assertTrue(any(url.endswith("/demo") for url in seen))


class PickTargetIdTests(unittest.TestCase):
    def test_matches_game_version_type(self) -> None:
        adapter = _adapter()
        entries = [{"ID": 100, "Label": "1.21.3", "gameVersionTypeID": 1}]
        self.assertEqual(adapter._pick_target_id("1.21.4", entries, frozenset({"1.21.3"})), 200)

    def test_missing_version_raises(self) -> None:
        adapter = _adapter()
        with self.assertRaises(PlatformError):
            adapter._pick_target_id("9.9", [], frozenset({"1.21.3"}))


class ProjectFilesTests(unittest.TestCase):
    def test_paginates_and_deduplicates(self) -> None:
        adapter = _adapter()
        first_page = [dict(ROW, id=index) for index in range(50)]
        second_page = [dict(ROW, id=999)]
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            side_effect=[first_page, second_page],
        ) as patched:
            with mock.patch("version_backfill.platforms.curseforge.time") as fake_time:
                rows = adapter._project_files(4242, {})
        fake_time.sleep.assert_called()
        self.assertEqual(patched.call_count, 2)
        self.assertEqual(len(rows), 51)

    def test_stops_on_short_page(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            return_value=[dict(ROW), dict(ROW)]  # 同一个 id，应被去重
        ) as patched:
            rows = adapter._project_files(4242, {"gameVersions": [100]})
        self.assertEqual(patched.call_count, 1)
        self.assertEqual(len(rows), 1)


def _candidate(**overrides) -> Candidate:
    values = dict(
        project=PROJECT,
        release=Release(
            platform="curseforge",
            project_id=PROJECT.id,
            id="5001",
            label="demo-1.0.jar",
            status="Approved",
            current=("1.21.3",),
        ),
        planned=("1.21.3", "1.21.4", "Client", "Server"),
        payload={"fileID": 5001, "gameVersions": [100, 200, 300, 301]},
    )
    values.update(overrides)
    return Candidate(**values)


class VerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def _verify(self, labels):
        row = dict(ROW, gameVersions=[{"ID": i, "Label": label} for i, label in enumerate(labels, 1)])
        with mock.patch.object(self.adapter, "_project_files", return_value=[row]):
            with mock.patch("version_backfill.platforms.curseforge.time"):
                return self.adapter.verify(_candidate())

    def test_true_when_everything_planned_is_present(self) -> None:
        self.assertTrue(self._verify(["1.21.3", "1.21.4", "Client", "Server"]))

    def test_false_when_target_missing(self) -> None:
        self.assertFalse(self._verify(["1.21.3", "Client", "Server"]))

    def test_false_when_a_previous_version_was_dropped(self) -> None:
        # gameVersions 是全量替换：目标写进去了但旧标签丢了，必须判失败。
        self.assertFalse(self._verify(["1.21.4", "Client", "Server"]))

    def test_false_when_file_is_not_returned(self) -> None:
        with mock.patch.object(self.adapter, "_project_files", return_value=[]):
            with mock.patch("version_backfill.platforms.curseforge.time"):
                self.assertFalse(self.adapter.verify(_candidate()))

    def test_read_back_error_propagates(self) -> None:
        # 读回请求本身失败是“不知道结果”，不是“校验不通过”，交给上层区分处理。
        with mock.patch.object(
            self.adapter, "_project_files", side_effect=ApiError(500, "boom")
        ):
            with self.assertRaises(ApiError):
                self.adapter.verify(_candidate())


class RestorePayloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def test_logged_revert_is_used_verbatim(self) -> None:
        event = {
            "current": ["1.21.3"],
            "revert": {"fileID": 5001, "gameVersions": [100]},
            "release_id": "5001",
        }
        self.assertEqual(
            dict(self.adapter.restore_payload(event)),
            {"fileID": 5001, "gameVersions": [100]},
        )

    def test_old_log_reconstructs_ids_by_name_and_type(self) -> None:
        # 没有 revert 的旧日志：1.21.3 有 type 1 / 2 两个 ID，应挑与当时写入同类型的。
        event = {
            "current": ["1.21.3", "Client"],
            "payload": {"fileID": 5001, "gameVersions": [100, 300]},
            "release_id": "5001",
        }
        self.assertEqual(
            dict(self.adapter.restore_payload(event)),
            {"fileID": 5001, "gameVersions": [100, 300]},
        )

    def test_old_log_falls_back_to_any_type(self) -> None:
        event = {
            "current": ["1.21.4"],
            "payload": {"fileID": 5001, "gameVersions": [999]},  # 未知类型
            "release_id": "5001",
        }
        self.assertEqual(
            dict(self.adapter.restore_payload(event))["gameVersions"], [200]
        )

    def test_old_log_with_unknown_version_raises(self) -> None:
        event = {"current": ["9.9"], "payload": {}, "release_id": "5001"}
        with self.assertRaises(PlatformError):
            self.adapter.restore_payload(event)


class ReadVersionsTests(unittest.TestCase):
    def test_locates_the_file_and_returns_labels(self) -> None:
        adapter = _adapter()
        with mock.patch.object(
            adapter, "_project_files", return_value=[dict(ROW)]
        ) as patched:
            labels = adapter.read_versions("4242", "5001", (100, 200))
        self.assertEqual(labels, frozenset({"1.21.3"}))
        self.assertEqual(patched.call_args.args[1], {"gameVersions": [100, 200]})

    def test_without_hints_the_filter_is_empty(self) -> None:
        adapter = _adapter()
        with mock.patch.object(
            adapter, "_project_files", return_value=[dict(ROW)]
        ) as patched:
            adapter.read_versions("4242", "5001")
        self.assertEqual(patched.call_args.args[1], {})

    def test_unknown_file_is_none(self) -> None:
        adapter = _adapter()
        with mock.patch.object(adapter, "_project_files", return_value=[]):
            self.assertIsNone(adapter.read_versions("4242", "5001"))


class ApplyTests(unittest.TestCase):
    def test_posts_metadata_through_multipart(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.curseforge.post_multipart", return_value={}
        ) as patched:
            adapter.apply(_candidate())
        url, field, value = patched.call_args.args
        self.assertTrue(url.endswith("/api/projects/4242/update-file"))
        self.assertEqual(field, "metadata")
        self.assertEqual(value, {"fileID": 5001, "gameVersions": [100, 200, 300, 301]})

    def test_update_file_uses_the_configured_session_headers(self) -> None:
        adapter = _adapter(curseforge_user_agent="Browser/1.0")
        adapter.cookie = "cf_clearance=abc"
        with mock.patch(
            "version_backfill.platforms.curseforge.post_multipart", return_value={}
        ) as patched:
            adapter.apply(_candidate())
        headers = patched.call_args.kwargs["headers"]
        self.assertEqual(headers["Cookie"], "cf_clearance=abc")
        self.assertEqual(headers["User-Agent"], "Browser/1.0")

    def test_missing_environment_error_is_translated(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.curseforge.post_multipart",
            side_effect=ApiError(400, '{"error":1021}'),
        ):
            with self.assertRaises(PlatformError) as caught:
                adapter.apply(_candidate())
        self.assertIn("environment", str(caught.exception))

    def test_missing_environment_on_a_promotion_says_tags_would_change(self) -> None:
        # 改发布类型承诺不动标签，所以这里不能替用户补 environment，只能讲清楚冲突。
        i18n.set_language("en")
        self.addCleanup(i18n.set_language, "en")
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.curseforge.post_multipart",
            side_effect=ApiError(400, '{"error":1021}'),
        ):
            with self.assertRaises(PlatformError) as caught:
                adapter.write_channel("4242", "12", "release", (10, 20))
        self.assertIn("environment", str(caught.exception))
        self.assertIn("tags", str(caught.exception))

    def test_unknown_channel_is_rejected_before_the_request(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.curseforge.post_multipart"
        ) as patched:
            with self.assertRaises(PlatformError):
                adapter.write_channel("4242", "12", "stable", (10, 20))
        patched.assert_not_called()

    def test_other_errors_propagate(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.curseforge.post_multipart",
            side_effect=ApiError(500, "boom"),
        ):
            with self.assertRaises(ApiError):
                adapter.apply(_candidate())


CHANNEL_ROWS = [
    {
        "id": 11,
        "displayName": "0.1 Forge",
        "status": 4,
        "releaseType": 2,
        "dateCreated": "2026-01-01T00:00:00Z",
        "gameVersions": [
            {"ID": 10, "Label": "1.19.2"},
            {"ID": 20, "Label": "Forge"},
        ],
    },
    {
        "id": 12,
        "displayName": "0.2 Forge",
        "status": 4,
        "releaseType": 2,
        "dateCreated": "2026-02-01T00:00:00Z",
        "gameVersions": [
            {"ID": 10, "Label": "1.19.2"},
            {"ID": 20, "Label": "Forge"},
        ],
    },
    {
        "id": 13,
        "displayName": "0.2 Fabric",
        "status": 4,
        "releaseType": 2,
        "dateCreated": "2026-02-02T00:00:00Z",
        "gameVersions": [
            {"ID": 10, "Label": "1.19.2"},
            {"ID": 21, "Label": "Fabric"},
        ],
    },
]


def _channel_query():
    return make_query(
        sources=frozenset({"1.19.2"}),
        version_types=frozenset({"beta"}),
        target_channel="release",
    )


class ChannelCandidatesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def _found(self, rows=None):
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            return_value=list(rows or CHANNEL_ROWS),
        ):
            return self.adapter.channel_candidates(PROJECT, _channel_query())

    def test_newest_per_loader(self) -> None:
        found, scan = self._found()
        self.assertEqual(sorted(item.release.id for item in found), ["12", "13"])
        self.assertEqual(scan.streams["1.19.2"]["forge"]["published"], 2)

    def test_payload_and_snapshot_come_from_the_same_row(self) -> None:
        found, _ = self._found()
        candidate = next(item for item in found if item.release.id == "12")
        self.assertEqual(dict(candidate.payload), {"version_type": "release"})
        # 整表回写要原样带回标签 ID（含 loader），不能重新推导。
        self.assertEqual(candidate.revert["gameVersions"], [10, 20])
        self.assertEqual(candidate.revert["version_type"], "beta")
        self.assertEqual(
            candidate.latest_for, (("1.19.2", "forge"),)
        )

    def test_explicit_environment_is_added_when_the_file_has_none(self) -> None:
        adapter = _adapter(curseforge_environment="both")
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            return_value=[dict(CHANNEL_ROWS[1])],
        ):
            found, _ = adapter.channel_candidates(PROJECT, _channel_query())
        candidate = found[0]
        self.assertEqual(
            candidate.planned, ("1.19.2", "Forge", "Client", "Server")
        )
        self.assertEqual(candidate.expected_tag_ids, (10, 20, 300, 301))
        # 还原快照仍然是写入前的那一份，一个环境标签都不多。
        self.assertEqual(candidate.revert["gameVersions"], [10, 20])
        self.assertIn("environment", candidate.note)

    def test_default_policy_never_adds_environment(self) -> None:
        # 默认不改标签：这种文件会被平台拒绝，错误信息负责解释冲突。
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            return_value=[dict(CHANNEL_ROWS[1])],
        ):
            found, _ = self.adapter.channel_candidates(PROJECT, _channel_query())
        self.assertEqual(found[0].planned, ("1.19.2", "Forge"))
        self.assertEqual(found[0].expected_tag_ids, (10, 20))
        self.assertEqual(found[0].note, "")

    def test_an_existing_environment_is_never_duplicated(self) -> None:
        adapter = _adapter(curseforge_environment="both")
        rows = [
            dict(
                CHANNEL_ROWS[1],
                gameVersions=[
                    {"ID": 10, "Label": "1.19.2"},
                    {"ID": 20, "Label": "Forge"},
                    {"ID": 301, "Label": "Server"},
                ],
            )
        ]
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json", return_value=rows
        ):
            found, _ = adapter.channel_candidates(PROJECT, _channel_query())
        self.assertEqual(found[0].planned, ("1.19.2", "Forge", "Server"))
        self.assertEqual(found[0].expected_tag_ids, (10, 20, 301))

    def test_a_release_can_win_several_versions(self) -> None:
        rows = [dict(CHANNEL_ROWS[2], gameVersions=[
            {"ID": 10, "Label": "1.19.2"},
            {"ID": 11, "Label": "1.19.3"},
            {"ID": 21, "Label": "Fabric"},
        ])]
        query = make_query(
            sources=frozenset({"1.19.2", "1.19.3"}),
            version_types=frozenset({"beta"}),
            target_channel="release",
        )
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            return_value=rows,
        ):
            found, _ = self.adapter.channel_candidates(PROJECT, query)
        self.assertEqual(len(found), 1)
        self.assertEqual(
            found[0].latest_for,
            (("1.19.2", "fabric"), ("1.19.3", "fabric")),
        )


class ChannelWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def test_sends_the_tag_ids_back_verbatim(self) -> None:
        with mock.patch(
            "version_backfill.platforms.curseforge.post_multipart"
        ) as patched:
            self.adapter.write_channel("4242", "12", "release", (10, 20))
        url, field, metadata = patched.call_args.args
        self.assertTrue(url.endswith("/api/projects/4242/update-file"))
        self.assertEqual(field, "metadata")
        self.assertEqual(
            metadata,
            {"fileID": 12, "releaseType": "release", "gameVersions": [10, 20]},
        )

    def test_refuses_to_write_without_a_tag_snapshot(self) -> None:
        # 没有快照就整表回写会把标签清空；宁可不写。
        with self.assertRaises(PlatformError):
            self.adapter.write_channel("4242", "12", "release", ())

    def test_read_release_returns_ids_and_labels(self) -> None:
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            return_value=list(CHANNEL_ROWS),
        ):
            state = self.adapter.read_release("4242", "12")
        self.assertEqual(state.channel, "beta")
        self.assertEqual(state.tag_ids, (10, 20))


def _channel_candidate() -> Candidate:
    return Candidate(
        project=PROJECT,
        release=Release(
            platform="curseforge",
            project_id=PROJECT.id,
            id="12",
            label="0.2 Forge",
            status="Approved",
            current=("1.19.2", "Forge"),
            channel="beta",
        ),
        planned=("1.19.2", "Forge"),
        payload={"version_type": "release"},
        revert={"version_type": "beta", "gameVersions": [10, 20]},
        field="version_type",
        latest_for=(("1.19.2", "forge"),),
    )


class ChannelVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def _verify(self, rows):
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json", return_value=rows
        ):
            return self.adapter.verify_channel(_channel_candidate())

    def test_true_when_channel_changed_and_ids_are_identical(self) -> None:
        rows = [dict(CHANNEL_ROWS[1], releaseType=1)]
        self.assertTrue(self._verify(rows))

    def test_false_when_the_tag_list_changed(self) -> None:
        rows = [
            dict(
                CHANNEL_ROWS[1],
                releaseType=1,
                gameVersions=[
                    {"ID": 10, "Label": "1.19.2"},
                    {"ID": 11, "Label": "1.19.3"},
                    {"ID": 20, "Label": "Forge"},
                ],
            )
        ]
        self.assertFalse(self._verify(rows))

    def test_false_when_an_environment_tag_disappeared(self) -> None:
        rows = [dict(CHANNEL_ROWS[1], releaseType=1, gameVersions=[{"ID": 10, "Label": "1.19.2"}])]
        self.assertFalse(self._verify(rows))

    def test_true_when_the_explicitly_added_environment_is_there(self) -> None:
        # 显式补 environment 的那次写入，读回必须同时看到渠道、原标签和新增的环境。
        candidate = replace(
            _channel_candidate(),
            planned=("1.19.2", "Forge", "Client", "Server"),
            expected_tag_ids=(10, 20, 300, 301),
        )
        rows = [
            dict(
                CHANNEL_ROWS[1],
                releaseType=1,
                gameVersions=[
                    {"ID": 10, "Label": "1.19.2"},
                    {"ID": 20, "Label": "Forge"},
                    {"ID": 300, "Label": "Client"},
                    {"ID": 301, "Label": "Server"},
                ],
            )
        ]
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json", return_value=rows
        ):
            self.assertTrue(self.adapter.verify_channel(candidate))


class ChannelPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def test_none_while_still_the_newest(self) -> None:
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            return_value=list(CHANNEL_ROWS),
        ):
            self.assertIsNone(self.adapter.preflight(_channel_candidate()))

    def test_a_newer_publish_invalidates_the_pick(self) -> None:
        newer = dict(CHANNEL_ROWS[1], id=14, dateCreated="2026-03-01T00:00:00Z")
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json",
            return_value=list(CHANNEL_ROWS) + [newer],
        ):
            self.assertEqual(
                self.adapter.preflight(_channel_candidate()), "no_longer_latest"
            )

    def test_changed_tags_invalidate_the_pick(self) -> None:
        rows = [
            dict(
                CHANNEL_ROWS[1],
                gameVersions=[
                    {"ID": 10, "Label": "1.19.2"},
                    {"ID": 11, "Label": "1.19.3"},
                    {"ID": 20, "Label": "Forge"},
                ],
            )
            for item in CHANNEL_ROWS
            if item["id"] == 12
        ]
        with mock.patch(
            "version_backfill.platforms.curseforge.request_json", return_value=rows
        ):
            self.assertEqual(
                self.adapter.preflight(_channel_candidate()), "changed_since_scan"
            )


if __name__ == "__main__":
    unittest.main()
