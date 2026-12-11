"""改发布类型的纯规则：每个 (游戏版本, loader) 只取最新，已达标的不回落。"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from version_backfill.promotion import (
    SKIP_ALREADY_TARGET,
    SKIP_CHANGED_SINCE_SCAN,
    SKIP_NO_LONGER_LATEST,
    SKIP_OTHER_CHANNEL,
    SKIP_TOO_RECENT,
    SKIP_UNDATED,
    Entry,
    Scan,
    select,
    still_latest,
)

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def entry(
    release_id: str,
    *,
    channel: str = "beta",
    tags=("1.19.2",),
    loaders=("fabric",),
    minutes: int = 0,
    tag_ids=(),
) -> Entry:
    return Entry(
        release_id=release_id,
        label=f"v-{release_id}",
        channel=channel,
        tags=frozenset(tags),
        loaders=frozenset(loaders),
        published=None if minutes < 0 else BASE + timedelta(minutes=minutes),
        tag_ids=tuple(tag_ids),
    )


def pick_ids(scan: Scan) -> list[str]:
    return [pick.entry.release_id for pick in scan.picks]


class SelectTests(unittest.TestCase):
    def test_only_the_newest_per_version_and_loader(self) -> None:
        entries = [
            entry("old", minutes=0),
            entry("new", minutes=10),
        ]
        scan = select(entries, ["1.19.2"], frozenset({"beta"}), "release")
        self.assertEqual(pick_ids(scan), ["new"])
        self.assertEqual(scan.streams["1.19.2"]["fabric"]["published"], 2)

    def test_each_loader_has_its_own_latest(self) -> None:
        entries = [
            entry("forge-old", loaders=("forge",), minutes=0),
            entry("forge-new", loaders=("forge",), minutes=5),
            entry("fabric-only", loaders=("fabric",), minutes=1),
        ]
        scan = select(entries, ["1.19.2"], frozenset({"beta"}), "release")
        self.assertEqual(sorted(pick_ids(scan)), ["fabric-only", "forge-new"])

    def test_loaders_are_never_merged(self) -> None:
        # 最新的是 neoforge 文件；forge 流不能被它顶掉，反过来也一样。
        entries = [
            entry("forge", loaders=("forge",), minutes=0),
            entry("neoforge", loaders=("neoforge",), minutes=30),
        ]
        scan = select(entries, ["1.19.2"], frozenset({"beta"}), "release")
        self.assertEqual(sorted(pick_ids(scan)), ["forge", "neoforge"])

    def test_the_same_release_can_win_several_versions(self) -> None:
        entries = [entry("both", tags=("1.19.2", "1.19.3"))]
        scan = select(
            entries, ["1.19.2", "1.19.3"], frozenset({"beta"}), "release"
        )
        self.assertEqual(pick_ids(scan), ["both"])
        self.assertEqual(
            scan.picks[0].latest_for, (("1.19.2", "fabric"), ("1.19.3", "fabric"))
        )

    def test_already_target_is_skipped_without_falling_back(self) -> None:
        entries = [
            entry("old-beta", minutes=0),
            entry("new-release", channel="release", minutes=10),
        ]
        scan = select(entries, ["1.19.2"], frozenset({"beta"}), "release")
        self.assertEqual(scan.picks, [])
        self.assertEqual(scan.skips[SKIP_ALREADY_TARGET], 1)

    def test_other_channel_is_skipped(self) -> None:
        # 来源是 beta，最新的却是 alpha：不升，也不回头找旧的 beta。
        entries = [
            entry("old-beta", minutes=0),
            entry("new-alpha", channel="alpha", minutes=10),
        ]
        scan = select(entries, ["1.19.2"], frozenset({"beta"}), "release")
        self.assertEqual(scan.picks, [])
        self.assertEqual(scan.skips[SKIP_OTHER_CHANNEL], 1)

    def test_undated_never_wins(self) -> None:
        entries = [
            entry("dated", minutes=1),
            entry("undated", minutes=-1),
        ]
        scan = select(entries, ["1.19.2"], frozenset({"beta"}), "release")
        self.assertEqual(pick_ids(scan), ["dated"])

    def test_a_stream_with_only_undated_entries_is_reported(self) -> None:
        entries = [entry("undated", minutes=-1)]
        scan = select(entries, ["1.19.2"], frozenset({"beta"}), "release")
        self.assertEqual(scan.picks, [])
        self.assertEqual(scan.skips[SKIP_UNDATED], 1)

    def test_ties_are_broken_deterministically(self) -> None:
        # 同一秒上传的两个文件不能“看平台返回顺序”，否则同一份数据两次跑结果不同。
        first = [entry("2", minutes=5), entry("10", minutes=5)]
        second = list(reversed(first))
        for entries in (first, second):
            with self.subTest(order=[item.release_id for item in entries]):
                scan = select(entries, ["1.19.2"], frozenset({"beta"}), "release")
                self.assertEqual(pick_ids(scan), ["10"])

    def test_a_version_without_releases_is_not_a_skip(self) -> None:
        scan = select([], ["1.19.2"], frozenset({"beta"}), "release")
        self.assertEqual(scan.picks, [])
        self.assertEqual(dict(scan.skips), {})

    def test_no_loader_stream(self) -> None:
        entries = [
            entry("datapack", loaders=("",), minutes=0),
            entry("datapack2", loaders=("",), minutes=3),
        ]
        scan = select(entries, ["1.19.2"], frozenset({"beta"}), "release")
        self.assertEqual(pick_ids(scan), ["datapack2"])
        self.assertIn("", scan.streams["1.19.2"])

    def test_sources_restrict_what_may_be_upgraded(self) -> None:
        entries = [entry("r", channel="beta")]
        self.assertEqual(
            pick_ids(
                select(entries, ["1.19.2"], frozenset({"alpha"}), "release")
            ),
            [],
        )

    def test_a_higher_channel_is_never_downgraded(self) -> None:
        # 参数解析已经禁止降级；这一层防御让别的调用方也绕不过去。
        entries = [entry("r", channel="release")]
        scan = select(entries, ["1.19.2"], frozenset({"release"}), "beta")
        self.assertEqual(scan.picks, [])
        self.assertEqual(scan.skips[SKIP_OTHER_CHANNEL], 1)


class AgeTests(unittest.TestCase):
    """R3：最新那次发布必须“放够久”，否则整条流跳过，不向更老的发布回落。"""

    def test_a_too_new_publish_skips_the_stream(self) -> None:
        entries = [entry("old", minutes=0), entry("new", minutes=10)]
        scan = select(
            entries,
            ["1.19.2"],
            frozenset({"beta"}),
            "release",
            BASE + timedelta(minutes=5),
        )
        # 老的 beta 虽然够老，但它已经不是最新，不能被顶上来。
        self.assertEqual(scan.picks, [])
        self.assertEqual(scan.skips[SKIP_TOO_RECENT], 1)
        self.assertEqual(
            scan.streams["1.19.2"]["fabric"], {"published": 2, "candidates": 0, SKIP_TOO_RECENT: 1}
        )

    def test_the_cutoff_is_inclusive(self) -> None:
        entries = [entry("new", minutes=10)]
        scan = select(
            entries,
            ["1.19.2"],
            frozenset({"beta"}),
            "release",
            BASE + timedelta(minutes=10),
        )
        self.assertEqual(pick_ids(scan), ["new"])

    def test_without_a_cutoff_age_is_not_filtered(self) -> None:
        entries = [entry("new", minutes=10)]
        scan = select(entries, ["1.19.2"], frozenset({"beta"}), "release")
        self.assertEqual(pick_ids(scan), ["new"])

    def test_already_target_is_reported_before_age(self) -> None:
        # 已经是 release 的流本来就没得升；不该被算成“太新”。
        entries = [entry("new-release", channel="release", minutes=10)]
        scan = select(
            entries, ["1.19.2"], frozenset({"beta"}), "release", BASE
        )
        self.assertEqual(scan.skips[SKIP_ALREADY_TARGET], 1)
        self.assertEqual(scan.skips.get(SKIP_TOO_RECENT, 0), 0)


class MergeTests(unittest.TestCase):
    def test_counts_and_streams_add_up(self) -> None:
        first = select([entry("a")], ["1.19.2"], frozenset({"beta"}), "release")
        second = select(
            [entry("b", channel="release")], ["1.19.2"], frozenset({"beta"}), "release"
        )
        merged = Scan()
        merged.merge(first)
        merged.merge(second)
        self.assertEqual(pick_ids(merged), ["a"])
        self.assertEqual(merged.streams["1.19.2"]["fabric"]["published"], 2)
        self.assertEqual(merged.streams["1.19.2"]["fabric"]["candidates"], 1)
        self.assertEqual(merged.skips[SKIP_ALREADY_TARGET], 1)
        self.assertEqual(
            merged.as_dict()["1.19.2"]["fabric"],
            {"published": 2, "candidates": 1, SKIP_ALREADY_TARGET: 1},
        )


class StillLatestTests(unittest.TestCase):
    def test_unchanged_is_fine(self) -> None:
        entries = [entry("a", minutes=0), entry("b", minutes=5)]
        self.assertIsNone(
            still_latest(entries, (("1.19.2", "fabric"),), "b", ("1.19.2",))
        )

    def test_a_newer_publish_invalidates_the_pick(self) -> None:
        entries = [entry("a", minutes=0), entry("new", minutes=9)]
        self.assertEqual(
            still_latest(entries, (("1.19.2", "fabric"),), "a", ("1.19.2",)),
            SKIP_NO_LONGER_LATEST,
        )

    def test_changed_tags_invalidate_the_pick(self) -> None:
        entries = [entry("a", tags=("1.19.2", "1.19.3"))]
        self.assertEqual(
            still_latest(entries, (("1.19.2", "fabric"),), "a", ("1.19.2",)),
            SKIP_CHANGED_SINCE_SCAN,
        )

    def test_changed_tag_ids_invalidate_the_pick(self) -> None:
        # 名字没变但 ID 换了，同样是“扫描之后被人改过”。
        entries = [entry("a", tags=("1.19.2",), tag_ids=(7,))]
        self.assertEqual(
            still_latest(entries, (("1.19.2", "fabric"),), "a", ("1.19.2",), (8,)),
            SKIP_CHANGED_SINCE_SCAN,
        )


if __name__ == "__main__":
    unittest.main()
