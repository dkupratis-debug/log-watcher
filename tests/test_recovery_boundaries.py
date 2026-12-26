"""Recover from temporary read denial and bounded JSON-decoder rejections."""

import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from logwatcher import parser
from logwatcher.__main__ import main
from logwatcher.follow import FileTail, follow_path
from logwatcher.parser import ParseError, parse_log

VALID = "2026-12-26T16:00:00Z ERROR fictional job failed"


@contextmanager
def deny_read(monkeypatch: pytest.MonkeyPatch, path: Path) -> Iterator[None]:
    """Only this synthetic log's read opens are temporarily denied."""
    original = Path.open

    def guarded_open(candidate: Path, mode: str = "r", *args, **kwargs):
        if candidate == path and mode == "rb":
            raise PermissionError("fictional temporary sharing restriction")
        return original(candidate, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", guarded_open)
        yield


def test_temporary_denial_does_not_replay_an_unchanged_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "fictional.log"
    path.write_text(VALID + "\n", encoding="utf-8")
    tail = FileTail(path, from_start=True)
    assert tail.poll() == [VALID]
    assert tail.take_reset() is False
    with deny_read(monkeypatch, path):
        assert tail.poll() == []
        assert tail.take_reset() is False
    assert tail.poll() == []
    assert tail.take_reset() is False


def test_temporary_denial_preserves_a_partial_utf8_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "fictional.log"
    path.write_bytes((VALID + "\n").encode() + b"next caf\xc3")
    tail = FileTail(path, from_start=True)
    assert tail.poll() == [VALID]
    with deny_read(monkeypatch, path):
        assert tail.poll() == []
    with path.open("ab") as output:
        output.write(b"\xa9\n")
    assert tail.poll() == ["next café"]
    assert tail.take_reset() is False


@pytest.mark.parametrize("replace", [True, False])
def test_real_file_change_during_denial_still_resets_the_stream(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replace: bool,
) -> None:
    path = tmp_path / "fictional.log"
    path.write_text("old complete\nold partial", encoding="utf-8")
    tail = FileTail(path, from_start=True)
    assert tail.poll() == ["old complete"]
    with deny_read(monkeypatch, path):
        assert tail.poll() == []
        if replace:
            replacement = tmp_path / "next.log"
            replacement.write_text("new stream\n", encoding="utf-8")
            replacement.replace(path)
        else:
            path.write_text("new stream\n", encoding="utf-8")
    assert tail.poll() == ["new stream"]
    assert tail.take_reset() is True
    assert tail.poll() == []
    assert tail.take_reset() is False


def test_first_read_denial_remains_an_explicit_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "fictional.log"
    path.write_text(VALID + "\n", encoding="utf-8")
    tail = FileTail(path, from_start=True)
    with deny_read(monkeypatch, path):
        with pytest.raises(PermissionError, match="Cannot read log file"):
            tail.poll()
    assert tail.poll() == [VALID]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file-sharing API")
def test_native_windows_sharing_lock_does_not_repeat_an_alert(tmp_path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    path = tmp_path / "fictional.log"
    path.write_text(VALID + "\n", encoding="utf-8")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = None
    step = 0
    events: list[str] = []

    def release() -> None:
        nonlocal handle
        if handle is not None:
            if not kernel.CloseHandle(handle):
                raise ctypes.WinError(ctypes.get_last_error())
            handle = None

    def next_poll(_seconds: float) -> None:
        nonlocal handle, step
        if step == 0:
            opened = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
            if opened == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            handle = opened
        else:
            release()
        step += 1

    try:
        follow_path(
            path,
            from_start=True,
            max_polls=3,
            sleep=next_poll,
            clock=lambda: datetime(2026, 12, 26, 17, tzinfo=UTC),
            emit=events.append,
        )
    finally:
        release()
    assert sum(event.startswith("error:") for event in events) == 1
    assert sum(event.startswith("new_pattern:") for event in events) == 1


@pytest.fixture(params=["integer", "nesting"])
def decoder_rejected_line(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    if request.param == "nesting":
        line = '{"ts":"2026-12-26T16:00:00Z","level":"ERROR","extra":"fixture"}'

        def reject_designated_line(text: str):
            if text == line:
                raise RecursionError("fictional decoder nesting limit")
            return json.loads(text)

        # Decoder nesting limits differ by interpreter. Inject only this error
        # path; keep the real parser, scan and follow behavior under test.
        monkeypatch.setattr(
            parser, "json", SimpleNamespace(loads=reject_designated_line)
        )
        yield line
        return
    previous = sys.get_int_max_str_digits()
    # Exercise the interpreter's guard at its supported minimum, then restore it.
    # Never disable the guard or allocate an unbounded fixture.
    sys.set_int_max_str_digits(640)
    try:
        yield '{"ts":"2026-12-26T16:00:00Z","level":"ERROR","extra":' + "9" * 641 + "}"
    finally:
        sys.set_int_max_str_digits(previous)


def test_real_nested_json_follows_the_interpreters_decoder_result() -> None:
    nested = "[" * 3000 + "0" + "]" * 3000
    line = '{"ts":"2026-12-26T16:00:00Z","level":"ERROR","extra":' + nested + "}"
    try:
        json.loads(line)
    except RecursionError:
        expected_skipped = 1
    else:
        expected_skipped = 0
    parsed = parse_log([line, VALID])
    assert parsed.skipped == expected_skipped
    assert len(parsed.records) == 2 - expected_skipped
    assert parsed.records[-1].message == "fictional job failed"


def test_decoder_rejection_skips_one_line_and_keeps_the_next_record(
    decoder_rejected_line: str,
) -> None:
    parsed = parse_log([decoder_rejected_line, VALID])
    assert parsed.skipped == 1
    assert len(parsed.records) == 1
    assert parsed.records[0].message == "fictional job failed"


def test_all_decoder_rejected_input_keeps_the_clear_parse_error(
    decoder_rejected_line: str,
) -> None:
    with pytest.raises(ParseError):
        parse_log([decoder_rejected_line])


@pytest.mark.parametrize("include_valid", [True, False])
def test_scan_exit_and_skipped_count_after_decoder_rejection(
    decoder_rejected_line: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    include_valid: bool,
) -> None:
    path = tmp_path / "fictional.log"
    path.write_text(
        decoder_rejected_line + "\n" + (VALID + "\n" if include_valid else ""),
        encoding="utf-8",
    )
    status = main([str(path)])
    captured = capsys.readouterr()
    assert status == (0 if include_valid else 2)
    assert "Traceback" not in captured.err
    if include_valid:
        assert "records: 1" in captured.out
        assert "skipped: 1" in captured.out
    else:
        assert captured.err


def test_follow_recovers_after_a_decoder_rejected_line(
    decoder_rejected_line: str,
    tmp_path: Path,
) -> None:
    path = tmp_path / "fictional.log"
    path.write_text(decoder_rejected_line + "\n" + VALID + "\n", encoding="utf-8")
    events: list[str] = []
    follow_path(
        path,
        from_start=True,
        max_polls=1,
        emit=events.append,
        clock=lambda: datetime(2026, 12, 26, 17, tzinfo=UTC),
    )
    assert sum(event.startswith("error:") for event in events) == 1
    assert any("fictional job failed" in event for event in events)
