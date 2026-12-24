"""Watch logs and report notable events.

``parse_log`` reads a text log or a JSON Lines log into structured records.
``detect_spikes`` flags a sudden burst of errors and reports a steady high
rate as repeated. ``detect_new_patterns`` reports an error pattern the first
time its key appears. The ``logwatcher`` command scans saved logs and can
follow a file as it grows.
"""

from __future__ import annotations

from logwatcher.parser import LogRecord, ParseError, ParseResult, parse_log
from logwatcher.patterns import (
    NewPattern,
    PatternReport,
    detect_new_patterns,
    normalize_message,
    pattern_key,
)
from logwatcher.spikes import (
    DEFAULT_MIN_COUNT,
    DEFAULT_MULTIPLIER,
    DEFAULT_WINDOW,
    RepeatedType,
    Spike,
    SpikeReport,
    detect_spikes,
)

__all__ = [
    "DEFAULT_MIN_COUNT",
    "DEFAULT_MULTIPLIER",
    "DEFAULT_WINDOW",
    "LogRecord",
    "NewPattern",
    "ParseError",
    "ParseResult",
    "PatternReport",
    "RepeatedType",
    "Spike",
    "SpikeReport",
    "detect_new_patterns",
    "detect_spikes",
    "normalize_message",
    "parse_log",
    "pattern_key",
    "__version__",
]

__version__ = "1.0.0"
