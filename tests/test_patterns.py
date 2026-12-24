"""Tests for pattern keys and first-seen error patterns."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

import logwatcher
from logwatcher.parser import LogRecord, parse_log
from logwatcher.patterns import (
    NUMBER_PLACEHOLDER,
    TIMESTAMP_PLACEHOLDER,
    UUID_PLACEHOLDER,
    NewPattern,
    PatternReport,
    detect_new_patterns,
    normalize_message,
    pattern_key,
)
from logwatcher.spikes import detect_spikes

NOON = datetime(2024, 3, 1, 12, 0, tzinfo=UTC)
FIXTURES = Path(__file__).parent / "fixtures"


def _record(
    message: str,
    *,
    kind: str = "error",
    level: str = "ERROR",
    error_type: str | None = None,
    exception: str | None = None,
    timestamp: datetime | None = NOON,
    raw: str | None = None,
) -> LogRecord:
    return LogRecord(
        timestamp=timestamp,  # type: ignore[arg-type]
        level=level,
        message=message,
        raw=message if raw is None else raw,
        kind=kind,  # type: ignore[arg-type]
        error_type=error_type,
        exception=exception,
    )


def test_empty_input() -> None:
    assert detect_new_patterns([]) == PatternReport(())
    records, skipped = parse_log(FIXTURES / "empty.log")
    assert records == []
    assert skipped == 0
    assert detect_new_patterns(records) == PatternReport(())


def test_first_seen_is_new_and_repeats_only_increase_the_count() -> None:
    records = [
        _record("connection refused"),
        _record("connection refused"),
        _record("disk full"),
        _record("connection refused"),
    ]
    report = detect_new_patterns(records)
    assert report.new_patterns == (
        NewPattern("connection refused", 3, NOON),
        NewPattern("disk full", 1, NOON),
    )


def test_a_single_occurrence_is_still_new() -> None:
    report = detect_new_patterns([_record("worker crashed")])
    assert report.new_patterns == (NewPattern("worker crashed", 1, NOON),)
    # One window is never a spike, and the pattern is still reported.
    assert detect_spikes([_record("worker crashed")]).spikes == ()


def test_messages_that_differ_only_by_an_id_share_a_key() -> None:
    left = _record("user 12 not found")
    right = _record("user 99 not found")
    assert pattern_key(left) == pattern_key(right)
    assert pattern_key(left) == f"user {NUMBER_PLACEHOLDER} not found"
    report = detect_new_patterns([left, right])
    assert report.new_patterns == (
        NewPattern(f"user {NUMBER_PLACEHOLDER} not found", 2, NOON),
    )


def test_messages_that_differ_only_by_a_timestamp_share_a_key() -> None:
    left = _record("deadline 2024-03-01T12:00:00Z missed")
    right = _record("deadline 2024-03-01T12:05:00+00:00 missed")
    assert pattern_key(left) == pattern_key(right)
    assert pattern_key(left) == f"deadline {TIMESTAMP_PLACEHOLDER} missed"


def test_uuid_in_the_message_is_one_placeholder() -> None:
    left = _record("job 550e8400-e29b-41d4-a716-446655440000 failed")
    right = _record("job 123e4567-e89b-12d3-a456-426614174000 failed")
    assert pattern_key(left) == pattern_key(right)
    assert pattern_key(left) == f"job {UUID_PLACEHOLDER} failed"
    # The UUID is not broken into separate number tokens.
    assert NUMBER_PLACEHOLDER not in pattern_key(left)


def test_different_exception_classes_do_not_share_a_key() -> None:
    value_error = _record("ValueError: invalid literal for int() with base 10: 'x'")
    key_error = _record("KeyError: 'user'")
    assert pattern_key(value_error) == "ValueError"
    assert pattern_key(key_error) == "KeyError"
    report = detect_new_patterns([value_error, key_error, value_error])
    assert [item.pattern for item in report.new_patterns] == ["ValueError", "KeyError"]
    assert [item.count for item in report.new_patterns] == [2, 1]


def test_dotted_exception_class_in_the_message() -> None:
    record = _record("java.lang.NullPointerException: Cannot invoke method")
    assert pattern_key(record) == "java.lang.NullPointerException"


def test_bare_exception_error_and_fault_class_names() -> None:
    exception = _record("Exception: database unavailable")
    other = _record("Exception: connection closed")
    error = _record("Error: disk failed")
    fault = _record("Fault: sensor offline")
    assert pattern_key(exception) == "Exception"
    assert pattern_key(other) == "Exception"
    assert pattern_key(error) == "Error"
    assert pattern_key(fault) == "Fault"
    report = detect_new_patterns([exception, other, error, fault])
    assert [item.pattern for item in report.new_patterns] == [
        "Exception",
        "Error",
        "Fault",
    ]
    assert [item.count for item in report.new_patterns] == [2, 1, 1]


def test_qualified_bare_exception_class_name() -> None:
    record = _record("System.Exception: operation failed")
    assert pattern_key(record) == "System.Exception"
    dotted = _record("java.lang.Exception: boom")
    assert pattern_key(dotted) == "java.lang.Exception"


def test_lowercase_error_words_are_not_exception_classes() -> None:
    lowered = _record("error: connection refused")
    assert pattern_key(lowered) == "error: connection refused"
    assert pattern_key(_record("connection refused")) == "connection refused"
    # The HTTP reason phrase ends in Error, and that is not a class name.
    assert pattern_key(_record("HTTP 500 Internal Server Error")) == "HTTP 500"


def test_error_type_field_wins_over_the_message() -> None:
    record = _record(
        "user 12 not found",
        error_type="UserMissing",
        exception="KeyError",
    )
    assert pattern_key(record) == "UserMissing"


def test_exception_field_is_used_when_error_type_is_absent() -> None:
    record = _record("user 12 not found", exception="LookupError")
    assert pattern_key(record) == "LookupError"


def test_json_fields_are_read_from_the_line() -> None:
    lines = [
        '{"ts": "2024-03-01T12:00:00Z", "level": "ERROR", '
        '"message": "user 12 missing", "error_type": "UserMissing"}',
        '{"ts": "2024-03-01T12:00:01Z", "level": "ERROR", '
        '"message": "user 99 missing", "error_type": "UserMissing"}',
        '{"ts": "2024-03-01T12:00:02Z", "level": "ERROR", '
        '"message": "boom", "exception": "RuntimeError"}',
    ]
    records = parse_log(lines).records
    assert records[0].error_type == "UserMissing"
    assert records[2].exception == "RuntimeError"
    report = detect_new_patterns(records)
    assert report.new_patterns == (
        NewPattern("UserMissing", 2, records[0].timestamp),
        NewPattern("RuntimeError", 1, records[2].timestamp),
    )


def test_blank_json_fields_fall_through_to_the_message() -> None:
    line = (
        '{"ts": "2024-03-01T12:00:00Z", "level": "ERROR", '
        '"message": "disk full", "error_type": "  ", "exception": ""}'
    )
    record = parse_log([line]).records[0]
    assert record.error_type is None
    assert record.exception is None
    assert pattern_key(record) == "disk full"


def test_non_string_json_fields_are_ignored() -> None:
    line = (
        '{"ts": "2024-03-01T12:00:00Z", "level": "ERROR", '
        '"message": "disk full", "error_type": 12, "exception": null}'
    )
    record = parse_log([line]).records[0]
    assert record.error_type is None
    assert record.exception is None
    assert pattern_key(record) == "disk full"


def test_http_5xx_token_is_the_key() -> None:
    first = _record("GET /checkout failed with HTTP 503")
    second = _record("upstream returned status 503")
    third = _record("HTTP 500 Internal Server Error")
    assert pattern_key(first) == "HTTP 503"
    assert pattern_key(second) == "HTTP 503"
    assert pattern_key(third) == "HTTP 500"
    report = detect_new_patterns([first, second, third])
    assert report.new_patterns == (
        NewPattern("HTTP 503", 2, NOON),
        NewPattern("HTTP 500", 1, NOON),
    )


def test_bare_5xx_with_a_reason_phrase_is_a_status() -> None:
    assert pattern_key(_record("503 Service Unavailable")) == "HTTP 503"


def test_a_plain_500_is_not_treated_as_an_http_status() -> None:
    record = _record("retried 500 times")
    assert pattern_key(record) == f"retried {NUMBER_PLACEHOLDER} times"


def test_exception_class_wins_over_an_http_status() -> None:
    record = _record("HTTPError: HTTP 502 from payments")
    assert pattern_key(record) == "HTTPError"


def test_fallback_normalized_message() -> None:
    record = _record("order 18 failed")
    assert pattern_key(record) == f"order {NUMBER_PLACEHOLDER} failed"
    assert normalize_message("order 18 failed") == pattern_key(record)


def test_warnings_and_context_are_not_patterns() -> None:
    records = [
        _record("queue delay", kind="warning", level="WARNING"),
        _record("ready", kind="context", level="INFO"),
        _record("disk full"),
    ]
    report = detect_new_patterns(records)
    assert report.new_patterns == (NewPattern("disk full", 1, NOON),)


def test_first_seen_order_follows_the_stream() -> None:
    later = datetime(2024, 3, 1, 12, 5, tzinfo=UTC)
    records = [
        _record("timeout", timestamp=later),
        _record("disk full", timestamp=NOON),
    ]
    report = detect_new_patterns(records)
    assert [item.pattern for item in report.new_patterns] == ["timeout", "disk full"]
    assert report.new_patterns[0].first_seen == later


def test_text_lines_have_no_structured_fields() -> None:
    record = parse_log(["2024-03-01T12:00:00Z ERROR connection refused"]).records[0]
    assert record.error_type is None
    assert record.exception is None
    assert pattern_key(record) == "connection refused"


def test_empty_error_message_is_one_pattern() -> None:
    report = detect_new_patterns([_record(""), _record("")])
    assert report.new_patterns == (NewPattern("", 2, NOON),)


def test_findings_are_frozen() -> None:
    report = detect_new_patterns([_record("disk full")])
    with pytest.raises(AttributeError):
        setattr(report.new_patterns[0], "count", 0)


def test_detect_new_patterns_is_exported_from_the_package() -> None:
    assert logwatcher.detect_new_patterns is detect_new_patterns
    assert logwatcher.pattern_key is pattern_key
    assert logwatcher.normalize_message is normalize_message
    assert logwatcher.NewPattern is NewPattern
    assert logwatcher.PatternReport is PatternReport


def test_calling_twice_returns_the_same_report() -> None:
    records = [_record("disk full"), _record("disk full")]
    assert detect_new_patterns(records) == detect_new_patterns(records)
    assert detect_new_patterns(iter(records)) == detect_new_patterns(records)
