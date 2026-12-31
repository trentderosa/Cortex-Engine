"""The local agent: its loop with a scripted model, the endpoints behind the page, and the lockout in hosted mode."""
import json
import socket
import threading
import time
from dataclasses import replace

import httpx
import pytest
from starlette.testclient import TestClient

from cortex_engine import api
from cortex_engine.core import agent_memory, local_agent
from cortex_engine.core.config import resolve_llm_settings
from cortex_engine.core.llm_wrapper import LLMEmptyResponse, LLMError, LLMUnavailable, LLMUnsupported, LLMWrapper, OllamaBackend
from cortex_engine.core.local_agent import MAX_STEPS, TOOLS, run_agent
from cortex_engine.core.local_store import LocalStore
from cortex_engine.core.local_workspace import Workspace, WorkspaceError
from cortex_engine.core.stop_signal import StopSignal
from tests.conftest import unique_email

BUGGY = "def add(a, b):\n    return a - b\n"
EDIT = {"path": "calc.py", "old_text": "return a - b", "new_text": "return a + b", "reason": "It subtracted."}


def call(name, **arguments):
    return {"function": {"name": name, "arguments": arguments}}


class Script:
    """A model that gives these replies in turn: text, a list of calls, (text, calls), an error to raise, or a function that returns one."""

    settings = resolve_llm_settings({})

    def __init__(self, *replies):
        self.replies = list(replies)
        self.seen = []
        self.efforts = []

    def agent_context(self, model=None):
        return self.settings.agent_num_ctx

    def chat_tools(self, messages, tools, max_tokens, model=None, stop=None, effort=None, num_ctx=None):
        self.efforts.append(effort)
        self.seen.append((json.loads(json.dumps(messages)), tools))
        if not self.replies and "If the task is complete without it" in messages[-1]["content"]:
            self.replies = [self.last]  # reminded of a next step, it says once more that it is done
        reply = self.replies.pop(0)
        if callable(reply):  # something happens while the model works
            reply = reply()
        self.last = reply
        if isinstance(reply, Exception):
            raise reply
        text, calls = reply if isinstance(reply, tuple) else (reply, []) if isinstance(reply, str) else ("", reply)
        if text:
            yield "content", text
        if calls:
            yield "calls", calls
        yield "done", "stop"

    @property
    def results(self):
        """What the tools told the model, as of its last turn."""
        return [m["content"] for m in self.seen[-1][0] if m["role"] == "tool"]


@pytest.fixture
def folder(tmp_path):
    root = (tmp_path / "project").resolve()
    root.mkdir()
    (root / "calc.py").write_text(BUGGY)
    return root


def run(folder, *replies):
    model = Script(*replies)
    events = list(run_agent(model, Workspace(str(folder)), [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]))
    assert events[-1][0] == "done"
    assert [data for kind, data in events if kind == "step"] == events[-1][1]["steps"]
    return model, events[-1][1]


# -- the loop ---------------------------------------------------------------------------------------


def test_it_reads_proposes_and_answers_without_writing(folder):
    model, result = run(folder, ("Let me look.", [call("list_files"), call("read_file", path="calc.py")]), [call("propose_file_edit", **EDIT)], "Fixed it, please approve.")
    assert result["answer"] == "Fixed it, please approve."
    assert [(s["tool"], s["target"], s["ok"], s["summary"]) for s in result["steps"]] == [
        ("list_files", ".", True, "1 items"),
        ("read_file", "calc.py", True, "lines 1–2 of 2"),
        ("propose_file_edit", "calc.py", True, "edit proposed"),
    ]
    assert [c.path for c in result["changes"]] == ["calc.py"]
    assert (folder / "calc.py").read_text() == BUGGY
    assert "Nothing is written yet" in model.results[-1]
    assert [m["role"] for m in model.seen[-1][0]] == ["system", "user", "assistant", "tool", "tool", "assistant", "tool"]


def test_the_same_failing_call_twice_ends_the_loop(folder):
    bad = [call("read_file", path="nope.py")]
    model, result = run(folder, bad, bad, "I could not find it.")
    assert result["answer"] == "I could not find it."
    assert [s["ok"] for s in result["steps"]] == [False] * 3 and result["steps"][-1]["summary"] == "Stopped: the same step failed twice"
    assert model.seen[-1][1] == []  # the last turn has no tools
    assert "the same call failed twice" in model.seen[-1][0][-1]["content"]


def test_a_repeated_failure_in_one_reply_skips_the_other_calls(folder):
    bad = call("read_file", path="nope.py")
    model, result = run(folder, [bad, bad, call("propose_file_edit", **EDIT)], "Stopped.")
    assert result["changes"] == [] and model.results[-1] == "Not run."


def test_different_failures_and_repeated_successes_do_not_trigger_it(folder):
    good = [call("read_file", path="calc.py")]
    _, result = run(folder, [call("read_file", path="a")], [call("read_file", path="b")], good, good, "Done.")
    assert "stop" not in [s["tool"] for s in result["steps"]]


def test_at_most_25_calls_run(folder):
    assert MAX_STEPS == 25
    model, result = run(folder, *[[call("search_files", query=f"a{n}")] for n in range(1, 26)], "Out of steps.")
    assert "at most 25 tool calls" in local_agent.build_messages("q", [], "p", "", [], None)[0]["content"]
    assert len(result["steps"]) == MAX_STEPS + 1 and "25 steps" in result["steps"][-1]["summary"]
    assert "With Full Autonomy it can be 80" in result["steps"][-1]["summary"]
    assert model.seen[-1][1] == []
    model, result = run(folder, [call("search_files", query=f"a{n}") for n in range(1, 29)], "Out of steps.")
    assert len(result["steps"]) == MAX_STEPS + 1
    assert model.results[MAX_STEPS:] == ["Not run."] * 3  # every call still gets a result


def test_a_model_that_never_stops_calling_is_stopped(folder):
    _, result = run(folder, *[[call("search_files", query=f"a{n}")] for n in range(MAX_STEPS)], [call("list_files")])  # it calls again although the tools are off
    assert result["answer"].startswith("I stopped before I could finish")


