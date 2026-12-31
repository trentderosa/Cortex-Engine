"""Saved logins, and the cards for signing in, writing and clicking in the desktop's browser. A stand-in for the Keychain and for the VM. No network."""
import json
from dataclasses import replace

import pytest

from cortex_engine import api
from cortex_engine.core import vault as v
from cortex_engine.core.local_browser import BY_CARD, Browser, wants_browser
from cortex_engine.core.local_workspace import WorkspaceError
from tests.test_desktop import machine  # noqa: F401
from tests.test_local_agent import User, call, chat, folder, local, owner, project, script  # noqa: F401
from tests.test_local_browser import Vm, asked, desktop, page, turn  # noqa: F401

HOST, NAME, WORD = "mylogin.jmu.edu", "duke-dog-77", "Zq9!correct-horse"
LOGIN = {"url": f"https://{HOST}/app", "host": HOST, "https": True, "user": True, "pass": True, "several": False, "safe": True, "signs": True}
SIGN_IN = {"url": LOGIN["url"], "title": "MyLogin", "sign_in": True, "need": "login", "captcha": False, "login": LOGIN}
FILLED = {"done": ["username", "password"], "sent": True, "still_there": False, "need": "", "sign_in": False, "captcha": False}
MAIL = page("https://mail.google.com/mail/", "Inbox", items=[])
MAIL["start"] = "s1"
MAIL["items"] = [
    {"id": 1, "kind": "field", "label": "To", "href": "", "ask": False, "search": False, "filled": False}, {"id": 2, "kind": "field", "label": "Message Body", "href": "", "ask": False, "search": False, "filled": True},
    {"id": 3, "kind": "button", "label": "Send", "href": "", "ask": True}, {"id": 4, "kind": "field", "label": "Search mail", "href": "", "ask": False, "search": True, "filled": False}, {"id": 5, "kind": "link", "label": "Drafts", "href": "https://mail.google.com/mail/#drafts", "ask": False},
]  # fmt: skip


def save(local, user, domain=HOST, username=NAME, password=WORD, label="JMU"):  # noqa: F811
    return local.post("/vault", json={"domain": domain, "label": label, "username": username, "password": password}, headers=user.headers)


# -- the vault ------------------------------------------------------------------------------------------


def test_add_change_and_delete(local, owner, keychain, caplog):  # noqa: F811
    with caplog.at_level("DEBUG"):
        made = save(local, owner, domain=f"https://{HOST}/app/x?y=1").json()
        assert made == {"id": made["id"], "domain": HOST, "label": "JMU", "username": NAME, "auto_sign_in": False} and [s.decode() for s in keychain.values()] == [WORD]
        assert save(local, owner).status_code == 409, "the same login twice"
        changed = local.put(f"/vault/{made['id']}", json={"domain": HOST, "label": "School", "username": NAME}, headers=owner.headers).json()
        assert changed["label"] == "School" and [s.decode() for s in keychain.values()] == [WORD]
        local.put(f"/vault/{made['id']}", json={"domain": HOST, "label": "", "username": NAME, "password": "other-word"}, headers=owner.headers)
        assert [s.decode() for s in keychain.values()] == ["other-word"]
        listed = local.get("/vault", headers=owner.headers)
        assert listed.json()["logins"][0]["username"] == NAME and "other-word" not in listed.text
        assert local.delete(f"/vault/{made['id']}", headers=owner.headers).json() == {"deleted": True}
    assert keychain == {} and local.get("/vault", headers=owner.headers).json() == {"logins": []}
    assert WORD not in caplog.text and "other-word" not in caplog.text and NAME not in caplog.text


def test_a_login_can_not_be_moved_to_another_website_without_its_password(local, owner):  # noqa: F811
    made = save(local, owner).json()
    moved = local.put(f"/vault/{made['id']}", json={"domain": "evil.com", "label": "", "username": NAME}, headers=owner.headers)
    assert moved.status_code == 409 and local.get("/vault", headers=owner.headers).json()["logins"][0]["domain"] == HOST


