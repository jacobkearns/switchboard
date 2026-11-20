"""A run streamed into a room (DESIGN.md §65): an agent's ``artifact: <name> | live`` line gets a stream
link, the command's output reaches the room's pages line by line as it arrives, cleaned and redacted, and
the log that is kept afterwards is exactly what the room saw.

The in-process broker, a scripted agent and a ``FakeClock``. The stream is a real chunked PUT, the way
``curl -T -`` sends a pipe. Frames are read off the broker's hub.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from conftest import FakeClock, InProcBroker
from fakes.fake_agent import FakeAgent

from switchboard.config import Config, FilesCfg
from switchboard.files import STREAM_MAX_S, UPLOAD_TTL_S

STREAM_RE = re.compile(r"curl --fail -sS -T - (http://\S+/api/upload/([A-Za-z0-9_-]+))")
SECRET = "ghp_" + "a" * 36  # the shape redact.py knows as a GitHub token


@pytest.fixture
def world(tmp_home: Path):
    clock = FakeClock()
    cfg = Config(human_name="alice", files=FilesCfg(max_mb=1)).with_delivery(quiet_s=0.0, max_hold_s=0.0)
    b = InProcBroker(tmp_home, cfg, clock=clock).start()
    web = b.web_client()
    made = web.post("/api/rooms", json={"name": "#build"}, headers=b.write_headers())
    assert made.status_code == 200, made.text
    b.web = web
    frames: list[tuple[str, dict]] = []
    hub = b.state.hub
    sent = hub.file_live

    def record(room: str, data: dict) -> int:
        frames.append((room, data))
        return sent(room, data)

    hub.file_live = record  # type: ignore[method-assign]
    yield b, clock, frames
    web.close()
    b.stop()


def chunks(*parts: bytes) -> Iterator[bytes]:
    """A body with no length, sent as it comes, like a pipe into ``curl -T -``."""
    yield from parts


async def start_run(b: InProcBroker, name: str = "tests.log") -> tuple[str, str, int]:
    """An agent posts a live artifact line. Returns the stream URL, its token and the message id. Each run
    is a new agent, so a test that starts several is not held by one agent's posting rate."""
    agent = "ada" + name.split(".")[0].replace("-", "")
    async with FakeAgent(b.home, agent) as ada:
        assert (await ada.join("#build", agent.capitalize()))["ok"]
        said = await ada.say("#build", f"Running the unit tests\nartifact: {name} | live")
    assert "share" in said, said
    found = STREAM_RE.search(said["share"])
    assert found, said["share"]
    assert '{ <command>; echo "[exit $?]"; } 2>&1 | tee /dev/stderr' in said["share"]
    assert said.get("posted_id"), said
    return found.group(1), found.group(2), int(said["posted_id"])


async def test_a_run_streams_line_by_line_and_its_log_is_what_the_room_saw(world) -> None:
    """Chunks that split a line and a secret arrive as whole lines, colours and carriage returns gone and
    the secret redacted; the end frame carries the exit code; the stored log is the redacted text; the
    message's files say live. Fails if a raw chunk, the secret or an escape reaches a frame or the log."""
    b, _clock, frames = world
    url, _token, mid = await start_run(b)
    hist = b.web.get("/api/rooms/build/messages").json()["messages"]
    msg = next(m for m in hist if m["id"] == mid)
    assert msg["files"][0]["live"] is True and msg["files"][0]["state"] == "pending"

    body = chunks(
        b"\x1b[32mPASS\x1b[0m test_one\nGITHUB_TOKEN=" + SECRET[:10].encode(),
        SECRET[10:].encode() + b"\nprogress 10%\rprogress 100%\n",
        b"[exit 1]\n",
    )
    put = httpx.put(url, content=body, timeout=10.0)
    assert put.status_code == 201, put.text
    assert "removed what looks like a secret" in put.text

    texts = "".join(d.get("text", "") for room, d in frames if room == "#build")
    assert texts == "PASS test_one\nGITHUB_TOKEN=[redacted: github token]\nprogress 100%\n[exit 1]\n"
    end = frames[-1][1]
    assert end["done"] is True and end["exit"] == 1 and end["message_id"] == mid and "error" not in end

    file_id = msg["files"][0]["id"]
    down = b.web.get(f"/api/files/{file_id}")
    assert down.status_code == 200
    assert down.text == texts
    assert SECRET not in down.text
    stored = next(m for m in b.web.get("/api/rooms/build/messages").json()["messages"] if m["id"] == mid)
    assert stored["files"] == [{"id": file_id, "name": "tests.log", "state": "stored", "live": True}]