@pytest.mark.parametrize(
    "bad, problem",
    [
        (call("delete_file", path="calc.py"), "There is no tool called 'delete_file'"),
        (call("read_file"), "also needs: path"),
        (call("read_file", path="calc.py", mode="w"), "does not take: mode"),
        (call("read_file", path="calc.py", start_line="two"), "start_line must be a whole number"),
        (call("read_file", path="calc.py", start_line=True), "start_line must be a whole number"),
        (call("read_file", path=["calc.py"]), "path must be text"),
        ({"function": {"name": "read_file", "arguments": "{broken"}}, "JSON object"),
        ({"function": {"name": "read_file", "arguments": None}}, "JSON object"),
        (call("read_file", path="../../etc/passwd"), "outside the project folder"),
        (call("read_file", path=".env"), "may hold secrets"),
        (call("_locate", path="calc.py"), "There is no tool called"),
        (call("apply", path="calc.py"), "There is no tool called"),
    ],
)
def test_bad_calls_get_a_clear_error_and_the_loop_goes_on(folder, bad, problem):
    (folder / ".env").write_text("SECRET")
    model, result = run(folder, [bad], "Understood.")
    assert model.results[0].startswith("Error: ") and problem in model.results[0]
    assert result["steps"][0]["ok"] is False and result["answer"] == "Understood."


def test_numbers_as_text_and_arguments_as_json_text_are_accepted(folder):
    model, _ = run(folder, [{"function": {"name": "read_file", "arguments": '{"path": "calc.py", "start_line": "2", "end_line": 2.0}'}}], "ok")
    assert "2\t    return a - b" in model.results[0]


def test_an_unexpected_failure_does_not_reveal_paths(folder, monkeypatch, caplog):
    monkeypatch.setattr(Workspace, "read_file", lambda self, path: 1 / 0)
    model, _ = run(folder, [call("read_file", path="private-name.py")], "ok")
    assert model.results == ["Error: this tool failed. Try something else."]
    assert "ZeroDivisionError" in caplog.text and "private-name" not in caplog.text


def test_a_newer_proposal_replaces_one_for_the_same_place_only(folder):
    (folder / "two.txt").write_text("one\ntwo\n")
    first = [call("propose_file_edit", **EDIT), call("propose_file_edit", path="two.txt", old_text="one", new_text="1", reason="r")]
    second = [call("propose_file_edit", **{**EDIT, "new_text": "return b + a"}), call("propose_file_edit", path="two.txt", old_text="two", new_text="2", reason="r")]
    new = [call("propose_new_file", path="n.txt", content=text, reason="r") for text in "ab"]
    model, result = run(folder, first, second, new, "ok")
    assert [c.new_text for c in result["changes"]] == ["1", "return b + a", "2", "b"]
    assert "replaces your earlier proposal" in model.results[2] and "replaces" not in model.results[3]


def test_proposing_the_same_change_again_is_an_error(folder):
    same = [call("propose_file_edit", **EDIT)]
    _, result = run(folder, same, same, same, "ok")
    assert len(result["changes"]) == 1 and result["steps"][-1]["tool"] == "stop"


def test_one_unreadable_or_empty_reply_is_retried_and_a_second_is_not(folder):
    for bad in ("", LLMError("bad tool call"), '<tool_call>{"name": "read_file"'):
        _, result = run(folder, bad, "Recovered.")
        assert result["answer"] == "Recovered."
    with pytest.raises(LLMEmptyResponse):
        run(folder, "", "")
    with pytest.raises(LLMError):
        run(folder, LLMError("x"), LLMError("x"))
    with pytest.raises(LLMUnavailable):
        run(folder, LLMUnavailable())  # Ollama is not running: no retry
    _, result = run(folder, [call("propose_file_edit", **EDIT)], "", "")
    assert "waiting for your approval" in result["answer"] and len(result["changes"]) == 1
    good = [call("read_file", path="calc.py")]
    _, result = run(folder, "", good, "", good, "Two hiccups, far apart.")
    assert result["answer"] == "Two hiccups, far apart."


def test_an_answer_may_mention_a_tool_tag(folder):
    _, result = run(folder, "The parser looks for `<tool_call>` and stops there.")
    assert result["answer"] == "The parser looks for `<tool_call>` and stops there."


def test_old_results_make_room_for_new_ones(folder):
    (folder / "big.txt").write_text("word 123 (x);\n" * 8000)
    reads = [[call("read_file", path="big.txt", start_line=n * 400 + 1, end_line=n * 400 + 400)] for n in range(18)]
    model, _ = run(folder, *reads, "ok")
    assert model.results[0].startswith("[Removed to save space") and "big.txt, lines 6801-" in model.results[-1]
    size = sum(local_agent.estimate_tokens(m["content"]) for m in model.seen[-1][0])
    assert size < Script.settings.agent_num_ctx - local_agent.MAX_OUTPUT_TOKENS


def test_a_small_context_window_is_refused(folder):
    model = Script("x")
    model.settings = resolve_llm_settings({"OLLAMA_NUM_CTX": "8192"})
    with pytest.raises(LLMError, match="OLLAMA_NUM_CTX"):
        list(run_agent(model, Workspace(str(folder)), []))


# -- stopping ---------------------------------------------------------------------------------------


def stopped_run(folder, *replies, runner=None):
    """replies get the signal if they are functions."""
    signal = StopSignal()
    model = Script(*[(lambda r=r: r(signal)) if callable(r) else r for r in replies])
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
    events = list(run_agent(model, Workspace(str(folder)), messages, runner=runner, signal=signal))
    assert events[-1][0] == "done" and events[-1][1]["stopped"] and not model.replies
    assert events[-1][1]["steps"][-1] == {"tool": "stop", "target": "", "ok": False, "summary": "Stopped by you"}
    return events[-1][1]


def test_stopping_keeps_what_was_done_and_runs_nothing_more(folder):
    def reply(signal):
        signal.stop()
        return [call("read_file", path="calc.py")]

    result = stopped_run(folder, [call("propose_file_edit", **EDIT)], reply)
    assert [s["tool"] for s in result["steps"]] == ["propose_file_edit", "stop"] and len(result["changes"]) == 1
    assert result["answer"].startswith("Stopped by you") and "waiting for your approval" in result["answer"]


def test_an_error_caused_by_stopping_is_not_shown_as_one(folder):
    def reply(signal):
        signal.stop()
        return LLMUnavailable()  # the connection was closed

    assert stopped_run(folder, reply)["answer"] == "Stopped by you before I was done."


