"""操作日志：格式、降级、开关。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from version_backfill.audit import AuditLog, default_log_path


class AuditLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "nested", "run.jsonl")

    def test_writes_one_json_object_per_line(self) -> None:
        log = AuditLog(self.path)
        log.event("session_start", mode="dry-run", platforms=["modrinth"])
        log.event("apply_result", release_id="1", result="success", verified=True)
        log.close()

        with open(self.path, encoding="utf-8") as handle:
            records = [json.loads(line) for line in handle if line.strip()]

        self.assertEqual([record["event"] for record in records], ["session_start", "apply_result"])
        self.assertEqual(records[0]["mode"], "dry-run")
        self.assertEqual(records[1]["verified"], True)
        for record in records:
            self.assertIn("time", record)

    def test_creates_parent_directories(self) -> None:
        AuditLog(self.path).close()
        self.assertTrue(os.path.exists(self.path))

    def test_disabled_by_flag(self) -> None:
        log = AuditLog(self.path, enabled=False)
        self.assertFalse(log.enabled)
        log.event("session_start")
        log.close()
        self.assertFalse(os.path.exists(self.path))

    def test_disabled_without_path(self) -> None:
        self.assertFalse(AuditLog("").enabled)

    def test_open_failure_degrades_to_stderr(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with mock.patch("builtins.open", side_effect=OSError("denied")):
                log = AuditLog(self.path)
        self.assertFalse(log.enabled)
        self.assertIn("denied", stderr.getvalue())
        # 降级之后继续调用不应该抛异常。
        log.event("session_start")
        log.close()

    def test_unserialisable_values_are_stringified(self) -> None:
        path = os.path.join(self._tmp.name, "objects.jsonl")
        log = AuditLog(path)
        log.event("weird", value=object())
        log.close()
        with open(path, encoding="utf-8") as handle:
            record = json.loads(handle.readline())
        self.assertEqual(record["event"], "weird")
        self.assertIn("object", record["value"])

    def test_default_log_path_shape(self) -> None:
        path = default_log_path()
        self.assertTrue(path.endswith(".jsonl"))
        self.assertIn(os.path.join("logs", "version_backfill"), path)


if __name__ == "__main__":
    unittest.main()
