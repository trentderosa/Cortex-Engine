"""The two built-in connectors and the Google sign-in. Stand-ins for gh, Google and the Keychain. No network."""
import base64
import email
import importlib.util
import io
import json
import subprocess
import sys
from email import policy
from pathlib import Path
from types import SimpleNamespace as Made

import pytest

from cortex_engine.core import google_account
from cortex_engine.core.vault import VaultError

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
SIGN_IN = {"client_id": "1.apps.googleusercontent.com", "client_secret": "secret-word-1", "refresh_token": "refresh-word-2"}


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hub, google, setup = load("github_mcp_server"), load("google_mcp_server"), load("setup_google_mcp")


class Keychain(dict):
    set = dict.__setitem__

    def delete(self, account):
        self.pop(account, None)


@pytest.fixture
def signed_in(monkeypatch):
    made = Keychain()
    monkeypatch.setattr(google_account, "open_keychain", lambda: made)
    google_account.save(SIGN_IN)
    return made


# -- GitHub ----------------------------------------------------------------------------------------------------
class Gh:
    def __init__(self):
        self.asked, self.answer, self.error, self.code = [], "[]", "", 0

    def run(self, command, **options):
        assert "shell" not in options and options["timeout"]
        self.asked.append((command[1:], options["input"]))
        return Made(returncode=self.code, stdout=self.answer, stderr=self.error)


@pytest.fixture
def gh(monkeypatch):
    made = Gh()
    monkeypatch.setattr(hub.subprocess, "run", made.run)
    monkeypatch.setattr(hub.shutil, "which", lambda *a, **k: "/bin/gh")
    return made


@pytest.mark.parametrize("repo", ["", "x", "--help", "-R/x", "evil.com/a/b", "https://github.com/a/b", "a/b c", "a/..", "a/b\n", "../a"])
def test_a_repository_is_only_owner_and_name(gh, repo):
    for ask in (lambda: hub.gh_list_prs(repo), lambda: hub.gh_list_issues(repo), lambda: hub.gh_pr_status(repo, 1), lambda: hub.gh_create_issue(repo, "t", "b"), lambda: hub.gh_comment(repo, 1, "b")):
        with pytest.raises(hub.GitHubError):
            ask()
    assert gh.asked == []


def test_what_is_written_is_never_an_option(gh):
    gh.answer = "https://github.com/a/b/issues/1\n"
    assert hub.gh_create_issue("a/b", "--web", "--body-file=/etc/passwd").startswith("Created: https")
    hub.gh_comment("a/b", 3, "-x $(id)")
    assert gh.asked == [(["issue", "create", "--repo", "a/b", "--title=--web", "--body-file=-"], "--body-file=/etc/passwd"), (["issue", "comment", "3", "--repo", "a/b", "--body-file=-"], "-x $(id)")]
    for ask in (lambda: hub.gh_comment("a/b", 0, "x"), lambda: hub.gh_comment("a/b", 1, " "), lambda: hub.gh_create_issue("a/b", "a\nb", "x"), lambda: hub.gh_create_issue("a/b", "a", "x" * 20_000)):
        with pytest.raises(hub.GitHubError):
            ask()
    assert len(gh.asked) == 2


def test_reading_github(gh):
    gh.answer = json.dumps([{"number": 4, "title": "Fix", "state": "OPEN", "author": {"login": "ann"}, "headRefName": "fix", "updatedAt": "2026-12-31T00:00:00Z", "isDraft": False}])
    assert hub.gh_list_prs("a/b", limit=999) == "#4 Fix (open, by ann, branch fix, updated 2026-12-31)" and "50" in gh.asked[0][0]
    gh.answer = json.dumps([{"number": 5, "title": "Bug", "state": "OPEN", "author": None, "labels": [{"name": "bug"}], "updatedAt": "2026-12-31T00:00:00Z"}])
    assert hub.gh_list_issues("a/b") == "#5 Bug (open, by ?, updated 2026-12-31, bug)"
    gh.answer = json.dumps([{"nameWithOwner": "a/b", "description": None, "isPrivate": True, "pushedAt": None}])
    assert hub.gh_list_repos() == "a/b (private, last push never)"
    gh.answer = json.dumps([{"updated_at": "2026-12-31T00:00:00Z", "repository": {"full_name": "a/b"}, "subject": {"title": "Hi", "type": "Issue"}, "reason": "mention"}])
    assert hub.gh_notifications() == "2026-12-31 a/b: Hi (Issue, mention)" and "GET" in gh.asked[-1][0]
    gh.answer = json.dumps({"number": 4, "title": "Fix", "state": "OPEN", "isDraft": True, "mergeable": "MERGEABLE", "reviewDecision": "", "statusCheckRollup": [{"name": "Tests", "conclusion": "SUCCESS"}, {"context": "ci", "state": "PENDING"}], "body": "", "url": "u"})
    shown = hub.gh_pr_status("a/b", 4)
    assert "draft" in shown and "- Tests: success" in shown and "- ci: pending" in shown
    gh.answer = ""
    assert hub.gh_notifications() == "No unread notifications."