def test_a_partly_written_answer_is_kept(folder):
    class Writer(Script):
        def chat_tools(self, *args, **named):
            yield "content", "The bug is "
            signal.stop()
            yield "content", "never shown"

    signal = StopSignal()
    events = list(run_agent(Writer(), Workspace(str(folder)), [], signal=signal))
    assert events[-1][1]["answer"] == "Stopped by you before I was done.\n\nThe bug is"


def test_a_turn_that_was_not_stopped_says_so(folder):
    assert run(folder, "Hi.")[1]["stopped"] is False


@pytest.mark.parametrize("answers_first", [False, True])
def test_stopping_closes_the_connection_to_ollama(answers_first):
    """Also while it still reads the prompt and has sent nothing at all."""
    server, closed, asked = socket.create_server(("127.0.0.1", 0)), threading.Event(), threading.Event()

    def ollama_that_hangs():
        while not closed.is_set():
            client, _ = server.accept()
            with client:
                request = client.recv(65536)
                if b"/api/show" in request:
                    client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                    continue
                if answers_first:
                    row = b'{"message": {"content": "Hm"}}\n'
                    client.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n%s\r\n" % (len(row), row))
                asked.set()
                client.settimeout(10)
                while client.recv(65536):  # the rest of the request, then b"" once Cortex has hung up
                    pass
                closed.set()

    threading.Thread(target=ollama_that_hangs, daemon=True).start()
    backend, signal = OllamaBackend(resolve_llm_settings({"OLLAMA_BASE_URL": f"http://127.0.0.1:{server.getsockname()[1]}"})), StopSignal()
    threading.Thread(target=lambda: (asked.wait(10), time.sleep(0.2), signal.stop()), daemon=True).start()
    started = time.monotonic()
    with pytest.raises(LLMError):
        list(backend.chat_tools([], TOOLS, 100, stop=signal))
    assert closed.wait(5) and time.monotonic() - started < 5
    server.close()


# -- the Ollama request -----------------------------------------------------------------------------


def ollama(respond):
    def handle(request):
        if request.url.path == "/api/show":
            return httpx.Response(200, json={})
        return respond(json.loads(request.content))

    return OllamaBackend(resolve_llm_settings({}), transport=httpx.MockTransport(handle))


def test_tools_use_the_native_chat_format():
    sent = []

    def respond(body):
        sent.append(body)
        rows = [{"message": {"content": "Look"}}, {"message": {"tool_calls": [call("list_files")]}}, {"message": {}, "done": True, "done_reason": "stop"}]
        return httpx.Response(200, text="\n".join(map(json.dumps, rows)))

    backend = ollama(respond)
    assert list(backend.chat_tools([], TOOLS, 100)) == [("content", "Look"), ("calls", [call("list_files")]), ("done", "stop")]
    list(backend.chat_tools([], [], 100))
    assert sent[0]["tools"] == TOOLS and sent[0]["options"]["num_predict"] == 100 and "tools" not in sent[1]


def test_a_model_without_tools_is_explained():
    backend = ollama(lambda body: httpx.Response(400, json={"error": "registry.ollama.ai/library/tiny:latest does not support tools"}))
    with pytest.raises(LLMUnsupported, match="can't use tools"):
        list(backend.chat_tools([], TOOLS, 100))


def test_a_hosted_model_never_gets_the_tools():
    wrapper = LLMWrapper(settings=resolve_llm_settings({"LOCAL_ONLY": "false", "LLM_PROVIDER": "openai"}), backend=object())
    with pytest.raises(LLMUnsupported):
        list(wrapper.chat_tools([], TOOLS, 100))


# -- the app ----------------------------------------------------------------------------------------


class User:
    def __init__(self, client):
        self.email = unique_email()
        response = client.post("/auth/register", json={"email": self.email, "password": "correct horse battery 1"})
        self.id = response.json()["user"]["id"]
        self.headers = {"Authorization": f"Bearer {response.json()['token']}"}
        client.cookies.clear()


