"""What the browser tools may open and click, and the program in the VM that holds to it. The real browser is in scripts/live_browser_check.py."""
import json
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from urllib.parse import unquote

import pytest

from cortex_engine.core import desktop as dt
from cortex_engine.desktop import browser_rules as rules
from cortex_engine.desktop.browser_rules import Refused, check_click, check_link, check_name, check_url, is_sign_in


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "chrome://settings", "javascript:alert(1)", "JavaScript:alert(1)", "data:text/html,x", "ftp://example.com/", "mailto:a@example.com", "view-source:https://example.com", "about:blank",
    "ws://example.com", "blob:https://example.com/1", "https:/example.com", "https:example.com", "http:///example.com", "", "   ", "https://", "zoommtg://x.com",
])  # fmt: skip
def test_only_web_addresses(url):
    with pytest.raises(Refused):
        check_url(url)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/", "http://127.1/", "http://localhost", "http://LOCALHOST:8000", "http://localhost./", "http://app.localhost/", "http://0.0.0.0/", "http://0/", "http://2130706433/", "http://0x7f000001/", "http://0x7f.1/",
    "http://0177.0.0.1/", "http://127.0.0.1./", "http://10.0.0.1/", "http://172.16.0.1/", "http://172.31.255.255", "http://192.168.1.1/", "http://192.168.64.1:8000/", "http://169.254.169.254/latest", "http://100.64.0.1/",
    "http://224.0.0.1/", "http://255.255.255.255/", "http://[::1]/", "http://[::]/", "http://[::ffff:127.0.0.1]/", "http://[::ffff:c0a8:101]/", "http://[fe80::1]/", "http://[fd00::1]/", "http://[64:ff9b::7f00:1]/", "http://[2002:7f00:1::]/",
    "http://[::127.0.0.1]/", "http://printer.local/", "http://router/", "http://nas.lan", "http://my.home.arpa/", "http://x.internal/", "http://\uff11\uff12\uff17.0.0.1/", "http://127\u30020\u30020\u30021/", "127.0.0.1:8000", "192.168.1.1",
])  # fmt: skip
def test_nothing_on_this_computer_or_the_home_network(url):
    with pytest.raises(Refused, match="home network|valid|Only"):
        check_url(url)


@pytest.mark.parametrize("url", [
    "https://canvas.jmu.edu@192.168.1.1/", "https://canvas.jmu.edu:x@evil.com/", "https://evil.com\\@canvas.jmu.edu/", "https://exa mple.com/", "https://example.com/\nHost: x", "https://%31%32%37.0.0.1/", "https://ex%61mple.com/",
    "https://example.com:99999/", "https://example..com/", "https://" + "a" * 2000 + ".com/",
])  # fmt: skip
def test_addresses_that_a_browser_may_read_differently(url):
    with pytest.raises(Refused):
        check_url(url)


@pytest.mark.parametrize("url, opened", [
    ("https://canvas.jmu.edu", "https://canvas.jmu.edu"), ("canvas.jmu.edu/courses/1", "https://canvas.jmu.edu/courses/1"), ("example.com:8443/x", "https://example.com:8443/x"), ("http://172.32.0.1/", "http://172.32.0.1/"),
    ("https://8.8.8.8/", "https://8.8.8.8/"), ("https://[2606:4700::1111]/", "https://[2606:4700::1111]/"), ("https://m\u00fcnchen.de/", "https://m\u00fcnchen.de/"), (" https://localhost.com/ ", "https://localhost.com/"),
])  # fmt: skip
def test_public_websites(url, opened):
    assert check_url(url) == opened


@pytest.mark.parametrize("found, fine", [
    (["93.184.216.34"], True), (["93.184.216.34", "2606:4700::1111"], True), (["192.168.1.1"], False), (["93.184.216.34", "10.0.0.1"], False), (["127.0.0.1"], False), (["::1"], False), (["::ffff:10.0.0.1"], False), ([], False),
])  # fmt: skip
def test_a_public_name_must_not_lead_home(found, fine):
    def look_up(host, port):
        assert host == "example.com"
        return [(0, 0, 0, "", (address, 0)) for address in found]

    if fine:
        return check_name("https://example.com/x", look_up)
    with pytest.raises(Refused, match="home network"):
        check_name("https://example.com/x", look_up)


