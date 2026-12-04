"""Structured JSON logging.

BAYAAN_MASTER_SPEC.md §197 requires logs as a reliability deliverable.
Every log line is a single JSON object so it can be ingested by any
log pipeline without pattern parsing.

BUG-TOKEN-003: log output is also a secret boundary. A browser cannot set an
``Authorization`` header on a WebSocket, so tokens historically travelled in the
query string - and uvicorn's access log writes the full request target. The
transport now uses ``Sec-WebSocket-Protocol`` (never logged), and
:class:`RedactCredentialsFilter` scrubs anything that still carries a token (the
MJPEG ``<img>`` stream must use a query string).
"""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any

# ``?token=...`` / ``&token=...`` in a URL or request target.
_TOKEN_IN_URL = re.compile(r"(?i)(token=)[^&\s\"']+")
# The WebSocket subprotocol carrier, should a stack ever log offered protocols.
_TOKEN_SUBPROTOCOL = re.compile(r"(?i)(bayaan\.token\.)[^\s,]+")


class RedactCredentialsFilter(logging.Filter):
    """Remove bearer/visitor tokens from every record this logger emits."""

    @staticmethod
    def _scrub(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        value = _TOKEN_IN_URL.sub(r"\1***", value)
        return _TOKEN_SUBPROTOCOL.sub(r"\1***", value)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._scrub(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(self._scrub(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: self._scrub(v) for k, v in record.args.items()}
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        # Allow structured fields via `extra={"event": ..., "data": ...}`
        if hasattr(record, "event"):
            payload["event"] = record.event
        if hasattr(record, "data"):
            payload["data"] = record.data
        return json.dumps(payload, ensure_ascii=False, default=str)


def _access_redactor() -> RedactCredentialsFilter:
    return RedactCredentialsFilter()


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    redactor = _access_redactor()
    handler.addFilter(redactor)
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    # uvicorn installs its OWN handlers, so the filter must sit on its loggers
    # (a handler filter would not reach them).
    for name in ("uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(name)
        if redactor not in logger.filters:
            logger.addFilter(redactor)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