@pytest.fixture
def local(monkeypatch):
    """The app as opened in a browser on this computer, with a scripted model."""
    monkeypatch.setattr(api.llm, "chat", lambda messages, model=None, **_: "Title")
    with TestClient(api.app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        yield client


@pytest.fixture
def owner(local):
    return User(local)


@pytest.fixture
def project(local, owner, folder):
    workspace_id = local.post("/workspaces", json={"name": "Calc"}, headers=owner.headers).json()["id"]
    response = local.put(f"/workspaces/{workspace_id}/local-folder", json={"path": str(folder)}, headers=owner.headers)
    assert response.json() == {"local_folder": {"path": str(folder), "problem": "", "sandbox": False, "allowed_commands": [], "autonomy": False, "execution": "single"}}
    return workspace_id


def script(monkeypatch, *replies):
    model = Script(*replies)
    monkeypatch.setattr(api.llm, "chat_tools", model.chat_tools)
    return model


def chat(client, user, stream=True, **body):
    response = client.post("/chat/stream" if stream else "/chat", json={"message": "Fix it", **body}, headers=user.headers)
    if not stream or response.status_code != 200:
        return response
    return [(b.split("\n")[0][7:], json.loads(b.split("data: ", 1)[1])) for b in response.text.split("\n\n") if b]


def propose(client, monkeypatch, user, project, *calls, **body):
    """One turn that proposes these changes. Returns the answer's payload."""
    script(monkeypatch, list(calls) or [call("propose_file_edit", **EDIT)], "Please approve.")
    return chat(client, user, workspace_id=project, **body)[-1][1]


def decide(client, user, change, decision, **headers):
    return client.post(f"/workspaces/{change['workspace_id']}/changes/{change['id']}/{decision}", headers={**user.headers, **headers})


@pytest.mark.parametrize("stream", [True, False])
def test_approving_writes_exactly_the_change_and_only_then(local, owner, project, folder, monkeypatch, stream):
    model = script(monkeypatch, [call("read_file", path="calc.py")], [call("propose_file_edit", **EDIT)], "Please approve.")
    reply = chat(local, owner, stream, workspace_id=project)
    if stream:
        assert [kind for kind, _ in reply if kind != "progress"] == ["meta", "step", "step", "token", "done"]
    payload = reply[-1][1] if stream else reply.json()
    assert payload["answer"] == "Please approve." and len(payload["agent"]["steps"]) == 2
    (change,) = payload["agent"]["changes"]
    assert (change["status"], change["path"], change["reason"]) == ("pending", "calc.py", "It subtracted.")
    assert "old_text" not in change and "+    return a + b" in change["diff"]
    assert (folder / "calc.py").read_text() == BUGGY
    assert "'project'" in model.seen[0][0][0]["content"]  # the folder's name, not where it is
    assert str(folder) not in json.dumps(model.seen)

    response = decide(local, owner, change, "approve")
    assert response.json() == {**change, "status": "applied", "can_undo": True}
    assert (folder / "calc.py").read_text() == BUGGY.replace("-", "+")
    for again in ("approve", "reject"):
        assert decide(local, owner, change, again).json()["detail"] == "This change was already applied."
    assert (folder / "calc.py").read_text() == BUGGY.replace("-", "+")


def test_rejecting_writes_nothing_and_is_final(local, owner, project, folder, monkeypatch):
    new = call("propose_new_file", path="sub/new.py", content="x\n", reason="r")
    changes = propose(local, monkeypatch, owner, project, call("propose_file_edit", **EDIT), new)["agent"]["changes"]
    for change in changes:
        assert decide(local, owner, change, "reject").json()["status"] == "rejected"
        assert decide(local, owner, change, "approve").status_code == 409
    assert [p.name for p in folder.iterdir()] == ["calc.py"] and (folder / "calc.py").read_text() == BUGGY


def test_a_conflict_writes_nothing_and_stays_open(local, owner, project, folder, monkeypatch):
    (change,) = propose(local, monkeypatch, owner, project)["agent"]["changes"]
    (folder / "calc.py").write_text("def add(a, b):\n    return sum((a, b))\n")
    response = decide(local, owner, change, "approve")
    assert response.status_code == 409 and "has changed since" in response.json()["detail"]
    assert "sum" in (folder / "calc.py").read_text()
    (folder / "calc.py").write_text(BUGGY)
    assert decide(local, owner, change, "approve").json()["status"] == "applied"


# -- undo -------------------------------------------------------------------------------------------


def test_an_edit_is_undone_once(local, owner, project, folder, monkeypatch):
    payload = propose(local, monkeypatch, owner, project)
    (change,) = payload["agent"]["changes"]
    assert change["can_undo"] is False and "not applied" in decide(local, owner, change, "undo").json()["detail"]
    decide(local, owner, change, "approve")
    assert decide(local, owner, change, "undo").json() == {**change, "status": "undone"}
    assert (folder / "calc.py").read_text() == BUGGY and [p.name for p in folder.iterdir()] == ["calc.py"]
    assert [decide(local, owner, change, d).status_code for d in ("undo", "approve", "reject")] == [409] * 3
    model = script(monkeypatch, "Ok.")
    chat(local, owner, conversation_id=payload["conversation_id"])
    assert "calc.py: approved, then undone by the user" in model.seen[0][0][-1]["content"]


def test_undo_never_overwrites_later_work(local, owner, project, folder, monkeypatch):
    new = call("propose_new_file", path="a/new.py", content="x\n", reason="r")
    changes = propose(local, monkeypatch, owner, project, call("propose_file_edit", **EDIT), new)["agent"]["changes"]
    for change, path in zip(changes, ("calc.py", "a/new.py")):
        decide(local, owner, change, "approve")
        applied = (folder / path).read_text()
        (folder / path).write_text(applied + "# mine\n")
        response = decide(local, owner, change, "undo")
        assert response.status_code == 409 and "has changed since this was applied" in response.json()["detail"]
        assert (folder / path).read_text() == applied + "# mine\n"
        (folder / path).write_text(applied)
        assert decide(local, owner, change, "undo").json()["status"] == "undone"
    assert (folder / "calc.py").read_text() == BUGGY and not (folder / "a").exists()


def test_changes_to_one_file_are_undone_newest_first(local, owner, project, folder, monkeypatch):
    monkeypatch.setattr("cortex_engine.core.local_store.utc_timestamp", lambda: "2026-12-27 12:00:00")  # approved within one second
    rename = call("propose_file_edit", path="calc.py", old_text="def add", new_text="def plus", reason="r")
    first, second = propose(local, monkeypatch, owner, project, call("propose_file_edit", **EDIT), rename)["agent"]["changes"]
    decide(local, owner, second, "approve")  # not in the order they were proposed
    middle = (folder / "calc.py").read_text()
    decide(local, owner, first, "approve")
    assert "Undo that one first" in decide(local, owner, second, "undo").json()["detail"]
    assert decide(local, owner, first, "undo").json()["status"] == "undone" and (folder / "calc.py").read_text() == middle
    assert decide(local, owner, second, "undo").json()["status"] == "undone" and (folder / "calc.py").read_text() == BUGGY


def crash_after(monkeypatch, step, act):
    """Do act, with the app stopping right after it wrote the file, so the status is not saved."""
    write = getattr(Workspace, step)

    def stop(*args, **kwargs):
        write(*args, **kwargs)
        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(Workspace, step, stop)
        with pytest.raises(RuntimeError):
            act()


IMPORT = {"path": "calc.py", "old_text": "def add", "new_text": "import os\n\ndef add", "reason": "r"}  # still matches once applied


def test_approving_again_after_a_crash_finishes_the_job(local, owner, project, folder, monkeypatch):
    (change,) = propose(local, monkeypatch, owner, project, call("propose_file_edit", **IMPORT))["agent"]["changes"]
    crash_after(monkeypatch, "write", lambda: decide(local, owner, change, "approve"))
    written = (folder / "calc.py").read_text()
    assert written == "import os\n\n" + BUGGY
    response = decide(local, owner, change, "reject")  # would say that nothing was written
    assert response.status_code == 409 and "already in the file" in response.json()["detail"]
    assert decide(local, owner, change, "approve").json()["status"] == "applied"
    assert (folder / "calc.py").read_text() == written
    crash_after(monkeypatch, "restore", lambda: decide(local, owner, change, "undo"))
    assert (folder / "calc.py").read_text() == BUGGY
    assert decide(local, owner, change, "undo").json()["status"] == "undone" and (folder / "calc.py").read_text() == BUGGY


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_a_file_edited_after_a_crash_is_left_alone(local, owner, project, folder, monkeypatch, decision):
    payload = propose(local, monkeypatch, owner, project, call("propose_file_edit", **IMPORT))
    (change,) = payload["agent"]["changes"]
    crash_after(monkeypatch, "write", lambda: decide(local, owner, change, "approve"))
    mine = (folder / "calc.py").read_text() + "# mine\n"
    (folder / "calc.py").write_text(mine)
    assert decide(local, owner, change, decision).json() == {**change, "status": "unclear"}
    assert (folder / "calc.py").read_text() == mine
    assert api._local_store().get_undo(change["id"])["before"] == BUGGY  # the real original
    model = script(monkeypatch, "Ok.")
    chat(local, owner, conversation_id=payload["conversation_id"])
    assert "may or may not be in the file" in model.seen[0][0][-1]["content"]


def test_an_interrupted_change_waits_while_its_folder_can_not_be_read(local, owner, project, folder, monkeypatch):
    (change,) = propose(local, monkeypatch, owner, project)["agent"]["changes"]
    crash_after(monkeypatch, "write", lambda: decide(local, owner, change, "approve"))
    folder.rename(folder.with_name("away"))
    assert [decide(local, owner, change, d).status_code for d in ("approve", "reject")] == [409, 409]
    folder.with_name("away").rename(folder)
    assert decide(local, owner, change, "approve").json()["status"] == "applied"
    assert decide(local, owner, change, "undo").json()["status"] == "undone" and (folder / "calc.py").read_text() == BUGGY


@pytest.mark.parametrize("decision, status", [("approve", "applied"), ("reject", "rejected")])
def test_a_crash_before_the_file_is_written_changes_nothing(local, owner, project, folder, monkeypatch, decision, status):
    (change,) = propose(local, monkeypatch, owner, project, call("propose_file_edit", **IMPORT))["agent"]["changes"]

    def stop(*_):
        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(Workspace, "write", stop)
        with pytest.raises(RuntimeError):
            decide(local, owner, change, "approve")
    assert decide(local, owner, change, decision).json()["status"] == status
    assert (folder / "calc.py").read_text() == ("import os\n\n" if decision == "approve" else "") + BUGGY


def test_a_failed_approval_never_lets_undo_delete_the_users_file(local, owner, project, folder, monkeypatch):
    new = call("propose_new_file", path="new.py", content="x\n", reason="r")
    (change,) = propose(local, monkeypatch, owner, project, new)["agent"]["changes"]

    def fail(*_):
        raise WorkspaceError("read-only")

    with monkeypatch.context() as patch:
        patch.setattr(Workspace, "write", fail)
        assert decide(local, owner, change, "approve").status_code == 409
    (folder / "new.py").write_text("x\n")  # the user made it, with the same content
    assert "already exists" in decide(local, owner, change, "approve").json()["detail"]
    assert decide(local, owner, change, "undo").status_code == 409 and (folder / "new.py").exists()


def test_the_original_is_kept_before_anything_is_written(local, owner, project, folder, monkeypatch):
    (change,) = propose(local, monkeypatch, owner, project)["agent"]["changes"]

    def fail(*_):
        raise WorkspaceError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(LocalStore, "save_undo", fail)
        assert decide(local, owner, change, "approve").status_code == 409
    assert (folder / "calc.py").read_text() == BUGGY
    decide(local, owner, change, "approve")
    with api._local_store().db.connect() as conn:  # applied by the version before Undo
        conn.execute("DELETE FROM local_undo WHERE change_id = ?", (change["id"],))
    assert "before Undo existed" in decide(local, owner, change, "undo").json()["detail"]
    assert api._public_change(api._local_store().get_change(project, change["id"]))["can_undo"] is False


def test_undo_has_the_same_limits_as_approve(local, owner, project, folder, tmp_path, monkeypatch):
    payload = propose(local, monkeypatch, owner, project)
    (change,) = payload["agent"]["changes"]
    decide(local, owner, change, "approve")
    applied = (folder / "calc.py").read_text()
    other = tmp_path / "other"
    other.mkdir()
    (other / "calc.py").write_text(applied)
    assert decide(local, owner, change, "undo", Origin="https://evil.example").status_code == 403
    url = f"/workspaces/{project}/local-folder"
    local.put(url, json={"path": str(other)}, headers=owner.headers)
    assert "another folder" in decide(local, owner, change, "undo").json()["detail"]
    assert (other / "calc.py").read_text() == (folder / "calc.py").read_text() == applied
    local.delete(f"/conversations/{payload['conversation_id']}", headers=owner.headers)
    assert api._local_store().get_undo(change["id"]) is None


def test_steps_and_changes_are_there_after_a_reload_and_go_with_the_chat(local, owner, project, monkeypatch):
    payload = propose(local, monkeypatch, owner, project)
    url = f"/conversations/{payload['conversation_id']}"
    question, answer = local.get(url, headers=owner.headers).json()["messages"]
    assert "agent" not in question and answer["agent"] == payload["agent"]
    decide(local, owner, payload["agent"]["changes"][0], "reject")
    assert local.get(url, headers=owner.headers).json()["messages"][1]["agent"]["changes"][0]["status"] == "rejected"
    model = script(monkeypatch, "Another way then.")
    chat(local, owner, conversation_id=payload["conversation_id"])
    assert "calc.py: rejected by the user (It subtracted.)" in model.seen[0][0][-1]["content"]
    local.delete(url, headers=owner.headers)
    store = api._local_store()
    assert store.list_changes(payload["conversation_id"]) == [] and store.get_steps(payload["conversation_id"]) == {}


def test_a_change_is_not_applied_to_another_folder(local, owner, project, folder, tmp_path, monkeypatch):
    (change,) = propose(local, monkeypatch, owner, project)["agent"]["changes"]
    other = tmp_path / "other"
    other.mkdir()
    (other / "calc.py").write_text(BUGGY)
    url = f"/workspaces/{project}/local-folder"
    local.put(url, json={"path": str(other)}, headers=owner.headers)
    assert "another folder" in decide(local, owner, change, "approve").json()["detail"]
    assert local.delete(url, headers=owner.headers).json() == {"local_folder": None}
    assert decide(local, owner, change, "approve").status_code == 409
    assert (other / "calc.py").read_text() == (folder / "calc.py").read_text() == BUGGY


def test_only_the_owner_can_see_or_use_the_folder(local, owner, project, folder, monkeypatch):
    payload = propose(local, monkeypatch, owner, project)
    (change,) = payload["agent"]["changes"]
    member, stranger = User(local), User(local)
    api.storage.add_workspace_member(project, member.id)
    for user in (member, stranger):
        assert local.put(f"/workspaces/{project}/local-folder", json={"path": str(folder)}, headers=user.headers).status_code == 403
        assert local.delete(f"/workspaces/{project}/local-folder", headers=user.headers).status_code == 403
        assert decide(local, user, change, "approve").status_code == 403
    assert "local_folder" not in local.get(f"/workspaces/{project}", headers=member.headers).json()
    assert "agent" not in local.get(f"/conversations/{payload['conversation_id']}", headers=member.headers).json()["messages"][1]
    script(monkeypatch)  # would fail if asked
    monkeypatch.setattr(api.llm, "chat_stream", lambda messages, model=None, **_: iter(["An ordinary answer."]))
    assert "agent" not in chat(local, member, workspace_id=project)[-1][1]
    mine = local.post("/workspaces", json={"name": "Mine"}, headers=stranger.headers).json()["id"]
    assert decide(local, stranger, {**change, "workspace_id": mine}, "approve").status_code == 404  # another project's change
    assert local.put(f"/workspaces/{project}/local-folder", json={"path": str(folder)}).status_code == 401
    assert (folder / "calc.py").read_text() == BUGGY


def test_sources_only_never_uses_the_folder(local, owner, project, monkeypatch):
    script(monkeypatch)
    assert "agent" not in chat(local, owner, workspace_id=project, sources_only=True)[-1][1]
    local.patch(f"/workspaces/{project}", json={"sources_only": True}, headers=owner.headers)
    assert "agent" not in chat(local, owner, workspace_id=project)[-1][1]


def test_projects_without_a_folder_and_other_chats_answer_as_before(local, owner, project, monkeypatch):
    script(monkeypatch)
    monkeypatch.setattr(api.llm, "chat_stream", lambda messages, model=None, **_: iter(["An ordinary answer."]))
    plain = local.post("/workspaces", json={"name": "Plain"}, headers=owner.headers).json()["id"]
    assert local.get(f"/workspaces/{plain}", headers=owner.headers).json()["local_folder"] is None
    for body in ({}, {"workspace_id": plain}):
        assert "agent" not in chat(local, owner, **body)[-1][1]


@pytest.mark.parametrize("path", ["/", "~", "nope", "/etc", "/does/not/exist", ""])
def test_a_folder_that_can_not_be_attached_leaves_the_old_one(local, owner, project, folder, path):
    response = local.put(f"/workspaces/{project}/local-folder", json={"path": path}, headers=owner.headers)
    assert response.status_code == 400
    assert local.get(f"/workspaces/{project}", headers=owner.headers).json()["local_folder"]["path"] == str(folder)


def test_a_missing_folder_is_explained_and_leaves_no_empty_chat(local, owner, project, folder, monkeypatch):
    folder.rename(folder.with_name("moved"))
    script(monkeypatch)
    response = chat(local, owner, workspace_id=project)
    assert response.status_code == 409 and "doesn't exist" in response.json()["detail"]
    detail = local.get(f"/workspaces/{project}", headers=owner.headers).json()
    assert "doesn't exist" in detail["local_folder"]["problem"] and detail["conversations"] == []


def test_a_failed_turn_saves_neither_answer_nor_changes(local, owner, project, monkeypatch):
    script(monkeypatch, [call("propose_file_edit", **EDIT)], LLMUnavailable())
    events = chat(local, owner, workspace_id=project)
    assert events[-1][0] == "error"
    conversation = events[0][1]["conversation_id"]
    assert api.storage.get_messages(conversation) == [] and api._local_store().list_changes(conversation) == []

    def fail(*_):
        raise RuntimeError

    monkeypatch.setattr(LocalStore, "add_turn", staticmethod(fail))
    script(monkeypatch, "Hello.")
    assert chat(local, owner, conversation_id=conversation)[-1][1]["detail"] == api.SAVE_FAILED
    assert api.storage.get_messages(conversation) == []


def test_a_change_settles_once_and_stays_open_when_writing_fails(open_store):
    store = LocalStore(open_store().db)
    change = local_agent.Change("edit", "a", "x", "y", "r", "d")
    with store.db.connect() as conn:
        store.add_turn(conn, "w", "c", 7, "/root", [{"tool": "x"}], [change])
    (row,) = store.list_changes("c")
    written = []

    def fail():
        raise ValueError

    with pytest.raises(ValueError):
        store.decide(row["id"], "applied", fail)
    assert store.get_change("w", row["id"])["status"] == "pending" and store.get_change("other", row["id"]) is None
    assert [store.decide(row["id"], "applied", lambda: written.append(1)) for _ in range(2)] == [True, False]
    assert written == [1]
    store = LocalStore(open_store().db)  # after a restart
    assert store.get_change("w", row["id"])["status"] == "applied" and store.get_steps("c") == {7: [{"tool": "x"}]}


# -- the lockouts -----------------------------------------------------------------------------------


def test_hosted_mode_locks_everything(local, owner, project, folder, monkeypatch):
    payload = propose(local, monkeypatch, owner, project)
    (change,) = payload["agent"]["changes"]
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    monkeypatch.setattr(api, "_local_store", lambda: pytest.fail("hosted mode touched the local agent's tables"))
    script(monkeypatch)
    monkeypatch.setattr(api.llm, "chat_stream", lambda messages, model=None, **_: iter(["Hosted answer."]))
    url = f"/workspaces/{project}/local-folder"
    for headers in (owner.headers, {}):
        responses = [
            local.put(url, json={"path": str(folder)}, headers=headers),
            local.put(url, json={}, headers=headers),
            local.delete(url, headers=headers),
            *(local.request(m, f"/workspaces/{project}/sandbox", json={"fingerprint": "x"}, headers=headers) for m in ("GET", "POST", "DELETE")),
            *(local.post(f"/workspaces/{project}/changes/{change['id']}/{d}", headers=headers) for d in ("approve", "reject", "undo")),
        ]
        assert [r.status_code for r in responses] == [403] * 9
    assert "local_folder" not in local.get(f"/workspaces/{project}", headers=owner.headers).json()
    assert all("agent" not in m for m in local.get(f"/conversations/{payload['conversation_id']}", headers=owner.headers).json()["messages"])
    assert "agent" not in chat(local, owner, workspace_id=project)[-1][1]
    assert local.delete(f"/conversations/{payload['conversation_id']}", headers=owner.headers).status_code == 200
    assert (folder / "calc.py").read_text() == BUGGY


def test_a_hosted_database_never_gets_the_tables(open_store):
    store = open_store()
    names = "SELECT table_name FROM information_schema.tables" if store.db.is_postgres else "SELECT name FROM sqlite_master"
    with store.db.connect() as conn:
        assert not [row[0] for row in conn.execute(names).fetchall() if row[0].startswith("local_")]


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "evil.example"},  # a domain that was pointed at this computer
        {"Host": "192.168.1.5:8000"},
        {"Origin": "https://evil.example"},
        {"Origin": "http://localhost:3000"},  # another app on this computer
        {"Origin": "null"},
        {"Host": "127.0.0.1.evil.example"},
        {"Host": "[broken"},
    ],
)
def test_other_web_pages_can_not_use_the_folder(local, owner, project, folder, monkeypatch, headers):
    (change,) = propose(local, monkeypatch, owner, project)["agent"]["changes"]
    assert decide(local, owner, change, "approve", **headers).status_code == 403
    response = local.put(f"/workspaces/{project}/local-folder", json={"path": str(folder)}, headers={**owner.headers, **headers})
    assert response.status_code == 403
    script(monkeypatch)
    response = local.post("/chat", json={"message": "Read it", "workspace_id": project}, headers={**owner.headers, **headers})
    assert response.status_code == 403
    assert (folder / "calc.py").read_text() == BUGGY