def test_an_unknown_name():
    def look_up(host, port):
        raise OSError

    with pytest.raises(Refused, match="no website"):
        check_name("https://nowhere.example.com", look_up)


@pytest.mark.parametrize("url", [
    "https://canvas.jmu.edu/logout", "https://x.com/account/sign_out", "https://x.com/?action=logout", "https://x.com/courses/1/drop", "https://x.com/item/5/delete", "https://x.com/#/logout", "https://x.com/unsubscribe?u=1", "https://x.com/log%6Fut",
    "https://canvas.jmu.edu/files/1/download?download_frd=1", "https://x.com/report.zip", "https://x.com/a.docx?x=1", "https://docs.google.com/forms/d/e/1/formResponse?entry.1=x", "https://x.com/cart/checkout", "https://x.com/Logout.aspx",
])  # fmt: skip
def test_addresses_that_act_when_they_are_opened(url):
    with pytest.raises(Refused):
        check_link(url)


@pytest.mark.parametrize("url", ["https://x.com/blog/how-to-delete-a-file", "https://canvas.jmu.edu/courses/1/assignments/2/submissions/3", "https://x.com/dropdown", "https://x.com/a.pdf", "https://en.wikipedia.org/wiki/Payment"])
def test_addresses_that_only_sound_like_it(url):
    assert check_link(url) == url


def link(label, href="https://canvas.jmu.edu/courses/1", **more):
    return {"tag": "a", "kind": "link", "label": label, "href": href, **more}


@pytest.mark.parametrize("item", [
    *[{"tag": "button", "kind": "button", "label": label} for label in ("Submit", "Send", "Delete", "Drop", "Post", "Save", "Enroll", "Pay now", "Confirm", "Sign out", "Next", "")],
    *[{"tag": tag, "kind": kind, "label": "Courses", "submits": True} for tag, kind in (("input", "button"), ("button", "opens"), ("button", "tab"))],
    {"tag": "input", "kind": "opens", "label": "Search"},
    *[{"tag": "button", "kind": kind, "label": label} for kind in ("opens", "tab") for label in ("Submit assignment", "Drop class", "Send", "Delete", "Post", "Save", "Enroll", "Pay", "Confirm", "Log out", "Really delete?", "")],
    *[link(label) for label in ("Submit Assignment", "submit", "\u2713 Submit", "Send message", "Delete", "Drop class", "Post reply", "Save changes", "Enroll now", "Pay tuition", "Confirm", "Sign out", "Log out", "Logout",
                                "Click here if you want to sign out of all of your sessions", "Withdraw")],
    link("Slides", download=True), link("Slides", "https://x.com/a.pptx"), link("Mail", "mailto:a@example.com"), link("Call", "tel:123"), link("Join", "zoommtg://x"), link("Menu", "javascript:submitAction()"), link("Router", "http://192.168.1.1/"),
    *[link(label) for label in ("Yes, delete course", "Quiz: Start", "Take the Quiz", "Resume quiz", "OK, submit it")], *[{"tag": "button", "kind": "opens", "label": label} for label in ("Deletes the course", "Submitting...")],
    {"tag": "span", "kind": "opens", "label": "Details", "inside": True}, {"tag": "a", "kind": "tab", "label": "Grades", "inside": True},
    link("Cortex", "http://127.0.0.1:8000/"), link("Bye", "https://canvas.jmu.edu/logout"), link("x", ""), {"label": "x"}, {},
])  # fmt: skip
def test_what_can_not_be_clicked(item):
    with pytest.raises(Refused):
        check_click(item)


