"""The page while the agent works, the menu of a project, and the Reviewer Model (see test_page_history.py)."""
import json
import threading

import pytest

from cortex_engine import api
from cortex_engine.core import local_commands as lc
from tests.test_local_agent import EDIT, call
from tests.test_local_github import folder as shop_folder  # noqa: F401
from tests.test_local_github import github  # noqa: F401
from tests.test_page_history import open_page, page, pytestmark, server  # noqa: F401
from tests.test_page_local_agent import BUTTONS, FINISH, IDLE, RUN, agent_page, ask, attach, cards, click, command_page, folder, local_only, start  # noqa: F401
from tests.test_sandbox import tool  # noqa: F401

STRIP = "[byId('liveTurn').style.display, byId('liveTurnText').textContent]"
OPEN = "[byId('toggleProjectPanelBtn').getAttribute('aria-expanded'), appEl.classList.contains('panel-open')]"


def until(page, condition):  # noqa: F811
    page.run(f"(async () => {{ const end = Date.now() + 10000; while (!({condition})) {{ if (Date.now() > end) throw new Error('waited too long for ' + {json.dumps(condition)}); await new Promise(r => setTimeout(r, 5)); }} }})()")


@pytest.fixture
def working(agent_page, monkeypatch):
    """The agent has read a file and is still at work. go_on lets it finish."""
    go_on = threading.Event()
    start(agent_page, monkeypatch, [call("read_file", path="calc.py")], lambda: go_on.wait(20) and "The answer.")
    until(agent_page, "chatEl.textContent.includes('Read calc.py')")
    agent_page.go_on, agent_page.project = go_on, agent_page.run("activeProjectId")
    yield agent_page
    go_on.set()


def finish(page):  # noqa: F811
    page.go_on.set()
    page.run(FINISH)


# -- closing the drawer, and looking elsewhere, while the agent works ------------------------------------------


@pytest.mark.parametrize("width", [1400, 390])
def test_closing_the_drawer_only_hides_it(working, width):
    page = working  # noqa: F811
    page.run(f"(window.innerWidth = {width}, setProjectPanel(true))")
    before = page.run("[conversationId, activeProjectId, agentRun.run_id, chatEl.children.length]")
    assert page.run(OPEN) == ["true", True]
    page.run("byId('closeProjectPanelBtn').click()")
    assert page.run(OPEN) == ["false", False] and page.run("[conversationId, activeProjectId, agentRun.run_id, chatEl.children.length]") == before
    assert page.run(BUTTONS)[0] == "none" and "Read calc.py" in page.chat and api._agent_runs, "the server still works on it too"
    finish(page)
    assert "The answer." in page.chat and page.run(BUTTONS) == IDLE and len(page.history) == 1


def test_stop_stays_in_reach_of_an_open_drawer(working):
    assert working.run("appEl.classList.contains('running')") is True
    finish(working)
    assert working.run("appEl.classList.contains('running')") is False


def test_another_project_does_not_lose_the_running_chat(working):
    """The real cause of 'Close cancels the run': opening the drawer through the sidebar emptied the chat."""
    page = working  # noqa: F811
    talk = page.run("conversationId")
    page.run("createProject('Other')")
    other = page.run("activeProjectId")
    assert "Read calc.py" not in page.chat and page.run(STRIP) == ["", 'Cortex is still working in the project "Calc".'] and page.run(BUTTONS)[1] == ""
    page.run(f"activateProject({json.dumps(page.project)})")
    assert "Fix it" in page.chat and "Read calc.py" in page.chat and page.run("conversationId") == talk and page.run(STRIP)[0] == "none"
    page.run(f"activateProject({json.dumps(other)})")
    finish(page)
    assert page.run("[activeProjectId, conversationId]") == [other, None], "nobody is moved to another chat"
    assert "The answer." not in page.chat and page.run(STRIP) == ["", 'Cortex has finished in the project "Calc".']
    page.run("byId('showLiveTurnBtn').click()")
    assert "The answer." in page.chat and page.run("[activeProjectId, conversationId]") == [page.project, talk] and page.run(STRIP)[0] == "none"


def test_the_running_chat_in_the_history_is_not_loaded_again(working):
    page = working  # noqa: F811
    page.run("refreshConversationList()")
    count = page.run("chatEl.children.length")
    page.run("loadConversation()")
    assert page.run("chatEl.children.length") == count and "restored" not in page.chat
    page.run("startNewChat(activeProjectId)")
    assert "Read calc.py" not in page.chat and "New chat started" in page.chat
    finish(page)
    assert "The answer." not in page.chat
    page.run("byId('showLiveTurnBtn').click()")
    assert page.chat.count("The answer.") == 1 and "Read calc.py" in page.chat