def test_other_computers_can_not_use_the_folder(local, owner, project, folder):
    far = TestClient(api.app, base_url="http://127.0.0.1:8000", client=("192.168.1.9", 50000))
    assert far.put(f"/workspaces/{project}/local-folder", json={"path": str(folder)}, headers=owner.headers).status_code == 403


def test_the_apps_own_page_is_allowed(local, owner, project, monkeypatch):
    (change,) = propose(local, monkeypatch, owner, project)["agent"]["changes"]
    assert decide(local, owner, change, "approve", Origin="http://127.0.0.1:8000").status_code == 200


# -- the Stop button --------------------------------------------------------------------------------


def stop_url(project):
    (run_id,) = api._agent_runs
    return f"/workspaces/{project}/runs/{run_id}/stop"


def test_a_stopped_turn_is_saved_and_its_changes_can_be_approved(local, owner, project, folder, monkeypatch):
    monkeypatch.setattr(api.llm, "chat", lambda *args, **kwargs: pytest.fail("no title: that would keep the user waiting"))
    replies = []

    def reply():
        replies.append(local.post(stop_url(project), headers=owner.headers))
        return [call("read_file", path="calc.py")]

    script(monkeypatch, [call("propose_file_edit", **EDIT)], reply)
    events = chat(local, owner, workspace_id=project)
    meta, payload = events[0][1], events[-1][1]
    assert meta["workspace_id"] == project and meta["run_id"] and replies[0].json() == {"stopping": True}
    assert [s["tool"] for s in payload["agent"]["steps"]] == ["propose_file_edit", "stop"]
    assert decide(local, owner, payload["agent"]["changes"][0], "approve").json()["status"] == "applied"
    messages = local.get(f"/conversations/{payload['conversation_id']}", headers=owner.headers).json()["messages"]
    assert messages[1]["content"].startswith("Stopped by you") and messages[1]["agent"]["steps"][-1]["summary"] == "Stopped by you"
    assert api._agent_runs == {}
    late = local.post(f"/workspaces/{project}/runs/{meta['run_id']}/stop", headers=owner.headers)
    assert late.status_code == 404
    script(monkeypatch, "Going on.")
    assert chat(local, owner, conversation_id=payload["conversation_id"])[-1][1]["answer"] == "Going on."