def test_no_password_in_the_database_or_in_an_error(local, owner, keychain, caplog):  # noqa: F811
    save(local, owner)
    with api.storage.db.connect() as conn:
        for table in ("local_logins", "local_browser_actions"):
            assert WORD not in json.dumps([dict(row) for row in conn.execute(f"SELECT * FROM {table}").fetchall()])
    keychain.set = lambda *a: (_ for _ in ()).throw(v.VaultError("macOS did not allow access to the Keychain."))
    with caplog.at_level("DEBUG"):
        answer = save(local, owner, username="second")
        wrong = local.post("/vault", json={"domain": "", "username": 5, "password": WORD}, headers=owner.headers)
    assert answer.status_code == 409 and WORD not in answer.text and wrong.status_code == 422 and WORD not in wrong.text and WORD not in caplog.text
    assert [login["username"] for login in local.get("/vault", headers=owner.headers).json()["logins"]] == [NAME], "no login without its password"
    assert WORD not in repr(api.SaveLogin(domain="x", username="y", password=WORD)) and WORD not in repr(api.ApproveBrowserAction(password=WORD))


def test_everybody_has_an_own_vault(local, owner):  # noqa: F811
    made, other = save(local, owner).json(), User(local)
    assert local.get("/vault", headers=other.headers).json() == {"logins": []} and local.get("/vault").status_code == 401
    assert local.delete(f"/vault/{made['id']}", headers=other.headers).status_code == 409 and local.get("/vault", headers=owner.headers).json()["logins"]


@pytest.mark.parametrize("typed, host", [("mylogin.jmu.edu", HOST), ("https://MyLogin.JMU.edu/app?x=1", HOST), (" example.com. ", "example.com"), ("m\u00fcnchen.de", "xn--mnchen-3ya.de")])
def test_the_address_of_a_login(typed, host):
    assert v.clean_domain(typed) == host


@pytest.mark.parametrize("typed", ["http://mylogin.jmu.edu", "https://mylogin.jmu.edu:8443", "localhost", "192.168.1.1", "javascript:1", "a b.com", "", "https://jmu.edu@evil.com"])
def test_addresses_that_can_not_have_a_login(typed):
    with pytest.raises(v.VaultError):
        v.clean_domain(typed)


def test_without_a_keychain_there_is_no_vault(local, owner, monkeypatch):  # noqa: F811
    monkeypatch.setattr(v.sys, "platform", "linux")
    monkeypatch.setattr(api, "_open_keychain", v.Keychain)
    assert local.get("/vault", headers=owner.headers).status_code == 501 and save(local, owner).status_code == 501


# -- what the model gets --------------------------------------------------------------------------------


def test_the_model_only_hears_names_of_websites(local, owner, keychain):  # noqa: F811
    save(local, owner)
    keychain.get = lambda *a: pytest.fail("a password was looked up")
    text, summary = Browser(Vm(), [], vault=api._vault({"id": owner.id})).vault_list_domains()
    assert f"- {HOST} (JMU)" in text and summary == "1 saved" and NAME not in text and WORD not in text


def test_a_sign_in_page_makes_a_card():
    browser = Browser(Vm(SIGN_IN), [])
    _, result = turn(browser, [call("browser_open_url", url="https://canvas.jmu.edu")])
    assert result["browser_actions"] == [{"kind": "login", "details": {"host": HOST}}] and "use the card below" in result["answer"] and len(browser.desktop.asked) == 1


