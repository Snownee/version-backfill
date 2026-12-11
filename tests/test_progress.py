"""进度板：每台平台一行，原地刷新；不往管道里写控制字符。"""

from __future__ import annotations

import io
import os
import re
import unicodedata
import unittest
from unittest import mock

from version_backfill.progress import ProgressBoard

_ESCAPES = re.compile(r"\033\[[0-9;]*[A-Za-z]")


def _visible(text: str) -> str:
    return _ESCAPES.sub("", text)


def _columns(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


class FakeTty(io.StringIO):
    def isatty(self) -> bool:  # type: ignore[override]
        return True


class ProgressBoardTests(unittest.TestCase):
    def test_draws_one_line_per_platform(self) -> None:
        stream = FakeTty()
        board = ProgressBoard(stream, live=True)
        board.update("modrinth", "[Modrinth] 1/2 projects · 0 candidate(s)")
        board.update("curseforge", "[CurseForge] 1/3 projects · 1 candidate(s)")
        self.assertIn("[Modrinth] 1/2 projects", stream.getvalue())
        self.assertIn("[CurseForge] 1/3 projects", stream.getvalue())

    def test_redraw_moves_the_cursor_back_to_the_top_of_the_block(self) -> None:
        stream = FakeTty()
        board = ProgressBoard(stream, live=True)
        board.update("modrinth", "one")
        board.update("curseforge", "two")
        board.update("modrinth", "three")
        # 第二次重绘之前，光标要先退回块首（两行），否则会把别的行覆盖掉。
        self.assertIn("\033[2A", stream.getvalue())
        self.assertIn("three", stream.getvalue())

    def test_close_clears_the_block(self) -> None:
        stream = FakeTty()
        board = ProgressBoard(stream, live=True)
        board.update("modrinth", "one")
        board.close()
        self.assertTrue(stream.getvalue().endswith("\033[1A"))

    def test_a_pipe_gets_nothing_at_all(self) -> None:
        stream = io.StringIO()  # isatty() 为 False
        board = ProgressBoard(stream)
        self.assertFalse(board.live)
        board.update("modrinth", "one")
        board.close()
        self.assertEqual(stream.getvalue(), "")

    def test_close_is_idempotent(self) -> None:
        stream = FakeTty()
        board = ProgressBoard(stream, live=True)
        board.update("modrinth", "one")
        board.close()
        first = stream.getvalue()
        board.close()
        board.update("modrinth", "two")
        self.assertEqual(stream.getvalue(), first)

    def test_write_puts_plain_text_above_the_block(self) -> None:
        # 逐条结果写在进度块下面：块先收起，写完再画回来。
        stream = FakeTty()
        board = ProgressBoard(stream, live=True)
        board.update("modrinth", "status-a")
        board.write("result line")
        raw = stream.getvalue()
        self.assertEqual(raw.count("result line"), 1)
        self.assertGreater(raw.rindex("status-a"), raw.index("result line"))

    def test_write_in_a_pipe_is_plain_text(self) -> None:
        stream = io.StringIO()
        board = ProgressBoard(stream)
        board.write("hello")
        self.assertEqual(stream.getvalue(), "hello\n")

    def test_a_too_wide_line_is_truncated_instead_of_wrapping(self) -> None:
        # 折行会让“块有几行”算错，下一次重绘就会盖掉别的行。
        stream = FakeTty()
        board = ProgressBoard(stream, live=True)
        with mock.patch(
            "version_backfill.progress.shutil.get_terminal_size",
            return_value=os.terminal_size((40, 24)),
        ):
            board.update("modrinth", "[Modrinth] 1/2 · " + "很长的项目名" * 10)
        lines = [line for line in _visible(stream.getvalue()).splitlines() if line]
        self.assertTrue(lines)
        self.assertLessEqual(_columns(lines[-1]), 40)
        self.assertTrue(lines[-1].endswith("…"))


if __name__ == "__main__":
    unittest.main()