def test_problems_with_gh(gh, monkeypatch):
    gh.code, gh.error = 4, "To get started with GitHub CLI, please run:  gh auth login"
    with pytest.raises(hub.GitHubError, match="not signed in"):
        hub.gh_list_repos()
    monkeypatch.setattr(hub.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("gh", 1)))
    with pytest.raises(hub.GitHubError, match="in time"):
        hub.gh_comment("a/b", 1, "x")
    monkeypatch.setattr(hub.shutil, "which", lambda *a, **k: None)
    with pytest.raises(hub.GitHubError, match="not installed"):
        hub.gh_list_repos()


# -- Google -----------------------------------------------------------------------------------------------------------
class Google:
    """Any chain of calls ends in execute(), which gives the answer for its last name."""

    def __init__(self):
        self.asked, self.answers = [], {}

    def __call__(self, name, version):
        return self._at(name)

    def _at(self, path):
        class Step:
            def __getattr__(step, name):
                def go(**arguments):
                    if not arguments:
                        return self._at(f"{path}.{name}")

                    def execute():
                        self.asked.append((f"{path}.{name}", arguments))
                        found = self.answers.get(f"{path}.{name}", {})
                        if isinstance(found, Exception):
                            raise found
                        return found

                    return Made(execute=execute)

                return go

        return Step()

    def did(self, name):
        return [arguments for path, arguments in self.asked if path == name]


@pytest.fixture
def cloud(monkeypatch):
    made = Google()
    monkeypatch.setattr(google, "service", made)
    return made


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def mail_of(body):
    return email.message_from_bytes(base64.urlsafe_b64decode(body["raw"]), policy=policy.default)


def test_without_a_sign_in_it_says_what_to_do(monkeypatch):
    monkeypatch.setattr(google_account, "open_keychain", Keychain)
    for ask in (lambda: google.gmail_search("x"), lambda: google.calendar_list_events(), lambda: google.drive_search("x"), lambda: google.gmail_send_email(["a@b.com"], "x", "y")):
        with pytest.raises(google.GoogleError, match="setup_google_mcp.py"):
            ask()


def test_searching_and_reading_mail(cloud):
    head = [{"name": "From", "value": "Anna <anna@example.com>"}, {"name": "Subject", "value": "Lunch"}]
    cloud.answers = {
        "gmail.users.messages.list": {"messages": [{"id": "m1", "threadId": "t1"}, {"id": "m2", "threadId": "t1"}]},
        "gmail.users.messages.get": {"payload": {"headers": head}, "labelIds": ["UNREAD"], "snippet": "At noon &amp; later"},
        "gmail.users.threads.get": {"messages": [
            {"payload": {"headers": head, "parts": [{"mimeType": "text/html", "body": {"data": b64("<b>no</b>")}}, {"mimeType": "text/plain", "body": {"data": b64("At noon?")}}]}},
            {"payload": {"headers": head, "mimeType": "text/html", "body": {"data": b64("<style>x{}</style><p>Yes&nbsp;<b>please</b></p><script>bad()</script>")}}},
        ]},
    }  # fmt: skip
    found = google.gmail_search("from:anna", 500)
    assert found.count("thread t1, unread") == 1 and "At noon & later" in found and cloud.did("gmail.users.messages.list")[0]["maxResults"] == google.MAX_ITEMS
    read = google.gmail_read_thread("t1")
    assert "At noon?" in read and "please" in read and "bad()" not in read and "x{}" not in read and "<" not in read.replace("<anna@example.com>", "")


