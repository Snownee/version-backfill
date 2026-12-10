"""项目筛选：条件解析、匹配规则，以及“打错字”的三类判定。"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from version_backfill.models import Project
from version_backfill.selection import Selection, TimeWindow, parse_specs

PLATFORMS = ("modrinth", "curseforge")


def _project(
    platform: str,
    project_id: str,
    slug: str,
    title: str,
    downloads: int | None = None,
    updated: datetime | None = None,
) -> Project:
    return Project(
        platform=platform,
        id=project_id,
        slug=slug,
        title=title,
        url=f"https://example.test/{platform}/{slug}",
        kind="mod",
        downloads=downloads,
        updated=updated,
    )


MODRINTH = _project("modrinth", "AbC12345", "demo", "Demo")
CURSEFORGE = _project("curseforge", "4242", "demo-cf", "Demo (CurseForge)")
ALL = {"modrinth": [MODRINTH], "curseforge": [CURSEFORGE]}
BOTH_SCANNED = {"modrinth", "curseforge"}


def _specs(*values: str) -> tuple:
    return parse_specs(list(values), PLATFORMS)


class ParseSpecsTests(unittest.TestCase):
    def test_bare_values_are_comma_separated_and_repeatable(self) -> None:
        specs = _specs("a, b", " c ")
        self.assertEqual([spec.display for spec in specs], ["a", "b", "c"])
        self.assertTrue(all(spec.platform is None for spec in specs))

    def test_platform_prefix_is_recognised_case_insensitively(self) -> None:
        spec, *_ = _specs("Modrinth:Demo")
        self.assertEqual(spec.platform, "modrinth")
        self.assertEqual(spec.key, "demo")
        self.assertEqual(spec.display, "Modrinth:Demo")

    def test_a_colon_that_is_not_a_platform_stays_in_the_value(self) -> None:
        # 标题里常有冒号（"Create: Above and Beyond"），不能一律当分隔符。
        spec, *_ = _specs("Create: Above and Beyond")
        self.assertIsNone(spec.platform)
        self.assertEqual(spec.key, "create: above and beyond")

    def test_duplicates_are_dropped_case_insensitively(self) -> None:
        self.assertEqual(len(_specs("Demo", "demo", "DEMO")), 1)

    def test_empty_input(self) -> None:
        self.assertEqual(parse_specs(None, PLATFORMS), ())
        self.assertEqual(parse_specs(["", " , "], PLATFORMS), ())


class SelectionTests(unittest.TestCase):
    def test_empty_selection_keeps_everything(self) -> None:
        selection = Selection()
        self.assertFalse(selection)
        self.assertEqual(
            selection.apply([MODRINTH, CURSEFORGE]), [MODRINTH, CURSEFORGE]
        )

    def test_include_matches_slug_id_and_title_across_platforms(self) -> None:
        for value, expected in (
            ("demo", [MODRINTH]),
            ("AbC12345", [MODRINTH]),
            ("demo (curseforge)", [CURSEFORGE]),
        ):
            with self.subTest(value=value):
                selection = Selection(include=_specs(value))
                self.assertEqual(selection.apply([MODRINTH, CURSEFORGE]), expected)

    def test_platform_prefix_pins_the_match(self) -> None:
        # curseforge 上没有 slug 叫 demo 的项目；带前缀就不该跨平台命中。
        selection = Selection(include=_specs("curseforge:demo"))
        self.assertEqual(selection.apply([MODRINTH, CURSEFORGE]), [])

    def test_exclude_wins_over_include(self) -> None:
        selection = Selection(
            include=_specs("demo-cf", "demo"), exclude=_specs("demo-cf")
        )
        self.assertEqual(selection.apply([MODRINTH, CURSEFORGE]), [MODRINTH])


class MissingTests(unittest.TestCase):
    """三种“对不上”要分开：没匹配到 / 无法确认 / 平台不在本次范围。"""

    def test_a_value_that_matches_nothing(self) -> None:
        selection = Selection(include=_specs("nope"))
        unmatched, unverified, unscanned = selection.missing(ALL, BOTH_SCANNED)
        self.assertEqual([spec.key for spec in unmatched], ["nope"])
        self.assertEqual((unverified, unscanned), ((), ()))

    def test_exclude_typos_are_reported_too(self) -> None:
        # 排除列表打错字最危险：以为排掉了，其实还在跑。
        selection = Selection(exclude=_specs("typo"))
        unmatched, _, _ = selection.missing(ALL, BOTH_SCANNED)
        self.assertEqual([spec.key for spec in unmatched], ["typo"])

    def test_a_platform_that_was_not_attempted(self) -> None:
        selection = Selection(include=_specs("curseforge:demo"))
        _, _, unscanned = selection.missing(ALL, {"modrinth"})
        self.assertEqual([spec.platform for spec in unscanned], ["curseforge"])

    def test_a_platform_whose_list_failed_cannot_be_verified(self) -> None:
        selection = Selection(include=_specs("curseforge:demo"))
        _, unverified, _ = selection.missing({"modrinth": [MODRINTH]}, BOTH_SCANNED)
        self.assertEqual([spec.platform for spec in unverified], ["curseforge"])

    def test_bare_value_is_unverifiable_when_a_platform_list_failed(self) -> None:
        # 裸值可能正好住在那台没列出来的平台上，不能判它不存在。
        selection = Selection(include=_specs("demo"))
        unmatched, unverified, _ = selection.missing(
            {"modrinth": [MODRINTH]}, BOTH_SCANNED
        )
        self.assertEqual(unmatched, ())
        self.assertEqual([spec.key for spec in unverified], ["demo"])


class MetricFilterTests(unittest.TestCase):
    """下载量下限与“项目最近活动”时间窗。"""

    def _project(self, project_id: str, downloads=None, updated=None) -> Project:
        return _project(
            "modrinth", project_id, project_id, project_id.upper(), downloads, updated
        )

    def test_metric_filters_count_as_selection(self) -> None:
        self.assertTrue(Selection(min_downloads=1))
        self.assertTrue(Selection(window=TimeWindow()))

    def test_min_downloads_keeps_projects_at_or_above_the_line(self) -> None:
        small = self._project("small", downloads=10)
        exact = self._project("exact", downloads=1000)
        big = self._project("big", downloads=1000_000)
        selection = Selection(min_downloads=1000)
        self.assertEqual(selection.apply([small, exact, big]), [exact, big])

    def test_a_project_without_a_download_count_does_not_pass(self) -> None:
        # 证明不了它达标，就不要默默放行。
        unknown = self._project("unknown")
        self.assertEqual(Selection(min_downloads=0).apply([unknown]), [])

    def test_the_time_window_includes_both_ends(self) -> None:
        window = TimeWindow(
            start=datetime(2026, 1, 1, tzinfo=timezone.utc),
            end=datetime(2026, 6, 30, tzinfo=timezone.utc),
        )
        before = self._project(
            "before", updated=datetime(2025, 12, 31, tzinfo=timezone.utc)
        )
        start = self._project(
            "start", updated=datetime(2026, 1, 1, tzinfo=timezone.utc)
        )
        end = self._project("end", updated=datetime(2026, 6, 30, tzinfo=timezone.utc))
        after = self._project(
            "after", updated=datetime(2026, 7, 1, tzinfo=timezone.utc)
        )
        self.assertEqual(
            Selection(window=window).apply([before, start, end, after]), [start, end]
        )

    def test_projects_without_an_activity_time_do_not_pass(self) -> None:
        unknown = self._project("unknown")
        window = TimeWindow(start=datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(Selection(window=window).apply([unknown]), [])


class MissingMetricsTests(unittest.TestCase):
    def test_reports_what_the_whole_platform_lacks(self) -> None:
        # 单个项目缺值可能只是数据问题；整批都没有说明适配器根本没填。
        projects = [_project("modrinth", "a", "a", "A")]
        self.assertEqual(
            Selection(min_downloads=1).missing_metrics(projects), ("downloads",)
        )
        self.assertEqual(
            Selection(window=TimeWindow()).missing_metrics(projects), ("updated",)
        )

    def test_nothing_missing_when_the_platform_fills_them(self) -> None:
        projects = [
            _project(
                "modrinth",
                "a",
                "a",
                "A",
                downloads=5,
                updated=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
        ]
        self.assertEqual(
            Selection(min_downloads=1, window=TimeWindow()).missing_metrics(projects),
            (),
        )

    def test_an_empty_project_list_cannot_prove_anything(self) -> None:
        self.assertEqual(Selection(min_downloads=1).missing_metrics([]), ())


if __name__ == "__main__":
    unittest.main()