@pytest.mark.parametrize("change, said", [
    ({"need": "code"}, "on your phone"), ({"need": "captcha"}, "you are a person"), ({"login": {**LOGIN, "url": f"http://{HOST}/"}, "url": f"http://{HOST}/"}, "https"), ({"login": {**LOGIN, "url": "https://evil.com/"}}, "has changed"),
    ({"login": {**LOGIN, "safe": False}}, "without https"), ({"login": {**LOGIN, "several": True}}, "more than one password"), ({"login": {**LOGIN, "signs": False}}, "does not say that it signs you in"), ({"login": {**LOGIN, "user": False, "pass": False}}, "no login fields of its own"),
])  # fmt: skip
def test_no_card_where_only_the_user_can_go_on(change, said):
    _, result = turn(Browser(Vm({**SIGN_IN, **change}), []), [call("browser_open_url", url="https://canvas.jmu.edu")])
    assert result["browser_actions"] == [] and said in result["answer"] and "ready" in result["answer"]


@pytest.mark.parametrize("domain, fine", [(HOST, True), (f"https://{HOST}/", True), ("jmu.edu", False), ("canvas.jmu.edu", False), ("mylogin.jmu.edu.evil.com", False), ("rnylogin.jmu.edu", False), ("myl\u043egin.jmu.edu", False)])
def test_browser_fill_login_is_for_exactly_the_open_website(domain, fine):
    vm = Vm(SIGN_IN)
    browser = Browser(vm, [])
    if fine:
        browser.browser_fill_login(domain)
        assert browser.actions == [{"kind": "login", "details": {"host": HOST}}] and vm.asked == [{"do": "login"}]
    else:
        with pytest.raises(WorkspaceError):
            browser.browser_fill_login(domain)
        assert browser.actions == []


def test_a_draft_is_one_card_for_all_its_fields():
    vm = Vm(MAIL)
    _, result = turn(Browser(vm, []), [call("browser_open_url", url="https://mail.google.com")], [call("browser_type", element_id=1, text="a@example.com"), call("browser_type", element_id=2, text="Hi\nyou")], "Please look at the draft.")
    (action,) = result["browser_actions"]
    assert action["kind"] == "draft" and [(f["label"], f["text"], f["filled"]) for f in action["details"]["fields"]] == [("To", "a@example.com", False), ("Message Body", "Hi\nyou", True)]
    assert len(vm.asked) == 1 and "Hi" not in json.dumps(result["steps"])


def test_nothing_else_happens_while_a_draft_waits():
    browser = Browser(Vm(MAIL), [])
    browser.browser_open_url("https://mail.google.com")
    browser.browser_type(1, "x")
    for do, given in ((browser.browser_click, (3,)), (browser.browser_click, (5,)), (browser.browser_open_url, ("https://mail.google.com",)), (browser.browser_snapshot, ()), (browser.browser_fill_login, (HOST,))):
        with pytest.raises(WorkspaceError, match="first has to decide"):
            do(*given)
    assert len(browser.actions) == 1


def test_send_only_makes_a_card():
    vm = Vm(MAIL)
    model, result = turn(Browser(vm, []), [call("browser_open_url", url="https://mail.google.com")], [call("browser_click", element_id=3), call("browser_click", element_id=5)], "Shall I send it?")
    assert result["browser_actions"] == [{"kind": "click", "details": {"host": "mail.google.com", "id": 3, "label": "Send", "href": "", "seen": "", "start": "s1"}}] and len(vm.asked) == 1
    assert "[3] Send" in model.results[0].split("Asks first")[1] and "[4] Search mail (search box)" in model.results[0]


def test_a_search_box_is_free_only_on_a_website_the_user_or_the_model_chose():
    vm = Vm(MAIL, page())
    browser = Browser(vm, [])
    browser.browser_open_url("https://mail.google.com")
    browser.browser_type(4, "from:prof")
    assert vm.asked[-1] == {"do": "type", "id": 4, "text": "from:prof"} and browser.actions == []
    lured = {**MAIL, "url": "https://evil.com/"}
    browser = Browser(Vm(lured), ["check canvas"], {"canvas.jmu.edu"}, read=True)
    browser.browser_snapshot()
    browser.browser_type(4, "exam 93")
    assert browser.actions[0]["kind"] == "draft" and len(browser.desktop.asked) == 1