def test_the_next_message_goes_to_the_open_chat(working, monkeypatch):
    page = working  # noqa: F811
    talk = page.run("conversationId")
    page.run("startNewChat(activeProjectId)")
    finish(page)
    ask(page, monkeypatch, "Something new.")
    assert "Something new." in page.chat and "The answer." not in page.chat and page.run("conversationId") != talk and page.run(STRIP)[0] == "none"
    assert len(api.storage.get_messages(talk)) == 2


def test_an_error_out_of_sight_is_kept_for_later(agent_page, monkeypatch):
    page, go_on = agent_page, threading.Event()  # noqa: F811

    def breaks():
        go_on.wait(20)
        raise RuntimeError("broken")

    start(page, monkeypatch, breaks)
    page.run("newChatEl.click()")
    go_on.set()
    page.run(FINISH)
    assert "server issue" not in page.chat
    page.run("byId('showLiveTurnBtn').click()")
    assert "Fix it" in page.chat and "Temporary server issue" in page.chat


def test_logging_out_forgets_the_running_chat(working):
    page = working  # noqa: F811
    page.run("newChatEl.click()")
    page.run("logoutBtnEl.click()")
    assert page.run(STRIP)[0] == "none"
    finish(page)
    assert page.run(STRIP)[0] == "none" and "The answer." not in page.chat and "Read calc.py" not in page.chat


# -- steps as they happen -----------------------------------------------------------------------------------------


def test_output_and_changes_show_while_the_agent_works(command_page, monkeypatch):
    page, go_on = command_page, threading.Event()  # noqa: F811
    ask(page, monkeypatch, [RUN], "Shall I?", "Fine.")
    click(page, "always")

    def slow(self, command, proposed=None):
        self.on_output("test_one PASSED\u202e")
        go_on.wait(20)
        return {"exit_code": 0, "output": "2 passed\n", "seconds": 1, "notes": [], "timed_out": False, "cut": False}

    monkeypatch.setattr(lc.CommandRunner, "run", slow)
    start(page, monkeypatch, [call("propose_file_edit", **EDIT)], [RUN], "Done.")
    until(page, "chatEl.textContent.includes('test_one PASSED')")
    last = "chatEl.children[chatEl.children.length - 1]"
    text = page.run(f"{last}.textContent")
    assert "Running pytest -q..." in text and "Proposed an edit to calc.py" in text and "+    return a + b" in text and "⟨U+202E⟩" in text
    assert page.run(f"{last}.querySelector('.agent-steps').open") is True and "2 passed" not in text
    go_on.set()
    page.run(FINISH)
    text = page.run(f"{last}.textContent")
    assert "Agent steps (2)" in text and "Running pytest" not in text and "test_one" not in text and "2 passed" in text and "Approve & Apply" in text


def test_a_step_folds_the_one_before(agent_page):
    page = agent_page  # noqa: F811
    page.run("""(globalThis.live = showLiveSteps(createBotBubble("")), live.progress({begins: "review_pr_diff", target: ""}), live.progress({note: "Reading part 1 of 2 with gemma"}))""")
    assert "Independent review of the pull request..." in page.chat and "Reading part 1 of 2 with gemma" in page.chat
    page.run("""(live.progress({detail: "calc.py:1: <img src=x>", kind: "text"}), live.step({tool: "review_pr_diff", target: "", ok: true, summary: "#1 clean"}))""")
    page.run("""(live.progress({begins: "propose_file_edit", target: "a.py"}), live.progress({detail: "@@ -1 +1 @@\\n-a\\n+b\\n", kind: "diff"}), live.step({tool: "propose_file_edit", target: "a.py", ok: true, summary: "x"}))""")
    assert page.run("chatEl.querySelectorAll('.step-view').map(v => v.open)") == [False, True] and "Reading part" not in page.chat
    assert page.run("[chatEl.querySelector('.added').textContent, chatEl.querySelector('.command-output').html]") == ["+b", "calc.py:1: <img src=x>"]
    page.run("(live.progress({begins: 'read_file', target: 'x'}), live.end())")
    assert "Reading x" not in page.chat and "Agent steps (2)" in page.chat


def test_scrolling_up_to_read_is_respected(page):  # noqa: F811
    at = "(Object.assign(chatEl, {scrollHeight: 1000, clientHeight: 400, scrollTop: %d}), followEnd({kept: %s}, () => {}), chatEl.scrollTop)"
    assert [page.run(at % (top, kept)) for top, kept in ((590, "null"), (100, "null"), (590, "[]"))] == [1000, 100, 590]


