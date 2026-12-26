"""Follow a log as it grows and report spikes when windows close.

Each error line is printed when it arrives. The first time an error
pattern key appears, a new-pattern line is printed as well. Later lines
with the same key are not announced again.

The default reader polls the file by name. A renamed or replaced file is
picked up from the new contents, and a file that shrinks is read again
from the start. Partial lines wait for a newline. ``time.sleep`` is the
default pause between polls. Tests pass their own ``clock``, ``sleep``,
and ``reader`` so they do not wait on wall time.

A window is closed when ``clock`` is at or past that window's end. Spike
detection then runs on the closed windows only, so a burst still inside
the current window is not reported yet. Error lines are reported as soon
as they are complete. Records are kept for the life of the process,
because a later window is compared with the earlier ones.

Only the Python standard library is used.
"""

from __future__ import annotations

import codecs
import json
import math
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Protocol

from logwatcher.parser import LogRecord, ParseError, parse_log
from logwatcher.patterns import NewPattern, pattern_key
from logwatcher.spikes import (
    DEFAULT_WINDOW,
    RepeatedType,
    Spike,
    detect_spikes,
    window_for,
)

# Enough of the file's prefix to notice a rewrite that never shrank below
# the offset we had already read (copytruncate that grew again).
_HEAD_BYTES = 256


class LineReader(Protocol):
    """Something that yields completed lines as they become available."""

    def poll(self) -> list[str]:
        """Return lines finished since the last poll. Empty when none."""

    def close(self) -> None:
        """Release whatever the reader is holding."""


class FileTail:
    """Read new lines from a path, following truncation and replacement.

    The path is followed by name. When that path points at a new file, or
    the bytes at the start of the file change, or the file shrinks below
    the offset already read, the next poll returns the new contents from
    the beginning. A line without a newline yet is held until it finishes
    or the file is replaced.

    The first time an existing file is opened, the read starts at the end
    unless ``from_start`` is set. A file that appears later is read from
    the beginning, because none of it was skipped on purpose.
    """

    def __init__(self, path: str | Path, *, from_start: bool = False) -> None:
        self.path = Path(path)
        # Seek to the end only for a file that is already there. If it is
        # missing, or it disappears before the first read, the bytes that
        # show up later are new and should not be skipped.
        self._start_at_end = not from_start and self.path.is_file()
        self._identity: tuple[int, int] | None = None
        self._position = 0
        self._partial = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._head = b""
        self._saw_file = False
        self._reset = False

    def poll(self) -> list[str]:
        """Return newly completed lines, possibly none."""
        try:
            opened = self.path.open("rb")
        except FileNotFoundError:
            self._start_at_end = False
            self.close()
            return []
        except PermissionError as exc:
            if not self._saw_file:
                raise PermissionError(f"Cannot read log file: {self.path}") from exc
            # A temporary sharing restriction says nothing about the contents.
            # Keep the offset, decoder and partial line; the next successful
            # _sync still detects a real replacement, rewrite or truncation.
            return []

        # Windows can deny replacements while a file is open. Keep the stream
        # state in memory and release the file handle before the next poll.
        with opened:
            self._sync(opened)
            chunk = opened.read()
            self._position = opened.tell()
            if chunk and len(self._head) < _HEAD_BYTES:
                opened.seek(0)
                self._head = opened.read(_HEAD_BYTES)
        text = self._decoder.decode(chunk)
        return self._completed_lines(text)

    def close(self) -> None:
        """Forget the current stream so a later poll reads it again."""
        self._identity = None
        self._position = 0
        self._partial = ""
        self._decoder.reset()
        self._head = b""

    def take_reset(self) -> bool:
        """Return whether the file was replaced or truncated since last time.

        The flag is cleared. A reset means the lines from this poll belong
        to a new byte stream, so earlier records are not part of that file
        anymore.
        """
        happened = self._reset
        self._reset = False
        return happened

    def _sync(self, opened: BinaryIO) -> None:
        """Seek to the previous offset or start reading a new stream."""
        stat = os.fstat(opened.fileno())
        identity = (stat.st_dev, stat.st_ino)
        head = opened.read(_HEAD_BYTES)
        # The prefix also detects files that were rewritten and grew past our
        # previous offset before we had a chance to observe the truncation.
        if (
            identity != self._identity
            or stat.st_size < self._position
            or not head.startswith(self._head)
        ):
            self._position = opened.seek(0, os.SEEK_END) if self._start_at_end else 0
            self._partial = ""
            self._decoder.reset()
            self._reset |= self._saw_file
        self._identity = identity
        self._head = head
        self._saw_file = True
        self._start_at_end = False
        opened.seek(self._position)

    def _completed_lines(self, text: str) -> list[str]:
        """Split ``text`` on newlines and keep an unfinished tail."""
        if text == "":
            return []
        parts = (self._partial + text).split("\n")
        self._partial = parts.pop()
        return [part[:-1] if part.endswith("\r") else part for part in parts]

class _State:
    """Records seen so far, and which findings were already printed."""

    def __init__(self) -> None:
        self.records: list[LogRecord] = []
        self.spikes = 0
        self._spike_keys: set[tuple[str, datetime]] = set()
        self._repeated: set[str] = set()
        self._patterns: set[str] = set()


class _TextEvents:
    """One human-readable line per follow event."""

    def error(self, record: LogRecord) -> str:
        stamp = record.timestamp.isoformat()
        if record.message:
            return f"error: {stamp} {record.level} {record.message}"
        return f"error: {stamp} {record.level}"

    def new_pattern(self, item: NewPattern) -> str:
        return f"new_pattern: {item.pattern} count={item.count}"

    def spike(self, spike: Spike) -> str:
        return (
            f"spike: {spike.error_type} "
            f"count={spike.count} "
            f"baseline_median={spike.baseline_median} "
            f"window={spike.window_start.isoformat()} .. "
            f"{spike.window_end.isoformat()}"
        )

    def repeated(self, item: RepeatedType) -> str:
        counts = ", ".join(str(count) for count in item.counts)
        return f"repeated: {item.error_type} median={item.median} counts={counts}"


