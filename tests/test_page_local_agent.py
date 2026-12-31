"""The local agent on the page: the folder setting, the steps, and the approval cards (see test_page_history.py)."""
import json
import threading

import pytest

from cortex_engine import api
from cortex_engine.core.local_workspace import Snapshot
from tests.conftest import DEFAULT_TEST_PASSWORD, unique_email
from tests.test_local_agent import BUGGY, EDIT, Script, call
from tests.test_page_history import open_page, page, pytestmark, server  # noqa: F401
from tests.test_sandbox import tool  # noqa: F401

SECTION = "byId('localFolderSection').style.display"
PATH = "byId('localFolderPath').textContent"
BADGE = "headerWorkspaceBadgeEl.textContent"


@pytest.fixture
def local_only():
    return True


@pytest.fixture
def folder(tmp_path):
    root = (tmp_path / "calc-project").resolve()
    root.mkdir()
    (root / "calc.py").write_text(BUGGY)
    return root


@pytest.fixture
def agent_page(page, folder):  # noqa: F811
    page.run("createProject('Calc')")
    attach(page, folder)
    return page


def attach(page, path):  # noqa: F811
    page.run(f"(localFolderInputEl.value = {json.dumps(str(path))}, byId('attachFolderBtn').click())")


def ask(page, monkeypatch, *replies):  # noqa: F811
    monkeypatch.setattr(api.llm, "chat_tools", Script(*replies).chat_tools)
    page.send("Fix it")


def cards(page):  # noqa: F811
    return page.run("chatEl.querySelectorAll('.change-card').map(c => c.textContent)")


def click(page, button, card=0):  # noqa: F811
    page.run(f"chatEl.querySelectorAll('.change-card')[{card}].querySelector('.{button}').click()")


def test_a_folder_is_attached_shown_and_detached(agent_page, folder):
    page = agent_page  # noqa: F811
    project = page.run("activeProjectId")
    assert api._local_store().get_folder(project) == str(folder)
    assert page.run(f"[{SECTION}, {PATH}, {BADGE}]") == ["", str(folder), "Project: Calc · Folder: calc-project"]
    attach(page, "/etc")
    assert "system folder" in page.run("localFolderStatusEl.textContent")
    assert page.run(f"[{PATH}, localFolderInputEl.value]") == [str(folder), "/etc"]  # what was typed can be corrected
    page.run("(sourcesOnlyEl.checked = true, sourcesOnlyEl.fire('change'))")
    assert "off: Sources only" in page.run(BADGE)
    page.run("byId('detachFolderBtn').click()")
    assert api._local_store().get_folder(project) is None
    assert page.run(BADGE) == "Project: Calc" and "Nothing is changed until you approve it" in page.run(PATH)


def test_one_projects_folder_is_not_shown_in_another(agent_page, folder):
    page = agent_page  # noqa: F811
    first = page.run("activeProjectId")
    page.run("(localFolderInputEl.value = '/half/typed')")
    page.run("createProject('Other')")
    assert str(folder) not in page.run(PATH) and page.run("localFolderInputEl.value") == ""
    page.run(f"activateProject({json.dumps(first)})")
    assert page.run(PATH) == str(folder)
    page.run("leaveProject()")
    assert page.run(SECTION) == "none"
    page.run(f"activateProject({json.dumps(first)})")
    page.run("logoutBtnEl.click()")
    assert str(folder) not in page.run(PATH) and page.run(SECTION) == "none"


def test_steps_and_a_change_are_shown_and_approved(agent_page, folder, monkeypatch):
    page = agent_page  # noqa: F811
    ask(page, monkeypatch, ("Thinking aloud.", [call("read_file", path="calc.py")]), [call("propose_file_edit", **EDIT)], "Please approve.")
    assert "Agent steps (2)" in page.chat and "Read calc.py — lines 1–2 of 2" in page.chat
    assert "Thinking aloud" not in page.chat and "Please approve." in page.chat
    (card,) = cards(page)
    for text in ("Edit: calc.py", "It subtracted.", "-    return a - b", "+    return a + b", "Approve & Apply", "Reject"):
        assert text in card
    assert page.run("chatEl.querySelectorAll('.added').length + chatEl.querySelectorAll('.removed').length") == 2
    assert (folder / "calc.py").read_text() == BUGGY
    click(page, "approve")
    assert (folder / "calc.py").read_text() == BUGGY.replace("-", "+")
    assert "Approved and applied" in cards(page)[0] and "Approve & Apply" not in cards(page)[0]
    page.run("loadConversation()")
    assert "Agent steps (2)" in page.chat and "Approved and applied" in cards(page)[0]


