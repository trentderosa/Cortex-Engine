"""The sidebar, tested by running the page's own script against a running server (see page_harness.js)."""
import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
import uvicorn

from cortex_engine import api
from cortex_engine.core.llm_wrapper import LLMAuthError
from cortex_engine.core.storage import ChatStorage
from tests.conftest import DEFAULT_TEST_PASSWORD, unique_email

# In CI a missing Node.js must fail and not quietly skip these.
pytestmark = pytest.mark.skipif(not shutil.which("node") and not os.environ.get("CI"), reason="Node.js is not installed")

EMPTY = "No saved conversations yet."


class Page:
    def __init__(self, url):
        self.process = subprocess.Popen(
            ["node", str(Path(__file__).with_name("page_harness.js")), url],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
        )
        self.settle()

    def run(self, code):
        self.process.stdin.write(json.dumps(code) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        assert line, "the page script stopped"
        reply = json.loads(line)
        assert "error" not in reply, reply["error"]
        return reply["value"]

    def settle(self):
        """Wait until the page has finished what it does when it opens."""
        self.run("(async () => { while (!chatEl.children.length) await new Promise(r => setTimeout(r, 5)); })()")

    def sign_in(self, email):
        self.run(f"(authEmailEl.value = {json.dumps(email)}, authPasswordEl.value = {json.dumps(DEFAULT_TEST_PASSWORD)}, loginOnly())")

    def send(self, message="Tell me a story"):
        self.run(f"(promptEl.value = {json.dumps(message)}, formEl.fire('submit'))")

    @property
    def history(self):
        return [" ".join(text.split()) for text in self.run("historyListEl.children.map(li => li.textContent)")]

    @property
    def project_chats(self):
        """What the open projects list under them."""
        return [" ".join(text.split()) for text in self.run("workspaceListEl.querySelectorAll('.project-chats').flatMap(ul => ul.children.map(li => li.textContent))")]

    @property
    def status(self):
        return self.run("authStatusEl.textContent")

    @property
    def chat(self):
        return self.run("chatEl.textContent")

    def close(self):
        self.process.kill()
        self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()


@pytest.fixture
def local_only():
    return False  # the prompt counter is hosted-only


@pytest.fixture
def server(tmp_path, monkeypatch, local_only):
    monkeypatch.setattr(api, "storage", ChatStorage(tmp_path / "page.db"))
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=local_only))
    monkeypatch.setattr(api.llm, "list_models", lambda: [api.DEFAULT_MODEL])
    monkeypatch.setattr(api.llm, "chat_stream", lambda messages, model=None, **_: iter(["It is ", "sunny."]))
    monkeypatch.setattr(api.llm, "chat", lambda messages, model=None, **_: "Weather chat")
    running = uvicorn.Server(uvicorn.Config(api.app, port=0, log_config=None, lifespan="off"))
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not running.started and time.monotonic() < deadline:
        time.sleep(0.01)
    port = running.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    running.should_exit = True
    running.force_exit = True
    thread.join(10)


@pytest.fixture
def open_page(server):
    pages = []

    def new():
        pages.append(Page(server))
        return pages[-1]

    yield new
    for page in pages:
        page.close()


@pytest.fixture
def page(open_page):
    """A page signed in to a new account."""
    email = unique_email()
    api.storage.create_user(email, DEFAULT_TEST_PASSWORD)
    page = open_page()
    page.sign_in(email)
    page.email = email
    assert page.email in page.status, page.chat
    return page


def end_sessions():
    with api.storage._connect() as conn:
        conn.execute("DELETE FROM user_sessions")


def test_a_new_chat_and_the_prompt_counter_show_at_once(page):
    assert page.history == [EMPTY]
    assert "used: 0" in page.status
    page.send()
    (item,) = page.history
    assert item.startswith("Weather chat")
    assert "used: 1" in page.status
    page.send("And tomorrow?")
    assert len(page.history) == 1
    assert "used: 2" in page.status


def test_an_ended_session_signs_the_page_out_and_keeps_the_message(page):
    """The original bug: the page went on looking signed in and said there were no saved conversations."""
    page.send()
    end_sessions()
    page.send("Do not lose me")
    assert "Your session has ended" in page.chat
    assert "Not logged in" in page.status
    assert page.run("promptEl.value") == "Do not lose me"
    assert EMPTY not in page.history
    assert len(api.storage.list_conversations()) == 1  # no chat without an owner was made
    page.sign_in(page.email)
    assert page.history[0].startswith("Weather chat")