@pytest.mark.parametrize("item", [
    *[link(label) for label in ("Dashboard", "Grades", "Announcements", "Post Office", "Discussion: your first post", "Submissions", "New announcements", "Exam 1", "Submitted work", "")],
    link("Syllabus", "https://x.com/a.pdf"),
    *[{"tag": "button", "kind": kind, "label": label} for kind in ("opens", "tab") for label in ("Spring 2027", "Course menu", "Past Enrollments", "Upcoming", "New grades")],
])  # fmt: skip
def test_what_can_be_clicked(item):
    check_click(item)


@pytest.mark.parametrize("url, title, facts, expected", [
    ("https://mylogin.jmu.edu/app/x/sso/saml?SAMLRequest=1", "MyLogin", {}, True),
    ("https://jmu.okta.com/", "", {}, True), ("https://api-1.duosecurity.com/frame", "", {}, True), ("https://login.microsoftonline.com/x", "", {}, True), ("https://accounts.google.com/v3", "", {}, True),
    ("https://x.com/start", "Welcome", {"passwords": 1, "length": 200}, True), ("https://x.com/users/login", "x", {"passwords": 1, "length": 9000}, True), ("https://x.com/", "Sign in - X", {"fields": 1, "length": 200}, True),
    ("https://x.com/", "Two-Factor Authentication", {"fields": 1, "length": 200}, True), ("https://x.com/", "x", {"frames": ["api-1.duosecurity.com"]}, True),
    ("https://canvas.jmu.edu/?login_success=1", "Dashboard", {"fields": 1, "length": 2000}, False), ("https://en.wikipedia.org/wiki/Login", "Login - Wikipedia", {"fields": 1, "length": 20000}, False),
    ("https://news.com/", "News", {"passwords": 1, "length": 20000}, False), ("https://x.com/", "Home", {"fields": 1, "length": 100}, False), ("https://notokta.com/", "", {}, False), ("https://sso2.x.edu/", "", {}, True), ("https://login-prod.x.edu/", "", {}, True),
    *[(f"https://{host}/", "", {}, False) for host in ("cash.app", "castle.com", "casper.com", "casetext.com", "ssoready.com")],
])  # fmt: skip
def test_sign_in_pages(url, title, facts, expected):
    assert is_sign_in(url, title, facts) is expected


def test_chromium_itself_keeps_every_page_off_the_home_network():
    policies = json.loads((dt.FILES / "policies.json").read_text())
    assert policies["WebRtcIPHandling"] == "disable_non_proxied_udp" and all(policies[name] == ["*"] for name in ("LocalNetworkAccessBlockedForUrls", "LocalNetworkBlockedForUrls", "LoopbackNetworkBlockedForUrls"))
    settings = policies["ProxySettings"]
    kind, script = settings["ProxyPacUrl"].split(",", 1)
    script = unquote(script)
    assert settings["ProxyMode"] == "pac_script" and settings["ProxyPacMandatory"] is True and kind == "data:application/x-ns-proxy-autoconfig"
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10", "fc00::/7", "fe80::/10"):
        assert f'"{network}"' in script


# -- the program in the VM ------------------------------------------------------------------------------


@pytest.fixture
def driver(monkeypatch):
    monkeypatch.setitem(sys.modules, "browser_rules", rules)
    loader = SourceFileLoader("cortex_driver", str(dt.FILES / "cortex-driver"))
    module = module_from_spec(spec_from_loader("cortex_driver", loader))
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    loader.exec_module(module)
    monkeypatch.setattr(rules, "check_name", lambda url: None)
    return module


