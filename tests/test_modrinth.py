"""Modrinth 适配器：候选筛选、写入、读回校验。"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from tests.helpers import make_args, make_query

from version_backfill.http import ApiError
from version_backfill.models import Candidate, Project, Release
from version_backfill.platforms.base import PlatformError, UsageError
from version_backfill.platforms.modrinth import ModrinthPlatform

PROJECT = Project(
    platform="modrinth",
    id="proj-1",
    slug="demo",
    title="Demo",
    url="https://modrinth.com/mod/demo",
    kind="mod",
)

VERSIONS = [
    {"id": "v1", "version_number": "1.0", "status": "listed", "game_versions": ["1.21.3"]},
    {"id": "v2", "version_number": "1.1", "status": "archived", "game_versions": ["1.21.3"]},
    {"id": "v3", "version_number": "1.2", "status": "listed", "game_versions": ["1.20.1"]},
    {
        "id": "v4",
        "version_number": "1.3",
        "status": "listed",
        "game_versions": ["1.21.3", "1.21.4"],
    },
]


def _adapter(**overrides) -> ModrinthPlatform:
    # 令牌只从环境变量读；测试里显式给一份，避免受开发机上的真实令牌影响。
    with mock.patch.dict(
        os.environ, {"MODRINTH_TOKEN": "test-modrinth-token"}, clear=False
    ):
        return ModrinthPlatform(make_args(**overrides))


class ValidateArgsTests(unittest.TestCase):
    def test_statuses_cannot_be_empty(self) -> None:
        with self.assertRaises(UsageError):
            ModrinthPlatform.validate_args(make_args(modrinth_statuses=" , "))

    def test_default_is_accepted(self) -> None:
        ModrinthPlatform.validate_args(make_args())

    def test_unreadable_token_file_is_a_usage_error(self) -> None:
        with self.assertRaises(UsageError) as caught:
            ModrinthPlatform.validate_args(
                make_args(modrinth_token_file=os.path.join("nope", "token.txt"))
            )
        self.assertIn("token.txt", str(caught.exception))

    def test_empty_token_file_is_a_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "token.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("  \n")
            with self.assertRaises(UsageError):
                ModrinthPlatform.validate_args(make_args(modrinth_token_file=path))


class PrepareTests(unittest.TestCase):
    def test_uses_token_account(self) -> None:
        adapter = _adapter(modrinth_user="")
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json",
            return_value={"id": "user-9", "username": "alice"},
        ):
            self.assertEqual(adapter.prepare(), "alice (user-9)")

    def test_token_file_wins_over_the_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "token.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("from-file\n")
            with mock.patch.dict(
                os.environ, {"MODRINTH_TOKEN": "from-env"}, clear=False
            ):
                adapter = ModrinthPlatform(make_args(modrinth_token_file=path))
        self.assertEqual(adapter.token, "from-file")

    def test_requires_token_or_user(self) -> None:
        # 不提供令牌、也不指定账号时必须明确报错，而不是静默跑空。
        with mock.patch.dict(os.environ, {"MODRINTH_TOKEN": ""}, clear=False):
            adapter = ModrinthPlatform(make_args(modrinth_user=""))
            with self.assertRaises(PlatformError):
                adapter.prepare()


class EnsureWriteTests(unittest.TestCase):
    def test_accepts_a_configured_token(self) -> None:
        _adapter().ensure_write()  # 不抛就算通过

    def test_missing_token_is_an_error_not_a_prompt(self) -> None:
        with mock.patch.dict(os.environ, {"MODRINTH_TOKEN": ""}, clear=False):
            adapter = ModrinthPlatform(make_args(modrinth_user="someone"))
        self.assertIsNone(adapter.token)
        with mock.patch("getpass.getpass") as prompt:
            with self.assertRaises(PlatformError) as caught:
                adapter.ensure_write()
        # 关键点：不再向用户索要令牌，而是直接报错让人用环境变量或 --modrinth-token-file。
        prompt.assert_not_called()
        self.assertIn("MODRINTH_TOKEN", str(caught.exception))


class ProjectsTests(unittest.TestCase):
    def _page(self, **overrides):
        project = {
            "id": "proj-1",
            "slug": "demo",
            "title": "Demo",
            "project_type": "mod",
            "downloads": 1234,
            "updated": "2026-08-29T08:24:58.747Z",
        }
        project.update(overrides)
        return [project]

    def test_metrics_come_from_the_project_object(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json",
            return_value=self._page(),
        ):
            projects = adapter.projects()
        self.assertEqual(projects[0].downloads, 1234)
        self.assertEqual(
            projects[0].updated,
            datetime(2026, 8, 29, 8, 24, 58, 747000, tzinfo=timezone.utc),
        )

    def test_missing_metrics_stay_none(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json",
            return_value=self._page(downloads=None, updated=None),
        ):
            projects = adapter.projects()
        self.assertIsNone(projects[0].downloads)
        self.assertIsNone(projects[0].updated)


class CandidatesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def test_filters_status_and_source_version(self) -> None:
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=VERSIONS
        ):
            found = self.adapter.candidates(PROJECT, make_query())

        # v2 状态不符，v3 没有源版本，v4 已有目标版本。
        self.assertEqual([item.release.id for item in found], ["v1"])
        candidate = found[0]
        self.assertEqual(candidate.planned, ("1.21.3", "1.21.4"))
        self.assertEqual(dict(candidate.payload), {"game_versions": ["1.21.3", "1.21.4"]})
        self.assertEqual(candidate.release.current, ("1.21.3",))
        self.assertIn("/version/1.0", candidate.url)

    def test_records_the_restore_payload(self) -> None:
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=VERSIONS
        ):
            found = self.adapter.candidates(PROJECT, make_query())
        self.assertEqual(dict(found[0].revert), {"game_versions": ["1.21.3"]})

    def test_multiple_targets_are_merged_in_order(self) -> None:
        query = make_query(targets=("1.21.4", "1.21.5"))
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=VERSIONS
        ):
            found = self.adapter.candidates(PROJECT, query)
        self.assertEqual(found[0].planned, ("1.21.3", "1.21.4", "1.21.5"))

    def test_duplicate_versions_are_not_repeated(self) -> None:
        versions = [
            {
                "id": "v9",
                "version_number": "9.0",
                "status": "listed",
                "game_versions": ["1.21.3", "1.21.3"],
            }
        ]
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=versions
        ):
            found = self.adapter.candidates(PROJECT, make_query())
        self.assertEqual(found[0].planned, ("1.21.3", "1.21.4"))

    def test_filters_release_types(self) -> None:
        versions = [
            {
                "id": "r",
                "version_number": "1.0",
                "status": "listed",
                "version_type": "release",
                "game_versions": ["1.21.3"],
            },
            {
                "id": "b",
                "version_number": "1.1-beta",
                "status": "listed",
                "version_type": "beta",
                "game_versions": ["1.21.3"],
            },
        ]
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=versions
        ):
            everything = self.adapter.candidates(PROJECT, make_query())
            release_only = self.adapter.candidates(
                PROJECT, make_query(version_types=frozenset({"release"}))
            )
        self.assertEqual([item.release.id for item in everything], ["r", "b"])
        self.assertEqual([item.release.id for item in release_only], ["r"])

    def test_nothing_to_do(self) -> None:
        versions = [
            {
                "id": "v8",
                "version_number": "8.0",
                "status": "listed",
                "game_versions": ["1.21.3", "1.21.4"],
            }
        ]
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=versions
        ):
            self.assertEqual(self.adapter.candidates(PROJECT, make_query()), [])


def _candidate(planned=("1.21.3", "1.21.4")) -> Candidate:
    return Candidate(
        project=PROJECT,
        release=Release(
            platform="modrinth",
            project_id=PROJECT.id,
            id="v1",
            label="1.0",
            status="listed",
            current=("1.21.3",),
        ),
        planned=planned,
        payload={"game_versions": list(planned)},
    )


class VerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def _verify(self, game_versions):
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json",
            return_value={"game_versions": game_versions},
        ):
            return self.adapter.verify(_candidate())

    def test_true_when_everything_planned_is_present(self) -> None:
        self.assertTrue(self._verify(["1.21.3", "1.21.4", "1.20.1"]))

    def test_false_when_target_missing(self) -> None:
        self.assertFalse(self._verify(["1.21.3"]))

    def test_false_when_a_previous_version_was_dropped(self) -> None:
        # game_versions 是全量替换：目标写进去了但旧标签丢了，必须判失败。
        self.assertFalse(self._verify(["1.21.4"]))

    def test_handles_missing_field(self) -> None:
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=None
        ):
            self.assertFalse(self.adapter.verify(_candidate()))


class KnownVersionsTests(unittest.TestCase):
    def test_result_is_cached(self) -> None:
        adapter = _adapter()
        payload = [{"version": "1.21.3"}, {"version": "1.21.4"}, {"version": ""}]
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=payload
        ) as patched:
            self.assertEqual(adapter.known_versions(), frozenset({"1.21.3", "1.21.4"}))
            adapter.known_versions()
        self.assertEqual(patched.call_count, 1)


class RestorePayloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def test_logged_revert_is_used_verbatim(self) -> None:
        event = {
            "current": ["1.21.3"],
            "revert": {"game_versions": ["1.21.3"]},
            "release_id": "v1",
        }
        self.assertEqual(
            dict(self.adapter.restore_payload(event)), {"game_versions": ["1.21.3"]}
        )

    def test_old_log_falls_back_to_current(self) -> None:
        event = {"current": ["1.21.3", "1.21.2"], "release_id": "v1"}
        self.assertEqual(
            dict(self.adapter.restore_payload(event)),
            {"game_versions": ["1.21.3", "1.21.2"]},
        )


class ReadVersionsTests(unittest.TestCase):
    def test_returns_a_set_of_labels(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json",
            return_value={"game_versions": ["1.21.3", "1.21.4"]},
        ):
            self.assertEqual(
                adapter.read_versions("proj-1", "v1"),
                frozenset({"1.21.3", "1.21.4"}),
            )

    def test_missing_release_is_none(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=None
        ):
            self.assertIsNone(adapter.read_versions("proj-1", "v1"))


class ApplyTests(unittest.TestCase):
    def test_patches_the_version_with_the_planned_tags(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json"
        ) as patched:
            adapter.apply(_candidate())
        method, url = patched.call_args.args
        self.assertEqual(method, "PATCH")
        self.assertTrue(url.endswith("/version/v1"))
        self.assertEqual(patched.call_args.kwargs["payload"], {"game_versions": ["1.21.3", "1.21.4"]})

    def test_api_error_propagates(self) -> None:
        adapter = _adapter()
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json",
            side_effect=ApiError(403, "forbidden"),
        ):
            with self.assertRaises(ApiError):
                adapter.apply(_candidate())


CHANNEL_VERSIONS = [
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
    {
        "id": "neoforge-new",
        "version_number": "0.3",
        "status": "listed",
        "version_type": "beta",
        "game_versions": ["1.19.2"],
        "loaders": ["neoforge"],
        "date_published": "2026-03-01T00:00:00Z",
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

    def _found(self, versions=None):
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json",
            return_value=list(versions or CHANNEL_VERSIONS),
        ):
            return self.adapter.channel_candidates(PROJECT, _channel_query())

    def test_the_newest_of_each_loader_is_picked(self) -> None:
        found, scan = self._found()
        self.assertEqual(
            sorted(item.release.id for item in found),
            ["fabric-new", "forge-new", "neoforge-new"],
        )
        # 候选按 release_id 排序，保证同一份数据两次跑顺序一致。
        self.assertEqual(scan.picks[0].entry.release_id, "fabric-new")

    def test_loader_streams_are_never_merged(self) -> None:
        found, _ = self._found()
        by_id = {item.release.id: item for item in found}
        # neoforge 更新，但 forge 流仍然选中 forge 自己的最新一个。
        self.assertEqual(by_id["forge-new"].latest_for, (("1.19.2", "forge"),))
        self.assertEqual(
            by_id["neoforge-new"].latest_for, (("1.19.2", "neoforge"),)
        )

    def test_payload_carries_only_the_release_type(self) -> None:
        found, _ = self._found()
        candidate = next(item for item in found if item.release.id == "forge-new")
        self.assertEqual(candidate.field, "version_type")
        self.assertEqual(dict(candidate.payload), {"version_type": "release"})
        self.assertEqual(dict(candidate.revert), {"version_type": "beta"})
        # planned 就是当前标签：读回校验要求它与写前完全相等。
        self.assertEqual(candidate.planned, ("1.19.2",))
        self.assertEqual(candidate.release.channel, "beta")

    def test_a_release_supporting_two_loaders_wins_both(self) -> None:
        versions = [
            {
                "id": "both",
                "version_number": "1.0",
                "status": "listed",
                "version_type": "beta",
                "game_versions": ["1.19.2"],
                "loaders": ["forge", "fabric"],
                "date_published": "2026-01-01T00:00:00Z",
            }
        ]
        found, _ = self._found(versions)
        self.assertEqual(len(found), 1)
        # loader 按名字排序，所以 fabric 在前；顺序固定即可。
        self.assertEqual(
            found[0].latest_for,
            (("1.19.2", "fabric"), ("1.19.2", "forge")),
        )

    def test_status_and_dates_come_from_the_version(self) -> None:
        found, _ = self._found()
        candidate = next(item for item in found if item.release.id == "forge-new")
        self.assertEqual(
            candidate.release.published,
            datetime(2026, 2, 1, tzinfo=timezone.utc),
        )
        self.assertEqual(candidate.release.status, "listed")


class ChannelWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def test_patch_body_has_only_the_release_type(self) -> None:
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json"
        ) as patched:
            self.adapter.write_channel("proj-1", "v1", "release", ())
        self.assertEqual(patched.call_args.args[0], "PATCH")
        self.assertTrue(patched.call_args.args[1].endswith("/version/v1"))
        self.assertEqual(
            patched.call_args.kwargs["payload"], {"version_type": "release"}
        )

    def test_read_release_returns_the_channel_and_tags(self) -> None:
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json",
            return_value={"version_type": "beta", "game_versions": ["1.19.2"]},
        ):
            state = self.adapter.read_release("proj-1", "v1")
        self.assertEqual(state.channel, "beta")
        self.assertEqual(state.tags, frozenset({"1.19.2"}))

    def test_missing_release_is_none(self) -> None:
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=None
        ):
            self.assertIsNone(self.adapter.read_release("proj-1", "v1"))


def _channel_candidate() -> Candidate:
    return Candidate(
        project=PROJECT,
        release=Release(
            platform="modrinth",
            project_id=PROJECT.id,
            id="forge-new",
            label="0.2",
            status="listed",
            current=("1.19.2",),
            channel="beta",
        ),
        planned=("1.19.2",),
        payload={"version_type": "release"},
        revert={"version_type": "beta"},
        field="version_type",
        latest_for=(("1.19.2", "forge"),),
    )


class ChannelVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def _verify(self, payload):
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=payload
        ):
            return self.adapter.verify_channel(_channel_candidate())

    def test_true_when_channel_changed_and_tags_are_identical(self) -> None:
        self.assertTrue(
            self._verify({"version_type": "release", "game_versions": ["1.19.2"]})
        )

    def test_false_when_the_tags_changed(self) -> None:
        # 标签从“1.19.2”变成别的：这正是“不修改 Minecraft 版本”承诺的破防点。
        self.assertFalse(
            self._verify(
                {"version_type": "release", "game_versions": ["1.19.2", "1.19.3"]}
            )
        )
        self.assertFalse(self._verify({"version_type": "release", "game_versions": []}))

    def test_false_when_the_channel_did_not_change(self) -> None:
        self.assertFalse(
            self._verify({"version_type": "beta", "game_versions": ["1.19.2"]})
        )


class ChannelPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = _adapter()

    def test_none_while_the_pick_still_holds(self) -> None:
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json",
            return_value=list(CHANNEL_VERSIONS),
        ):
            self.assertIsNone(self.adapter.preflight(_channel_candidate()))

    def test_a_newer_publish_invalidates_the_pick(self) -> None:
        newer = dict(
            CHANNEL_VERSIONS[1],
            id="forge-newer",
            date_published="2026-02-03T00:00:00Z",
        )
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json",
            return_value=list(CHANNEL_VERSIONS) + [newer],
        ):
            self.assertEqual(
                self.adapter.preflight(_channel_candidate()), "no_longer_latest"
            )

    def test_changed_tags_invalidate_the_pick(self) -> None:
        changed = dict(CHANNEL_VERSIONS[1], game_versions=["1.19.2", "1.19.3"])
        rows = [item for item in CHANNEL_VERSIONS if item["id"] != "forge-new"] + [
            changed
        ]
        with mock.patch(
            "version_backfill.platforms.modrinth.request_json", return_value=rows
        ):
            self.assertEqual(
                self.adapter.preflight(_channel_candidate()), "changed_since_scan"
            )


if __name__ == "__main__":
    unittest.main()
