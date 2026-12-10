"""日志解析：只有确实尝试过写入的记录才需要还原。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from version_backfill.undo import UndoError, attempted_count, load_records, undoable_events


def record(event: str, **fields) -> dict:
    return {"time": "2026-12-11T02:00:00+08:00", "event": event, **fields}


def candidate(release_id: str = "r1", platform: str = "modrinth", **overrides) -> dict:
    fields = {
        "platform": platform,
        "project_id": "p1",
        "project": "Demo",
        "release_id": release_id,
        "release": "1.0",
        "current": ["1.21.3"],
        "planned": ["1.21.3", "1.21.4"],
        "payload": {"game_versions": ["1.21.3", "1.21.4"]},
        "revert": {"game_versions": ["1.21.3"]},
    }
    fields.update(overrides)
    return record("candidate", **fields)


class LoadRecordsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "run.jsonl")

    def _write(self, text: str) -> str:
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return self.path

    def test_reads_json_lines_and_skips_blank_lines(self) -> None:
        path = self._write(
            json.dumps(record("session_start"))
            + "\n\n"
            + json.dumps(record("session_end"))
            + "\n"
        )
        self.assertEqual(
            [item["event"] for item in load_records(path)],
            ["session_start", "session_end"],
        )

    def test_bad_line_reports_its_number(self) -> None:
        path = self._write(json.dumps(record("session_start")) + "\n{not json}\n")
        with self.assertRaises(UndoError) as caught:
            load_records(path)
        self.assertIn("line 2", str(caught.exception))

    def test_non_object_line_is_rejected(self) -> None:
        path = self._write("[1, 2, 3]\n")
        with self.assertRaises(UndoError) as caught:
            load_records(path)
        self.assertIn("not a JSON object", str(caught.exception))

    def test_empty_log_is_rejected(self) -> None:
        path = self._write("\n\n")
        with self.assertRaises(UndoError):
            load_records(path)

    def test_missing_file_is_reported(self) -> None:
        with self.assertRaises(UndoError):
            load_records(os.path.join(self._tmp.name, "nope.jsonl"))

    def test_unrelated_json_is_not_accepted_as_a_log(self) -> None:
        # 能解析但不是日志：里面没有事件，交给上层判定“没有可还原内容”。
        path = self._write(json.dumps({"hello": "world"}) + "\n")
        self.assertEqual(undoable_events(load_records(path)), [])

    def test_bom_from_an_editor_is_tolerated(self) -> None:
        # 记事本 / PowerShell 重写日志时会加 BOM，不能因此判定日志损坏。
        with open(self.path, "w", encoding="utf-8-sig") as handle:
            handle.write(json.dumps(record("session_start")) + "\n")
        self.assertEqual(len(load_records(self.path)), 1)


class UndoableEventsTests(unittest.TestCase):
    def test_only_attempted_writes_are_returned(self) -> None:
        records = [
            record("session_start", mode="apply"),
            candidate("r1"),
            candidate("r2"),
            record("apply_start", platform="modrinth", release_id="r1"),
            record("apply_result", platform="modrinth", release_id="r1", result="success"),
            record("session_end", exit_code=0),
        ]
        events = undoable_events(records)
        self.assertEqual([event["release_id"] for event in events], ["r1"])
        self.assertEqual(events[0]["apply_result"], "success")

    def test_nothing_attempted(self) -> None:
        records = [candidate("r1"), record("cancelled")]
        self.assertEqual(undoable_events(records), [])

    def test_first_record_per_release_wins(self) -> None:
        records = [
            candidate("r1", planned=["1.21.3"]),
            record("apply_start", platform="modrinth", release_id="r1"),
            candidate("r1", planned=["1.21.3", "1.21.4"]),
        ]
        events = undoable_events(records)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["planned"], ["1.21.3"])

    def test_different_platforms_are_distinct(self) -> None:
        records = [
            candidate("1", platform="modrinth"),
            candidate("1", platform="curseforge"),
            record("apply_start", platform="modrinth", release_id="1"),
            record("apply_start", platform="curseforge", release_id="1"),
        ]
        self.assertEqual(
            sorted(event["platform"] for event in undoable_events(records)),
            ["curseforge", "modrinth"],
        )

    def test_attempted_count(self) -> None:
        records = [
            record("apply_start", platform="modrinth", release_id="r1"),
            record("apply_start", platform="modrinth", release_id="r1"),
            record("apply_start", platform="curseforge", release_id="r2"),
        ]
        self.assertEqual(attempted_count(records), 2)


if __name__ == "__main__":
    unittest.main()
