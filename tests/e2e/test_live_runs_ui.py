"""A run streamed into a room (DESIGN.md §65): the card shows the lines as they arrive, then the result and
a download. Light, dark and a phone width. Marker ``e2e``.

The run is set up the way an agent's ``say()`` sets it up (a pending live file bound to the message, and a
stream grant), and streamed with a real chunked PUT from a thread, paced by the test, so the page is seen
mid-run and after.
"""

from __future__ import annotations

import os
import shutil
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import InProcBroker, make_tmp_home, sanitize_env
from playwright.sync_api import Browser, Page, expect
from test_web_ui import PHASE_REPORTS, PHONE, UI, no_horizontal_scroll

from switchboard.broker.auth import WebOrigin
from switchboard.files import UPLOAD_TTL_S, new_file_id, new_token

pytestmark = pytest.mark.e2e

ADMIN_PW = "correct horse battery"


@pytest.fixture(scope="module")
def hosted(playwright: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[InProcBroker, str]]:
    with pytest.MonkeyPatch.context() as mp:
        sanitize_env(mp, tmp_path_factory)
        home = make_tmp_home()
        b = InProcBroker(home, web_origin=lambda port: WebOrigin.parse(f"http://sb.localhost:{port}")).start()
        origin = b.state.web_origin.origin
        one_time = b.paths.test_claim_link.read_text().strip().split("#t=", 1)[1]
        headers = {"Origin": origin, "X-Switchboard": "1"}
        with httpx.Client(base_url=origin, headers=headers) as client:
            assert (
                client.post("/api/signin/password", json={"name": "admin", "password": one_time}).status_code
                == 200
            )
            assert client.post("/api/setup/password", json={"password": ADMIN_PW}).status_code == 200
            cookie = client.cookies.get("switchboard_session")
            assert cookie
            assert client.post("/api/rooms", json={"name": "#runs"}).status_code == 200
        try:
            yield b, cookie
        finally:
            b.stop()
            shutil.rmtree(home, ignore_errors=True)


@pytest.fixture
def ui(browser: Browser, request: pytest.FixtureRequest) -> Iterator[UI]:
    u = UI(browser, None)  # type: ignore[arg-type]
    shutil.rmtree(u.artifacts_dir(request.node.nodeid), ignore_errors=True)
    yield u
    reports = request.node.stash.get(PHASE_REPORTS, {})
    failed = any(r.failed for r in reports.values()) or bool(u.problems)
    u.finish(failed, request.node.nodeid)
    if u.problems:
        pytest.fail("the browser reported problems:\n  " + "\n  ".join(u.problems), pytrace=False)


def open_room(ui: UI, hosted: tuple[InProcBroker, str], **options: Any) -> Page:
    b, cookie = hosted
    origin = b.state.web_origin.origin
    ctx = ui.context(**options)
    ctx.add_cookies([{"name": "switchboard_session", "value": cookie, "url": origin}])
    page = ctx.new_page()
    page.goto(origin + "/#runs")
    expect(page.locator("#st-conn")).to_have_text("Connected")
    if not page.locator('#tabs .room[data-room="#runs"]').is_visible():
        page.click("#rooms-toggle")
    page.locator('#tabs .room[data-room="#runs"]').click()
    expect(page.locator("#room-title")).to_have_text("runs")
    return page


def shot(page: Page, name: str) -> None:
    """A picture for the pull request's previews, only when ``SWITCHBOARD_E2E_SHOTS`` names a folder."""
    where = os.environ.get("SWITCHBOARD_E2E_SHOTS")
    if where:
        page.locator("#log .md-artifact").first.screenshot(path=str(Path(where) / f"{name}.png"))


def live_run(b: InProcBroker, cookie: str, name: str) -> str:
    """A message naming a live run, with its pending file and stream link, as ``say()`` leaves them."""
    origin = b.state.web_origin.origin
    headers = {"Origin": origin, "X-Switchboard": "1"}
    with httpx.Client(base_url=origin, headers=headers, cookies={"switchboard_session": cookie}) as client:
        said = client.post(
            "/api/rooms/runs/say", json={"text": f"Running the unit tests\nartifact: {name} | live"}
        )
        assert said.status_code == 200, said.text
        mid = said.json()["id"]
    store, now = b.state.store, b.state.clock.now()
    room = store.get_room("#runs")
    assert room is not None
    file_id = new_file_id()
    token, hashed = new_token()
    store.file_insert(
        file_id=file_id,
        room_id=room.id,
        name=name,
        size=None,
        sha256=None,
        content_type="",
        uploader_name="claude-1",
        uploader_kind="agent",
        state="pending",
        created_at=now,
        stored_at=None,
        message_id=mid,
        live=True,
    )
    store.grant_insert(token_hash=hashed, file_id=file_id, kind="stream", expires_at=now + UPLOAD_TTL_S)
    return f"{origin}/api/upload/{token}"


def test_a_run_is_shown_as_it_streams_then_its_result_and_download(
    ui: UI, hosted: tuple[InProcBroker, str]
) -> None:
    """The first lines show while the run is still going, the status says running, then failed with the
    exit code, and the card gains a download. Fails if lines wait for the end, an escape or a secret is
    shown, or the card overflows a phone."""
    b, cookie = hosted
    url = live_run(b, cookie, "unit-tests.log")
    page = open_room(ui, hosted, color_scheme="light")
    card = page.locator("#log .md-artifact").first
    expect(card.locator(".md-live-status")).to_have_text("running")

    more = threading.Event()

    def body() -> Iterator[bytes]:
        yield b"\x1b[32mPASS\x1b[0m test_parser\nGITHUB_TOKEN=ghp_" + b"c" * 36 + b"\n"
        more.wait(20)
        yield b"FAIL test_render\n[exit 1]\n"

    result: dict[str, Any] = {}
    sender = threading.Thread(
        target=lambda: result.setdefault("put", httpx.put(url, content=body(), timeout=30))
    )
    sender.start()
    log = card.locator("pre.md-live")
    expect(log).to_have_text("PASS test_parser\nGITHUB_TOKEN=[redacted: github token]\n")
    expect(card.locator(".md-live-status")).to_have_text("running")
    shot(page, "live-run-running-light")
    more.set()
    sender.join(30)
    assert result["put"].status_code == 201, result["put"].text
    expect(card.locator(".md-live-status")).to_have_text("failed (exit 1)")
    expect(card.locator("a.md-file")).to_be_visible()
    expect(log).to_contain_text("FAIL test_render")
    assert "ghp_" not in log.inner_text()
    shot(page, "live-run-done-light")

    page.emulate_media(color_scheme="dark")
    shot(page, "live-run-done-dark")

    phone = open_room(ui, hosted, **PHONE)
    expect(phone.locator("#log .md-artifact a.md-file").first).to_be_visible()
    no_horizontal_scroll(phone)