class _JsonEvents:
    """One JSON object per follow event, with no extra whitespace."""

    def error(self, record: LogRecord) -> str:
        return json.dumps(
            {
                "event": "error",
                "timestamp": record.timestamp.isoformat(),
                "level": record.level,
                "message": record.message,
            }
        )

    def new_pattern(self, item: NewPattern) -> str:
        return json.dumps(
            {
                "event": "new_pattern",
                "pattern": item.pattern,
                "count": item.count,
                "first_seen": (
                    None if item.first_seen is None else item.first_seen.isoformat()
                ),
            }
        )

    def spike(self, spike: Spike) -> str:
        return json.dumps(
            {
                "event": "spike",
                "error_type": spike.error_type,
                "count": spike.count,
                "baseline_median": spike.baseline_median,
                "window_start": spike.window_start.isoformat(),
                "window_end": spike.window_end.isoformat(),
            }
        )

    def repeated(self, item: RepeatedType) -> str:
        return json.dumps(
            {
                "event": "repeated",
                "error_type": item.error_type,
                "median": item.median,
                "counts": list(item.counts),
                "windows": [start.isoformat() for start in item.window_starts],
            }
        )


def follow_path(
    path: str | Path,
    *,
    from_start: bool = False,
    emit: Callable[[str], None] = print,
    clock: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] | None = None,
    interval: float = 0.5,
    max_polls: int | None = None,
    reader: LineReader | None = None,
    output_format: str = "text",
    window: timedelta = DEFAULT_WINDOW,
) -> int:
    """Watch ``path`` and emit errors, new patterns, spikes, and repeated types.

    Returns how many spikes were emitted. ``KeyboardInterrupt`` is not
    caught: Ctrl-C and ``SIGTERM`` leave the caller, which exits 0.

    ``clock`` is the current time. A window is reported only once ``clock``
    has reached its end. ``sleep`` is called with ``interval`` between
    polls; the default is ``time.sleep``. ``max_polls`` stops the loop
    after that many reads, before sleeping, so a caller can run one pass.
    ``reader`` replaces the file tail. ``output_format`` is ``text`` or
    ``json`` (one JSON object per line).

    Raises:
        ValueError: ``interval`` is not greater than 0, ``window`` is not
            a positive ``timedelta``, or ``output_format`` is unknown.
        OSError: The file cannot be opened on the first poll.
    """
    if (
        isinstance(interval, bool)
        or not isinstance(interval, (int, float))
        or not math.isfinite(interval)
        or interval <= 0
    ):
        raise ValueError("interval must be greater than 0")
    if output_format == "text":
        events: _TextEvents | _JsonEvents = _TextEvents()
    elif output_format == "json":
        events = _JsonEvents()
    else:
        raise ValueError("output format must be 'text' or 'json'")

    if clock is None:
        clock = _now
    if sleep is None:
        sleep = time.sleep
    own_reader = reader is None
    if reader is None:
        reader = FileTail(path, from_start=from_start)

    state = _State()
    polls = 0
    try:
        while True:
            lines = reader.poll()
            # A replaced or truncated file is a new byte stream. Drop the
            # records from the bytes that are gone so they are not a baseline
            # for the new contents. Lines from this poll are the new stream.
            if isinstance(reader, FileTail) and reader.take_reset():
                state = _State()
            for line in lines:
                _accept(line, state, events, emit)
            _emit_closed(state, clock(), window, events, emit)
            polls += 1
            if max_polls is not None and polls >= max_polls:
                return state.spikes
            sleep(interval)
    finally:
        if own_reader:
            reader.close()


def _accept(
    line: str,
    state: _State,
    events: _TextEvents | _JsonEvents,
    emit: Callable[[str], None],
) -> None:
    """Parse one finished line. A line that does not match is ignored.

    ``parse_log`` raises when every line in its input failed to match.
    One bad line in a stream is that case, and follow keeps going.
    """
    try:
        result = parse_log([line])
    except ParseError:
        return
    for record in result.records:
        state.records.append(record)
        if record.kind == "error":
            emit(events.error(record))
            key = pattern_key(record)
            if key not in state._patterns:
                state._patterns.add(key)
                emit(
                    events.new_pattern(
                        NewPattern(
                            pattern=key,
                            count=1,
                            first_seen=record.timestamp,
                        )
                    )
                )


def _emit_closed(
    state: _State,
    now: datetime,
    window: timedelta,
    events: _TextEvents | _JsonEvents,
    emit: Callable[[str], None],
) -> None:
    """Emit findings whose windows have ended, once each.

    The open window is left out of the baseline. Including it would let
    a burst that has not finished yet change the report.
    """
    moment = _as_utc(now)
    closed = [
        record
        for record in state.records
        if window_for(record.timestamp, window)[1] <= moment
    ]
    report = detect_spikes(closed, window=window)
    for spike in report.spikes:
        key = (spike.error_type, spike.window_start)
        if key in state._spike_keys:
            continue
        state._spike_keys.add(key)
        state.spikes += 1
        emit(events.spike(spike))
    for item in report.repeated:
        if item.error_type in state._repeated:
            continue
        state._repeated.add(item.error_type)
        emit(events.repeated(item))


def _now() -> datetime:
    """Current time in UTC. Tests pass their own clock instead."""
    return datetime.now(UTC)


def _as_utc(moment: datetime) -> datetime:
    """Read a naive clock value as UTC. Convert an aware value to UTC."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)
