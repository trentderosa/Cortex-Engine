"""What the agent does is shown while it does it, and is not lost or left running when nobody looks any more. No network."""
import json
import threading
import time

import httpx
import uvicorn

from cortex_engine import api
from cortex_engine.core import local_agent
from cortex_engine.core import local_commands as lc
from cortex_engine.core.local_agent import run_agent
from cortex_engine.core.local_workspace import Workspace
from cortex_engine.core.sandbox import Sandbox
from cortex_engine.core.stop_signal import Stopped, StopSignal
from tests.test_local_agent import BUGGY, EDIT, Script, call, chat, folder, local, owner, project, script  # noqa: F401
from tests.test_sandbox import pytestmark, tool  # noqa: F401

RUN = call("run_command", argv=["pytest", "-q"], reason="r")


def agent(folder, *replies, runner=None, signal=None, **more):  # noqa: F811
    return run_agent(Script(*replies), Workspace(str(folder)), [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}], runner=runner, signal=signal, **more)


def allowed(folder):  # noqa: F811
    return lc.CommandRunner(Workspace(str(folder)), "volume", "f", allowed=[["pytest", "-q"]])


def test_a_step_is_announced_before_it_runs_and_its_result_comes_with_it(folder):  # noqa: F811
    events = list(agent(folder, [call("read_file", path="calc.py"), call("propose_file_edit", **EDIT)], "Done."))
    news = [data if kind == "progress" else data["tool"] for kind, data in events if kind in ("progress", "step")]
    assert news[0] == {"begins": "read_file", "target": "calc.py"} and news[1] == "read_file"
    assert news[2] == {"begins": "propose_file_edit", "target": "calc.py"} and news[3]["kind"] == "diff" and "+    return a + b" in news[3]["detail"] and news[4] == "propose_file_edit"
    assert events[-1][1]["steps"] == [data for kind, data in events if kind == "step"], "what is saved is as before"


def test_output_appears_while_the_command_still_runs(folder, monkeypatch):  # noqa: F811
    seen, order = threading.Event(), []

    def slow(self, command, proposed=None):
        self.on_output("1 passed")
        order.append("seen while it runs" if seen.wait(10) else "never shown")
        self.on_output("2 passed")
        self.on_output("3 passed")  # at once after the last one, and then nothing for a while: it must not get lost
        time.sleep(local_agent.LIVE_SECONDS * 2)
        return {"exit_code": 0, "output": "3 passed\n", "seconds": 1, "notes": [], "timed_out": False, "cut": False}

    monkeypatch.setattr(lc.CommandRunner, "run", slow)
    runner, shown = allowed(folder), []
    for kind, data in agent(folder, [RUN], "Done.", runner=runner):
        if kind == "progress":
            shown.append(data)
            if data.get("output") == "1 passed":
                seen.set()
    assert order == ["seen while it runs"] and shown[0] == {"begins": "run_command", "target": "pytest -q"}
    assert [d["output"] for d in shown if "output" in d][-1] == "3 passed" and shown[-1] == {"detail": "3 passed\n", "kind": "output"}
    assert runner.on_output is None


def test_a_chatty_command_does_not_flood_the_page(folder, monkeypatch):  # noqa: F811
    def chatty(self, command, proposed=None):
        for number in range(5000):
            self.on_output(f"line {number}")
        return {"exit_code": 0, "output": "end", "seconds": 1, "notes": [], "timed_out": False, "cut": False}

    monkeypatch.setattr(lc.CommandRunner, "run", chatty)
    events = [data for kind, data in agent(folder, [RUN], "Done.", runner=allowed(folder)) if kind == "progress"]
    assert len(events) < 50


def test_the_sandbox_passes_on_only_what_the_command_writes(tool, tmp_path):  # noqa: F811
    seen = []
    tool.does(output="hello \x1b[31mred\x1b[0m\n", times=2000)
    (tmp_path / "work").mkdir()
    result = Sandbox().run(tmp_path / "work", ["pytest"], 30, on_output=seen.append)
    assert seen and all("starting" not in text and len(text) <= 4100 for text in seen) and result.output.endswith(seen[-1])


def test_an_error_in_a_step_is_still_reported(folder, monkeypatch):  # noqa: F811
    monkeypatch.setattr(lc.CommandRunner, "run", lambda *_: 1 / 0)
    events = list(agent(folder, [RUN], "It failed.", runner=allowed(folder)))
    assert [data["ok"] for kind, data in events if kind == "step"] == [False] and events[-1][0] == "done"


def test_closing_the_page_stops_a_command(folder, monkeypatch):  # noqa: F811
    signal, ended = StopSignal(), []

    def endless(self, command, proposed=None):
        self.on_output("still at it")
        while True:
            try:
                signal.check()
            except Stopped:
                ended.append("stopped")
                raise
            time.sleep(0.01)

    monkeypatch.setattr(lc.CommandRunner, "run", endless)
    turn = agent(folder, [RUN], runner=allowed(folder), signal=signal)
    while next(turn)[1] != {"output": "still at it"}:
        pass
    turn.close()
    assert ended == ["stopped"], "close() returns only when it has ended"


def test_closing_the_page_stops_a_command_that_says_nothing(local, owner, project, monkeypatch):  # noqa: F811
    """With a real server, which notices it only when it sends something."""
    began, ended = threading.Event(), threading.Event()

    def silent(name, raw, *_):
        began.set()
        (signal,) = [signal for _, signal in api._agent_runs.values()]
        while True:
            try:
                signal.check()
            except Stopped:
                ended.set()
                raise
            time.sleep(0.01)

    monkeypatch.setattr(local_agent, "_run_tool", lambda workspace, name, raw, *rest: silent(name, raw))
    monkeypatch.setattr(local_agent, "QUIET_SECONDS", 0.05)
    script(monkeypatch, [call("read_file", path="calc.py")], "Never said.")
    server = uvicorn.Server(uvicorn.Config(api.app, port=0, log_config=None, lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        while not server.started:
            time.sleep(0.01)
        address = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        with httpx.stream("POST", f"{address}/chat/stream", json={"message": "Read it", "workspace_id": project}, headers=owner.headers, timeout=10) as answer:
            next(line for line in answer.iter_lines() if "begins" in line)
            assert began.wait(5) and not ended.is_set()
        assert ended.wait(5), "it was left running"
    finally:
        for _, signal in list(api._agent_runs.values()):
            signal.stop()
        server.should_exit = server.force_exit = True
        thread.join(10)


def test_closing_the_page_lets_a_change_end(monkeypatch):
    """Half of a commit or an edit would be worse than waiting for it."""
    signal, done = StopSignal(), []

    def work(tell):
        tell({"note": "half"})
        time.sleep(0.2)
        signal.check()
        done.append(True)

    turn = local_agent._live(work, signal, finish=True)
    assert next(turn) == ("progress", {"note": "half"})
    turn.close()
    signal.check()  # nobody was told to stop
    assert done == [True]


def test_the_browser_gets_it_and_it_is_not_saved(local, owner, project, monkeypatch):  # noqa: F811
    script(monkeypatch, [call("propose_file_edit", **EDIT)], "Please approve.")
    events = chat(local, owner, workspace_id=project)
    kinds = [kind for kind, _ in events]
    assert kinds == ["meta", "progress", "progress", "step", "token", "done"]
    saved = local.get(f"/conversations/{events[-1][1]['conversation_id']}", headers=owner.headers).json()["messages"][-1]
    assert saved["agent"]["steps"] == [events[3][1]] and "begins" not in json.dumps(saved)
