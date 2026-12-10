"""语言检测与消息目录。"""

from __future__ import annotations

import argparse
import os
import string
import unittest
from unittest import mock

from version_backfill import i18n


class NormalizeLanguageTests(unittest.TestCase):
    def test_recognises_common_forms(self) -> None:
        cases = {
            "zh": "zh",
            "zh_CN": "zh",
            "zh_CN.UTF-8": "zh",
            "zh-CN": "zh",
            " ZH ": "zh",
            "zh@modifier": "zh",
            "en": "en",
            "en-US": "en",
            "en_US@euro": "en",
            "Chinese (Simplified)_China": "zh",
            "chinese": "zh",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(i18n.normalize_language(raw), expected)

    def test_unsupported_or_empty(self) -> None:
        for raw in ("de_DE", "fr", "C", "C.UTF-8", "POSIX", "", "   ", None):
            with self.subTest(raw=raw):
                self.assertIsNone(i18n.normalize_language(raw))


class DetectLanguageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = {name: os.environ.get(name) for name in i18n.LANGUAGE_ENV_VARS}
        for name in i18n.LANGUAGE_ENV_VARS:
            os.environ.pop(name, None)

    def tearDown(self) -> None:
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def test_explicit_env_var_wins(self) -> None:
        os.environ["VERSION_BACKFILL_LANG"] = "zh"
        self.assertEqual(i18n.detect_language(), "zh")

    def test_c_locale_means_english(self) -> None:
        os.environ["LC_ALL"] = "C"
        self.assertEqual(i18n.detect_language(), "en")

    def test_language_list_picks_first_supported(self) -> None:
        os.environ["LANGUAGE"] = "de_DE:zh_CN"
        self.assertEqual(i18n.detect_language(), "zh")


class ResolveLanguageTests(unittest.TestCase):
    def test_auto_and_empty_fall_back_to_detection(self) -> None:
        with mock.patch.object(i18n, "detect_language", return_value="zh"):
            self.assertEqual(i18n.resolve_language("auto"), "zh")
            self.assertEqual(i18n.resolve_language(None), "zh")
            self.assertEqual(i18n.resolve_language("  "), "zh")

    def test_unsupported_explicit_value_falls_back_to_english(self) -> None:
        # --lang 的 choices 不会让它进来；这里锁住“未知值不炸”的行为。
        self.assertEqual(i18n.resolve_language("fr"), "en")


class MessageCatalogTests(unittest.TestCase):
    def tearDown(self) -> None:
        i18n.set_language("en")

    def test_every_key_has_all_supported_languages(self) -> None:
        missing = {
            key: sorted(set(i18n.SUPPORTED_LANGUAGES) - set(entry))
            for key, entry in i18n._MESSAGES.items()
            if set(i18n.SUPPORTED_LANGUAGES) - set(entry)
        }
        self.assertEqual(missing, {})

    def test_no_blank_translations(self) -> None:
        for key, entry in i18n._MESSAGES.items():
            for language, text in entry.items():
                with self.subTest(key=key, language=language):
                    self.assertTrue(text.strip(), f"{key}[{language}] is blank")

    def test_translation_placeholders_match_across_languages(self) -> None:
        for key, entry in i18n._MESSAGES.items():
            placeholders = {
                language: _placeholders(text) for language, text in entry.items()
            }
            with self.subTest(key=key):
                self.assertEqual(
                    len({frozenset(value) for value in placeholders.values()}),
                    1,
                    f"placeholders differ: {placeholders}",
                )


def _placeholders(text: str) -> set[str]:
    return {
        name for _, name, _, _ in string.Formatter().parse(text) if name is not None
    }


class TranslateTests(unittest.TestCase):
    def tearDown(self) -> None:
        i18n.set_language("en")

    def test_english_and_chinese(self) -> None:
        i18n.set_language("en")
        self.assertIn("Platform", i18n.t("cli.arg.platform"))
        i18n.set_language("zh")
        self.assertIn("平台", i18n.t("cli.arg.platform"))

    def test_unknown_key_returns_key(self) -> None:
        i18n.set_language("en")
        self.assertEqual(i18n.t("no.such.key"), "no.such.key")
        i18n.set_language("zh")
        self.assertEqual(i18n.t("no.such.key"), "no.such.key")

    def test_format_parameters(self) -> None:
        i18n.set_language("en")
        self.assertIn("Modrinth", i18n.t("platform.account", title="Modrinth", account="x"))

    def test_bad_parameters_do_not_raise(self) -> None:
        i18n.set_language("en")
        text = i18n.t("platform.account")  # 缺参数，应原样返回
        self.assertIn("{title}", text)

    def test_set_language_returns_effective_code(self) -> None:
        self.assertEqual(i18n.set_language("zh"), "zh")
        self.assertEqual(i18n.get_language(), "zh")
        self.assertEqual(i18n.set_language("en"), "en")


class JoinTests(unittest.TestCase):
    def tearDown(self) -> None:
        i18n.set_language("en")

    def test_separators_follow_language(self) -> None:
        i18n.set_language("en")
        self.assertEqual(i18n.join(["a", "b"]), "a, b")
        self.assertEqual(i18n.join(["a", "b"], "stat"), "a; b")
        i18n.set_language("zh")
        self.assertEqual(i18n.join(["a", "b"]), "a、b")
        self.assertEqual(i18n.join(["a", "b"], "phrase"), "a，b")
        self.assertEqual(i18n.join(["a", "b"], "stat"), "a；b")

    def test_unknown_kind_raises(self) -> None:
        with self.assertRaises(ValueError):
            i18n.join(["a"], "nonsense")


class ArgparseTranslationTests(unittest.TestCase):
    def tearDown(self) -> None:
        i18n.set_language("en")

    def test_translation_is_installed_and_restored(self) -> None:
        original = i18n._ARGPARSE_GETTEXT
        if original is None:
            self.skipTest("this Python does not expose argparse._")
        i18n.set_language("zh")
        self.assertIs(argparse._, i18n.t)
        i18n.set_language("en")
        self.assertIs(argparse._, original)


if __name__ == "__main__":
    unittest.main()