def test_an_applied_change_can_be_undone_also_after_a_reload(agent_page, folder, monkeypatch):
    page = agent_page  # noqa: F811
    ask(page, monkeypatch, [call("propose_file_edit", **EDIT)], "Ok.")
    has_undo = "!!chatEl.querySelector('.undo')"
    assert page.run(has_undo) is False
    click(page, "approve")
    page.run("loadConversation()")
    (folder / "calc.py").write_text("mine\n")
    click(page, "undo")
    assert "it was not undone" in cards(page)[0] and (folder / "calc.py").read_text() == "mine\n"
    (folder / "calc.py").write_text(BUGGY.replace("-", "+"))
    click(page, "undo")
    assert (folder / "calc.py").read_text() == BUGGY
    assert "Undone. The file is as it was before." in cards(page)[0] and page.run(has_undo) is False


def test_a_change_interrupted_by_a_crash_is_explained(agent_page, folder, monkeypatch):
    page = agent_page  # noqa: F811
    ask(page, monkeypatch, [call("propose_file_edit", **EDIT)], "Ok.")
    (change,) = api._local_store().list_changes(page.run("conversationId"))
    api._local_store().save_undo(change["id"], Snapshot("calc.py", BUGGY, "written", []))
    (folder / "calc.py").write_text("edited since\n")
    click(page, "approve")
    assert "Cortex stopped while applying this" in cards(page)[0] and "Approve & Apply" not in cards(page)[0]
    assert (folder / "calc.py").read_text() == "edited since\n"


def test_changes_are_decided_one_by_one_also_after_a_reload(agent_page, folder, monkeypatch):
    page = agent_page  # noqa: F811
    ask(page, monkeypatch, [call("propose_file_edit", **EDIT), call("propose_new_file", path="n.txt", content="hi\n", reason="r")], "Two.")
    page.run("loadConversation()")
    click(page, "reject", 0)
    assert "Rejected. Nothing was written." in cards(page)[0] and "Approve & Apply" in cards(page)[1]
    assert (folder / "calc.py").read_text() == BUGGY and not (folder / "n.txt").exists()
    click(page, "approve", 1)
    assert "New file: n.txt" in cards(page)[1] and (folder / "n.txt").read_text() == "hi\n"


def test_a_conflict_is_explained_and_the_buttons_work_again(agent_page, folder, monkeypatch):
    page = agent_page  # noqa: F811
    ask(page, monkeypatch, [call("propose_file_edit", **EDIT)], "Ok.")
    (folder / "calc.py").write_text("something else\n")
    click(page, "approve")
    assert "has changed since this was proposed" in cards(page)[0]
    assert page.run("chatEl.querySelector('.approve').disabled") is False
    assert (folder / "calc.py").read_text() == "something else\n"


def test_a_diff_can_not_hide_characters_or_run_as_html(agent_page, monkeypatch):
    page = agent_page  # noqa: F811
    text = "<img src=x onerror=alert(1)>\nif admin\u202e: \u200bpass\ttab\u3164\U000e0041\r\n"
    ask(page, monkeypatch, [call("propose_new_file", path="<b>x.txt", content=text, reason="<i>r</i>\u202e")], "Ok.")
    rows = page.run("chatEl.querySelectorAll('.added').map(r => r.html)")
    assert rows == ["+<img src=x onerror=alert(1)>", "+if admin⟨U+202E⟩: ⟨U+200B⟩pass\ttab⟨U+3164⟩⟨U+E0041⟩"]
    assert page.run("chatEl.querySelector('.change-reason').html") == "<i>r</i>⟨U+202E⟩"
    assert "innerHTML" not in page.run("renderChangeCard.toString() + renderAgentSteps.toString()")  # the stand-in page has one html field


def test_a_failed_step_and_an_early_stop_are_visible(agent_page, monkeypatch):
    page = agent_page  # noqa: F811
    bad = [call("read_file", path=".env")]
    ask(page, monkeypatch, bad, bad, "It is blocked.")
    assert "Agent steps (2)" in page.chat and "may hold secrets" in page.chat and "Stopped: the same step failed twice" in page.chat
    assert page.run("chatEl.querySelectorAll('.failed').length") == 3


def test_a_member_does_not_see_the_folder_setting(agent_page, open_page):  # noqa: F811
    project, email = agent_page.run("activeProjectId"), unique_email()
    api.storage.add_workspace_member(project, api.storage.create_user(email, DEFAULT_TEST_PASSWORD)["id"])
    member = open_page()
    member.sign_in(email)
    member.run(f"activateProject({json.dumps(project)})")
    assert member.run(f"[{SECTION}, {BADGE}]") == ["none", "Project: Calc"]