@pytest.fixture
def chromium(driver, monkeypatch):
    """The driver with a stand-in for Chromium. .now: the element as it is at the click. .page: what a snapshot finds."""
    made = driver.Chromium.__new__(driver.Chromium)
    made.stop, made.loading, made.gone, made.number = driver.threading.Event(), None, False, 0
    made.born = "start-1"
    made.secrets, made.write = [], 0  # write: the pipe
    made.one, made.turn, made.run_now, made.ended, made.reading = driver.threading.Lock(), driver.threading.Lock(), None, [], None
    made.typing, made.there, made.icons = "", 5, []
    made.calls, made.now, made.spot = [], None, {"x": 1, "y": 2, "free": True}
    made.page = {"url": "https://canvas.jmu.edu/", "title": "Dashboard", "text": "Hi", "items": [], "moreItems": 0, "passwords": 0, "fields": 0, "frames": [], "captcha": False, "length": 5000}

    def call(method, session=None, seconds=10, **params):
        made.calls.append((method, params))
        script = params.get("functionDeclaration", "")
        if method == "DOM.getNodeForLocation":  # what a click there really reaches
            made.looked_at = params["x"], params["y"]
            return {"backendNodeId": made.there}
        if method == "DOM.describeNode":
            return {"node": {"backendNodeId": 5, "pseudoElements": made.icons}}
        if params.get("returnByValue") and ".data" in params.get("expression", ""):
            return {"result": {"value": json.loads(json.dumps(made.page))}}
        if script == driver.TYPE:
            return {"result": {"value": made.typing}}
        if "this.data" in script:
            return {"result": {"value": json.loads(json.dumps(made.page))}}
        if "describe" in script:
            return {"result": {"value": made.now}}
        if script:
            return {"result": {"value": made.spot}}
        return {"result": {"objectId": "kept"}}

    made.call, made.apart, made.settle, made.tab = call, lambda session: 1, lambda session: None, lambda: ("s", "t")
    made.logins = []  # what the login form says, one after the other. The last one stays

    def run(session, script, *args, **more):
        if script == driver.LOGIN:
            made.calls.append(("LOGIN", args))
            return made.logins.pop(0) if len(made.logins) > 1 else made.logins[0]
        if "scrollX" in script:
            return [0, 2000.5]
        return made.page["url"].split("/")[2] if "location.host" in script and "href" not in script else [made.page["url"], "x"]

    made.run = run
    return made


def form(host="login.example.com", user=True, password=True, **more):
    return {"born": 1, "url": f"https://{host}/", "host": host, "https": True, "user": user, "pass": password, "several": False, "safe": True, "signs": True, **more}


def did(chromium, method):
    return [params for name, params in chromium.calls if name == method]


def test_only_what_can_be_clicked_gets_a_number(chromium):
    chromium.page["items"] = [link("Grades"), {"tag": "button", "kind": "button", "label": "Submit", "href": ""}, {"tag": "button", "kind": "opens", "label": "Courses", "href": ""}, link("Log out"), {"tag": "input", "kind": "button", "label": "Agree", "href": ""}]
    page = chromium.answer({"do": "look"})
    assert [(i["id"], i["label"], i["ask"]) for i in page["items"]] == [(1, "Grades", False), (2, "Submit", True), (3, "Courses", False), (4, "Log out", True)] and page["blocked"] == ["Agree"]
    assert [i["id"] for i in chromium.answer({"do": "look"})["items"]] == [5, 6, 7, 8]  # an old number never means something new
    assert "latest snapshot" in chromium.answer({"do": "click", "id": 1})["refused"]


def test_menus_keep_a_place_beside_a_long_page(chromium):
    chromium.page["items"] = [link(f"Item {n}", main=True) for n in range(100)] + [link(f"Menu {n}") for n in range(50)]
    page = chromium.answer({"do": "look"})
    assert [i["label"] for i in page["items"]] == [f"Item {n}" for n in range(60)] + [f"Menu {n}" for n in range(30)] and page["moreItems"] == 60
    chromium.page["items"] = [link(f"Menu {n}") for n in range(100)]
    assert len(chromium.answer({"do": "look"})["items"]) == 90


def test_a_link_is_opened_by_its_address(chromium):
    chromium.page["items"] = [link("Grades")]
    chromium.answer({"do": "look"})
    chromium.now = link("Grades")
    assert chromium.answer({"do": "click", "id": 1})["clicked"] == "Grades"
    assert did(chromium, "Page.navigate") == [{"url": "https://canvas.jmu.edu/courses/1"}] and not did(chromium, "Input.dispatchMouseEvent")