def test_browser_type_refuses_what_is_no_field():
    browser = Browser(Vm(MAIL), [])
    browser.browser_snapshot()
    for number, text in ((3, "x"), (99, "x"), (1, ""), (1, "x" * 6001)):
        with pytest.raises(WorkspaceError):
            browser.browser_type(number, text)
    assert browser.actions == []


# -- the cards, through the app -------------------------------------------------------------------------


def ask_for(local, owner, monkeypatch, machine, *replies, message="Check my JMU Canvas dashboard", more=None, **pages):  # noqa: F811
    """(the answer, its card)"""
    machine.does(pages=pages)
    script(monkeypatch, *replies)
    done = chat(local, owner, message=message, **(more or {}))[-1][1]
    (card,) = done["agent"]["browser_actions"]
    return done, card


def approve(local, owner, card, **body):  # noqa: F811
    return local.post(f"/browser-actions/{card['id']}/approve", json=body, headers=owner.headers)


def sign_in_card(local, owner, monkeypatch, machine, **pages):  # noqa: F811
    return ask_for(local, owner, monkeypatch, machine, [call("browser_open_url", url="https://canvas.jmu.edu")], **{"open": SIGN_IN, "login": SIGN_IN, "fill": FILLED, **pages})


def test_a_saved_login_is_filled_in_after_the_click(desktop, machine, local, owner, monkeypatch, caplog):  # noqa: F811
    login = save(local, owner).json()
    with caplog.at_level("DEBUG"):
        done, card = sign_in_card(local, owner, monkeypatch, machine)
        assert card["details"] == {"host": HOST} and not [r for r in asked(machine) if r["do"] == "fill"]
        answer = approve(local, owner, card, login_id=login["id"])
    assert answer.json()["status"] == "done" and answer.json()["result"]["go_on"] is True
    assert [r for r in asked(machine) if r["do"] == "fill"] == [{"do": "fill", "host": HOST, "username": NAME, "password": WORD, "submit": True}]
    assert approve(local, owner, card, login_id=login["id"]).status_code == 409, "one click, one sign-in"
    # The login went to the VM on the program's input, and is nowhere else.
    history = local.get(f"/conversations/{done['conversation_id']}", headers=owner.headers).text
    model = script(monkeypatch, "Fine.")
    chat(local, owner, message=f"{BY_CARD}{answer.json()['result']['summary']}\nContinue if there is more to do.", conversation_id=done["conversation_id"])
    with api.storage.db.connect() as conn:
        rows = json.dumps([dict(row) for table in ("local_browser_actions", "local_agent_steps", "messages") for row in conn.execute(f"SELECT * FROM {table}").fetchall()], default=str)
    for text in (answer.text, history, json.dumps(model.seen, default=str), caplog.text, (machine.folder / "calls").read_text(), rows):
        assert WORD not in text and NAME not in text
    assert "sign in on mylogin.jmu.edu: was approved by the user and is done" in model.seen[0][0][-1]["content"] and {"browser_type"} <= {t["function"]["name"] for t in model.seen[0][1]}


def test_a_login_from_the_card_can_be_saved(desktop, machine, local, owner, monkeypatch, keychain):  # noqa: F811
    _, card = sign_in_card(local, owner, monkeypatch, machine)
    assert approve(local, owner, card).status_code == 409 and not [r for r in asked(machine) if r["do"] == "fill"]
    answer = approve(local, owner, card, username=NAME, password=WORD, save=True, submit=False)
    assert "saved in the Vault" in answer.json()["result"]["summary"] and answer.json()["result"]["go_on"] is False and WORD not in answer.text
    assert local.get("/vault", headers=owner.headers).json()["logins"][0]["domain"] == HOST and list(keychain.values()) == [WORD.encode()]


