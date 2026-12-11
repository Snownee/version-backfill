"""每个平台一行的进度显示。

扫描阶段一次要跑几十个项目，中间只有网络在忙；没有进度时，一条 `--dry-run` 看起来
就像卡住了。这里给每台平台画一行原地刷新的进度：

    [Modrinth] 7/21 · Jade 🔍 · 候选 3
    [CurseForge] 写入 2/4 · Jade 🔍 / [Fabric 26.1.X] 26.1.11

进度块下面还要继续打印逐条的结果，所以 ``write()`` 会先把块收起来、写完再画回来：
光标在一个共享终端上只有一个，两个平台又在各自的线程里推进，重绘必须在锁里完成。

只在真正的终端上重绘，而且 Windows 控制台要先成功打开 VT 解析：往管道、日志文件或
CI 里写光标控制字符只会得到一堆乱码，那种情况下这里只写普通文本。超宽的行会按显示
宽度截断——折行会让“块有几行”算错，下一次重绘就会盖掉别的行。
"""

from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from threading import Lock


def _vt_capable(stream) -> bool:
    """这个流能不能吃 ANSI 光标控制。Windows 控制台默认不吃，尽力打开。"""
    if os.name != "nt":
        return True
    try:
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(stream.fileno())
        kernel32 = ctypes.windll.kernel32
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING：打开后控制台才解析 \033[... 序列。
        flag = 0x0004
        if mode.value & flag:
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | flag))
    except Exception:
        return False


def _char_width(char: str) -> int:
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _width(text: str) -> int:
    return sum(_char_width(char) for char in text)


def _fit(text: str, width: int) -> str:
    """按显示宽度截断一行；折行会让进度块的行数算错，后续重绘就会错位。"""
    if width <= 0:
        return ""
    if _width(text) <= width:
        return text
    used = 0
    kept: list[str] = []
    for char in text:
        step = _char_width(char)
        if used + step > width - 1:
            break
        kept.append(char)
        used += step
    return "".join(kept) + "…"


class ProgressBoard:
    """一台平台一行、原地刷新的进度板；不是终端时只写普通文本。"""

    def __init__(self, stream=None, live: bool | None = None, lock=None) -> None:
        self._stream = sys.stdout if stream is None else stream
        self._lock = lock if lock is not None else Lock()
        self._lines: dict[str, str] = {}
        self._order: list[str] = []
        #: 已经画出来的行数；重绘前要按它把光标移回块首。
        self._drawn = 0
        self._closed = False
        if live is None:
            live = bool(getattr(self._stream, "isatty", lambda: False)()) and _vt_capable(
                self._stream
            )
        self._live = live

    @property
    def live(self) -> bool:
        return self._live

    def update(self, key: str, text: str) -> None:
        """更新一台平台的进度行；首次出现的 key 决定行的顺序。"""
        with self._lock:
            if self._closed:
                return
            if key not in self._lines:
                self._order.append(key)
            self._lines[key] = text
            if self._live:
                self._redraw()

    def write(self, text: str) -> None:
        """在进度块下面写一段普通输出：块先收起，写完再画回来。"""
        with self._lock:
            if not self._live or self._closed:
                self._stream.write(text + "\n")
                self._stream.flush()
                return
            self._clear_block()
            self._stream.write(text + "\n")
            self._stream.flush()
            self._redraw()

    def close(self) -> None:
        """收起进度块，把光标放回块首，让后续的正常输出从这里接着写。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if not self._live:
                return
            self._clear_block()
            self._stream.flush()

    def _clear_block(self) -> None:
        if not self._drawn:
            return
        self._stream.write(f"\033[{self._drawn}A")
        for _ in range(self._drawn):
            self._stream.write("\033[2K\n")
        self._stream.write(f"\033[{self._drawn}A")
        self._drawn = 0

    def _redraw(self) -> None:
        if self._drawn:
            self._stream.write(f"\033[{self._drawn}A")
        width = max(1, shutil.get_terminal_size(fallback=(80, 24)).columns)
        for key in self._order:
            self._stream.write("\033[2K" + _fit(self._lines[key], width) + "\n")
        self._drawn = len(self._order)
        self._stream.flush()
