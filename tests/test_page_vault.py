"""The Vault and the browser's cards on the page (see test_page_history.py)."""
import json

import pytest

from tests.test_page_history import open_page, page, pytestmark, server  # noqa: F401

HOST, NAME, WORD = "mylogin.jmu.edu", "duke-dog-77", "Zq9!correct-horse"


@pytest.fixture
def local_only():
    return True


def add(page, domain=HOST, name=NAME, word=WORD, label="JMU"):  # noqa: F811
    for field, value in (("Domain", domain), ("Label", label), ("Username", name), ("Password", word)):
        page.run(f"(byId('vault{field}').value = {json.dumps(value)}, 1)")
    page.run("byId('vaultForm').fire('submit')")


@pytest.fixture
def vault(page):  # noqa: F811
    page.run("(byId('vaultPane').showModal = function () { this.open = true; }, byId('vaultPane').close = function () { this.open = false; }, 1)")
    page.run("byId('openVaultBtn').click()")
    return page


def status(page):  # noqa: F811
    return page.run("byId('vaultStatus').textContent")


def test_add_edit_and_delete_a_login(vault, keychain):
    assert vault.run("byId('openVaultBtn').style.display") == "" and "No logins" in status(vault)
    add(vault)
    assert status(vault) == "Saved." and vault.run("byId('vaultPassword').value") == "" and list(keychain.values()) == [WORD.encode()]
    shown = vault.run("byId('vaultList').textContent")
    assert HOST in shown and NAME in shown and WORD not in shown and "\u2022" in shown
    vault.run("byId('vaultList').children[0].children[2].click()")
    assert vault.run("[byId('vaultUsername').value, byId('vaultPassword').value]") == [NAME, ""]
    vault.run("(byId('vaultLabel').value = 'School', 1)")
    vault.run("byId('vaultForm').fire('submit')")
    assert "School" in vault.run("byId('vaultList').textContent") and list(keychain.values()) == [WORD.encode()]
    vault.run("byId('vaultList').children[0].children[3].click()")
    assert vault.run("byId('vaultList').children.length") == 0 and keychain == {}


def test_a_refused_address_is_explained_and_closing_forgets_the_password(vault, keychain):
    add(vault, domain="http://mylogin.jmu.edu")
    assert "https" in status(vault) and keychain == {}
    vault.run("byId('vaultCloseBtn').click()")
    assert vault.run("[byId('vaultPassword').value, byId('vaultPane').open]") == ["", False]


def card(page, kind, details, status="pending", result=None):  # noqa: F811
    action = {"id": 5, "conversation_id": "c", "kind": kind, "status": status, "result": result, "details": {"host": HOST, **details}}
    page.run(f"(globalThis.sent = [], globalThis.went = [], globalThis.real = apiFetch, apiFetch = async (path, o = {{}}) => path === '/vault' ? real(path, o) : (sent.push([path, o.body || '']), new Response(JSON.stringify(globalThis.reply), {{ status: globalThis.code || 200 }})), continueAfter = async (d, m) => went.push(m), 1)")
    page.run(f"(globalThis.place = document.createElement('div'), globalThis.card = renderBrowserCard({json.dumps(action)}), place.appendChild(card), 1)")
    page.run("new Promise(r => setTimeout(r, 150))")
    return action


def press(page, label):  # noqa: F811
    page.run(f"place.querySelectorAll('*').filter(b => b.tag === 'button' && b.textContent === {json.dumps(label)})[0].click()")


INPUTS = "place.querySelectorAll('*').filter(e => e.tag === 'input')"


def test_a_login_typed_on_the_card_goes_only_into_the_request(page):  # noqa: F811
    action = card(page, "login", {})
    assert page.run(f"{INPUTS}.map(i => i.type)") == ["text", "password", "checkbox"] and f"https://{HOST}" in page.run("place.textContent")
    page.run(f"({INPUTS}[0].value = {json.dumps(NAME)}, {INPUTS}[1].value = {json.dumps(WORD)}, {INPUTS}[2].checked = true, globalThis.old = {INPUTS}[1], 1)")
    page.run(f"(globalThis.code = 409, globalThis.reply = {{ detail: 'may be wrong' }}, 1)")
    press(page, "Fill in and sign in")
    assert "may be wrong" in page.run("place.textContent") and page.run("old.value") == "" and page.run("went") == []
    page.run(f"(old.value = {json.dumps(WORD)}, globalThis.code = 200, globalThis.reply = {json.dumps({**action, 'status': 'done', 'result': {'summary': 'The login was sent.', 'go_on': True}})}, 1)")
    press(page, "Fill in and sign in")
    path, body = page.run("sent[1]")
    assert path == "/browser-actions/5/approve" and json.loads(body) == {"username": NAME, "password": WORD, "save": True, "submit": True}
    assert page.run("went") == ["Approved. In the browser: The login was sent.\nContinue if there is more to do."] and page.run("old.value") == "" and WORD not in page.run("place.textContent")