def test_only_the_owner_on_the_apps_own_page_can_stop_a_run(local, owner, project, monkeypatch):
    other, member = User(local), User(local)
    api.storage.add_workspace_member(project, member.id)
    theirs = local.post("/workspaces", json={"name": "Other"}, headers=other.headers).json()["id"]
    codes = []

    def reply():
        url = stop_url(project)
        codes.append(local.post(url, headers=other.headers).status_code)
        codes.append(local.post(url, headers=member.headers).status_code)
        codes.append(local.post(url.replace(project, theirs), headers=other.headers).status_code)
        codes.append(local.post(url, headers={**owner.headers, "Origin": "https://evil.example"}).status_code)
        monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
        codes.append(local.post(url, headers=owner.headers).status_code)
        monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=True))
        return "Finished."

    script(monkeypatch, reply)
    assert chat(local, owner, workspace_id=project)[-1][1]["answer"] == "Finished."
    assert len(codes) == 5 and set(codes) <= {403, 404}


def test_a_failed_turn_leaves_no_run_behind_and_other_chats_have_none(local, owner, project, monkeypatch):
    script(monkeypatch, LLMUnavailable())
    assert chat(local, owner, workspace_id=project)[-1][0] == "error" and api._agent_runs == {}
    monkeypatch.setattr(api.chat_service, "ask_stream", lambda **_: iter([("done", {"answer": "Hi", "hits": [], "web_results": []})]))
    assert list(chat(local, owner)[0][1]) == ["conversation_id"]