async def test_a_stream_link_works_once_and_lasts_the_run_not_the_start_window(world) -> None:
    """The link must be started within the upload window, then streams once, and its run is not swept
    while it lasts. Fails if a second stream is accepted, a late start works, or the sweep removes a
    running log."""
    b, clock, _frames = world
    url, _token, _mid = await start_run(b)
    first = httpx.put(url, content=chunks(b"one\n"), timeout=10.0)
    assert first.status_code == 201, first.text
    again = httpx.put(url, content=chunks(b"two\n"), timeout=10.0)
    assert again.status_code == 409

    late_url, _t, _m = await start_run(b, "late.log")
    clock.advance(UPLOAD_TTL_S + 1)
    late = httpx.put(late_url, content=chunks(b"x\n"), timeout=10.0)
    assert late.status_code == 410

    # A started run's link is good for the run's length: the hourly sweep leaves its pending file be.
    run_url, run_token, run_mid = await start_run(b, "long.log")
    got, _limit = b.state.attachments.begin_stream(run_token)
    assert got is not None
    clock.advance(UPLOAD_TTL_S * 3)
    assert got.id not in b.state.attachments.sweep()
    clock.advance(STREAM_MAX_S)
    assert got.id in b.state.attachments.sweep()


async def test_a_page_that_opens_mid_run_gets_the_tail_and_an_outsider_gets_nothing(world) -> None:
    """``/api/files/<id>/live`` gives a signed-in reader the text so far while the run streams, and a 404
    once it is over or to a request with no session. Fails if it serves an ended run or answers without
    a sign-in."""
    b, _clock, _frames = world
    _url, token, mid = await start_run(b)
    att = b.state.attachments
    file_id = next(m for m in b.web.get("/api/rooms/build/messages").json()["messages"] if m["id"] == mid)[
        "files"
    ][0]["id"]
    before = b.web.get(f"/api/files/{file_id}/live")
    assert before.status_code == 200 and before.json() == {"text": "", "running": False}
    got, _limit = att.begin_stream(token)
    assert got is not None
    att.stream_text(got, att.live[got.id].feed(b"collecting 12 items\n"))
    live = b.web.get(f"/api/files/{got.id}/live")
    assert live.status_code == 200, live.text
    assert live.json() == {"text": "collecting 12 items\n", "running": True}
    assert "no-store" in live.headers["cache-control"]
    with httpx.Client(base_url=str(b.web.base_url)) as stranger:
        assert stranger.get(f"/api/files/{got.id}/live").status_code == 401
    att.end_stream(got, None, 0, "")
    assert b.web.get(f"/api/files/{got.id}/live").status_code == 404
    hist = b.web.get("/api/rooms/build/messages").json()["messages"]
    assert "files" not in next(m for m in hist if m["id"] == mid)  # a run cut off keeps no file


async def test_a_log_over_the_cap_is_dropped_and_the_page_is_told(world) -> None:
    """A run that prints more than ``[files] max_mb`` stops there: nothing is kept, and the end frame says
    why. Fails if a partial log is stored or the page is left showing a run that never ends."""
    b, _clock, frames = world
    url, _token, _mid = await start_run(b)
    line = b"x" * 1023 + b"\n"
    put = httpx.put(url, content=chunks(*([line * 64] * 20)), timeout=10.0)
    assert put.status_code == 413, put.text
    end = frames[-1][1]
    assert end["done"] is True and "passed 1 MB" in end["error"]
    assert b.state.store.con.execute("SELECT COUNT(*) FROM files WHERE state='stored'").fetchone()[0] == 0