def test_an_ended_session_is_noticed_when_the_history_reloads(page):
    end_sessions()
    page.run("refreshConversationList()")
    assert "Not logged in" in page.status
    assert page.history == ["Sign in to keep your chat history."]


@pytest.mark.parametrize(
    "first",
    ["loadConversation()", "historyListEl.querySelector('.history-item-btn').click()", "loadProjects()", "refreshNotes()", "deleteConversation(conversationId)"],
)
def test_any_request_can_be_the_one_that_finds_the_session_ended(page, first):
    page.send()
    end_sessions()
    page.run(first)
    assert "Not logged in" in page.status
    assert "Your session has ended" in page.chat
    assert page.history == ["Sign in to keep your chat history."]


def test_signing_out_in_another_tab_is_noticed_before_a_chat_is_saved(page):
    page.run("cookies.clear()")
    page.send("Do not lose me")
    assert "Not logged in" in page.status
    assert page.run("promptEl.value") == "Do not lose me"
    assert api.storage.list_conversations() == []


def test_a_message_with_a_file_is_kept_when_the_session_has_ended(page):
    end_sessions()
    page.run("void (pendingFiles = [new File(['text'], 'a.txt', { type: 'text/plain' })])")
    page.send("Read this")
    assert page.run("promptEl.value") == "Read this"
    assert page.run("pendingFiles.length") == 1


def test_a_failed_history_request_is_shown_and_can_be_retried(page):
    page.send()
    page.run("network.fail = (url) => url.startsWith('/conversations?') ? 500 : null")
    page.run("refreshConversationList()"), page.run("refreshConversationList()")
    note, item = page.history  # one note, and the chats already listed stay
    assert note.startswith("Could not load your conversations.") and item.startswith("Weather chat")
    page.run("network.fail = null")
    page.run("historyListEl.querySelector('.bubble-retry-btn').click()")
    assert len(page.history) == 1 and page.history[0].startswith("Weather chat")


def test_a_server_problem_does_not_sign_the_page_out(page):
    page.run("network.fail = (url) => url === '/auth/me' ? 500 : null")
    page.send()
    assert page.email in page.status
    assert page.history[0].startswith("Weather chat")


def test_a_failed_answer_still_updates_the_counter(page, monkeypatch):
    def broken(*_, **__):
        raise RuntimeError
        yield

    monkeypatch.setattr(api.llm, "chat_stream", broken)
    page.send()
    assert "used: 1" in page.status


def test_a_slow_older_answer_does_not_replace_a_newer_one(page):
    page.send()
    page.run("network.delay = (url) => url.startsWith('/conversations?') ? 150 : 0")
    page.run("void (globalThis.old = refreshConversationList())")
    page.run("network.delay = null")
    page.run("conversationId && deleteConversation(conversationId)")
    assert page.history == [EMPTY]
    page.run("globalThis.old")
    assert page.history == [EMPTY]


def test_the_sidebar_follows_the_open_chat_and_not_an_old_project(page):
    """A project used earlier came back at sign-in while a general chat was open, so its replies never showed."""
    page.send()
    page.run("createProject('Launch')")
    assert page.project_chats == ["No chats yet."]
    page.run("logoutBtnEl.click()")
    user = api.storage.get_user_by_email(page.email)["id"]
    page.run(f"localStorage.setItem(PROJECT_KEY, {json.dumps(api.storage.list_user_workspaces(user)[0]['id'])})")
    page.sign_in(page.email)
    assert page.history[0].startswith("Weather chat")
    page.send("And tomorrow?")
    assert page.history[0].startswith("Weather chat")
    assert page.run("activeProjectId") is None


def test_a_reply_moves_the_sidebar_to_its_own_project(page):
    page.run("createProject('Launch')")
    project = page.run("activeProjectId")
    page.run("leaveProject()")
    page.send()
    page.run(f"activateProject({json.dumps(project)}, {{ keepConversation: true }})")
    assert page.project_chats == ["No chats yet."]
    page.send("And tomorrow?")
    assert page.history[0].startswith("Weather chat")