# -- thinking, and what is carried over ---------------------------------------------------------------------------------------------


class Thinker(Script):
    def chat_tools(self, *args, **named):
        yield "thinking", "Let me see."
        yield from super().chat_tools(*args, **named)


def turn(folder, *replies, model=Script, **named):
    model = model(*replies)
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
    events = list(run_agent(model, Workspace(str(folder)), messages, **named))
    return model, events


def test_thinking_goes_back_to_the_model_and_to_nobody_else(folder):
    model, events = turn(folder, [call("list_files")], "Done.", model=Thinker, effort="high")
    assert [m.get("thinking") for m in model.seen[1][0] if m["role"] == "assistant"] == ["Let me see."]
    assert "Let me see" not in json.dumps(events, default=str) and model.efforts == ["high", "high"]


def test_after_a_stop_thinking_can_not_cost_the_answer(folder):
    class Lost(Script):
        """At the end it thinks until the space is used up, unless it may not think."""

        def chat_tools(self, messages, tools, max_tokens, model=None, stop=None, effort=None, num_ctx=None):
            if tools or not effort:
                yield from super().chat_tools(messages, tools, max_tokens, model, stop, effort)
            else:
                self.efforts.append(effort)
                yield "thinking", "Hmm"
                yield "done", "length"

    gone = [call("read_file", path="gone.py")]
    model, events = turn(folder, gone, gone, "The file is missing.", model=Lost, effort="high")
    assert events[-1][1]["answer"] == "The file is missing." and model.efforts == ["high"] * 3 + [None]
    assert model.seen[-1][1] == [], "the tools stay off"