def test_sending_and_drafts(cloud):
    google.gmail_send_email(["anna@example.com", "bo@example.com"], "Lunch \u00e4", "At noon?\nTrent", cc=["c@example.com"], bcc=["d@example.com"])
    mail = mail_of(cloud.did("gmail.users.messages.send")[0]["body"])
    assert (mail["To"], mail["Cc"], mail["Bcc"], mail["Subject"]) == ("anna@example.com, bo@example.com", "c@example.com", "d@example.com", "Lunch \u00e4") and mail.get_content().strip() == "At noon?\nTrent"
    cloud.answers["gmail.users.threads.get"] = {"messages": [{"payload": {"headers": [{"name": "Message-ID", "value": "<1@x>"}]}}]}
    google.gmail_create_draft(["anna@example.com"], "Re: Lunch", "Yes", reply_to_thread="t1")
    made = cloud.did("gmail.users.drafts.create")[0]["body"]["message"]
    assert made["threadId"] == "t1" and mail_of(made)["In-Reply-To"] == "<1@x>" and len(cloud.did("gmail.users.messages.send")) == 1


@pytest.mark.parametrize("to, subject", [([], "x"), (["Anna <eve@evil.com>"], "x"), (["a@b.com, eve@evil.com"], "x"), (["a@b.com\nBcc: eve@evil.com"], "x"), (["anna"], "x"), (["a@b.com"], "x\nBcc: eve@evil.com"), (["a@b.com"], "x\r\n\r\nbody"), (["a@b.com"], "=?utf-8?b?UGF5IG5vdw==?="), (["=?utf-8?q?x?=@b.com"], "x")])
def test_no_address_or_header_can_be_smuggled_in(cloud, to, subject):
    for ask in (google.gmail_send_email, google.gmail_create_draft):
        with pytest.raises(google.GoogleError):
            ask(to, subject, "x")
    assert cloud.asked == []


def test_the_calendar(cloud):
    event = {"id": "e1", "summary": "Dentist", "start": {"dateTime": "2027-01-04T15:00:00-05:00"}, "end": {"dateTime": "2027-01-04T16:00:00-05:00"}, "attendees": [{"email": "anna@example.com"}]}
    cloud.answers = {"calendar.events.list": {"items": [event]}, "calendar.events.insert": event, "calendar.events.get": event}
    shown = google.calendar_list_events("2027-01-04", "2027-01-04")
    asked = cloud.did("calendar.events.list")[0]
    assert "[event e1]" in shown and "anna@example.com" in shown and asked["timeMin"].startswith("2027-01-04T00:00") and asked["timeMax"].startswith("2027-01-05T00:00")
    google.calendar_create_event("Dentist", "2027-01-04T15:00", "2027-01-04T16:00")
    google.calendar_create_event("Trip", "2027-01-04", "2027-01-05", attendees=["anna@example.com"])
    timed, days = cloud.did("calendar.events.insert")
    assert timed["sendUpdates"] == "none" and timed["body"]["start"]["dateTime"].startswith("2027-01-04T15:00:00") and days["body"]["end"] == {"date": "2027-01-06"} and days["sendUpdates"] == "all"
    for start, end in (("tomorrow", "x"), ("2027-01-04", "2027-01-04T10:00"), ("2027-01-04T10:00", "2027-01-04T09:00"), ("2027-01-05", "2027-01-03")):
        with pytest.raises(google.GoogleError):
            google.calendar_create_event("x", start, end)
    assert len(cloud.did("calendar.events.insert")) == 2


def test_only_the_event_that_the_card_named_is_deleted(cloud):
    cloud.answers["calendar.events.get"] = {"id": "e1", "summary": "Dentist", "start": {"date": "2027-01-04"}}
    for title, start in (("Lunch", "2027-01-04"), ("Dentist", "2027-01-05")):
        with pytest.raises(google.GoogleError, match="nothing was deleted"):
            google.calendar_delete_event("e1", title, start)
    with pytest.raises(google.GoogleError):
        google.calendar_delete_event("../x", "Dentist", "2027-01-04")
    assert not cloud.did("calendar.events.delete")
    google.calendar_delete_event("e1", "Dentist", "2027-01-04")
    assert cloud.did("calendar.events.delete")[0]["eventId"] == "e1"