def test_a_wrong_password_is_not_saved_and_the_card_stays(desktop, machine, local, owner, monkeypatch, keychain):  # noqa: F811
    _, card = sign_in_card(local, owner, monkeypatch, machine, fill={**FILLED, "still_there": True, "need": "login", "sign_in": True})
    answer = approve(local, owner, card, username=NAME, password=WORD, save=True)
    assert answer.status_code == 409 and "may be wrong" in answer.json()["detail"] and keychain == {}
    machine.does(pages={"login": SIGN_IN, "fill": {**FILLED, "need": "code", "sign_in": True}})
    answer = approve(local, owner, card, username=NAME, password=WORD).json()
    assert answer["status"] == "done" and answer["result"]["go_on"] is False and "on your phone" in answer["result"]["summary"]


@pytest.mark.parametrize("now", [
    {**LOGIN, "url": "https://evil.com/"}, {**LOGIN, "url": f"http://{HOST}/"}, {**LOGIN, "url": f"https://{HOST}.evil.com/"}, {**LOGIN, "url": "https://rnylogin.jmu.edu/"}, {**LOGIN, "url": f"https://{HOST}:8443/"},
    {**LOGIN, "url": "https://jmu.edu/"}, {**LOGIN, "safe": False}, {**LOGIN, "several": True}, {**LOGIN, "user": False, "pass": False}, {**LOGIN, "signs": False},
])  # fmt: skip
def test_the_page_is_checked_again_before_the_keychain_is_opened(desktop, machine, local, owner, monkeypatch, keychain, now):  # noqa: F811
    login = save(local, owner).json()
    _, card = sign_in_card(local, owner, monkeypatch, machine, login={**SIGN_IN, "login": now})
    keychain.get = lambda *a: pytest.fail("the password was looked up")
    assert approve(local, owner, card, login_id=login["id"]).status_code == 409 and approve(local, owner, card, username=NAME, password=WORD).status_code == 409
    assert not [r for r in asked(machine) if r["do"] == "fill"]


def test_a_login_of_another_website_is_never_used(desktop, machine, local, owner, monkeypatch, keychain):  # noqa: F811
    other = save(local, owner, domain="jmu.edu").json()
    _, card = sign_in_card(local, owner, monkeypatch, machine)
    keychain.get = lambda *a: pytest.fail("the password was looked up")
    answer = approve(local, owner, card, login_id=other["id"])
    assert answer.status_code == 409 and "exactly its own website" in answer.json()["detail"]


def test_full_autonomy_changes_nothing(desktop, machine, local, owner, project, monkeypatch, keychain):  # noqa: F811
    save(local, owner)
    keychain.get = lambda *a: pytest.fail("the password was looked up")
    api._local_store().set_autonomy(project, api._local_store().get_folder(project))
    _, card = ask_for(local, owner, monkeypatch, machine, [call("browser_open_url", url="https://canvas.jmu.edu")], more={"workspace_id": project}, open=SIGN_IN)
    assert card["kind"] == "login" and card["status"] == "pending"
    _, card = ask_for(local, owner, monkeypatch, machine, [call("browser_open_url", url="https://mail.google.com")], [call("browser_click", element_id=3)], "?", message="Open mail.google.com and send my draft", more={"workspace_id": project}, open=MAIL)
    assert card["kind"] == "click" and card["status"] == "pending" and {r["do"] for r in asked(machine)} == {"open"}


def test_the_agent_has_no_way_to_approve():
    """Whatever the agent can call only makes a card: the requests that act are sent by perform() and fill_login(), and those only by the route.
    The exception is what the user switched on in the Vault, and that is one method (test_auto_sign_in.py)."""
    import inspect

    from cortex_engine.core import local_agent, local_browser

    source = inspect.getsource(local_browser.Browser).replace(inspect.getsource(local_browser.Browser._sign_in_alone), "") + inspect.getsource(local_agent)
    assert not any(word in source for word in ('"act"', '"point"', '"draft", "host": details', '"fill"', "perform(", " fill_login(", ".secret(", "stop_auto", "auto_sign_in"))
    assert "browser" not in inspect.getsource(api.Autopilot).lower() and "pilot" not in inspect.signature(local_browser.perform).parameters


