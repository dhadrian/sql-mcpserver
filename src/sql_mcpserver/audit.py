"""Write log: one JSON line per write attempt (successful or not)."""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from typing import Any, Iterator

MAX_VALUE_CHARS = 200
MAX_ROWS_LOGGED = 50


def _shorten(value: Any) -> Any:
    if isinstance(value, str):
        return value if len(value) <= MAX_VALUE_CHARS else value[:MAX_VALUE_CHARS] + f"...(+{len(value) - MAX_VALUE_CHARS} chars)"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(value))} bytes>"
    if isinstance(value, dict):
        return {str(k): _shorten(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        items = [_shorten(v) for v in value[:MAX_ROWS_LOGGED]]
        if len(value) > MAX_ROWS_LOGGED:
            items.append(f"...(+{len(value) - MAX_ROWS_LOGGED} more)")
        return items
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value)


class AuditLog:
    """Appends JSON lines to ``path`` (rotated at 10 MB, 5 backups). A no-op when ``path`` is None."""

    def __init__(self, path: str | None = None):
        self.path = path
        self._logger: logging.Logger | None = None
        self._handler: logging.Handler | None = None
        if path:
            self._handler = RotatingFileHandler(path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
            self._handler.setFormatter(logging.Formatter("%(message)s"))
            self._logger = logging.getLogger(f"sql_mcpserver.audit.{id(self)}")
            self._logger.propagate = False
            self._logger.setLevel(logging.INFO)
            self._logger.addHandler(self._handler)

    @property
    def enabled(self) -> bool:
        return self._logger is not None

    def write(self, entry: dict[str, Any]) -> None:
        if self._logger is None:
            return
        line = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"), **entry}
        self._logger.info(json.dumps(_shorten(line), default=str, ensure_ascii=False))

    @contextmanager
    def record(self, tool: str, **fields: Any) -> Iterator[dict[str, Any]]:
        """Log one operation. The caller may add keys (e.g. ``rowcount``, ``sql``) to the yielded dict."""
        entry: dict[str, Any] = {"tool": tool, **{k: v for k, v in fields.items() if v is not None}}
        start = time.perf_counter()
        try:
            yield entry
        except Exception as exc:
            entry["status"] = "error"
            entry["error"] = f"{type(exc).__name__}: {exc}"[:1000]
            raise
        else:
            entry["status"] = "ok"
        finally:
            entry["duration_ms"] = round((time.perf_counter() - start) * 1000, 1)
            self.write(entry)

    def close(self) -> None:
        if self._logger and self._handler:
            self._logger.removeHandler(self._handler)
            self._handler.close()
            self._logger = None
