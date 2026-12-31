"""Auto sign-in: the user lets the app sign in on one website without a click. Every other guard stays. A stand-in for the Keychain and the VM."""
import json

import pytest

from cortex_engine import api
from cortex_engine.core.desktop import DesktopError
from cortex_engine.core.local_browser import Browser
from cortex_engine.core.stop_signal import Stopped
from tests.test_desktop import machine  # noqa: F401
from tests.test_local_agent import User, call, chat, folder, local, owner, project, script  # noqa: F401
from tests.test_local_browser import Vm, asked, desktop, page, turn  # noqa: F401
from tests.test_vault import FILLED, HOST, LOGIN, NAME, SIGN_IN, WORD, save

CANVAS = page(text="Exam 1: 93%")
OPEN = [call("browser_open_url", url="https://canvas.jmu.edu")]


def switch(local, user, login, on=True, **more):  # noqa: F811
    body = {key: login[key] for key in ("domain", "label", "username")}
    return local.put(f"/vault/{login['id']}", json={**body, "auto_sign_in": on, **more}, headers=user.headers)


@pytest.fixture
def auto(local, owner):  # noqa: F811
    login = switch(local, owner, save(local, owner).json()).json()
    assert login["auto_sign_in"] is True
    return login


def browser(owner, *answers):  # noqa: F811
    return Browser(Vm(*answers), [], vault=api._vault({"id": owner.id}))


def did(browser):
    return [request["do"] for request in browser.desktop.asked]


def is_on(local, owner):  # noqa: F811
    return [login["auto_sign_in"] for login in local.get("/vault", headers=owner.headers).json()["logins"]]


# -- it signs in ----------------------------------------------------------------------------------------


def test_it_signs_in_without_a_click_and_goes_on(auto, owner):  # noqa: F811
    seen = browser(owner, SIGN_IN, SIGN_IN, FILLED, CANVAS)
    model, result = turn(seen, OPEN, "Your exam: 93%.")
    assert result["browser_actions"] == [] and result["answer"] == "Your exam: 93%." and "Exam 1: 93%" in model.results[0]
    assert seen.desktop.asked[2] == {"do": "fill", "host": HOST, "username": NAME, "password": WORD, "submit": True} and did(seen) == ["open", "login", "fill", "look"]
    assert result["steps"][0]["summary"].startswith(f"signed in on {HOST} with Auto sign-in")


def test_through_the_app_the_login_is_nowhere_but_in_the_vm(auto, desktop, machine, local, owner, monkeypatch, caplog):  # noqa: F811
    machine.does(pages={"open": SIGN_IN, "login": SIGN_IN, "fill": FILLED, "look": CANVAS})
    model = script(monkeypatch, OPEN, "Your exam: 93%.")
    with caplog.at_level("DEBUG"):
        events = chat(local, owner, message="Check my JMU Canvas dashboard for recent grades")
    done = events[-1][1]
    assert done["answer"] == "Your exam: 93%." and [r["do"] for r in asked(machine)] == ["open", "login", "fill", "look"]
    history = local.get(f"/conversations/{done['conversation_id']}", headers=owner.headers).text
    with api.storage.db.connect() as conn:
        rows = json.dumps([dict(row) for table in ("local_browser_actions", "local_agent_steps", "messages") for row in conn.execute(f"SELECT * FROM {table}").fetchall()], default=str)
    for text in (json.dumps(events, default=str), json.dumps(model.seen, default=str), history, rows, caplog.text, (machine.folder / "calls").read_text()):
        assert WORD not in text and NAME not in text


# -- only where the user switched it on -----------------------------------------------------------------


def test_it_is_off_by_default(local, owner):  # noqa: F811
    assert save(local, owner).json()["auto_sign_in"] is False
    seen = browser(owner, SIGN_IN)
    _, result = turn(seen, OPEN)
    assert [a["kind"] for a in result["browser_actions"]] == ["login"] and did(seen) == ["open"]


@pytest.mark.parametrize("saved", ["jmu.edu", "canvas.jmu.edu", "mylogin.jmu.edu.evil.com", "login.jmu.edu"])
def test_another_website_never_gets_it(local, owner, keychain, saved):  # noqa: F811
    switch(local, owner, save(local, owner, domain=saved).json())
    keychain.get = lambda *a: pytest.fail("a password was looked up")
    seen = browser(owner, SIGN_IN)
    _, result = turn(seen, OPEN)
    assert result["browser_actions"] == [{"kind": "login", "details": {"host": HOST}}] and did(seen) == ["open"]