def test_project_chats_show_in_the_project_at_once(page):
    page.run("createProject('Launch')")
    page.send()
    assert page.project_chats[0].startswith("Weather chat") and page.history == [EMPTY]


def test_project_memory_is_listed_and_can_be_forgotten(page):
    memory = "document.getElementById('workspaceMemoryList')"
    page.run("createProject('Launch')")
    page.send("We decided to launch <b>Zephyr</b> on May 1.")
    assert "Zephyr" in page.run(f"{memory}.textContent") and "Zephyr" in page.run("activeWorkspaceSummaryEl.textContent")
    project = page.run("activeProjectId")
    (decision,) = [m for m in api.storage.list_workspace_memory_items(project) if m["memory_type"] == "decision"]
    page.run(f"forgetProjectMemory(activeProjectId, {decision['id']})")
    assert api.storage.list_workspace_memory_items(project) == []
    assert "Zephyr" not in page.run(f"{memory}.textContent") + page.run("activeWorkspaceSummaryEl.textContent")


def test_a_saved_choice_of_a_retired_model_falls_back_to_the_default(page):
    page.run("localStorage.setItem(MODEL_KEY, 'gpt-4o')")
    page.run("loadModels()")
    assert page.run("modelSelectEl.value") == api.DEFAULT_MODEL
    page.send()
    assert page.history[0].startswith("Weather chat")


def test_a_guest_is_told_to_sign_in(open_page):
    page = open_page()
    page.send()
    assert page.history == ["Sign in to keep your chat history."]


def test_opening_the_page_again_restores_the_project_of_the_open_chat(page):
    page.run("createProject('Launch')")
    project = page.run("activeProjectId")
    page.send()
    page.run("(projects = [], activeProjectId = null, openChatProjectId = undefined, localStorage.removeItem(PROJECT_KEY))")
    page.run("(async () => { await loadConversation(); await loadProjects(); await refreshConversationList(); })()")
    assert page.run("activeProjectId") == project
    assert page.project_chats[0].startswith("Weather chat")


def test_a_rejected_provider_key_is_not_an_ended_session(page, monkeypatch):
    def rejected(**_):
        raise LLMAuthError()

    monkeypatch.setattr(api.llm, "generate_image", rejected)
    page.send("/image a cat")
    assert "Invalid API key" in page.chat
    assert "session has ended" not in page.chat
    assert page.email in page.status


def sources_only_sent(page):
    """What the page sent with its last question."""
    return page.run("JSON.parse(lastChat).sources_only")


@pytest.fixture
def project_page(page):
    page.run("(realFetch = apiFetch, apiFetch = (url, o) => { if (url === '/chat/stream') lastChat = o.body; return realFetch(url, o); })")
    page.run("createProject('Launch')")
    return page


def test_the_sources_only_switch_is_sent_shown_and_remembered(project_page):
    page = project_page
    page.send()
    assert sources_only_sent(page) is False and "Sources only" not in page.chat
    page.run("(sourcesOnlyEl.checked = true, sourcesOnlyEl.fire('change'))")
    page.send()
    assert sources_only_sent(page) is True and "Sources only · no file cited" in page.chat
    assert page.run("[byId('sourcesOnlyLabel').textContent, webSearchEl.disabled, localStorage.getItem(SOURCES_ONLY_KEY)]") == ["Sources only: on", True, "1"]
    page.run("loadConversation()")
    assert page.chat.count("Sources only · no file cited") == 1  # the first answer was not
    page.run("leaveProject()")
    assert page.run("sourcesOnlyActive()") is True  # it is the user's own, so it stays until switched off
    page.run("(sourcesOnlyEl.checked = false, sourcesOnlyEl.fire('change'))")
    assert page.run("[sourcesOnlyActive(), byId('sourcesOnlyLabel').textContent]") == [False, "Sources only"]


def test_the_project_setting_locks_the_switch_only_in_that_project(project_page):
    page = project_page
    project = page.run("activeProjectId")
    page.run("(projectSourcesOnlyEl.checked = true, projectSourcesOnlyEl.fire('change'))")
    assert api.storage.get_workspace(project)["sources_only"] is True
    assert page.run("[sourcesOnlyEl.checked, sourcesOnlyEl.disabled, byId('sourcesOnlyLabel').textContent]") == [True, True, "Sources only: on for this project"]
    page.run("leaveProject()")
    assert page.run("[sourcesOnlyEl.checked, sourcesOnlyEl.disabled]") == [False, False]


