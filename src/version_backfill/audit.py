"""操作日志：JSON Lines，默认开启。

每条一行，包含时间、事件名和事件字段；不记录任何令牌。
"""

from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime

from .i18n import t


class AuditLog:
    def __init__(self, path: str = "", enabled: bool = True) -> None:
        self.path = path
        self.enabled = bool(enabled and path)
        self._fh = None
        # 平台在各自的线程里写入：不加锁两条记录会交错，日志就不再是逐行 JSON。
        self._lock = threading.Lock()
        if not self.enabled:
            return
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            self._fh = open(path, "a", encoding="utf-8")
        except OSError as exc:
            print(t("audit.open_failed", path=path, error=exc), file=sys.stderr)
            self.enabled = False

    def event(self, name: str, **fields) -> None:
        if not self.enabled or self._fh is None:
            return
        record = {
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "event": name,
        }
        record.update(fields)
        with self._lock:
            if not self.enabled or self._fh is None:
                return
            try:
                self._fh.write(
                    json.dumps(record, ensure_ascii=False, default=str) + "\n"
                )
                self._fh.flush()
            except (OSError, ValueError) as exc:
                print(t("audit.write_failed", error=exc), file=sys.stderr)
                self.enabled = False

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


def default_log_path() -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return os.path.join("logs", "version_backfill", f"{stamp}-{os.getpid()}.jsonl")
