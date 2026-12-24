"""Normalize error messages and report a pattern the first time it appears.

``pattern_key`` turns one error record into a stable key. The key prefers
an explicit ``error_type`` field, then an ``exception`` field, then an
exception class name in the message, then an HTTP 5xx status, then the
message with UUIDs, timestamps, and digit runs replaced by placeholders.

``detect_new_patterns`` walks records in order. The first error whose key
has not been seen in this pass is a new pattern, even when that key
appears only once. Later errors with the same key add to its count and
are not reported again. Warnings and context lines are ignored.

This pass does not look at windows, baselines, or spike thresholds. A
brand-new error is reported even when spike detection would stay quiet.

Only the Python standard library is used.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from logwatcher.parser import LogRecord

# Placeholders written into a normalized message. Distinct tokens keep a
# UUID, a timestamp, and a plain id from collapsing into one another.
UUID_PLACEHOLDER = "<uuid>"
TIMESTAMP_PLACEHOLDER = "<timestamp>"
NUMBER_PLACEHOLDER = "<n>"

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)

# A timestamp sitting inside the message, not the log line's own clock.
_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
    r"(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\b"
)

_NUMBER_RE = re.compile(r"\d+")

# Exception class names in a message. A prefixed name such as ValueError
# or java.lang.NullPointerException matches on its own. Bare Exception,
# Error, and Fault match when a colon follows, including qualified forms
# such as System.Exception. The colon keeps "Internal Server Error" from
# looking like a class name. Lowercase words such as "error" and
# "connection refused" do not match.
_EXCEPTION_RE = re.compile(
    r"\b("
    r"(?:[A-Za-z_][\w]*\.)+(?:[A-Z][A-Za-z0-9_]*)?(?:Error|Exception|Fault)"
    r"|"
    r"(?:Error|Exception|Fault)(?=\s*:)"
    r"|"
    r"[A-Z][A-Za-z0-9_]+(?:Error|Exception|Fault)"
    r")\b"
)

# A 5xx status named as HTTP, a status code, or a bare code plus the
# usual reason phrase. A lone 500 in "retried 500 times" is not a status.
_HTTP_5XX_RE = re.compile(
    r"(?:"
    r"\bHTTP(?:/\d(?:\.\d+)?)?\s+"
    r"|\bstatus(?:[_\s-]?code)?\s*[=:]?\s*"
    r"|\bcode\s*[=:]?\s*"
    r")"
    r"(5\d{2})\b"
    r"|"
    r"\b(5\d{2})\s+(?:"
    r"Internal Server Error|Not Implemented|Bad Gateway|"
    r"Service Unavailable|Gateway Timeout|HTTP Version Not Supported|"
    r"Variant Also Negotiates|Insufficient Storage|Loop Detected|"
    r"Not Extended|Network Authentication Required"
    r")\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class NewPattern:
    """One error pattern, counted from its first appearance in the stream.

    ``pattern`` is the key from ``pattern_key``. ``count`` is how many
    error records shared that key, including the first one. ``first_seen``
    is the timestamp of that first record, or ``None`` when the record
    had no timestamp.
    """

    pattern: str
    count: int
    first_seen: datetime | None = None


@dataclass(frozen=True)
class PatternReport:
    """New patterns found in one pass, in first-seen order."""

    new_patterns: tuple[NewPattern, ...]


def pattern_key(record: LogRecord) -> str:
    """Return the pattern key for one record.

    The record's kind is not checked here. Callers that want errors only
    skip warnings and context before calling this.
    """
    if record.error_type:
        return record.error_type
    if record.exception:
        return record.exception
    exception_name = _exception_class(record.message)
    if exception_name is not None:
        return exception_name
    status = _http_5xx(record.message)
    if status is not None:
        return f"HTTP {status}"
    return normalize_message(record.message)


def normalize_message(message: str) -> str:
    """Replace UUIDs, timestamps, and digit runs with placeholders.

    UUIDs are replaced first so their hex digits are not split into
    separate number tokens. Timestamps are replaced next, then any
    remaining digit run.
    """
    text = _UUID_RE.sub(UUID_PLACEHOLDER, message)
    text = _TIMESTAMP_RE.sub(TIMESTAMP_PLACEHOLDER, text)
    return _NUMBER_RE.sub(NUMBER_PLACEHOLDER, text)


def detect_new_patterns(records: Iterable[LogRecord]) -> PatternReport:
    """Report each error pattern the first time its key appears.

    ``records`` is read once, in the order given. The first error for a
    key is new. Later errors with that key increase ``count``. An empty
    input, or an input with no errors, returns an empty report.
    """
    order: list[str] = []
    counts: dict[str, int] = {}
    first_seen: dict[str, datetime | None] = {}
    for record in records:
        if record.kind != "error":
            continue
        key = pattern_key(record)
        if key not in counts:
            order.append(key)
            counts[key] = 1
            first_seen[key] = record.timestamp
            continue
        counts[key] += 1
    found = tuple(
        NewPattern(
            pattern=key,
            count=counts[key],
            first_seen=first_seen[key],
        )
        for key in order
    )
    return PatternReport(found)


def _exception_class(message: str) -> str | None:
    """Return the first exception class name in ``message``, if any."""
    match = _EXCEPTION_RE.search(message)
    if match is None:
        return None
    return match.group(1)


def _http_5xx(message: str) -> str | None:
    """Return a 5xx status from ``message``, if the text names one."""
    match = _HTTP_5XX_RE.search(message)
    if match is None:
        return None
    return match.group(1) or match.group(2)