# -- the menu of a project ------------------------------------------------------------------------------------------

MENU = "workspaceListEl.querySelector('.workspace-menu-btn')"
NAMES = "workspaceListEl.querySelectorAll('.workspace-item-btn').map(b => b.textContent.trim())"


def menu(page, choice):  # noqa: F811
    page.run(f"{MENU}.click()")
    page.run(f"workspaceListEl.querySelector('.{choice}').click()")


def test_renaming_in_the_sidebar(agent_page):
    page = agent_page  # noqa: F811
    menu(page, "rename")
    assert page.run("projectMenu.input.value") == "Calc"
    page.run("(projectMenu.input.value = '  ', workspaceListEl.querySelector('.workspace-rename').fire('submit'))")
    assert "Type a name first" in page.run("workspaceListEl.textContent")
    page.run("(projectMenu.input.value = 'Half ty')")
    page.run("loadProjectDetail(activeProjectId)")
    assert page.run("workspaceListEl.querySelector('.workspace-input').value") == "Half ty", "an answer that arrives meanwhile doesn't take it away"
    page.run("(projectMenu.input.value = 'Shop <b>1</b>', workspaceListEl.querySelector('.workspace-rename').fire('submit'))")
    assert api.storage.get_workspace(page.run("activeProjectId"))["name"] == "Shop <b>1</b>"
    assert "&lt;b&gt;1" in page.run("workspaceListEl.querySelector('.workspace-item-btn').html") and "Shop <b>1</b>" in page.run("headerWorkspaceBadgeEl.html")
    assert page.run("[activeWorkspaceNameEl.html, projectMenu.id]") == ["Shop <b>1</b>", None]


def test_escape_leaves_the_name_and_the_menu(agent_page):
    page = agent_page  # noqa: F811
    menu(page, "rename")
    page.run("document.listeners.keydown.forEach(f => f({ key: 'Escape', preventDefault() {} }))")
    assert page.run("projectMenu.id") is None and "Calc" in page.run(NAMES)[0]
    page.run(f"{MENU}.click()")
    assert page.run(f"{MENU}.getAttribute('aria-expanded')") == "true"
    page.run("document.fire('click')")
    assert page.run(f"{MENU}.getAttribute('aria-expanded')") == "false"


def test_deleting_asks_first(agent_page, folder):
    page = agent_page  # noqa: F811
    project = page.run("activeProjectId")
    page.run("(globalThis.asked = [], globalThis.confirm = (text) => (asked.push(text), false))")
    menu(page, "danger")
    (asked,) = page.run("asked")
    assert 'Delete the project "Calc"' in asked and "cannot be undone" in asked and "folder on this computer stays" in asked and api.storage.get_workspace(project)
    page.run("(globalThis.confirm = () => true)")
    menu(page, "danger")
    assert api.storage.get_workspace(project) is None and "No projects yet" in page.run("workspaceListEl.innerHTML") and 'The project "Calc" was deleted.' in page.chat
    assert page.run("[activeProjectId, conversationId]") == [None, None] and (folder / "calc.py").exists()


def test_a_working_project_can_not_be_deleted(working):
    page = working  # noqa: F811
    menu(page, "danger")
    assert api.storage.get_workspace(page.project) and "Cortex is working in this project" in page.chat and "Calc" in page.run(NAMES)[0]
    finish(page)
    assert "The answer." in page.chat


def test_people_are_only_on_the_hosted_page(page, monkeypatch):  # noqa: F811
    assert page.run("byId('peopleSection').style.display") == "none"
    page.run("refreshAuthRuntime()")
    assert page.run("byId('peopleSection').style.display") == "none"
    page.run("(async () => { const real = fetch; globalThis.fetch = async () => new Response(JSON.stringify({ local_only: false })); await refreshAuthRuntime(); fetch = real; })()")
    assert page.run("byId('peopleSection').style.display") == ""


# -- the Reviewer Model --------------------------------------------------------------------------------------------------

OPTIONS = "reviewerSelectEl.children.map(o => o.textContent)"
SAID = "byId('reviewerText').textContent"