@pytest.mark.parametrize("now", [
    {"tag": "button", "kind": "opens", "label": "Submit", "href": ""}, {"tag": "button", "kind": "opens", "label": "Courses", "href": "", "submits": True}, link("Grades", "http://192.168.1.1/"), link("Grades", "https://canvas.jmu.edu/logout"), None,
])  # fmt: skip
def test_the_element_is_judged_as_it_is_at_the_click(chromium, now):
    chromium.page["items"] = [{"tag": "button", "kind": "opens", "label": "Courses", "href": ""}]
    chromium.answer({"do": "look"})
    chromium.now = now
    assert "refused" in chromium.answer({"do": "click", "id": 1})
    assert not did(chromium, "Input.dispatchMouseEvent") and not did(chromium, "Page.navigate")


@pytest.mark.parametrize("free, clicks", [(True, 3), (False, 0)])
def test_a_menu_is_clicked_only_if_nothing_covers_it(chromium, free, clicks):
    menu = {"tag": "button", "kind": "opens", "label": "Courses", "href": ""}
    chromium.page["items"], chromium.now, chromium.spot["free"] = [menu], menu, free
    chromium.answer({"do": "look"})
    assert ("refused" in chromium.answer({"do": "click", "id": 1})) is not free
    assert len(did(chromium, "Input.dispatchMouseEvent")) == clicks


def test_a_menu_that_is_covered_when_the_mouse_arrives(chromium):
    """What may move a little is checked at the place of the mouse, without scrolling again."""
    menu = {"tag": "button", "kind": "opens", "label": "Courses", "href": ""}
    chromium.page["items"], chromium.now = [menu], menu
    chromium.answer({"do": "look"})
    real, asked = chromium.call, []

    def call(method, *args, **params):
        if params.get("type") == "mouseMoved":
            chromium.spot = {"x": 1, "y": 0.5, "free": lift}
        if "at[0]" in params.get("functionDeclaration", ""):
            asked.append([a.get("value") for a in params["arguments"]][1:])
        return real(method, *args, **params)

    chromium.call, lift = call, False
    assert "covers" in chromium.answer({"do": "click", "id": 1})["refused"] and len(did(chromium, "Input.dispatchMouseEvent")) == 1
    chromium.spot, lift = {"x": 1, "y": 2, "free": True}, True
    assert "refused" not in chromium.answer({"do": "click", "id": 1}) and [(c["x"], c["y"]) for c in did(chromium, "Input.dispatchMouseEvent")] == [(1, 2)] * 4
    assert asked == [[], [[1, 2]]] * 2


@pytest.mark.parametrize("icons, clicks", [([], 0), ([{"backendNodeId": 7}], 0), ([{"backendNodeId": 6}], 3)])
def test_a_menu_that_hides_something_is_not_clicked(chromium, icons, clicks):
    """A closed shadow root can hold another website's page, which the scripts can't see. An icon that the style draws is nothing of its own."""
    menu = {"tag": "button", "kind": "opens", "label": "Courses", "href": ""}
    chromium.page["items"], chromium.now, chromium.there, chromium.icons = [menu], menu, 6, icons
    chromium.answer({"do": "look"})
    assert ("refused" in chromium.answer({"do": "click", "id": 1})) is (clicks == 0) and len(did(chromium, "Input.dispatchMouseEvent")) == clicks
    assert chromium.looked_at == (1, 2002), "Chromium counts from the start of the page"


def test_a_sign_in_page_is_not_passed_on(chromium):
    chromium.page.update(url="https://mylogin.jmu.edu/", title="MyLogin", text="secret")
    chromium.logins = [form(host="mylogin.jmu.edu")]
    found = chromium.answer({"do": "look"})
    assert found["sign_in"] is True and found["need"] == "login" and "secret" not in json.dumps(found) and "items" not in found


@pytest.mark.parametrize("url", ["http://127.0.0.1:8099/", "http://192.168.1.1/admin"])
def test_a_page_of_the_home_network_is_not_read(chromium, url):
    chromium.page["url"] = url
    assert chromium.answer({"do": "look"}) == {"refused": rules.LOCAL}


