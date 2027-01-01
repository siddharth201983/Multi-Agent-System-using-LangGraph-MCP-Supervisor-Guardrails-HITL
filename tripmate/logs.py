"""Structured (JSON) logs with the run ID on every line.

Each log line is one JSON object, so CloudWatch Logs Insights can filter it:
``filter run_id = "run-..."`` pulls out one user's whole run in seconds.

The run ID and owner live in context variables. ``bind_run()`` sets them once
when a run starts, and every log line written inside that run (including from
graph nodes running as separate asyncio tasks) carries them automatically.

Never log prompts, user text or model output at INFO: they can hold personal
data. Log IDs, counts, timings and error types instead.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

run_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("run_id", default="")
owner_var: contextvars.ContextVar[str] = contextvars.ContextVar("owner", default="")

# Attributes every LogRecord has; anything else came from ``extra=...``.
_STANDARD_ATTRS = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys() | {"message", "asctime", "taskName"}
)


# Last line of defence: whatever an exception or a third-party message
# contains, these never reach a log line. (Tool errors can echo a request URL,
# and some APIs put the key in the URL: appid=..., access_key=...)
_REDACTIONS = [
    (
        re.compile(r"(?i)\b(appid|access_key|api_key|apikey|key|token|secret|password|tavilyApiKey)=[^&\s\"']+"),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\b(x-api-key|authorization)([\"']?\s*[:=]\s*[\"']?)[^\"'\s,}]+"), r"\1\2[REDACTED]"),
    (re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\btvly-[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    # LLM gateway keys (sk-...), and the masked tail LiteLLM puts in its errors (sk-...z7OA).
    (re.compile(r"\bsk-(?:\.\.\.)?[A-Za-z0-9_-]{4,}"), "[REDACTED]"),
]


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def owner_hash(owner: str) -> str:
    """A short, stable stand-in for a user ID, so logs don't carry the raw ID."""
    return hashlib.sha256(owner.encode()).hexdigest()[:12] if owner else ""


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        if run_id := run_id_var.get():
            line["run_id"] = run_id
        if owner := owner_var.get():
            line["owner"] = owner_hash(owner)
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS and not key.startswith("_"):
                line[key] = redact(value) if isinstance(value, str) else value
        if record.exc_info:
            line["error_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
            line["traceback"] = redact(self.formatException(record.exc_info))
        return json.dumps(line, default=str)


class RedactingFormatter(logging.Formatter):
    """The plain-text format (local runs), with the same redaction."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(log_format: str = "json", level: str = "INFO") -> None:
    """Configure the root logger once (idempotent)."""
    root = logging.getLogger()
    handler = logging.StreamHandler(sys.stdout)
    if log_format == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.handlers[:] = [handler]
    root.setLevel(level)
    # Chatty libraries: keep their warnings, drop their per-request info lines.
    for name in ("httpx", "botocore", "urllib3", "mcp", "anthropic"):
        logging.getLogger(name).setLevel(logging.WARNING)


@contextmanager
def bind_run(run_id: str, owner: str = "") -> Iterator[None]:
    """Attach a run ID (and owner) to every log line written inside the block."""
    run_token = run_id_var.set(run_id)
    owner_token = owner_var.set(owner)
    try:
        yield
    finally:
        run_id_var.reset(run_token)
        owner_var.reset(owner_token)