class TestHosted:
    @pytest.fixture
    def local_only(self):
        return False

    def test_nothing_of_it_is_shown(self, page, folder):  # noqa: F811
        page.run("createProject('Calc')")
        assert page.run(SECTION) == "none"
        attach(page, folder)
        assert "LOCAL_ONLY=true" in page.run("localFolderStatusEl.textContent")
        assert page.run(f"[{SECTION}, {BADGE}]") == ["none", "Project: Calc"]
        page.send()
        assert "Agent steps" not in page.chat


def test_the_sandbox_is_set_up_after_its_packages_were_shown(agent_page, folder, tool):  # noqa: F811
    page = agent_page  # noqa: F811
    (folder / "requirements.txt").write_text("six\n-e .\n")
    shown = "[" + ",".join(f"byId('{name}SandboxBtn').style.display" for name in ("show", "install", "cancel", "remove")) + "]"
    assert page.run(shown) == ["", "none", "none", "none"] and "not set up" in page.run("byId('sandboxText').textContent")
    page.run("byId('showSandboxBtn').click()")
    assert page.run("byId('sandboxPackages').children.map(li => li.textContent)") == ["Python: six", "Python: pytest", "Python: ruff", "Left out: requirements.txt: -e ."]
    assert page.run(shown) == ["none", "", "", "none"] and tool.calls == []
    page.run("byId('cancelSandboxBtn').click()")
    assert page.run(shown) == ["", "none", "none", "none"]
    page.run("byId('showSandboxBtn').click()")
    page.run("byId('installSandboxBtn').click()")
    assert page.run("byId('sandboxStatus').textContent") == "The sandbox is ready." and tool.runs
    assert "Sandbox: ready" in page.run("byId('sandboxText').textContent") and page.run(shown) == ["", "none", "none", ""]
    tool.does(output="no such package\n", code=1)
    page.run("byId('showSandboxBtn').click()")
    page.run("byId('installSandboxBtn').click()")
    assert "no such package" in page.run("byId('sandboxStatus').textContent") and "Sandbox: ready" in page.run("byId('sandboxText').textContent")
    page.run("byId('removeSandboxBtn').click()")
    assert "not set up" in page.run("byId('sandboxText').textContent")


RUN = call("run_command", argv=["pytest", "-q"], reason="See <b>if</b> it works.")


@pytest.fixture
def command_page(agent_page, tool):  # noqa: F811
    agent_page.run("byId('showSandboxBtn').click()")
    agent_page.run("byId('installSandboxBtn').click()")
    (tool.folder / "calls").unlink()
    return agent_page


def test_a_command_runs_after_a_click_and_the_agent_goes_on(command_page, tool, monkeypatch):  # noqa: F811
    page = command_page  # noqa: F811
    ask(page, monkeypatch, [RUN], "Shall I?", "All tests pass.")
    (card,) = cards(page)
    for text in ("Run this command?", "$ pytest -q", "without internet", "Run once", "Always allow in this project", "Reject"):
        assert text in card
    assert page.run("chatEl.querySelector('.change-reason').html") == "See <b>if</b> it works." and tool.runs == []
    tool.does(output="3 passed\u202e <i>x</i>\n")
    page.run("pendingFiles = [{ name: 'for-later.txt' }]")
    click(page, "run")
    assert page.run("pendingFiles.length") == 1  # chosen for the user's own next message
    assert len(tool.runs) == 1 and "Finished with exit code 0" in cards(page)[0] and "Run once" not in cards(page)[0]
    assert page.run("chatEl.querySelector('.command-output').html") == "3 passed⟨U+202E⟩ <i>x</i>\n"
    assert "The command has run: pytest -q" in page.chat and "All tests pass." in page.chat
    page.run("loadConversation()")
    assert "3 passed" in cards(page)[0]


def test_always_allow_is_shown_and_can_be_taken_back(command_page, tool, monkeypatch):  # noqa: F811
    page = command_page  # noqa: F811
    listed = "byId('allowedCommands').children.map(li => li.children[0].textContent)"
    ask(page, monkeypatch, [RUN], "Shall I?", "Fine.", [RUN], "Ran it again.")
    click(page, "always")
    assert page.run(listed) == ["pytest -q"] and "Fine." in page.chat
    page.send("Again")
    assert len(tool.runs) == 2 and "Ran it again." in page.chat and "Run this command?" not in page.chat
    page.run("byId('allowedCommands').children[0].children[1].click()")
    assert page.run(listed) == []