def test_an_approved_draft_and_an_approved_click(desktop, machine, local, owner, monkeypatch):  # noqa: F811
    replies = ([call("browser_open_url", url="https://mail.google.com")], [call("browser_type", element_id=1, text="a@example.com")], "Look at it.")
    done, card = ask_for(local, owner, monkeypatch, machine, *replies, message="Draft an email in Gmail", open=MAIL, draft={"done": 1})
    assert card["details"]["fields"] == [{"label": "To", "text": "a@example.com", "filled": False}]
    result = approve(local, owner, card).json()["result"]
    assert result == {"summary": "1 text was filled in on mail.google.com. Nothing was sent.", "go_on": True}
    assert asked(machine)[-1] == {"do": "draft", "host": "mail.google.com", "start": "s1", "fields": [{"id": 1, "label": "To", "text": "a@example.com"}]}
    _, card = ask_for(local, owner, monkeypatch, machine, [call("browser_snapshot")], [call("browser_click", element_id=3)], "?", message="send it", more={"conversation_id": done["conversation_id"]}, look=MAIL, act={"refused": "The page has changed."})
    assert approve(local, owner, card).status_code == 409
    machine.does(pages={"act": {"done": True}})
    assert approve(local, owner, card).json()["status"] == "done" and asked(machine)[-1] == {"do": "act", "host": "mail.google.com", "id": 3, "label": "Send", "href": "", "seen": "", "start": "s1"}


@pytest.mark.parametrize("card_of", ["login", "click"])
def test_no_answer_in_time_ends_the_card(desktop, machine, local, owner, monkeypatch, card_of):  # noqa: F811
    from cortex_engine.core.sandbox import SandboxError

    if card_of == "login":
        _, card = sign_in_card(local, owner, monkeypatch, machine)
    else:
        _, card = ask_for(local, owner, monkeypatch, machine, [call("browser_open_url", url="https://mail.google.com")], [call("browser_click", element_id=3)], "?", message="Open mail.google.com and send my draft", open=MAIL)
    real = api.Desktop.ask_browser
    monkeypatch.setattr(api.Desktop, "ask_browser", lambda self, request, *a: real(self, request, *a) if request["do"] == "login" else (_ for _ in ()).throw(SandboxError("too slow")))
    answer = approve(local, owner, card, username=NAME, password=WORD, save=True).json()
    assert answer["status"] == "unclear" and "may have been done" in answer["result"]["summary"] and not answer["result"]["go_on"]
    assert approve(local, owner, card, username=NAME, password=WORD).status_code == 409 and local.get("/vault", headers=owner.headers).json() == {"logins": []}


def test_two_clicks_at_once_do_it_once(desktop, machine, local, owner, monkeypatch):  # noqa: F811
    import threading

    _, card = ask_for(local, owner, monkeypatch, machine, [call("browser_open_url", url="https://mail.google.com")], [call("browser_click", element_id=3)], "?", message="Open mail.google.com and send my draft", open=MAIL)
    did, inside, go = [], threading.Event(), threading.Event()

    def slow(desktop, action):
        did.append(action["id"])
        inside.set()
        go.wait(10)
        return {"summary": "x", "go_on": True}

    monkeypatch.setattr(api, "perform", slow)
    first = threading.Thread(target=lambda: approve(local, owner, card))
    first.start()
    assert inside.wait(10)
    second, rejected = approve(local, owner, card), local.post(f"/browser-actions/{card['id']}/reject", headers=owner.headers)
    go.set()
    first.join()
    assert second.status_code == rejected.status_code == 409 and did == [card["id"]]