def test_with_two_logins_the_user_chooses(auto, local, owner):  # noqa: F811
    switch(local, owner, save(local, owner, username="second").json())
    seen = browser(owner, SIGN_IN)
    assert turn(seen, OPEN)[1]["browser_actions"] and did(seen) == ["open"]


def test_it_belongs_to_one_user(auto, local):  # noqa: F811
    other = User(local)
    assert switch(local, other, auto, on=False).status_code == 409
    seen = browser(other, SIGN_IN)
    assert turn(seen, OPEN)[1]["browser_actions"] and did(seen) == ["open"]


def test_changes_keep_it_but_another_website_does_not(auto, local, owner):  # noqa: F811
    change = {"domain": HOST, "label": "School", "username": NAME}
    local.put(f"/vault/{auto['id']}", json=change, headers=owner.headers)
    assert is_on(local, owner) == [True]
    local.put(f"/vault/{auto['id']}", json={**change, "domain": "example.com", "password": "new"}, headers=owner.headers)
    assert is_on(local, owner) == [False]


# -- the guards -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("change", [
    {"need": "code"}, {"need": "captcha"}, {"login": {**LOGIN, "url": f"http://{HOST}/"}, "url": f"http://{HOST}/"}, {"login": {**LOGIN, "url": "https://evil.com/"}}, {"login": {**LOGIN, "url": f"https://{HOST}:8443/"}},
    {"login": {**LOGIN, "safe": False}}, {"login": {**LOGIN, "several": True}}, {"login": {**LOGIN, "signs": False}}, {"login": {**LOGIN, "user": False, "pass": False}},
])  # fmt: skip
def test_what_has_no_card_is_not_signed_in_either(auto, owner, keychain, change):  # noqa: F811
    """signs is False for "Delete my account", "Confirm password" and every other button that does not say that it signs in (test_desktop_driver)."""
    keychain.get = lambda *a: pytest.fail("a password was looked up")
    seen = browser(owner, {**SIGN_IN, **change})
    _, result = turn(seen, OPEN)
    assert did(seen) == ["open"] and result["browser_actions"] == [] and "ready" in result["answer"]


@pytest.mark.parametrize("now", [{"url": "https://evil.com/", "host": "evil.com"}, {"url": f"http://{HOST}/"}, {"safe": False}, {"several": True}, {"signs": False}, {"user": False, "pass": False}])
def test_the_page_is_checked_again_before_the_keychain_is_opened(auto, owner, keychain, now):  # noqa: F811
    keychain.get = lambda *a: pytest.fail("a password was looked up")
    seen = browser(owner, SIGN_IN, {**SIGN_IN, "login": {**LOGIN, **now}})
    _, result = turn(seen, OPEN)
    assert did(seen) == ["open", "login"] and "Auto sign-in was not possible" in result["answer"] and result["browser_actions"]


@pytest.mark.parametrize("change", [
    {"title": "Sign in to delete your account"}, {"url": f"https://{HOST}/login?next=%2Fsettings%2Fdeactivate"}, {"title": "Confirm your password"}, {"title": "Sign in again to close account"}, {"url": f"https://{HOST}/reauth"}, {"title": "Sign in to pay"}, {"title": "Change password"},
])  # fmt: skip
def test_a_sign_in_before_something_is_done_is_left_to_the_user(auto, owner, keychain, change):  # noqa: F811
    keychain.get = lambda *a: pytest.fail("a password was looked up")
    seen = browser(owner, {**SIGN_IN, **change, "login": {**LOGIN, "url": change.get("url", LOGIN["url"])}})
    assert turn(seen, OPEN)[1]["browser_actions"] and did(seen) == ["open"]


@pytest.mark.parametrize("sign_in", [True, False])
def test_when_the_model_asks_for_it_there_is_always_a_card(auto, owner, keychain, sign_in):  # noqa: F811
    """What the VM answers then has no title, so "Sign in to delete your account" could not be seen. Nothing it reads on a page may lead to a sign-in either."""
    keychain.get = lambda *a: pytest.fail("a password was looked up")
    answer = {key: value for key, value in SIGN_IN.items() if key != "title"}
    seen = browser(owner, {**answer, "sign_in": sign_in})
    seen.browser_fill_login(HOST)
    assert did(seen) == ["login"] and seen.actions == [{"kind": "login", "details": {"host": HOST}}]


def test_an_ordinary_page_with_a_name_field_after_it_is_no_wrong_password(auto, local, owner):  # noqa: F811
    seen = browser(owner, SIGN_IN, SIGN_IN, {**FILLED, "need": "login", "still_there": True, "sign_in": False}, CANVAS)
    _, result = turn(seen, OPEN, "Your exam: 93%.")
    assert result["answer"] == "Your exam: 93%." and is_on(local, owner) == [True]