def test_choosing_the_reviewer(page, shop_folder, monkeypatch):  # noqa: F811
    models = [api.DEFAULT_MODEL, "gemma:27b"]
    monkeypatch.setattr(api.llm, "list_models", lambda: list(models))
    page.run("loadModels()")
    page.run("createProject('Shop')")
    attach(page, shop_folder)
    project = page.run("activeProjectId")
    assert page.run(OPTIONS) == ["Same as the coding model", *models] and page.run("reviewerSelectEl.value") == "" and "Choose another one" in page.run(SAID)
    page.run("(reviewerSelectEl.value = 'gemma:27b', reviewerSelectEl.fire('change'))")
    assert api._local_store().get_reviewer(project) == "gemma:27b" and page.run(SAID).startswith("gemma:27b reads every pull request")
    models.pop()
    page.run("loadModels()")
    assert page.run(OPTIONS)[-1] == "gemma:27b (not installed)" and "the coding model reviews" in page.run(SAID)
    page.run("(reviewerSelectEl.value = '', reviewerSelectEl.fire('change'))")
    assert api._local_store().get_reviewer(project) is None and "Only one model is installed" in page.run(SAID)


def test_a_choice_that_was_not_saved_is_not_shown(page, shop_folder, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api.llm, "list_models", lambda: [api.DEFAULT_MODEL, "gemma:27b"])
    page.run("loadModels()")
    page.run("createProject('Shop')")
    attach(page, shop_folder)
    page.run("(network.fail = (url) => url.endsWith('/reviewer') ? 500 : null)")
    page.run("(reviewerSelectEl.value = 'gemma:27b', reviewerSelectEl.fire('change'))")
    assert page.run("[reviewerSelectEl.value, reviewerStatusEl.textContent]") == ["", "broken on purpose"]


# -- Execution mode and the workers ----------------------------------------------------------------------------------------


def test_choosing_the_execution_mode(page, shop_folder):  # noqa: F811
    page.run("createProject('Shop')")
    assert page.run("byId('executionSection').style.display") == "none", "it is only for a folder"
    attach(page, shop_folder)
    project = page.run("activeProjectId")
    assert page.run("[byId('executionSection').style.display, executionSelectEl.value]") == ["", "single"]
    page.run("(executionSelectEl.value = 'workers', executionSelectEl.fire('change'))")
    assert api._local_store().get_execution(project) == "workers" and "fresh context" in page.run("byId('executionText').textContent")
    page.run("(network.fail = (url) => url.endsWith('/execution') ? 500 : null)")
    page.run("(executionSelectEl.value = 'auto', executionSelectEl.fire('change'))")
    assert page.run("[executionSelectEl.value, byId('executionStatus').textContent]") == ["workers", "broken on purpose"]


def test_the_active_worker_is_shown(agent_page):
    page = agent_page  # noqa: F811
    page.run("(globalThis.live = showLiveSteps(createBotBubble('')), live.progress({begins: 'pre_audit', target: ''}))")
    assert "Pre-Audit: looking at the size of the task..." in page.chat
    page.run("(live.step({tool: 'worker', target: 'Planner', ok: true, summary: 'reads'}), live.progress({begins: 'worker', target: 'Planner'}))")
    assert "Planner — reads" in page.chat and "Working as Planner..." in page.chat and "Pre-Audit" not in page.chat
    page.run("(live.step({tool: 'read_file', target: 'a.py', ok: true, summary: '1 line'}), live.end())")
    assert "Agent steps (1)" in page.chat and "Working as" not in page.chat and page.run("chatEl.querySelectorAll('.stage').length") == 1
    steps = [{"tool": "worker", "target": "Coder", "ok": True, "summary": "s"}, {"tool": "save_brief", "target": "", "ok": True, "summary": "1 files"}]
    assert "Agent steps (1) Coder — s Handed over the brief" in page.run(f"renderAgentSteps({json.dumps(steps)}).textContent"), "also after a reload"


# -- the new cards ---------------------------------------------------------------------------------------------------------


def card(page, kind, status="pending", **details):  # noqa: F811
    action = {"id": 1, "workspace_id": "w", "conversation_id": "c", "kind": kind, "status": status, "reason": "Because", "auto": False, "details": {"repo": "trent/shop", "public": True, "account": "trent", **details}}
    return page.run(f"renderGitCard({json.dumps(action)}).textContent")


def test_the_cards_for_a_switch_and_a_closing(page):  # noqa: F811
    text = card(page, "checkout", branch="feat/x\u202e", here=False, **{"from": "main"})
    for part in ("Switch to this branch?", "feat/x⟨U+202E⟩", "From main.", "It comes from trent/shop on GitHub", "Switch branch", "Reject"):
        assert part in text, part
    close = {"number": 12, "title": "Fix", "branch": "feat/x", "base": "main", "url": "u"}
    text = card(page, "close", delete_branch=True, **close)
    for part in ("Close this pull request?", "Pull request #12: Fix", "without merging it", "deletes the branch feat/x on GitHub", "Close and delete the branch"):
        assert part in text, part
    text = card(page, "close", delete_branch=False, **close)
    assert "The branch feat/x stays" in text and "Close pull request" in text and "deletes" not in text