def test_reject(desktop, machine, local, owner, monkeypatch):  # noqa: F811
    done, card = sign_in_card(local, owner, monkeypatch, machine)
    assert local.post(f"/browser-actions/{card['id']}/reject", headers=owner.headers).json()["status"] == "rejected" and approve(local, owner, card, username=NAME, password=WORD).status_code == 409
    model = script(monkeypatch, "Fine.")
    chat(local, owner, message="and now?", conversation_id=done["conversation_id"])
    assert "rejected by the user" in model.seen[0][0][-1]["content"] and not [r for r in asked(machine) if r["do"] == "fill"]
    local.delete(f"/conversations/{done['conversation_id']}", headers=owner.headers)
    assert api._local_store().list_browser_actions(done["conversation_id"]) == []


def test_a_card_belongs_to_its_user_and_to_this_page(desktop, machine, local, owner, monkeypatch):  # noqa: F811
    _, card = sign_in_card(local, owner, monkeypatch, machine)
    assert approve(local, User(local), card, username=NAME, password=WORD).status_code == 404 and local.post(f"/browser-actions/{card['id']}/approve", json={}).status_code == 401
    headers = {**owner.headers, "origin": "https://evil.com"}
    for method, path in (("post", f"/browser-actions/{card['id']}/approve"), ("post", f"/browser-actions/{card['id']}/reject"), ("get", "/vault")):
        assert getattr(local, method)(path, headers=headers, **({"json": {}} if method == "post" else {})).status_code == 403


def test_hosted_mode_has_no_vault_and_no_cards(local, owner, monkeypatch, keychain):  # noqa: F811
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    monkeypatch.setattr(api, "_open_keychain", lambda: pytest.fail("the Keychain was opened"))
    body = {"domain": HOST, "username": NAME, "password": WORD}
    for method, path in (("GET", "/vault"), ("POST", "/vault"), ("PUT", "/vault/1"), ("DELETE", "/vault/1"), ("POST", "/browser-actions/1/approve"), ("POST", "/browser-actions/1/reject"), ("GET", "/desktop"), ("POST", "/browser-runs/x/stop")):
        for given in (body, {}):
            assert local.request(method, path, json=given, headers=owner.headers).status_code == 403, path


def test_a_website_that_only_a_card_named_is_not_one_the_user_wrote(desktop, machine, local, owner, monkeypatch):  # noqa: F811
    done, _ = sign_in_card(local, owner, monkeypatch, machine)
    script(monkeypatch, "Ok.")
    question = f"{BY_CARD}The button on evil.com was clicked.\nContinue if there is more to do."
    made = []
    monkeypatch.setattr(api, "Browser", lambda *a, **k: made.append(Browser(*a, **k)) or made[0])
    chat(local, owner, message=question, conversation_id=done["conversation_id"])
    assert "evil.com" not in made[0].said and not made[0]._chosen("evil.com")


def test_after_a_card_the_browser_goes_on():
    question = f"{BY_CARD}2 texts were filled in on mail.google.com. Nothing was sent.\nContinue if there is more to do."
    assert wants_browser(question, True, True) and not wants_browser(question, False, False) and not wants_browser("Approved. Commit abc was pushed\nContinue if there is more to do.", False, True)


@pytest.mark.parametrize("question", ["Draft an email to my professor in Gmail", "Sign in to canvas.jmu.edu", "log in to https://example.com", "Please check my Outlook", "Open mail.google.com and send my draft"])
def test_questions_for_the_browser(question):
    assert wants_browser(question, False, False) and wants_browser(question, False, True)


@pytest.mark.parametrize("question", ["Why is Gmail so slow?", "Draft an email to my professor", "Write a login page"])
def test_questions_that_need_no_browser(question):
    assert not wants_browser(question, False, False)
