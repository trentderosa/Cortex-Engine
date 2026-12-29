"""The desktop's pane on the page (see test_page_history.py). A stand-in draws the screen."""
import time

import pytest

from tests.test_desktop import machine  # noqa: F401
from tests.test_page_history import open_page, page, pytestmark, server  # noqa: F401

BUTTONS = ("Start", "Screen", "Browser", "Paste", "Stop", "Update", "Reset", "Large")
SCREEN = """(loadScreen = async () => class {
  constructor(place, url) { (globalThis.views ||= []).push(this); this.url = url; this.on = {}; }
  addEventListener(type, fn) { this.on[type] = fn; }
  disconnect() { this.closed = true; this.on.disconnect(); }
  focus() {}
}, 1)"""


@pytest.fixture
def local_only():
    return True


@pytest.fixture
def pane(machine, page):  # noqa: F811
    page.run(SCREEN)
    page.run("setDesktopOpen(true)")
    return page


def shown(page):  # noqa: F811
    return [b for b in BUTTONS if page.run(f"byId('desktop{b}Btn').style.display") == ""]


def state(page):  # noqa: F811
    return page.run("byId('desktopState').textContent")


def start(page):  # noqa: F811
    page.run("byId('desktopStartBtn').click()")
    end = time.monotonic() + 20
    while state(page) != "Running":
        assert time.monotonic() < end, page.run("byId('desktopText').textContent")
        time.sleep(0.1)
        page.run("refreshDesktop()")


def test_start_watch_and_stop(pane, machine):  # noqa: F811
    assert state(pane) == "Stopped" and shown(pane) == ["Start", "Update", "Reset"]
    start(pane)
    assert shown(pane) == ["Browser", "Paste", "Stop", "Update", "Reset", "Large"]
    assert pane.run("views.length") == 1 and pane.run("views[0].url").endswith("/desktop/screen")
    pane.run("byId('desktopStopBtn').click()")
    assert state(pane) == "Stopped" and pane.run("[views[0].closed, desktopView]") == [True, None] and "disconnected" not in pane.run("byId('desktopText').textContent")


def test_closing_the_pane_leaves_it_running(pane, machine):  # noqa: F811
    start(pane)
    pane.run("setDesktopOpen(false)")
    assert pane.run("views[0].closed") is True and machine.has("container")
    pane.run("setDesktopOpen(true)")
    assert state(pane) == "Running" and pane.run("views.length") == 2


def test_a_lost_screen_comes_back_with_a_click(pane):
    start(pane)
    pane.run("views[0].disconnect()")
    pane.run("refreshDesktop()")
    assert "Screen" in shown(pane) and "another tab" in pane.run("byId('desktopText').textContent") and pane.run("views.length") == 1
    pane.run("byId('desktopScreenBtn').click()")
    assert pane.run("views.length") == 2 and "Screen" not in shown(pane)


def test_paste_goes_only_into_the_desktop(pane, machine):  # noqa: F811
    start(pane)
    pane.run("(navigator.clipboard = { readText: async () => 'code 123' }, 1)")
    pane.run("pasteIntoDesktop()")
    assert (machine.folder / "pasted").read_text() == "code 123" and pane.run("views[0].on.clipboard") is None
    assert state(pane) == "Running" and pane.run("views.length") == 1 and pane.run("byId('desktopText').textContent") == ""
    pane.run("(navigator.clipboard = { readText: async () => { throw new Error('no') } }, 1)")
    pane.run("pasteIntoDesktop()")
    assert "did not allow" in pane.run("byId('desktopText').textContent")


def test_problems_are_shown(pane, machine):  # noqa: F811
    machine.does(fails=["image pull"])
    pane.run("byId('desktopStartBtn').click()")
    end = time.monotonic() + 10
    while state(pane) != "Error" and time.monotonic() < end:
        time.sleep(0.05)
        pane.run("refreshDesktop()")
    assert "could not be downloaded" in pane.run("byId('desktopText').textContent") and "Start" in shown(pane)


def test_signing_out_closes_it(pane):
    start(pane)
    pane.run("setAuthState(null)")
    assert pane.run("[desktopOpen, views[0].closed, byId('toggleDesktopBtn').style.display]") == [False, True, "none"]


class TestHosted:
    @pytest.fixture
    def local_only(self):
        return False

    def test_there_is_no_button(self, machine, page):  # noqa: F811
        assert page.run("byId('toggleDesktopBtn').style.display") == "none"
        page.run("setDesktopOpen(true)")
        assert page.run("desktopOpen") is False and machine.calls == []