@pytest.mark.parametrize("url", ["http://10.0.0.1/", "file:///etc/passwd", "https://canvas.jmu.edu/logout"])
def test_the_vm_refuses_addresses_too(chromium, url):
    assert "refused" in chromium.answer({"do": "open", "url": url}) and not did(chromium, "Page.navigate")


@pytest.mark.parametrize("cut_off, opened", [(1, True), (9, False)])
def test_a_page_is_opened_again_if_the_network_was_not_ready(chromium, cut_off, opened):
    real, tries = chromium.call, []

    def call(method, *args, **params):
        if method == "Page.navigate":
            tries.append(1)
            return {"errorText": "net::ERR_NETWORK_CHANGED"} if len(tries) <= cut_off else {}
        return real(method, *args, **params)

    chromium.call = call
    assert ("url" in chromium.answer({"do": "open", "url": "https://example.com"})) is opened and len(tries) == (2 if opened else 3)


def test_downloads_are_off_while_the_agent_reads(chromium):
    chromium.answer({"do": "open", "url": "https://example.com"})
    assert [p["behavior"] for p in did(chromium, "Browser.setDownloadBehavior")] == ["deny", "default"]


def test_dialogs_are_the_users_when_the_agent_is_not_reading(chromium, driver, monkeypatch):
    seen = []
    chromium.settle = lambda session: seen.append(chromium.reading)
    chromium.answer({"do": "open", "url": "https://example.com"})
    assert seen == ["s"] and chromium.reading is None and [name for name, _ in chromium.calls if name in ("Page.enable", "Page.disable")] == ["Page.enable", "Page.disable"]
    dismissed = driver.threading.Event()
    opening = json.dumps({"method": "Page.javascriptDialogOpening", "sessionId": "s", "params": {}}).encode() + b"\0"
    chromium.news, chromium.dismiss = driver.threading.Condition(), lambda session: dismissed.set()
    for reading, expected in ((None, False), ("other", False), ("s", True)):
        parts = [opening, b""]
        chromium.reading, chromium.read = reading, type("Pipe", (), {"read": lambda self, size, parts=parts: parts.pop(0)})()
        chromium.listen()
        assert dismissed.wait(1 if expected else 0.1) is expected


def test_stop_ends_only_its_own_run(chromium):
    chromium.settle = lambda session: (chromium.ask({"do": "stop", "run": "other"}), chromium.check())
    assert "url" in chromium.ask({"do": "open", "url": "https://example.com", "run": "mine"})
    assert chromium.ask({"do": "look", "run": "other"}) == {"refused": "Stopped."}, "it was stopped while it waited"
    chromium.settle = lambda session: (chromium.ask({"do": "stop", "run": "mine"}), chromium.check())
    assert chromium.ask({"do": "open", "url": "https://example.com", "run": "mine"}) == {"refused": "Stopped."}
    chromium.settle = lambda session: None
    assert "url" in chromium.ask({"do": "look", "run": "next"})


FIELD = {"tag": "textarea", "kind": "field", "label": "Message", "href": "", "search": False, "filled": False}
SEARCH = {**FIELD, "tag": "input", "label": "Search", "search": True}
SEND = {"tag": "button", "kind": "button", "label": "Send", "seen": "Send", "href": "", "submits": True}


def looked(chromium, *items):
    chromium.page["items"] = list(items)
    return chromium.answer({"do": "look"})["items"]


def test_only_a_search_box_takes_text_without_approval(chromium):
    looked(chromium, FIELD, SEARCH)
    chromium.now = FIELD
    assert "approve" in chromium.answer({"do": "type", "id": 1, "text": "x"})["refused"] and not did(chromium, "Input.dispatchKeyEvent")
    chromium.now = SEARCH
    assert "url" in chromium.answer({"do": "type", "id": 2, "text": "x"}) and len(did(chromium, "Input.dispatchKeyEvent")) == 2