def test_a_command_that_can_not_run_explains_and_can_be_tried_again(command_page, tool, monkeypatch):  # noqa: F811
    page = command_page  # noqa: F811
    ask(page, monkeypatch, [RUN], "Shall I?")
    tool.does(broken=True)
    click(page, "run")
    assert "could not start the command" in cards(page)[0] and page.run("chatEl.querySelector('.run').disabled") is False
    click(page, "reject")
    assert "Rejected. It was not run." in cards(page)[0] and "The command has run" not in page.chat


# -- Stop -------------------------------------------------------------------------------------------

BUTTONS = "[sendEl.style.display, stopEl.style.display, stopEl.textContent, stopEl.disabled]"
IDLE = ["", "none", "Stop", False]


def start(page, monkeypatch, *replies):  # noqa: F811
    """Send a message and don't wait for the answer."""
    monkeypatch.setattr(api.llm, "chat_tools", Script(*replies).chat_tools)
    page.run("(promptEl.value = 'Fix it', formEl.fire('submit'), null)")
    page.run("(async () => { while (!agentRun) await new Promise(r => setTimeout(r, 5)); })()")


FINISH = "(async () => { while (sendEl.disabled) await new Promise(r => setTimeout(r, 5)); })()"


def test_stop_ends_the_run_and_shows_what_was_done(agent_page, monkeypatch):
    page = agent_page  # noqa: F811
    asked, go_on = threading.Event(), threading.Event()

    def reply():
        asked.set()
        go_on.wait(10)
        return [call("read_file", path="calc.py")]

    start(page, monkeypatch, [call("propose_file_edit", **EDIT)], reply)
    assert asked.wait(10) and page.run(BUTTONS) == ["none", "", "Stop", False]
    page.run("stopEl.click()")
    assert page.run(BUTTONS) == ["none", "", "Stopping...", True]
    go_on.set()
    page.run(FINISH)
    assert page.run(BUTTONS) == IDLE and "Stopped by you before I was done." in page.chat and "Read calc.py" not in page.chat
    assert "Approve & Apply" in cards(page)[0]


def test_stop_can_be_tried_again_when_it_fails(agent_page, monkeypatch):
    page = agent_page  # noqa: F811
    go_on = threading.Event()
    start(page, monkeypatch, lambda: go_on.wait(10) and "Finished.")
    page.run("(network.fail = (url) => (url.endsWith('/stop') ? 500 : 0))")
    page.run("stopEl.click()")
    assert page.run(BUTTONS) == ["none", "", "Stop", False] and "Could not stop the agent" in page.chat
    page.run("(network.fail = null)")
    go_on.set()
    page.run(FINISH)
    assert page.run(BUTTONS) == IDLE and "Finished." in page.chat


# -- code in answers --------------------------------------------------------------------------------

CODE = """def greet(name):
    if name == "O'Brien" and 1 < 2:

        return f'Hi & **bye** `{name}`'"""
ESCAPED = CODE.replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;").replace("'", "&#39;")
BLOCK = f"<pre><code>{ESCAPED}</code></pre>"


def shown(page, text):  # noqa: F811
    return page.run(f"formatMessageText({json.dumps(text)})")


def test_code_with_quotes_is_escaped_once_and_keeps_its_lines(page):  # noqa: F811
    assert shown(page, f"It's here:\n\n```python\n{CODE}\n```\n- done") == f"<p>It&#39;s here:</p>{BLOCK}<ul><li>done</li></ul>"
    assert shown(page, f"```\r\n{CODE}\r\n```".replace("\n", "\r\n").replace("\r\r", "\r")) == BLOCK
    indented = "\n".join("   " + line if line else "" for line in f"```py\n{CODE}\n```".split("\n"))
    assert shown(page, f"1. First\n{indented}\n2. Then") == f"<ol><li>First</li></ol>{BLOCK}<ol><li>Then</li></ol>"
    assert shown(page, f"```python\n{CODE}\n```\nand\n```\n{CODE}\n```") == f"{BLOCK}<p>and</p>{BLOCK}"


