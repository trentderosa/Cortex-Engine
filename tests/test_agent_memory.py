"""What the local agent keeps in view, when it goes in circles, and that it doesn't stop halfway. A scripted model, no network."""
import json
import time

import pytest

from cortex_engine.core import agent_memory, local_agent
from cortex_engine.core.agent_memory import KNOWN, REMOVED, fit, size
from cortex_engine.core.config import resolve_llm_settings
from cortex_engine.core.local_agent import AUTO_COMMANDS, AUTO_STEPS, build_messages
from tests.test_local_agent import EDIT, Script, call, folder, run, turn  # noqa: F401

JAVA = "\n".join(
    line for n in range(70) for line in (f"    public String handle{n}(Request request) {{", *[f'        log.info("step {n}.{k}", request.path());' for k in range(11)], "    }")
)  # fmt: skip


def shown(path, text, first=1):
    rows = text.split("\n")
    return f"{path}, lines {first}-{first + len(rows) - 1} of {len(rows)}:\n" + "\n".join(f"{n}\t{row}" for n, row in enumerate(rows, first))


def talk(*steps):
    """(tool, arguments, result) each"""
    messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "q"}]
    for name, arguments, result in steps:
        messages += [{"role": "assistant", "content": "", "tool_calls": [call(name, **arguments)]}, {"role": "tool", "tool_name": name, "content": result}]
    return messages


def results(messages):
    return [m["content"] for m in messages if m["role"] == "tool"]


# -- the window and the limits --------------------------------------------------------------------------


def test_full_autonomy_has_room_for_a_large_feature():
    assert AUTO_STEPS >= 50 and AUTO_COMMANDS >= 15


@pytest.mark.parametrize("env, chat, agent", [({}, 32768, 65536), ({"OLLAMA_NUM_CTX": "16384"}, 16384, 16384), ({"OLLAMA_NUM_CTX": "131072"}, 131072, 131072), ({"OLLAMA_AGENT_NUM_CTX": "40000"}, 32768, 40000)])
def test_the_agent_has_a_larger_window_unless_the_user_chose_a_small_one(env, chat, agent):
    settings = resolve_llm_settings(env)
    assert (settings.ollama_num_ctx, settings.agent_num_ctx) == (chat, agent)


def test_ollama_is_told_the_same_window_that_the_prompt_was_made_for(folder):  # noqa: F811
    class Asked(Script):
        def chat_tools(self, *args, num_ctx=None, **named):
            self.window = num_ctx
            yield from super().chat_tools(*args, num_ctx=num_ctx, **named)

    model, _ = turn(folder, "Hi.", model=Asked)
    assert model.window == 65536


def test_a_large_file_is_read_in_one_call(folder):  # noqa: F811
    (folder / "Server.java").write_text(JAVA)
    model, result = run(folder, [call("read_file", path="Server.java")], "ok")
    assert result["steps"][0]["summary"] == "lines 1–910 of 910" and "There is more" not in model.results[0]


