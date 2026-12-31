"""The Connectors panel and its cards on the page (see test_page_history.py)."""
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace as Made

import pytest

from cortex_engine import api
from cortex_engine.core import mcp_client as mc
from tests.test_page_history import open_page, page, pytestmark, server  # noqa: F401
from tests.test_page_vault import press

WORD = "zebra-lamp-77-secret"
TOOLS = [Made(name="find", description="Find it.", annotations=Made(read_only_hint=True, destructive_hint=None), input_schema={}), Made(name="send", description="", annotations=None, input_schema={})]


@pytest.fixture
def local_only():
    return True


class Fake:
    async def list_tools(self, cursor=None):
        return Made(tools=TOOLS, next_cursor=None)


@asynccontextmanager
async def opener(launch):
    if launch.command == ("broken",):
        raise RuntimeError("no")
    yield Fake()


@pytest.fixture
def panel(page, monkeypatch):  # noqa: F811
    hub = mc.Hub(opener)
    monkeypatch.setattr(api, "connector_hub", hub)
    page.run("(byId('connectorsPane').showModal = function () { this.open = true; }, byId('connectorsPane').close = function () { this.open = false; }, 1)")
    page.run("byId('openConnectorsBtn').click()")
    yield page
    hub.shutdown()


def text(page, name):  # noqa: F811
    return page.run(f"byId('connector{name}').textContent")


def save(page, name="Notes", command="notes-server\n--stdio"):  # noqa: F811
    page.run(f"(byId('connectorName').value = {json.dumps(name)}, byId('connectorCommand').value = {json.dumps(command)}, 1)")
    page.run("byId('connectorForm').fire('submit')")


ROW = "byId('connectorList').children"
IN_ROW = ROW + "[{}].querySelectorAll('*').filter(e => e.tag === '{}')"


def switch(page, row, on=True):  # noqa: F811
    box = IN_ROW.format(row, "input") + "[0]"
    page.run(f"({box}.checked = {json.dumps(on)}, {box}.fire('change'))")


def test_add_switch_on_and_delete(panel, keychain):
    assert panel.run("byId('openConnectorsBtn').style.display") == "" and panel.run(f"{ROW}.length") == 2 and "setup_google_mcp.py" in panel.run("byId('googleSetup').textContent")
    panel.run("byId('connectorSecretBtn').click()")
    panel.run(f"(connectorSecretRows[0].name.value = 'API_KEY', connectorSecretRows[0].value.value = {json.dumps(WORD)}, 1)")
    save(panel)
    assert "saved and off" in text(panel, "Status") and [v.decode() for v in keychain.values()] == [WORD] and panel.run("connectorSecretRows.length") == 0
    switch(panel, 2)
    shown = text(panel, "List")
    assert text(panel, "Status") == "Notes is on." and "Read-only" in shown and "Asks you first" in shown and WORD not in shown
    panel.run(IN_ROW.format(2, "button") + "[1].click()")
    assert panel.run("[byId('connectorName').value, byId('connectorCommand').value, connectorSecretRows[0].name.value, connectorSecretRows[0].value.value]") == ["Notes", "notes-server\n--stdio", "API_KEY", ""]
    save(panel, "Notes 2")
    assert "Notes 2 is saved" in text(panel, "Status") and [v.decode() for v in keychain.values()] == [WORD]
    panel.run(IN_ROW.format(2, "button") + "[2].click()")
    assert text(panel, "Status") == "Deleted." and panel.run(f"{ROW}.length") == 2 and keychain == {}


def test_problems_are_shown(panel):
    save(panel, command="bash\n-c\nx")
    assert "not a shell" in text(panel, "Status")
    save(panel, command="broken")
    switch(panel, 2)
    assert "did not start" in text(panel, "Status") and panel.run(IN_ROW.format(2, "input") + "[0].checked") is False


def test_a_built_in_one_with_one_click(panel):
    switch(panel, 1)
    assert text(panel, "Status") == "GitHub is on."
    panel.run("byId('connectorCloseBtn').click()")
    assert panel.run("byId('connectorsPane').open") is False


def card(page, arguments, destructive=False):  # noqa: F811
    action = {"id": 5, "conversation_id": "c1", "kind": "mcp", "status": "pending", "result": None, "details": {"connector": "Google Workspace", "tool": "gmail_send_email", "arguments": mc.shown_arguments(arguments), "destructive": destructive}}
    page.run("(globalThis.sent = [], globalThis.went = [], apiFetch = async (path, o = {}) => (sent.push([path, o.body || '']), new Response(JSON.stringify(globalThis.reply), { status: globalThis.code || 200 })), continueAfter = async (d, m) => went.push(m), 1)")
    page.run(f"(globalThis.place = document.createElement('div'), place.appendChild(renderConnectorCard({json.dumps(action)})), 1)")
    return action


def test_the_card_shows_everything_that_is_sent(page):  # noqa: F811
    long = "Dear Anna,\n" + "x" * 5000 + " the end"
    card(page, {"to": ["anna@example.com", "bo@example.com"], "subject": "Lunch\u202egnp", "body": long, "extra": {"deep": [1]}, "number": 9007199254740993})
    shown = page.run("place.textContent")
    for part in ("Google Workspace", "gmail_send_email", '["anna@example.com", "bo@example.com"]', long, '"deep"', "9007199254740993"):
        assert part in shown
    assert "\u202e" not in shown, "hidden characters are made visible"
    card(page, {}, destructive=True)
    assert "can delete" in page.run("place.textContent") and "Without any details" in page.run("place.textContent")


def test_approving_and_rejecting(page):  # noqa: F811
    action = card(page, {"to": ["a@b.com"]})
    page.run("(globalThis.code = 409, globalThis.reply = { detail: 'It is off.' }, 1)")
    press(page, "Approve")
    page.run("new Promise(r => setTimeout(r, 50))")
    assert "It is off." in page.run("place.textContent") and page.run("went") == []
    done = {**action, "status": "done", "result": {"summary": "It is done.", "go_on": True}}
    page.run(f"(globalThis.code = 200, globalThis.reply = {json.dumps(done)}, 1)")
    press(page, "Approve")
    page.run("new Promise(r => setTimeout(r, 50))")
    assert page.run("sent.at(-1)") == ["/api/local/connectors/cards/5/approve", '{"conversation_id":"c1"}'] and page.run("went") == ["Approved. With a connector: It is done.\nContinue if there is more to do."] and mc.BY_CARD in page.run("went")[0]
    assert "\u2713 It is done." in page.run("place.textContent")
    card(page, {})
    page.run(f"(globalThis.reply = {json.dumps({**action, 'status': 'rejected'})}, 1)")
    press(page, "Reject")
    page.run("new Promise(r => setTimeout(r, 50))")
    assert "Nothing was done" in page.run("place.textContent") and page.run("went") == []


class TestHosted:
    @pytest.fixture
    def local_only(self):
        return False

    def test_the_hosted_page_shows_nothing_of_it(self, page):  # noqa: F811
        assert page.run("byId('openConnectorsBtn').style.display") == "none"