def test_unusual_fences(page):  # noqa: F811
    assert shown(page, f"```python\n{CODE}") == BLOCK  # still being written
    assert shown(page, "```\n    x = 1\n```") == "<pre><code>    x = 1</code></pre>"
    assert shown(page, "````md\n```\nx\n```\n````") == "<pre><code>```\nx\n```</code></pre>"
    after = "<pre><code>x = &#39;y&#39;</code></pre><p>It&#39;s done</p>"
    for closing in ("\n``` It's done", "```\nIt's done", "\n```  \nIt's done", "\n````\nIt's done"):
        assert shown(page, f"```py\nx = 'y'{closing}") == after
    assert shown(page, "```py\nx = '```'\ny\n```") == "<pre><code>x = &#39;```&#39;\ny</code></pre>"
    assert shown(page, "Run: ```a 'b'``` now") == "<p>Run:</p><pre><code>a &#39;b&#39;</code></pre><p>now</p>"
    assert shown(page, "Like: ```python\nx = 'y'\n```\nend") == "<p>Like:</p><pre><code>x = &#39;y&#39;</code></pre><p>end</p>"
    assert shown(page, "Use `it's` and **\"this\"**") == "<p>Use <code>it&#39;s</code> and <strong>&quot;this&quot;</strong></p>"


def test_html_in_an_answer_is_text(page):  # noqa: F811
    bad = "<pre><code><img src=x onerror=alert(1)></code></pre>"
    assert "<img" not in shown(page, bad) and "<img" not in shown(page, f"```\n{bad}\n```") and "<img" not in shown(page, f"```{bad}\nx\n```")


# -- Full Autonomy ------------------------------------------------------------------------------------------

AUTONOMY = "[byId('autonomySection').style.display, autonomyToggleEl.checked, byId('autonomyBadge').style.display]"


def switch_autonomy(page, on):  # noqa: F811
    page.run(f"(autonomyToggleEl.checked = {json.dumps(on)}, autonomyToggleEl.fire('change'))")


def test_full_autonomy_is_switched_on_shown_and_used(agent_page, folder, monkeypatch):
    page = agent_page  # noqa: F811
    project = page.run("activeProjectId")
    assert page.run(AUTONOMY) == ["", False, "none"]
    switch_autonomy(page, True)
    assert page.run(AUTONOMY) == ["", True, ""] and api._local_store().get_autonomy(project, str(folder))
    ask(page, monkeypatch, [call("propose_file_edit", **EDIT)], "Fixed.")
    assert (folder / "calc.py").read_text() == BUGGY.replace("-", "+")
    (card,) = cards(page)
    assert "Applied automatically" in card and "Show the change" in card and "+    return a + b" in card and "Approve" not in card
    assert "Edit calc.py \u2014 edit applied" in page.chat and "Proposed an edit" not in page.chat
    click(page, "undo")
    assert "Undone" in cards(page)[0] and (folder / "calc.py").read_text() == BUGGY
    switch_autonomy(page, False)
    assert page.run(AUTONOMY) == ["", False, "none"]
    ask(page, monkeypatch, [call("propose_file_edit", **EDIT)], "Please approve.")
    assert "Approve & Apply" in cards(page)[1] and (folder / "calc.py").read_text() == BUGGY


def test_the_switch_shows_what_the_server_says(agent_page, folder):
    page = agent_page  # noqa: F811
    page.run("(network.fail = (url) => url.endsWith('/autonomy') ? 500 : null)")
    switch_autonomy(page, True)
    assert page.run(AUTONOMY) == ["", False, "none"] and "broken on purpose" in page.run("byId('autonomyStatus').textContent")
    page.run("(network.fail = null)")
    switch_autonomy(page, True)
    page.run("(sourcesOnlyEl.checked = true, sourcesOnlyEl.fire('change'))")
    assert page.run(AUTONOMY) == ["", True, "none"], "Sources only switches the agent off"
    page.run("(sourcesOnlyEl.checked = false, sourcesOnlyEl.fire('change'))")
    first = page.run("activeProjectId")
    page.run("createProject('Other')")
    assert page.run(AUTONOMY) == ["none", False, "none"]
    page.run(f"activateProject({json.dumps(first)})")
    assert page.run(AUTONOMY) == ["", True, ""]
    page.run("byId('detachFolderBtn').click()")
    assert page.run(AUTONOMY) == ["none", False, "none"]


def test_the_tools_for_c_and_java_are_shown_before_they_are_downloaded(agent_page, folder, tool):  # noqa: F811
    (folder / "list.c").write_text("int x;\n")
    (folder / "Cart.java").write_text("class Cart {}\n")
    agent_page.run("byId('showSandboxBtn').click()")
    shown = agent_page.run("byId('sandboxPackages').children.map(li => li.textContent)")
    assert shown[-2] == "C: gcc and make" and shown[-1].startswith("Java: OpenJDK 21 and JUnit") and tool.calls == []