def test_a_saved_login_is_offered_only_on_its_own_website(vault):
    add(vault)
    add(vault, domain="jmu.edu", name="other-name")
    card(vault, "login", {})
    chosen = "place.querySelectorAll('*').filter(e => e.tag === 'select')[0]"
    assert "other-name" not in vault.run("place.textContent") and vault.run(f"{chosen}.children.map(o => o.textContent)") == [f"JMU: {NAME}", "Another login"]
    vault.run("(globalThis.code = 409, globalThis.reply = { detail: 'x' }, 1)")
    press(vault, "Only fill in")
    assert json.loads(vault.run("sent[0][1]")) == {"login_id": 1, "submit": False}


def test_auto_sign_in_is_switched_for_one_login(vault):
    add(vault)
    box = "byId('vaultList').children[0].querySelectorAll('*').filter(e => e.type === 'checkbox')[0]"
    saved = "real('/vault').then(r => r.json()).then(d => d.logins.map(l => l.auto_sign_in))"
    vault.run("(globalThis.real = apiFetch, 1)")
    assert vault.run(f"{box}.checked") is False and vault.run(saved) == [False], "off by default"
    vault.run(f"({box}.checked = true, 1)")
    vault.run(f"{box}.fire('change')")
    assert status(vault) == f"Auto sign-in is on for {HOST}." and vault.run(saved) == [True]
    vault.run("(apiFetch = async () => new Response(JSON.stringify({ detail: 'no' }), { status: 409 }), 1)")
    vault.run(f"({box}.checked = false, 1)")
    vault.run(f"{box}.fire('change')")
    assert status(vault) == "no" and vault.run(f"{box}.checked") is True, "it shows what is saved"


def test_signing_in_is_the_main_button_and_enter_presses_it(page):  # noqa: F811
    action = card(page, "login", {})
    buttons = "place.querySelectorAll('*').filter(b => b.tag === 'button')"
    assert page.run(f"{buttons}.map(b => [b.textContent, b.className])") == [["Fill in and sign in", "approve"], ["Reject", "reject"], ["Only fill in", "quiet"]]
    enter = "fire('keydown', { key: 'Enter', preventDefault() {} })"
    page.run(f"({INPUTS}[0].value = 'me', globalThis.reply = {json.dumps({**action, 'status': 'done', 'result': {'summary': 'x', 'go_on': False}})}, 1)")
    page.run(f"{INPUTS}[0].{enter}")
    assert page.run("sent") == [], "without a password it only goes on to that field"
    page.run(f"({INPUTS}[1].value = 'word', 1)")
    page.run(f"{INPUTS}[1].{enter}")
    assert json.loads(page.run("sent[0][1]"))["submit"] is True and page.run("sent.length") == 1


def test_a_draft_and_a_click_show_exactly_what_happens(page):  # noqa: F811
    card(page, "draft", {"fields": [{"label": "To", "text": "a@example.com", "filled": False}, {"label": "Body", "text": "Hi\u202eyou", "filled": True}]})
    shown = page.run("place.textContent")
    assert "a@example.com" in shown and "has text already" in shown and "\u202e" not in shown and "Nothing is sent" in shown
    action = card(page, "click", {"label": "Send", "href": "https://x.com/a", "seen": "Delete all"})
    shown = page.run("place.textContent")
    assert "Link: Send" in shown and "it says: Delete all" in shown and "Leads to: https://x.com/a" in shown
    page.run(f"(globalThis.reply = {json.dumps({**action, 'status': 'rejected'})}, 1)")
    press(page, "Reject")
    assert page.run("sent") == [["/browser-actions/5/reject", ""]] and page.run("went") == [] and "Nothing was done" in page.run("place.textContent")


class TestHosted:
    @pytest.fixture
    def local_only(self):
        return False

    def test_there_is_no_vault_button(self, page):  # noqa: F811
        assert page.run("byId('openVaultBtn').style.display") == "none"
