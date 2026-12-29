from __future__ import annotations

from telehealth_edge.collector import Line, LineSplitter


def test_lines_split_across_chunks_and_crlf():
    splitter = LineSplitter()
    assert splitter.feed(b'{"a":1}\r\n{"b"') == [Line(b'{"a":1}')]
    assert splitter.feed(b":2}\n") == [Line(b'{"b":2}')]


def test_partial_line_is_returned_once_on_disconnect():
    splitter = LineSplitter()
    splitter.feed(b'{"type":"sample","seq":3')
    assert splitter.take_partial() == b'{"type":"sample","seq":3'
    assert splitter.take_partial() == b""


def test_over_long_garbage_is_reported_once_and_bounded():
    splitter = LineSplitter(max_bytes=16)
    first = splitter.feed(b"x" * 40)
    assert first == [Line(b"x" * 16, too_long=True)]
    assert splitter.feed(b"y" * 100) == []  # still inside the same line
    assert splitter.feed(b"zz\nok\n") == [Line(b"ok")]
    assert splitter.take_partial() == b""


def test_complete_over_long_line_is_flagged():
    splitter = LineSplitter(max_bytes=8)
    assert splitter.feed(b"0123456789\n") == [Line(b"01234567", too_long=True)]