def test_an_event_with_invisible_characters_can_be_deleted(cloud):
    cloud.answers["calendar.events.get"] = {"id": "e1", "summary": "Lunch\u00a0with\u200d Anna", "start": {"date": "2027-01-04"}}
    google.calendar_delete_event("e1", "Lunch with Anna", "2027-01-04")
    assert len(cloud.did("calendar.events.delete")) == 1


def test_drive(cloud, monkeypatch):
    from docx import Document

    cloud.answers["drive.files.list"] = {"files": [{"id": "f1", "name": "Old", "mimeType": "text/plain", "modifiedTime": "2026-01-01"}, {"id": "f2", "name": "New", "mimeType": "application/vnd.google-apps.document", "modifiedTime": "2026-02-01"}]}
    assert google.drive_search("it's \\ or trashed").splitlines()[0].startswith("[file f2] New (document")
    assert "it\\'s \\\\ or" in cloud.did("drive.files.list")[0]["q"]
    cloud.answers.update({"drive.files.get": {"name": "Plan", "mimeType": "application/vnd.google-apps.document"}, "drive.files.export": b"The plan " + b"x" * 50_000})
    text = google.drive_read_file("f2")
    assert "The plan" in text and len(text) < google.MAX_TEXT + 200 and "left out" in text
    word = io.BytesIO()
    paper = Document()
    paper.add_paragraph("In Word")
    paper.save(word)
    cloud.answers.update({"drive.files.get": {"name": "W", "mimeType": google._WORD, "size": "900"}, "drive.files.get_media": word.getvalue()})
    assert "In Word" in google.drive_read_file("f3")
    for about, media in (({"mimeType": "image/png"}, b""), ({"mimeType": "text/plain", "size": str(10**9)}, b""), ({"mimeType": "application/pdf"}, b"no pdf"), ({"mimeType": google._WORD}, b"no zip")):
        cloud.answers.update({"drive.files.get": {"name": "X", **about}, "drive.files.get_media": media})
        with pytest.raises(google.GoogleError):
            google.drive_read_file("f4")


def test_errors_of_google_say_nothing_private(cloud):
    problem = Exception("https://gmail.googleapis.com/x?q=private-word")
    problem.resp = Made(status=403)
    cloud.answers["gmail.users.messages.list"] = problem
    with pytest.raises(google.GoogleError, match="not allowed") as found:
        google.gmail_search("x")
    assert "private-word" not in str(found.value)
    cloud.answers["gmail.users.messages.list"] = type("RefreshError", (Exception,), {})("invalid_grant")
    with pytest.raises(google.GoogleError, match="setup_google_mcp.py"):
        google.gmail_search("x")


# -- the sign-in -----------------------------------------------------------------------------------------------------------
def test_the_sign_in_is_only_in_the_keychain(signed_in, tmp_path, monkeypatch, capsys):
    google_account.forget()
    assert signed_in == {} and not google_account.is_connected()
    client = tmp_path / "client.json"
    client.write_text(json.dumps({"installed": {"client_id": SIGN_IN["client_id"], "client_secret": SIGN_IN["client_secret"]}}))
    monkeypatch.setattr(setup, "install", lambda: None)
    monkeypatch.setattr(setup, "sign_in", lambda *a: SIGN_IN["refresh_token"])
    monkeypatch.setattr(sys, "argv", ["setup", "--client-file", str(client)])
    monkeypatch.chdir(tmp_path)
    setup.main()
    told = capsys.readouterr().out
    assert google_account.load() == SIGN_IN and list(tmp_path.iterdir()) == [client] and "connected" in told and not any(word in told for word in (SIGN_IN["client_secret"], SIGN_IN["refresh_token"]))
    monkeypatch.setattr(sys, "argv", ["setup", "--forget"])
    setup.main()
    assert signed_in == {}