def test_a_draft_goes_only_into_the_fields_on_the_card(chromium):
    looked(chromium, FIELD)
    draft = {"do": "draft", "start": "start-1", "host": "canvas.jmu.edu", "fields": [{"id": 1, "label": "Message", "text": "Hi"}]}
    for now, host in (({**FIELD, "label": "To"}, "canvas.jmu.edu"), (SEND, "canvas.jmu.edu"), (None, "canvas.jmu.edu"), (FIELD, "other.com")):
        chromium.now = now
        assert "refused" in chromium.answer({**draft, "host": host})
    assert not [p for p in did(chromium, "Runtime.callFunctionOn") if "insertText" in p["functionDeclaration"]]
    chromium.now = FIELD
    assert chromium.answer(draft) == {"done": 1} and not did(chromium, "Input.dispatchKeyEvent") and not did(chromium, "Input.dispatchMouseEvent")
    assert "refused" in chromium.answer({**draft, "start": "start-0"}), "a card from before a restart"
    chromium.typing = "focus"
    assert "0 of 1" in chromium.answer(draft)["partly"] and "refused" in chromium.answer(draft), "not twice"


def test_an_approved_click_hits_only_what_the_card_showed(chromium):
    looked(chromium, SEND)
    chromium.now = SEND
    assert "refused" in chromium.answer({"do": "click", "id": 1}), "without a card it is never clicked"
    act = {"do": "act", "start": "start-1", "id": 1, "label": "Send", "seen": "Send", "href": "", "host": "canvas.jmu.edu"}
    for wrong in ({"start": "start-0"}, {"seen": "Delete all"}, {"label": "Delete"}, {"href": "https://x.com/"}, {"host": "other.com"}, {"id": 2}):
        assert "refused" in chromium.answer({**act, **wrong})
    assert not did(chromium, "Input.dispatchMouseEvent")
    chromium.spot = {"x": 1, "y": 2, "free": False}
    assert "covers" in chromium.answer(act)["refused"], "nothing was clicked, so the card can be used again"
    chromium.spot = {"x": 1, "y": 2, "free": True}
    assert chromium.answer(act) == {"done": True} and len(did(chromium, "Input.dispatchMouseEvent")) == 3
    assert "refused" in chromium.answer(act), "one approval is one click"


@pytest.mark.parametrize("item", [
    SEND, {"tag": "input", "kind": "button", "label": "Pay", "presses": True, "submits": True}, link("Log out", "https://canvas.jmu.edu/logout"), link("Enroll", "javascript:submitAction()"), {"tag": "button", "kind": "opens", "label": "Delete"},
])  # fmt: skip
def test_what_acts_needs_a_card(item):
    with pytest.raises(Refused):
        check_click(item)
    rules.needs_card(item)


@pytest.mark.parametrize("item", [
    {**SEND, "label": ""}, {**SEND, "inside": True}, {"tag": "input", "kind": "button", "label": "Agree"}, {"tag": "select", "kind": "button", "label": "Term"}, FIELD, link("File", "https://x.com/a.zip"), link("Mail", "mailto:a@example.com"),
    link("Router", "http://192.168.1.1/reboot"), link("Slides", download=True), {},
])  # fmt: skip
def test_what_is_never_clicked(item):
    with pytest.raises(Refused):
        rules.needs_card(item)


def test_a_click_that_gets_no_answer_is_never_repeated(chromium, driver):
    looked(chromium, SEND)
    chromium.now, real = SEND, chromium.call
    act = {"do": "act", "start": "start-1", "id": 1, "label": "Send", "seen": "Send", "href": "", "host": "canvas.jmu.edu"}

    def call(method, *args, **params):
        if params.get("type") == "mouseReleased":
            raise driver.Gone("too slow")
        return real(method, *args, **params)

    chromium.call = call
    assert "may have been done" in chromium.answer(act)["partly"] and "refused" in chromium.answer(act)


# -- signing in ----------------------------------------------------------------------------------------

FILL = {"do": "fill", "host": "login.example.com", "username": "Trent@Example.com", "password": "p&ss w0rd!", "submit": True}


def filled(chromium):
    return [args[:3] for args in did(chromium, "LOGIN") if args[1]]


