"""A run streamed into a room (DESIGN.md §65), the pure half: the ``live`` artifact line, the stream line
``say()`` hands back, and ``LiveTap``, which turns a command's bytes into the lines the room may see."""

from __future__ import annotations

from switchboard.files import LIVE_FRAME, LIVE_TAIL, LiveTap, clean_line, parse_artifact_line, stream_line

SECRET = "ghp_" + "b" * 36


def test_live_is_its_own_kind_and_only_exactly_live() -> None:
    """``| live`` asks for a stream; a path or URL that merely contains the word does not. Fails if a
    local path named ``live`` were streamed, or ``Live`` were taken for the keyword."""
    assert parse_artifact_line("artifact: tests.log | live").kind == "live"
    assert parse_artifact_line("artifact: tests.log | Live").kind == "path"
    assert parse_artifact_line("artifact: tests.log | ./live").kind == "path"
    assert parse_artifact_line("artifact: tests.log | https://example.com/live").kind == "url"


def test_the_stream_line_never_puts_the_name_into_the_shell() -> None:
    """The card's name is a label; the agent fills in its own command. Fails if a name with shell syntax
    lands in the command part of the line."""
    line = stream_line("$(rm -rf ~).log", "http://switchboard.localhost:1", "TOKEN")
    command = line.split("run: ", 1)[1]
    assert "$(rm" not in command
    assert command == (
        '{ <command>; echo "[exit $?]"; } 2>&1 | tee /dev/stderr'
        " | curl --fail -sS -T - http://switchboard.localhost:1/api/upload/TOKEN"
    )


def test_a_terminal_line_becomes_plain_text() -> None:
    """Colours, cursor moves, OSC titles and stray controls go; a carriage return keeps the last thing
    drawn. Fails if an escape could reach a page or the stored log."""
    assert clean_line("\x1b[1;31mFAIL\x1b[0m a\tb") == "FAIL a\tb"
    assert clean_line("\x1b]0;title\x07done") == "done"
    assert clean_line("10%\r50%\r100%") == "100%"
    assert clean_line("bell\x07 null\x00") == "bell null"


def test_lines_come_out_whole_so_a_split_secret_is_still_caught() -> None:
    """Bytes split mid-line, mid-secret and mid-UTF-8 character come out as whole, redacted lines. Fails
    if a chunk boundary lets half a token through, or breaks a multi-byte character."""
    tap = LiveTap()
    word = "naïve".encode()
    out = tap.feed(b"TOKEN=" + SECRET[:9].encode())
    out += tap.feed(SECRET[9:].encode() + b"\n" + word[:3])
    out += tap.feed(word[3:] + b"\n[exit 2]")
    out += tap.finish()
    assert out == "TOKEN=[redacted: github token]\nnaïve\n[exit 2]\n"
    assert SECRET not in out
    assert tap.exit_code == 2 and tap.redacted == ["github token"]


def test_a_huge_line_is_let_out_and_the_tail_is_bounded() -> None:
    """A line with no newline doesn't grow without bound, and a late page is sent at most ``LIVE_TAIL``.
    Fails if memory follows the size of the run instead of the caps."""
    tap = LiveTap()
    out = tap.feed(b"y" * (LIVE_FRAME + 10))
    assert len(out) == LIVE_FRAME + 11  # let out whole once it passed a frame, with its newline
    for _ in range(4):
        tap.feed(b"z" * LIVE_FRAME + b"\n")
    assert len(tap.tail) == LIVE_TAIL