def test_a_setting_that_was_not_saved_is_not_shown_as_on(project_page):
    page = project_page
    page.run("(network.fail = (url) => url.startsWith('/workspaces/') ? 500 : 0)")
    page.run("(projectSourcesOnlyEl.checked = true, projectSourcesOnlyEl.fire('change'))")
    assert page.run("[projectSourcesOnlyEl.checked, sourcesOnlyActive()]") == [False, False]
    assert "Could not save the project settings" in page.chat


def test_instructions_are_saved_cleared_and_not_lost_while_typing(project_page):
    page = project_page
    project = page.run("activeProjectId")
    page.run("(projectInstructionsEl.value = 'Be brief', byId('saveInstructionsBtn').click())")
    assert api.storage.get_workspace(project)["instructions"] == "Be brief"
    assert page.run("[projectInstructionsStatusEl.textContent, byId('projectInstructionsTitle').textContent]") == ["Saved.", "Custom instructions (on)"]
    page.run("(projectInstructionsEl.value = 'Be brief and')")
    page.send()  # reloads the project
    assert page.run("projectInstructionsEl.value") == "Be brief and"
    page.run("createProject('Other')")
    assert page.run("projectInstructionsEl.value") == ""
    page.run(f"activateProject({json.dumps(project)})")
    assert page.run("projectInstructionsEl.value") == "Be brief"
    page.run("byId('clearInstructionsBtn').click()")
    assert api.storage.get_workspace(project)["instructions"] == ""


def test_a_member_sees_the_settings_but_cannot_change_them(project_page, open_page):
    project = project_page.run("activeProjectId")
    project_page.run("(projectInstructionsEl.value = 'Be brief', byId('saveInstructionsBtn').click())")
    email = unique_email()
    api.storage.add_workspace_member(project, api.storage.create_user(email, DEFAULT_TEST_PASSWORD)["id"])
    member = open_page()
    member.sign_in(email)
    member.run(f"activateProject({json.dumps(project)})")
    state = "[projectInstructionsEl.value, projectInstructionsEl.readOnly, projectSourcesOnlyEl.disabled, byId('projectInstructionsActions').style.display]"
    assert member.run(state) == ["Be brief", True, True, "none"]


def test_one_projects_instructions_are_never_saved_to_another(project_page):
    page = project_page
    first = page.run("activeProjectId")
    page.run("(projectInstructionsEl.value = 'Only for Launch', byId('saveInstructionsBtn').click())")
    page.run("createProject('Other')")
    second = page.run("activeProjectId")
    page.run(f"activateProject({json.dumps(first)})")
    page.run("(network.fail = (url) => url.startsWith('/workspaces/') ? 500 : 0)")  # the details of the next project never arrive
    page.run(f"activateProject({json.dumps(second)})")
    assert page.run("projectInstructionsEl.value") == ""
    page.run("(network.fail = null, byId('saveInstructionsBtn').click())")
    assert [api.storage.get_workspace(p)["instructions"] for p in (first, second)] == ["Only for Launch", ""]


def test_a_failed_clear_shows_what_is_still_active_and_a_failed_save_keeps_the_text(project_page):
    page = project_page
    page.run("(projectInstructionsEl.value = 'Be brief', byId('saveInstructionsBtn').click())")
    page.run("(network.fail = (url) => url.startsWith('/workspaces/') ? 500 : 0)")
    page.run("byId('clearInstructionsBtn').click()")
    assert page.run("[projectInstructionsEl.value, projectInstructionsStatusEl.textContent]") == ["Be brief", "Not saved."]
    page.run("(projectInstructionsEl.value = 'Be long', byId('saveInstructionsBtn').click())")
    assert page.run("projectInstructionsEl.value") == "Be long"


def test_logging_out_removes_the_instructions_from_the_page(project_page):
    project_page.run("(projectInstructionsEl.value = 'A private draft')")
    project_page.run("logoutBtnEl.click()")
    assert project_page.run("[projectInstructionsEl.value, shownInstructions.projectId]") == ["", None]