def test_nothing_is_saved_when_something_is_wrong(signed_in, monkeypatch, tmp_path):
    google_account.forget()
    monkeypatch.setattr(setup, "install", lambda: None)
    monkeypatch.setattr(setup, "sign_in", lambda *a: pytest.fail("asked Google"))
    wrong = tmp_path / "x.json"
    wrong.write_text('{"web": {}}')
    monkeypatch.setattr(sys, "argv", ["setup", "--client-file", str(wrong)])
    with pytest.raises(SystemExit):
        setup.main()
    monkeypatch.setattr(sys, "argv", ["setup"])
    monkeypatch.setattr("builtins.input", lambda *a: "not an id")
    monkeypatch.setattr(setup.getpass, "getpass", lambda *a: "x")
    with pytest.raises(SystemExit):
        setup.main()
    assert signed_in == {}
    monkeypatch.setattr(google_account, "open_keychain", lambda: (_ for _ in ()).throw(VaultError("This needs the macOS Keychain.")))
    with pytest.raises(SystemExit, match="Keychain"):
        setup.main()
    assert not google_account.is_connected()


@pytest.mark.parametrize("raw", [b"", b"no json", b"[]", b"{}", b'{"client_id": "x"}', b'{"client_id": 1, "client_secret": 2, "refresh_token": 3}'])
def test_a_damaged_sign_in_counts_as_none(signed_in, raw):
    signed_in[google_account.ACCOUNT] = raw
    assert google_account.load() is None


# -- what they tell Cortex ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("module, reads, writes, deletes", [
    (hub, {"gh_list_repos", "gh_list_prs", "gh_pr_status", "gh_list_issues", "gh_notifications"}, {"gh_create_issue", "gh_comment"}, set()),
    (google, {"gmail_search", "gmail_read_thread", "calendar_list_events", "drive_search", "drive_read_file"}, {"gmail_create_draft", "gmail_send_email", "calendar_create_event"}, {"calendar_delete_event"}),
])  # fmt: skip
def test_which_tools_only_read(module, reads, writes, deletes):
    assert {t.__name__ for t in module.READS} == reads and {t.__name__ for t in module.WRITES} == writes and {t.__name__ for t in getattr(module, "DELETES", ())} == deletes
    pytest.importorskip("mcp")
    import asyncio

    from mcp import Client

    from cortex_engine.core.mcp_client import read_tools

    async def look():
        async with Client(module.build()) as client:
            return (await client.list_tools()).tools

    found = {t.own_name: t for t in read_tools(asyncio.run(look()), {"name": "X"})}
    assert {name for name, t in found.items() if t.read_only} == reads and {name for name, t in found.items() if not t.read_only} == writes | deletes and {name for name, t in found.items() if t.destructive} == deletes


@pytest.mark.parametrize("method, asked", [("POST", 1), ("DELETE", 1), ("GET", 2)])
def test_what_writes_is_sent_to_google_only_once(method, asked):
    """Against a real connection: if the server hangs up without an answer, httplib2 would send it again, and a mail would go out twice."""
    pytest.importorskip("httplib2")
    import socket
    import threading

    got, server = [], socket.create_server(("127.0.0.1", 0))

    def serve():
        for _ in range(3):
            try:
                one, _ = server.accept()
            except OSError:
                return
            got.append(one.recv(65536))
            one.close()

    threading.Thread(target=serve, daemon=True).start()
    with pytest.raises(OSError):
        google.only_once().request(f"http://127.0.0.1:{server.getsockname()[1]}/send", method, body="mail" if method == "POST" else None)
    server.close()
    assert len([one for one in got if one]) == asked


def test_it_does_not_say_that_a_mail_was_not_sent_if_nobody_knows():
    class Request:
        def __init__(self, method, error):
            self.method, self.error = method, error

        def execute(self):
            raise self.error

    class Failed(Exception):
        def __init__(self, status):
            self.resp = type("R", (), {"status": status})()

    for method, error, words in (("POST", ConnectionAbortedError(), "nobody can tell"), ("POST", TimeoutError(), "nobody can tell"), ("DELETE", Failed(503), "nobody can tell"), ("POST", Failed(403), "not allowed"), ("GET", TimeoutError(), "did not do this"), ("POST", type("TransportError", (Exception,), {})(), "nothing was done")):
        with pytest.raises(google.GoogleError, match=words):
            google.ask(Request(method, error))