def test_even_the_last_thinking_goes_before_the_rules_do():
    messages = [{"role": "system", "content": "rules"}, {"role": "assistant", "content": "", "thinking": "word " * 8000}, {"role": "tool", "content": "end"}]
    agent_memory.fit(messages, 1000)
    assert "thinking" not in messages[1] and messages[0]["content"] == "rules" and messages[2]["content"] == "end"


class Connected:
    def __init__(self, repo):
        self.connection = {"repo": repo}

    def pr_checks(self):
        return "1 failed", "1 fail"

    def checks(self):  # it also stands in for the Merger
        return self.pr_checks()

    def propose(self, name, arguments, waiting):
        return local_agent.GitAction("branch", "r", {"branch": "fix/x"})


def test_what_github_said_is_kept_for_the_same_repository_until_a_push(folder):
    ask_checks, wait = call("gh_pr_checks"), {"function": {"name": "git_create_branch", "arguments": {"name": "fix/x", "reason": "r"}}}
    runner = type("Runner", (), {"allowed": []})()
    command = call("run_command", argv=["pytest"], reason="r")
    _, events = turn(folder, [ask_checks, call("list_files"), command], "Ok?", github=Connected("a/b"), merger=Connected("a/b"), runner=runner)
    carry = events[-1][1]["carry"]
    assert [read["name"] for read in carry] == ["gh_pr_checks", "list_files"]

    def known(github):
        model, _ = turn(folder, "Done.", github=github, carried=carry)
        return [m["content"] for m in model.seen[0][0] if m["role"] == "tool"]

    assert known(Connected("a/b"))[0] == "1 failed" and len(known(Connected("a/b"))) == 2
    assert len(known(Connected("a/other"))) == len(known(None)) == 1

    _, events = turn(folder, [ask_checks, call("list_files"), wait], "Ok?", github=Connected("a/b"), merger=Connected("a/b"))
    assert [read["name"] for read in events[-1][1]["carry"]] == ["list_files"]
    assert turn(folder, [call("list_files")], "Done.")[1][-1][1]["carry"] is None


def test_stop_while_it_reads_again(folder):
    signal = StopSignal()
    signal.stop()
    model, events = turn(folder, carried=[{"name": "list_files", "arguments": {}}], signal=signal)
    assert events[-1][1]["stopped"] and events[-1][1]["carry"] is None and model.seen == []


def test_old_thinking_goes_first_when_space_runs_out():
    messages = [{"role": "assistant", "content": "", "thinking": "word " * 4000}, {"role": "tool", "content": "result " * 50}, {"role": "assistant", "content": "", "thinking": "last"}, {"role": "tool", "content": "end"}]
    agent_memory.fit(messages, 1000)
    assert [m.get("thinking") for m in messages] == [None, None, "last", None] and messages[1]["content"].startswith("result")


def test_what_was_read_before_is_limited_and_the_newest_counts(folder):
    for n in range(6):
        (folder / f"f{n}.txt").write_text("4821, 4821, 4821\n" * 180)
    carried = [{"name": "read_file", "arguments": {"path": f"f{n}.txt"}} for n in range(6)]
    carried += [{"name": "gh_pr_checks", "arguments": {}, "text": "1 failed", "repo": "a/b"}, {"name": "read_file", "arguments": {"path": "../secret"}}]
    model, _ = turn(folder, "Done.", carried=carried)
    results = [m["content"] for m in model.seen[0][0] if m["role"] == "tool"]
    calls = [c["function"]["arguments"]["path"] for m in model.seen[0][0] for c in m.get("tool_calls") or []]
    assert 0 < len(results) < 6 and calls == [f"f{n}.txt" for n in range(6 - len(calls), 6)] and "1 failed" not in results, "GitHub is not connected"
    assert sum(map(local_agent.estimate_tokens, results)) <= local_agent.CARRIED_TOKENS


@pytest.mark.parametrize("more, wanted", [({}, False), ({"has_git": True, "has_github": True}, True), ({"autonomous": True}, True), ({"autonomous": True, "can_run": False}, False)])
def test_python_code_is_linted_where_it_is_committed(more, wanted):
    """In an ordinary chat it would only be one more command to approve."""
    system = local_agent.build_messages("Fix it", [], "shop", "", [], None, **{"can_run": True, **more})[0]["content"]
    assert ('["ruff", "check", "."]' in system) is wanted and "{lint}" not in system


@pytest.mark.parametrize("autonomous", [False, True])
@pytest.mark.parametrize("github", [False, True])
def test_the_rules_allow_a_demo_that_was_asked_for_and_ask_for_a_recap(autonomous, github):
    system = local_agent.build_messages("q", [], "shop", "", [], None, can_run=True, has_git=github, has_github=github, autonomous=autonomous)[0]["content"]
    rules = " ".join(system.split())
    assert "only tries something out for yourself doesn't" in rules
    assert "A demo, example or benchmark script that the user asks for is different: it is the task, so write it as a file" in rules
    assert "2 or 3 short sentences in plain English" in rules and "one short example of how to use it" in rules
    assert "as long as the work isn't finished" in rules and "Show only commands and options that really exist" in rules


def test_a_demo_script_that_was_asked_for_can_be_proposed_and_approved(local, owner, project, folder, monkeypatch):
    demo = call("propose_new_file", path="examples/demo.py", content="print('hello')\n", reason="The demo you asked for.")
    script(monkeypatch, [demo], "Here is the demo.")
    (change,) = chat(local, owner, workspace_id=project, message="Write a demo script")[-1][1]["agent"]["changes"]
    assert change["path"] == "examples/demo.py" and not (folder / "examples").exists()
    assert local.post(f"/workspaces/{project}/changes/{change['id']}/approve", headers=owner.headers).status_code == 200
    assert (folder / "examples/demo.py").read_text() == "print('hello')\n"


@pytest.mark.parametrize("autonomous", [False, True])
def test_the_agent_knows_how_to_test_c_and_java(autonomous):
    def system(can_run):
        return local_agent.build_messages("q", [], "lab", "", [], None, can_run=can_run, autonomous=autonomous)[0]["content"]

    for part in ("-Wall -Wextra -g -fsanitize=address,undefined", "/deps/java/junit.jar execute", "--fail-if-no-tests", "in one command"):
        assert part in system(True) and part not in system(False)
    assert "{compiled}" not in system(True)
