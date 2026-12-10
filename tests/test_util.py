"""共享解析工具。"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from version_backfill.util import (
    dedupe,
    parse_time_bound,
    parse_timestamp,
    parse_types,
    read_token_file,
    resolve_token,
    split_values,
)


class SplitValuesTests(unittest.TestCase):
    def test_trims_and_drops_empty_items(self) -> None:
        self.assertEqual(split_values("a, b ,, c"), {"a", "b", "c"})
        self.assertEqual(split_values("  "), set())
        self.assertEqual(split_values(""), set())
        self.assertEqual(split_values(None), set())


class ParseTypesTests(unittest.TestCase):
    def test_all_and_empty_mean_no_filter(self) -> None:
        self.assertIsNone(parse_types("all"))
        self.assertIsNone(parse_types(" ALL "))
        self.assertIsNone(parse_types(""))
        self.assertIsNone(parse_types(None))

    def test_normal_values_are_a_set(self) -> None:
        self.assertEqual(parse_types("mod,modpack"), frozenset({"mod", "modpack"}))

    def test_types_are_case_insensitive(self) -> None:
        # 平台的取值都是小写；用户写 MOD 不该筛出 0 个项目。
        self.assertEqual(parse_types("MOD, Datapack"), frozenset({"mod", "datapack"}))


class DedupeTests(unittest.TestCase):
    def test_keeps_order_and_drops_duplicates(self) -> None:
        self.assertEqual(dedupe(["b", "a", "b", "c", "a"]), ["b", "a", "c"])
        self.assertEqual(dedupe([]), [])


NOW = datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc)


class ParseTimestampTests(unittest.TestCase):
    def test_understands_the_formats_the_platforms_return(self) -> None:
        expected = datetime(2026, 12, 9, 2, 28, 9, 84202, tzinfo=timezone.utc)
        for text in (
            "2026-12-09T02:28:09.084202Z",  # Modrinth
            "2026-12-09T02:28:09.084202+00:00",
            "2026-12-09T10:28:09.084202+08:00",
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_timestamp(text), expected)

    def test_short_fractions_are_padded(self) -> None:
        # CurseForge 的 dateLastReleasedFile 实测给过两位小数，3.9 的 fromisoformat 不吃。
        self.assertEqual(
            parse_timestamp("2026-08-29T08:19:48.97Z"),
            datetime(2026, 8, 29, 8, 19, 48, 970000, tzinfo=timezone.utc),
        )

    def test_naive_timestamps_are_treated_as_utc(self) -> None:
        self.assertEqual(
            parse_timestamp("2026-08-29T08:19:48"),
            datetime(2026, 8, 29, 8, 19, 48, tzinfo=timezone.utc),
        )

    def test_unparsable_values_are_none(self) -> None:
        for text in (None, "", "soon", "2026-13-01T00:00:00Z"):
            with self.subTest(text=text):
                self.assertIsNone(parse_timestamp(text))


class ParseTimeBoundTests(unittest.TestCase):
    def test_relative_units_count_backwards(self) -> None:
        self.assertEqual(parse_time_bound("7d", NOW), NOW - timedelta(days=7))
        self.assertEqual(parse_time_bound("2w", NOW), NOW - timedelta(weeks=2))
        self.assertEqual(parse_time_bound("1y", NOW), NOW.replace(year=2025))
        self.assertEqual(
            parse_time_bound("3mo", NOW),
            datetime(2026, 9, 11, 7, 0, tzinfo=timezone.utc),
        )

    def test_relative_values_also_work_as_an_upper_bound(self) -> None:
        # "--updated-until 2w" = 两周前就已经没动静的项目。
        self.assertEqual(
            parse_time_bound("2w", NOW, end=True), NOW - timedelta(weeks=2)
        )

    def test_months_clamp_to_the_end_of_the_month(self) -> None:
        moment = datetime(2026, 5, 31, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(
            parse_time_bound("1mo", moment),
            datetime(2026, 4, 30, 12, 0, tzinfo=timezone.utc),
        )

    def test_a_date_upper_bound_covers_the_whole_day(self) -> None:
        self.assertEqual(
            parse_time_bound("2026-06-30", NOW),
            datetime(2026, 6, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            parse_time_bound("2026-06-30", NOW, end=True),
            datetime(2026, 6, 30, 23, 59, 59, 999999, tzinfo=timezone.utc),
        )

    def test_a_full_timestamp_is_taken_as_is(self) -> None:
        self.assertEqual(
            parse_time_bound("2026-06-30T12:00:00Z", NOW),
            datetime(2026, 6, 30, 12, 0, tzinfo=timezone.utc),
        )

    def test_unparsable_values_are_none(self) -> None:
        for text in (None, "", "soon", "5x", "2026-02-30"):
            with self.subTest(text=text):
                self.assertIsNone(parse_time_bound(text, NOW))


class TokenFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _write(self, text: str, encoding: str = "utf-8") -> str:
        path = os.path.join(self._tmp.name, "token.txt")
        with open(path, "w", encoding=encoding, newline="") as handle:
            handle.write(text)
        return path

    def test_trailing_newline_is_stripped(self) -> None:
        # echo/Set-Content 都会带一个行尾换行，令牌本身不含它。
        self.assertEqual(read_token_file(self._write("s3cret\n")), "s3cret")
        self.assertEqual(read_token_file(self._write("  s3cret \r\n")), "s3cret")

    def test_bom_from_an_editor_is_tolerated(self) -> None:
        self.assertEqual(
            read_token_file(self._write("s3cret\n", encoding="utf-8-sig")), "s3cret"
        )

    def test_empty_file_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            read_token_file(self._write("  \n\n"))

    def test_missing_file_raises(self) -> None:
        with self.assertRaises(OSError):
            read_token_file(os.path.join(self._tmp.name, "nope.txt"))


class ResolveTokenTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _write(self, text: str) -> str:
        path = os.path.join(self._tmp.name, "token.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_file_wins_over_the_environment(self) -> None:
        path = self._write("from-file\n")
        with mock.patch.dict(os.environ, {"MODRINTH_TOKEN": "from-env"}, clear=False):
            self.assertEqual(resolve_token(path, "MODRINTH_TOKEN"), "from-file")

    def test_environment_is_the_fallback(self) -> None:
        with mock.patch.dict(os.environ, {"MODRINTH_TOKEN": " from-env "}, clear=False):
            self.assertEqual(resolve_token(None, "MODRINTH_TOKEN"), "from-env")

    def test_blank_environment_means_no_token(self) -> None:
        with mock.patch.dict(os.environ, {"MODRINTH_TOKEN": "   "}, clear=False):
            self.assertIsNone(resolve_token(None, "MODRINTH_TOKEN"))

    def test_nothing_configured(self) -> None:
        with mock.patch.dict(os.environ, {"MODRINTH_TOKEN": ""}, clear=False):
            self.assertIsNone(resolve_token(None, "MODRINTH_TOKEN"))


if __name__ == "__main__":
    unittest.main()
