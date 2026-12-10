"""共享解析工具。"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from version_backfill.util import (
    dedupe,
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


class DedupeTests(unittest.TestCase):
    def test_keeps_order_and_drops_duplicates(self) -> None:
        self.assertEqual(dedupe(["b", "a", "b", "c", "a"]), ["b", "a", "c"])
        self.assertEqual(dedupe([]), [])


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
