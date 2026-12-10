"""共享解析工具。"""

from __future__ import annotations

import unittest

from version_backfill.util import dedupe, parse_types, split_values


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


class DedupeTests(unittest.TestCase):
    def test_keeps_order_and_drops_duplicates(self) -> None:
        self.assertEqual(dedupe(["b", "a", "b", "c", "a"]), ["b", "a", "c"])
        self.assertEqual(dedupe([]), [])


if __name__ == "__main__":
    unittest.main()
