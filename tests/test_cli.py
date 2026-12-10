"""命令行解析层：切分、预扫描、必填参数、--version。"""

from __future__ import annotations

import contextlib
import io
import unittest
from unittest import mock

from version_backfill import i18n
from version_backfill._version import __version__
from version_backfill.cli import _parse_targets, _prescan_language, _selection, parse_args
from version_backfill.platforms import available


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

    def test_target_and_source_are_required(self) -> None:
        cases = [
            ([], ["--target", "--source"]),
            (["--target", "1.21.4"], ["--source"]),
            (["--source", "1.21.3"], ["--target"]),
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
        args = parse_args(["--target", "1.21.4", "--source", "1.21.3"])
        self.assertEqual(args.target, ["1.21.4"])
        self.assertEqual(args.source, "1.21.3")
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
                        "--source",
                        "1.21.3",
                        "--no-such-option",
                    ]
                )
        self.assertIn("无法识别的参数", stderr.getvalue())

    def test_platform_choices_come_from_the_registry(self) -> None:
        args = parse_args(
            ["--target", "1.21.4", "--source", "1.21.3", "--platform", available()[0]]
        )
        self.assertEqual(args.platform, available()[0])

    def test_project_filters_are_repeatable_and_comma_separated(self) -> None:
        args = parse_args(
            [
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--project",
                "demo",
                "--project",
                "other,third",
                "--exclude-project",
                "skip-me",
            ]
        )
        self.assertEqual(args.project, ["demo", "other,third"])
        self.assertEqual(args.exclude_project, ["skip-me"])

    def test_unknown_project_type_exits_2(self) -> None:
        # 拼错的类型过去会静默筛出 0 个项目；现在必须当场报错。
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                parse_args(
                    ["--target", "1.21.4", "--source", "1.21.3", "--types", "mods"]
                )
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("mods", stderr.getvalue())

    def test_datapack_is_a_valid_project_type(self) -> None:
        args = parse_args(
            ["--target", "1.21.4", "--source", "1.21.3", "--types", "datapack"]
        )
        self.assertEqual(args.types, "datapack")

    def test_undo_rejects_project_filters(self) -> None:
        # --undo 还原的是日志里记录的内容，项目筛选在它这里没有意义。
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                parse_args(["--undo", "run.jsonl", "--project", "demo"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("--undo", stderr.getvalue())

    def test_undo_rejects_release_filters_too(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                parse_args(["--undo", "run.jsonl", "--version-types", "release"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("--undo", stderr.getvalue())

    def test_metric_and_release_filters_are_parsed(self) -> None:
        args = parse_args(
            [
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--min-downloads",
                "500",
                "--updated-since",
                "2026-01-01",
                "--updated-until",
                "2026-06-30",
                "--version-types",
                "Release,BETA",
            ]
        )
        self.assertEqual(args.min_downloads, 500)
        self.assertEqual(args.version_types, frozenset({"release", "beta"}))
        self.assertEqual(args.time_window.start.day, 1)
        # 上界是“含当天”，所以落在那一天的最后一刻。
        self.assertEqual(args.time_window.end.hour, 23)

    def test_relative_time_bounds_are_resolved(self) -> None:
        args = parse_args(
            [
                "--target",
                "1.21.4",
                "--source",
                "1.21.3",
                "--updated-since",
                "2w",
            ]
        )
        self.assertIsNotNone(args.time_window.start)
        self.assertIsNone(args.time_window.end)
        self.assertTrue(args.time_window.start.tzinfo is not None)

    def test_negative_min_downloads_exits_2(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                parse_args(
                    [
                        "--target",
                        "1.21.4",
                        "--source",
                        "1.21.3",
                        "--min-downloads",
                        "-1",
                    ]
                )
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("--min-downloads", stderr.getvalue())

    def test_unparsable_time_exits_2(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                parse_args(
                    [
                        "--target",
                        "1.21.4",
                        "--source",
                        "1.21.3",
                        "--updated-since",
                        "soon",
                        "--lang",
                        "en",
                    ]
                )
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("cannot parse", stderr.getvalue())

    def test_an_empty_time_range_exits_2(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                parse_args(
                    [
                        "--target",
                        "1.21.4",
                        "--source",
                        "1.21.3",
                        "--updated-since",
                        "2026-06-30",
                        "--updated-until",
                        "2026-01-01",
                        "--lang",
                        "en",
                    ]
                )
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("empty", stderr.getvalue())

    def test_unknown_version_type_exits_2(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                parse_args(
                    [
                        "--target",
                        "1.21.4",
                        "--source",
                        "1.21.3",
                        "--version-types",
                        "stable",
                    ]
                )
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("stable", stderr.getvalue())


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
        args = parse_args(["--target", "1.21.4", "--source", "1.21.3"])
        self.assertEqual(_selection(args), available())

    def test_single_platform(self) -> None:
        args = parse_args(
            ["--target", "1.21.4", "--source", "1.21.3", "--platform", available()[0]]
        )
        self.assertEqual(_selection(args), [available()[0]])


if __name__ == "__main__":
    unittest.main()