def test_files_stay_in_view_during_a_large_feature(folder):  # noqa: F811
    """The report from use: an 870-line server, its tests and a pull request, and the server had to be read again and again."""
    (folder / "Server.java").write_text(JAVA)
    (folder / "ServerTest.java").write_text(JAVA[: len(JAVA) // 3])
    for n in range(12):
        (folder / f"Old{n}.java").write_text(JAVA[: len(JAVA) // 3])
    edits = [[call("propose_file_edit", path="Server.java", old_text=f"handle{n}(", new_text=f"serve{n}(", reason="r")] for n in range(8)]
    old = [[call("read_file", path=f"Old{n}.java")] for n in range(12)]
    model, _ = run(folder, *old, [call("read_file", path="Server.java", end_line=1000)], [call("read_file", path="ServerTest.java")], *edits, "Done.")
    assert model.results[12].startswith("Server.java, lines 1-910") and model.results[13].startswith("ServerTest.java, lines 1-")
    assert model.results[0].startswith("[Removed to save space: Old0.java, lines 1-")


# -- what goes first ------------------------------------------------------------------------------------


def test_what_was_read_again_goes_before_what_was_not():
    a, b, tail = shown("a.py", "x = 1\n" * 400), shown("b.py", "y = 2\n" * 400), ("list_files", {}, "a.py")
    messages = talk(("read_file", {"path": "b.py"}, b), ("read_file", {"path": "a.py"}, a), ("read_file", {"path": "a.py"}, a), tail)
    fit(messages, size(messages) - 200)
    assert [r.startswith("[Removed") for r in results(messages)] == [False, True, False, False]


def test_old_outputs_go_before_files_and_the_newest_ones_stay():
    a, out = shown("a.py", "x = 1\n" * 400), "FAILED test\n" * 400
    messages = talk(("read_file", {"path": "a.py"}, a), *[("run_command", {"argv": ["pytest", str(n)]}, out) for n in range(4)], ("git_status", {}, "clean"))
    fit(messages, size(messages) - 200)
    assert [r == REMOVED for r in results(messages)] == [False, True, False, False, False, False]


def test_a_file_that_was_worked_on_last_stays_longest():
    one, two = shown("one.py", "x = 1\n" * 400), shown("two.py", "y = 2\n" * 400)
    messages = talk(("read_file", {"path": "one.py"}, one), ("read_file", {"path": "two.py"}, two), ("propose_file_edit", {"path": "one.py", "old_text": "x", "new_text": "z", "reason": "r"}, "ok"), ("list_files", {}, "."))
    fit(messages, size(messages) - 200)
    assert [r.startswith("[Removed") for r in results(messages)] == [False, True, False, False]


def test_what_it_wrote_itself_is_as_good_as_a_read():
    code = "x = 1\n" * 400
    messages = talk(("read_file", {"path": "old.py"}, shown("old.py", code)), ("propose_new_file", {"path": "new.py", "content": code, "reason": "r"}, "ok"), ("list_files", {}, "."))
    fit(messages, size(messages) - 200)
    assert messages[4]["tool_calls"][0]["function"]["arguments"]["content"] == code and results(messages)[0].startswith("[Removed")


def test_results_that_the_model_has_not_read_yet_go_last():
    names = ("old.py", "a.py", "b.py", "c.py")
    messages = talk(("read_file", {"path": "old.py"}, shown("old.py", "x = 1\n" * 400)), ("propose_file_edit", {"path": "old.py", "old_text": "x", "new_text": "y", "reason": "r"}, "ok"))
    messages.append({"role": "assistant", "content": "", "tool_calls": [call("read_file", path=name) for name in names[1:]]})
    messages += [{"role": "tool", "tool_name": "read_file", "content": shown(name, f"{name[0]} = 1\n" * 400)} for name in names[1:]]
    fit(messages, size(messages) - 200)
    assert [r.startswith("[Removed") for r in results(messages)] == [True, False, False, False, False]


def test_the_note_says_where_things_are():
    messages = talk(("read_file", {"path": "S.java"}, shown("S.java", JAVA)), ("list_files", {}, "."))
    fit(messages, 2000)
    note = results(messages)[0]
    assert "S.java, lines 1-910" in note and "read only those lines" in note and "14: public String handle1(Request request) {" in note and "log.info" not in note
    before = json.dumps(messages)
    fit(messages, 50)  # a second time there is nothing left to take
    assert results(messages)[0] == note and "rules" in before


@pytest.mark.parametrize("line, found", [("def f(x):", 1), ("async function go() {", 1), ("static int add(int a, int b) {", 1), ("int main(void) {", 1), ("const run = async (x) => {", 1), ("class A:", 1), ("    return f(x)", 0), ("x = f(1)", 0), ("else if (a) {", 0)])
def test_definitions(line, found):
    assert bool(agent_memory._DEFINES.match(line)) == bool(found)


def test_a_strange_file_costs_no_time():
    rows = "\n".join(["public " + "a " * 490 + "("] * 300 + ["a" * 900] * 300 + ["a a" * 300 + "("] * 300)
    messages = talk(("read_file", {"path": "x"}, shown("x", rows)), ("list_files", {}, "."))
    began = time.monotonic()
    fit(messages, 1000)
    assert time.monotonic() - began < 5


# -- going in circles -----------------------------------------------------------------------------------


def test_the_same_read_again_is_answered_with_a_hint(folder):  # noqa: F811
    whole, part = [call("read_file", path="calc.py")], [call("read_file", path="calc.py", start_line=2, end_line=2)]
    model, _ = run(folder, whole, part, whole, "ok")
    assert model.results[0].startswith("calc.py, lines 1-2") and model.results[1:] == [KNOWN, KNOWN]


def test_a_changed_file_is_shown_again(folder):  # noqa: F811
    def change():
        (folder / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        return [call("read_file", path="calc.py")]

    model, _ = run(folder, [call("read_file", path="calc.py")], change, "ok")
    assert "return a + b" in model.results[1]


def test_reading_without_getting_further_is_stopped(folder):  # noqa: F811
    again = [call("read_file", path="calc.py")]
    model, result = run(folder, *[again] * 4, "I have it.")
    assert result["steps"][-1]["summary"].startswith("Stopped: it repeated") and result["answer"] == "I have it." and model.seen[-1][1] == []
    between = [call("read_file", path="calc.py"), call("propose_file_edit", **EDIT)], *[[call("read_file", path="calc.py"), call("propose_new_file", path=f"n{n}.py", content="x", reason="r")] for n in range(5)]
    _, result = run(folder, *between, "ok")
    assert "stop" not in [s["tool"] for s in result["steps"]], "work in between is not a circle"


# -- to the end of the task -----------------------------------------------------------------------------


def reminders(model):
    return [m["content"] for m in model.seen[-1][0] if m["role"] == "user" and "If the task is complete without it" in m["content"]]


def test_the_prompt_says_that_files_are_not_the_end():
    auto = build_messages("q", [], "p", "", [], None, autonomous=True, can_run=True, has_git=True, has_github=True)[0]["content"]
    assert "never the end of a task" in auto and "never announce a next step" in auto and f"at most {AUTO_STEPS} tool calls" in auto
    assert "never the end of a task" not in build_messages("q", [], "p", "", [], None)[0]["content"]


def test_without_full_autonomy_the_cards_are_the_end(folder):  # noqa: F811
    model, result = run(folder, [call("propose_file_edit", **EDIT)], "Please approve.")
    assert result["answer"] == "Please approve." and reminders(model) == []


def test_a_second_push_does_not_ask_for_a_second_pull_request():
    progress, ok = local_agent._Progress(), {"ok": True}
    for name in ("git_create_branch", "propose_file_edit", "run_command", "git_commit_and_push", "gh_open_pr", "review_pr_diff", "propose_file_edit", "run_command", "git_commit_and_push"):
        progress.note(name, ok, "a.py")
    assert "review_pr_diff" in progress.left(True) and progress.left(True) == ""


def test_what_was_read_is_there_after_all_steps_were_used(folder):  # noqa: F811
    _, result = run(folder, [call("read_file", path="calc.py")], *[[call("search_files", query=f"a{n}")] for n in range(24)], "Out of steps.")
    assert result["carry"][0]["arguments"] == {"path": "calc.py"}