def test_the_login_is_filled_in_and_sent(chromium):
    chromium.page.update(url="https://home.example.com/", title="Home")
    chromium.logins = [form(done=["username", "password"]), form(done=[]), form(user=False, password=False)]
    answer = chromium.ask(FILL)
    assert answer["done"] == ["username", "password"] and answer["sent"] is True and answer["sign_in"] is False
    assert filled(chromium) == [("login.example.com", {"username": FILL["username"], "password": FILL["password"]}, False)]


def test_a_password_on_a_second_page(chromium):
    first, second = form(password=False), form(url="https://login.example.com/2")
    chromium.page.update(url="https://home.example.com/", title="Home")
    chromium.logins = [{**first, "done": ["username"]}, {**first, "done": []}, second, {**second, "done": ["password"]}, {**second, "done": []}, form("home.example.com", False, False)]
    answer = chromium.ask(FILL)
    assert answer["done"] == ["username", "password"] and answer["sign_in"] is False and [list(args[1]) for args in filled(chromium)] == [["username", "password"], ["password"]]


def test_nothing_is_filled_in_on_another_page(chromium):
    chromium.logins = [form("evil.com", done=None)]
    assert "Nothing was filled in" in chromium.ask(FILL)["refused"]


def test_a_login_never_comes_back(chromium):
    from urllib.parse import quote, quote_plus

    chromium.logins = [form(done=["username", "password"])]
    chromium.ask({**FILL, "submit": False})
    name, word = FILL["username"], FILL["password"]
    chromium.page.update(url=f"https://www.example.com/x?user={quote_plus(name)}&p={quote_plus(word)}", title=f"Hi {name}", text=f"{word} {name.lower()} {quote(word)}",
                         items=[link(f"{name}'s page", f"https://login.example.com/u/{quote(name, safe='')}")])  # fmt: skip
    answer = chromium.ask({"do": "look"})
    sent = json.dumps(answer).lower()
    assert "trent" not in sent and "w0rd" not in sent and answer["url"].startswith("https://www.example.com/x?user=(hidden)") and answer["items"][0]["label"] == "(hidden)'s page"


@pytest.mark.parametrize("url", ["http://login.example.com/", "https://login.example.com:8443/", "https://192.168.1.1/", "https://user@login.example.com/"])
def test_where_no_login_is_ever_used(url):
    with pytest.raises(Refused):
        rules.login_host(url)


@pytest.mark.parametrize("facts, title, expected", [
    ({"login": {"user": True}}, "MyLogin", "login"), ({"login": {"user": True, "pass": True}, "captcha": True}, "Sign in", "login"), ({"login": {}}, "MyLogin", "code"), ({"login": {}, "captcha": True}, "x", "captcha"),
    ({"login": {"user": True}}, "Two-Factor Authentication", "code"), ({"login": {"user": True, "pass": True}, "frames": ["api-1.duosecurity.com"]}, "x", "code"),
])  # fmt: skip
def test_what_a_sign_in_page_waits_for(facts, title, expected):
    assert rules.sign_in_need("https://mylogin.jmu.edu/", title, facts) == expected


@pytest.mark.parametrize("url, title, yes", [("https://mylogin.jmu.edu/", "x", True), ("https://a.com/login", "x", True), ("https://a.com/", "Sign in", True), ("https://github.com/settings/admin", "Delete account", False), ("https://a.com/", "Newsletter", False)])
def test_a_password_field_alone_makes_no_sign_in_page(url, title, yes):
    assert rules.called_sign_in(url, title) is yes


def test_the_page_can_not_choose_where_a_login_goes(driver):
    """Checked where it is filled in, in the same step. The real browser is in the live check."""
    script = driver.LOGIN
    guard = "if (!state.https || location.host !== host || window.top !== window || state.several || !safe || !signs) return"
    assert guard in script and script.index(guard) < script.index("put(user") and "contentDocument" not in script and "iframe" not in script.lower()


def test_the_desktops_chromium_keeps_no_passwords_and_no_bad_certificates():
    policies = json.loads((dt.FILES / "policies.json").read_text())
    assert policies["PasswordManagerEnabled"] is False and policies["SSLErrorOverrideAllowed"] is False