@pytest.mark.parametrize("trouble", [DesktopError("no answer in time"), {"refused": "The page did not respond as expected: gone"}])
def test_an_attempt_that_is_not_clear_is_not_repeated(auto, local, owner, trouble):  # noqa: F811
    _, result = turn(browser(owner, SIGN_IN, SIGN_IN, trouble), OPEN)
    assert "switched it off" in result["answer"] and is_on(local, owner) == [False]


def test_a_refusal_in_the_vm_leads_to_the_card(auto, owner):  # noqa: F811
    seen = browser(owner, SIGN_IN, SIGN_IN, {"refused": "Nothing was filled in: the open page is not that website any more."})
    _, result = turn(seen, OPEN)
    assert result["browser_actions"] and "not that website any more" in result["answer"]


@pytest.mark.parametrize("after, said", [({"need": "code", "sign_in": True}, "on your phone"), ({"need": "captcha", "sign_in": True}, "captcha")])
def test_codes_duo_passkeys_and_captchas_wait_for_the_user(auto, owner, after, said):  # noqa: F811
    seen = browser(owner, SIGN_IN, SIGN_IN, {**FILLED, **after})
    _, result = turn(seen, OPEN)
    assert said in result["answer"] and "ready" in result["answer"] and result["browser_actions"] == [] and did(seen) == ["open", "login", "fill"]


def test_a_wrong_password_is_sent_once_and_switches_it_off(auto, local, owner):  # noqa: F811
    wrong = {**FILLED, "need": "login", "still_there": True, "sign_in": True}
    seen = browser(owner, SIGN_IN, SIGN_IN, wrong)
    _, result = turn(seen, OPEN)
    assert result["browser_actions"] and "switched it off" in result["answer"] and WORD not in result["answer"] and is_on(local, owner) == [False]
    later = browser(owner, SIGN_IN)
    turn(later, OPEN)
    assert did(later) == ["open"]


def test_it_tries_once_in_a_turn(auto, local, owner):  # noqa: F811
    seen = browser(owner, SIGN_IN, SIGN_IN, FILLED, SIGN_IN)  # signed in, and asked again at once
    _, result = turn(seen, OPEN)
    assert did(seen) == ["open", "login", "fill", "look"] and result["browser_actions"] and is_on(local, owner) == [False]


def test_stop_ends_it(auto, owner):  # noqa: F811
    for when, answers in (("fill", (SIGN_IN, SIGN_IN, Stopped(), {})), ("login", (SIGN_IN, SIGN_IN))):
        seen = browser(owner, *answers)
        asks = seen.desktop.ask_browser
        seen.desktop.ask_browser = lambda request, *a, seen=seen, asks=asks, when=when: (seen.stop.stop() if request["do"] == when else None, asks(request, *a))[1]
        _, result = turn(seen, OPEN)
        assert result["stopped"] and result["browser_actions"] == [] and ("fill" in did(seen)) == (when == "fill")


def test_the_model_can_not_switch_it_on_or_learn_of_it(auto, owner):  # noqa: F811
    from cortex_engine.core.local_agent import BROWSER_TOOLS, TOOLS

    assert "auto" not in json.dumps([*BROWSER_TOOLS, *TOOLS]).lower().replace("automatically", "")
    seen = browser(owner)
    assert "auto" not in seen.vault_list_domains()[0].lower()
    model, result = turn(seen, [call("_sign_in_alone", host=HOST, answer="x"), call("ask_browser", request="x")], "ok")
    assert [s["ok"] for s in result["steps"]] == [False, False] and did(seen) == []


def test_hosted_and_strangers_can_not_change_it(auto, local, owner, monkeypatch):  # noqa: F811
    from dataclasses import replace

    body = {"domain": HOST, "label": "", "username": NAME, "auto_sign_in": False}
    assert local.put(f"/vault/{auto['id']}", json=body, headers={**owner.headers, "origin": "https://evil.com"}).status_code == 403
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    assert local.put(f"/vault/{auto['id']}", json=body, headers=owner.headers).status_code == 403


def test_a_database_from_before_gets_the_setting_switched_off(tmp_path):
    from cortex_engine.core.local_store import LocalStore
    from cortex_engine.core.storage import ChatStorage

    storage = ChatStorage(tmp_path / "old.db")
    with storage.db.connect() as conn:
        conn.execute("CREATE TABLE local_logins (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, domain TEXT NOT NULL, label TEXT NOT NULL, username TEXT NOT NULL)")
        conn.execute("INSERT INTO local_logins (user_id, domain, label, username) VALUES (1, 'a.com', '', 'me')")
    assert [login["auto_sign_in"] for login in LocalStore(storage.db).list_logins(1)] == [False]
