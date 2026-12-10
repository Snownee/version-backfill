"""命令行解析层：切分、预扫描、必填参数、--version。"""

from __future__ import annotations

import contextlib
import io
import unittest
from unittest import mock

from version_backfill import i18n
from version_backfill._version import __version__
from version_backfill.cli import _parse_targets, _prescan_language, _selection, _split, parse_args
from version_backfill.platforms import available


class SplitTests(unittest.TestCase):
    def test_split_trims_and_drops_empty(self) -> None:
        self.assertEqual(_split("a, b ,, c"), {"a", "b", "c"})
        self.assertEqual(_split("  "), set())


class ParseTargetsTests(unittest.TestCase):
    def test_repeatable_and_comma_separated(self) -> None:
        self.assertEqual(
            _parse_targets(["1.21.4, 1.21.5", "1.21.4"]),
            ["1.21.4", "1.21.5"],
        )

    def test_preserves_order_and_dedupes(self) -> None:
        self.assertEqual(_parse_targets(["b", "a", "b"]), ["b", "a"])

    def test_empty_input_yields_nothing(self) -> None:
        self.assertEqual(_parse_targets(None), [])
        self.assertEqual(_parse_targets([]), [])
        self.assertEqual(_parse_targets(["", " , "]), [])


class PrescanLanguageTests(unittest.TestCase):
    def test_supported_forms(self) -> None:
        self.assertEqual(_prescan_language(["--lang", "zh"]), "zh")
        self.assertEqual(_prescan_language(["--lang=zh"]), "zh")
        self.assertIsNone(_prescan_language([]))

    def test_last_value_wins(self) -> None:
        self.assertEqual(_prescan_language(["--lang", "zh", "--lang", "en"]), "en")

    def test_stops_at_double_dash(self) -> None:
        self.assertIsNone(_prescan_language(["--", "--lang", "zh"]))


class ParseArgsTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_language("en")

    def tearDown(self) -> None:
        i18n.set_language("en")

    def test_target_and_sources_are_required(self) -> None:
        cases = [
            ([], ["--target", "--sources"]),
            (["--target", "1.21.4"], ["--sources"]),
            (["--sources", "1.21.3"], ["--target"]),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as caught:
                        parse_args(argv)
                self.assertEqual(caught.exception.code, 2)
                for name in expected:
                    self.assertIn(name, stderr.getvalue())

    def test_minimal_invocation(self) -> None:
        args = parse_args(["--target", "1.21.4", "--sources", "1.21.3"])
        self.assertEqual(args.target, ["1.21.4"])
        self.assertEqual(args.sources, "1.21.3")
        self.assertEqual(args.platform, "all")
        self.assertFalse(args.dry_run)
        self.assertTrue(args.log)

    def test_version_flag(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as caught:
                parse_args(["--version"])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn(__version__, stdout.getvalue())

    def test_lang_applies_to_the_parser(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit):
                parse_args(
                    [
                        "--lang",
                        "zh",
                        "--target",
                        "1.21.4",
                        "--sources",
                        "1.21.3",
                        "--no-such-option",
                    ]
                )
        self.assertIn("无法识别的参数", stderr.getvalue())

    def test_platform_choices_come_from_the_registry(self) -> None:
        args = parse_args(
            ["--target", "1.21.4", "--sources", "1.21.3", "--platform", available()[0]]
        )
        self.assertEqual(args.platform, available()[0])


class StdioConfigurationTests(unittest.TestCase):
    """回归：argparse 输出之前必须已经配好 stdio。

    Windows 上把输出重定向到非 UTF-8 句柄时（CI 就是这样），`--lang zh --help`
    的中文文案会撞 UnicodeEncodeError 而不是降级为替换字符，因为帮助文本是在
    parse_args 内部写出的。
    """

    class _StrictStream(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.configured = False

        def reconfigure(self, **kwargs) -> None:
            self.configured = True

        def write(self, text: str) -> int:
            if not self.configured:
                raise AssertionError("stdio must be configured before argparse writes")
            return super().write(text)

    def test_version_output_happens_after_stdio_setup(self) -> None:
        stream = self._StrictStream()
        with mock.patch("sys.stdout", stream):
            with self.assertRaises(SystemExit) as caught:
                parse_args(["--version"])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn(__version__, stream.getvalue())

    def test_help_output_happens_after_stdio_setup(self) -> None:
        for language in ("en", "zh"):
            with self.subTest(language=language):
                stream = self._StrictStream()
                with mock.patch("sys.stdout", stream):
                    with self.assertRaises(SystemExit) as caught:
                        parse_args(["--lang", language, "--help"])
                self.assertEqual(caught.exception.code, 0)
                self.assertIn("--target", stream.getvalue())


class SelectionTests(unittest.TestCase):
    def test_all_expands_to_every_platform(self) -> None:
        args = parse_args(["--target", "1.21.4", "--sources", "1.21.3"])
        self.assertEqual(_selection(args), available())

    def test_single_platform(self) -> None:
        args = parse_args(
            ["--target", "1.21.4", "--sources", "1.21.3", "--platform", available()[0]]
        )
        self.assertEqual(_selection(args), [available()[0]])


if __name__ == "__main__":
    unittest.main()
