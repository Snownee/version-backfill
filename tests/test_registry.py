"""平台注册表。"""

from __future__ import annotations

import unittest

from version_backfill.platforms import registry
from version_backfill.platforms.base import PlatformAdapter


class _DummyAdapter(PlatformAdapter):
    key = "dummy"
    title = "Dummy"

    def prepare(self) -> str:
        return "dummy"

    def projects(self) -> list:
        return []

    def candidates(self, project, query) -> list:  # type: ignore[override]
        return []

    def apply(self, candidate) -> None:
        return None

    def verify(self, candidate) -> bool:
        return True

    def request_summary(self, candidate) -> str:
        return "PUT /fake"


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._snapshot = dict(registry._REGISTRY)
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        registry._REGISTRY.clear()
        registry._REGISTRY.update(self._snapshot)

    def test_register_and_lookup(self) -> None:
        registry.register(_DummyAdapter)
        self.assertIs(registry.get_platform("dummy"), _DummyAdapter)
        self.assertIn("dummy", registry.available())

    def test_available_preserves_registration_order(self) -> None:
        self.assertEqual(registry.available(), list(self._snapshot))

    def test_missing_key_is_rejected(self) -> None:
        class _NoKey(PlatformAdapter):
            key = ""
            title = "NoKey"

            def prepare(self) -> str:
                return ""

            def projects(self) -> list:
                return []

            def candidates(self, project, query) -> list:  # type: ignore[override]
                return []

            def apply(self, candidate) -> None:
                return None

            def verify(self, candidate) -> bool:
                return True

            def request_summary(self, candidate) -> str:
                return "PUT /fake"

        with self.assertRaises(ValueError):
            registry.register(_NoKey)

    def test_builtin_platforms_are_registered(self) -> None:
        self.assertEqual(set(registry.available()), {"modrinth", "curseforge"})


if __name__ == "__main__":
    unittest.main()
