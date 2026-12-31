"""The tree of projects in the sidebar, on both pages, and the two modes of Local Cortex (see test_page_history.py)."""
import json

import pytest

from cortex_engine import api
from tests.test_page_history import EMPTY, open_page, page, pytestmark, server  # noqa: F401
from tests.test_page_local_agent import agent_page, folder, local_only  # noqa: F401

ROWS = "workspaceListEl.querySelectorAll('.workspace-item-btn')"
NAMES = ROWS + ".map(b => [b.textContent.trim(), b.getAttribute('aria-expanded')])"
MORE = "workspaceListEl.querySelectorAll('.link-btn')"
CODE = "['localFolderSection', 'codeHint', 'modeSwitch', 'headerTitle'].map(id => byId(id).style.display)"


@pytest.fixture
def hosted(page):  # noqa: F811
    """The same page as cortex-engine.com serves it."""
    page.run("(async () => { const real = fetch; globalThis.fetch = async () => new Response(JSON.stringify({ local_only: false })); await refreshAuthRuntime(); fetch = real; renderProjectsList(); })()")
    return page


@pytest.fixture(params=["local", "hosted"])
def either(request, page):  # noqa: F811
    return request.getfixturevalue("hosted") if request.param == "hosted" else page


def user_id(page):  # noqa: F811
    return api.storage.get_user_by_email(page.email)["id"]


def fill(page, count, project=None):  # noqa: F811
    for n in range(count):
        chat = api.storage.create_conversation(user_id=user_id(page), workspace_id=project)
        api.storage.add_message(chat, "user", f"Question {n}")


def test_general_chats_stay_in_sight(either):
    page = either  # noqa: F811
    page.send()
    page.run("createProject('Launch')")
    assert len(page.history) == 1 and page.history != [EMPTY] and page.project_chats == ["No chats yet."]
    page.send()
    assert len(page.history) == 1 and len(page.project_chats) == 1
    page.run("historyListEl.querySelector('.history-item-btn').click()")
    assert page.run("activeProjectId") is None and len(page.project_chats) == 1, "the project stays open in the tree"
    page.run("workspaceListEl.querySelector('.history-item-btn').click()")
    assert page.run("projects.find(p => p.id === activeProjectId).name") == "Launch" and len(page.history) == 1


def listed(page):  # noqa: F811
    return page.run("workspaceListEl.querySelectorAll('.history-item').length")


def test_five_chats_and_then_more(either):
    page = either  # noqa: F811
    page.run("createProject('Launch')")
    project = page.run("activeProjectId")
    fill(page, 5, project)
    page.run("refreshConversationList()")
    assert listed(page) == 5 and page.run(MORE + ".length") == 0
    fill(page, 2, project)
    page.run("refreshConversationList()")
    assert listed(page) == 5 and page.run(MORE + "[0].textContent") == "Show more"
    page.run(MORE + "[0].click()")
    assert listed(page) == 7 and page.run(MORE + "[0].textContent") == "Show less"
    page.run(MORE + "[0].click()")
    assert listed(page) == 5 and page.history == [EMPTY]


def test_opening_and_closing_a_project_is_remembered_and_leaves_the_chat_alone(either):
    page = either  # noqa: F811
    page.run("createProject('One')")
    page.run("createProject('Two')")
    page.send()
    chat = page.run("conversationId")
    assert page.run(NAMES) == [["Two", "true"], ["One", "true"]]
    page.run(ROWS + "[0].click()")
    assert page.run(NAMES) == [["Two", "false"], ["One", "true"]] and page.project_chats == ["No chats yet."]
    page.send("And then?")
    page.run("loadProjects()")
    assert dict(page.run(NAMES)) == {"Two": "false", "One": "true"}, "an answer doesn't open it again"
    assert page.run("conversationId") == chat and len(json.loads(page.run("localStorage.getItem(OPEN_PROJECTS_KEY)"))) == 1
    page.run(ROWS + ".find(b => b.textContent.includes('Two')).click()")
    assert len(page.project_chats) == 2


def test_new_chat_in_a_project_and_a_general_one(either):
    page = either  # noqa: F811
    page.run("createProject('One')")
    one = page.run("activeProjectId")
    page.run("createProject('Two')")
    page.send()
    page.run("workspaceListEl.querySelectorAll('.workspace-new-btn')[1].click()")
    assert page.run("[activeProjectId, conversationId]") == [one, None] and 'New chat started in project "One".' in page.chat
    page.send()
    assert api.storage.get_conversation_record(page.run("conversationId"))["workspace_id"] == one
    page.run("newChatEl.click()")
    assert page.run("[activeProjectId, conversationId]") == [None, None]
    page.send()
    assert api.storage.get_conversation_record(page.run("conversationId"))["workspace_id"] is None and len(page.history) == 1


def test_the_menu_of_an_owner_and_of_a_member(hosted):
    page = hosted  # noqa: F811
    page.run("createProject('Launch')")
    project = page.run("activeProjectId")
    page.run("leaveProject()")
    items = "workspaceListEl.querySelector('.workspace-menu').children.map(b => b.textContent)"
    page.run("workspaceListEl.querySelector('.workspace-menu-btn').click()")
    assert page.run(items) == ["Project settings", "Rename", "Delete..."]
    page.run("workspaceListEl.querySelector('.settings').click()")
    assert page.run("[activeProjectId, appEl.classList.contains('panel-open'), projectMenu.id]") == [project, True, None]
    page.run("(globalThis.asked = [], globalThis.confirm = (text) => (asked.push(text), true))")
    page.run("deleteProject(projects[0])")
    assert "people you invited" in page.run("asked")[0] and api.storage.get_workspace(project) is None and "No projects yet" in page.run("workspaceListEl.innerHTML")
    page.run("(projects = [{ id: 'x', name: 'X', role: 'member' }], projectMenu = { id: 'x' }, renderProjectsList())")
    assert page.run(items) == ["Project settings"]


def test_names_are_only_text(either):
    page = either  # noqa: F811
    page.run("createProject('<img src=x>')")
    assert "&lt;img" in page.run(ROWS + "[0].html") and "<img" not in page.run(ROWS + "[0].html")


def test_chats_that_do_not_load_can_be_tried_again(either):
    page = either  # noqa: F811
    page.run("createProject('Launch')")
    page.send()
    page.run("network.fail = (url) => url.includes('workspace_id=') ? 500 : null")
    page.run("refreshConversationList()")
    assert len(page.project_chats) >= 2 and "Could not load the chats." in page.project_chats and page.history == [EMPTY]
    page.run("network.fail = null")
    page.run(MORE + "[0].click()")
    assert len(page.project_chats) == 1


def test_a_slow_older_answer_does_not_bring_a_deleted_chat_back(page):  # noqa: F811
    page.run("createProject('Launch')")
    page.send()
    page.run("network.delay = (url) => url.includes('workspace_id=') ? 150 : 0")
    page.run("void (globalThis.old = refreshConversationList())")
    page.run("network.delay = null")
    page.run("(globalThis.confirm = () => true, deleteConversation(conversationId))")
    page.run("globalThis.old")
    assert page.project_chats == ["No chats yet."]


@pytest.mark.parametrize("trouble", ["500", "404", "'offline'"])
def test_a_chat_that_does_not_open_leaves_the_next_message_where_it_was(either, trouble):
    """Otherwise the text would go to a chat, and perhaps a project with other people in it, that is not on the screen."""
    page = either  # noqa: F811
    page.run("createProject('Launch')")
    page.send()
    page.run("startNewChat()")
    page.send()
    shown = page.run("conversationId")
    answer = f"{{ if (/conversations.[0-9a-f-]{{36}}$/.test(url)) {{ if ({trouble} === 'offline') throw new Error('offline'); return new Response(JSON.stringify({{ detail: 'Conversation not found.' }}), {{ status: {trouble} }}); }} return real(url, o); }}"
    page.run(f"(globalThis.real = apiFetch, apiFetch = async (url, o) => {answer}, 0)")
    page.run("workspaceListEl.querySelector('.history-item-btn').click()")
    assert page.run("conversationId") == shown and "could not be opened" in page.chat
    page.run("(apiFetch = real, 0)")
    page.send("And then?")
    assert page.run("[conversationId, activeProjectId]") == [shown, None] and len(api.storage.get_messages(shown)) == 4


OPEN = "historyListEl.querySelectorAll('.history-item-btn').find(b => b.html.includes('{}')).click()"


def three_chats(page):  # noqa: F811
    """Chats "Question 0" and "Question 1" in the list, and a third one on the screen."""
    fill(page, 2)
    page.send("On the screen")
    chats = {c["preview"]: c["conversation_id"] for c in api.storage.list_conversations(user_id=user_id(page))}
    return page.run("conversationId"), chats["Question 0"], chats["Question 1"]


@pytest.mark.parametrize("trouble", ["500", "404"])
def test_two_quick_clicks_where_the_second_chat_fails(either, trouble):
    """The first chat never came on the screen, so the next message must not go there."""
    page = either  # noqa: F811
    shown, first, second = three_chats(page)
    page.run(f"(network.delay = (url) => url.endsWith('{first}') ? 150 : 0, network.fail = (url) => url.endsWith('{second}') ? {trouble} : null, 0)")
    page.run("void (globalThis.slow = " + OPEN.format("Question 0") + ")")
    page.run(OPEN.format("Question 1"))
    page.run("slow")
    page.run("(network.delay = network.fail = null, 0)")
    assert page.run("conversationId") == shown and "On the screen" in page.chat and "could not be opened" in page.chat
    page.send("And then?")
    assert [len(api.storage.get_messages(c)) for c in (shown, first, second)] == [4, 1, 1]


def test_two_quick_clicks_open_the_second_chat(either):
    page = either  # noqa: F811
    shown, first, second = three_chats(page)
    page.run(f"(network.delay = (url) => url.endsWith('{first}') ? 150 : 0, 0)")
    page.run("void (globalThis.slow = " + OPEN.format("Question 0") + ")")
    page.run(OPEN.format("Question 1"))
    page.run("slow")
    assert page.run("conversationId") == second and "Question 1" in page.chat and "Question 0" not in page.chat


@pytest.mark.parametrize("then, stays", [("sendMessage('And then?').then(() => 0)", True), ("newChatEl.click()", False)])
def test_who_goes_on_before_a_chat_has_loaded_is_not_moved(either, then, stays):
    page = either  # noqa: F811
    shown, first, _ = three_chats(page)
    page.run(f"(network.delay = (url) => url.endsWith('{first}') ? 150 : 0, 0)")
    page.run("void (globalThis.slow = " + OPEN.format("Question 0") + ")")
    assert page.run("conversationId") == shown, "it is not on the screen yet"
    page.run(then)
    page.run("slow")
    assert page.run("conversationId") == (shown if stays else None) and "Question 0" not in page.chat
    assert [len(api.storage.get_messages(c)) for c in (shown, first)] == [4 if stays else 2, 1]


def test_a_chat_clicked_during_an_answer_still_opens(either):
    page = either  # noqa: F811
    shown, first, _ = three_chats(page)
    page.run(f"(network.delay = (url) => url.endsWith('{first}') ? 300 : 0, 0)")
    page.run("void (globalThis.answer = sendMessage('And then?').then(() => 0))")
    page.run("void (globalThis.slow = " + OPEN.format("Question 0") + ")")
    page.run("answer")
    page.run("slow")
    assert page.run("conversationId") == first and "Question 0" in page.chat
    assert [len(api.storage.get_messages(c)) for c in (shown, first)] == [4, 1]


@pytest.mark.parametrize("on_screen", [False, True])
def test_a_chat_deleted_while_it_loads_does_not_come_back(either, on_screen):
    page = either  # noqa: F811
    shown, first, _ = three_chats(page)
    gone = shown if on_screen else first
    page.run(f"(network.delay = (url, o) => url.endsWith('{gone}') && o?.method !== 'DELETE' ? 200 : 0, 0)")
    page.run(f"void (globalThis.slow = loadConversation('{gone}', true))")
    page.run(f"(async () => {{ await new Promise(r => setTimeout(r, 80)); await deleteConversation('{gone}'); }})()")  # the server has answered already
    page.run("slow")
    assert page.run("conversationId") == (None if on_screen else shown) and "Question 0" not in page.chat and "could not be opened" not in page.chat
    assert page.run("localStorage.getItem(KEY)") == (None if on_screen else shown)


def test_a_card_does_not_go_on_when_the_user_is_leaving(either):
    page = either  # noqa: F811
    shown, first, _ = three_chats(page)
    page.run(f"(network.delay = (url) => url.endsWith('{first}') ? 150 : 0, 0)")
    page.run("void (globalThis.slow = " + OPEN.format("Question 0") + ")")
    page.run(f"continueAfter({{ conversation_id: '{shown}' }}, 'Approved. Continue if there is more to do.')")
    page.run("slow")
    assert page.run("conversationId") == first and len(api.storage.get_messages(shown)) == 2


def test_a_chat_that_loads_when_the_session_ends_is_not_shown(either):
    page = either  # noqa: F811
    _, first, _ = three_chats(page)
    page.run(f"(network.delay = (url) => url.endsWith('{first}') ? 150 : 0, 0)")
    page.run("void (globalThis.slow = " + OPEN.format("Question 0") + ")")
    page.run("endSession()")
    page.run("slow")
    assert "Question 0" not in page.chat and "session has ended" in page.chat


def test_the_retry_line_of_projects_stays(either):
    page = either  # noqa: F811
    page.run("createProject('Launch')")
    page.run("leaveProject()")
    page.run("(projects = [], network.fail = (url) => url === '/workspaces' ? 500 : null)")
    page.run("loadProjects()")
    page.run("setMode('code')")
    page.run("setMode('chat')")
    page.run("leaveProject()")
    assert "Could not load your projects" in page.run("workspaceListEl.textContent") and "No projects yet" not in page.run("workspaceListEl.innerHTML")
    page.run("(network.fail = null, " + MORE + "[0].click())")
    assert [name for name, _ in page.run(NAMES)] == ["Launch"]
    page.run("(globalThis.confirm = () => true, deleteProject(projects[0]))")
    assert "No projects yet" in page.run("workspaceListEl.innerHTML")


def test_projects_that_do_not_load_are_not_called_missing(either):
    page = either  # noqa: F811
    page.run("createProject('Launch')")
    page.run("(projects = [], network.fail = (url) => url === '/workspaces' ? 500 : null)")
    page.run("loadProjects()")
    assert "Could not load your projects" in page.run("workspaceListEl.textContent") and "No projects yet" not in page.run("workspaceListEl.innerHTML")
    page.run("(network.fail = null, " + MORE + "[0].click())")
    assert [name for name, _ in page.run(NAMES)] == ["Launch"]


def test_signing_out_empties_the_tree(either):
    page = either  # noqa: F811
    page.run("createProject('Launch')")
    page.send()
    page.run("logoutBtnEl.click()")
    assert page.run("[projectChats.size, workspaceListEl.children.length, byId('workspaceSection').style.display]") == [0, 0, "none"]


def test_the_list_without_project_chats(server):  # noqa: F811
    """What "Chats" asks for. Without general=true the list is what it was."""
    user = api.storage.create_user("general-list@example.com", "x" * 60)
    project = api.storage.create_workspace("P", int(user["id"]))["id"]
    general, inside = (api.storage.create_conversation(user_id=int(user["id"]), workspace_id=w) for w in (None, project))
    ids = lambda **more: {c["conversation_id"] for c in api.storage.list_conversations(user_id=int(user["id"]), **more)}  # noqa: E731
    assert ids(general_only=True) == {general} and ids() == {general, inside}


# -- Cortex and Cortex Code ----------------------------------------------------------------------------------------


def test_the_hosted_page_has_no_modes(hosted):
    page = hosted  # noqa: F811
    page.run("(localStorage.setItem(MODE_KEY, 'code'), chosenMode = 'code')")
    page.run("createProject('Launch')")
    page.run("(projects[0].local_folder = { path: '/x/y', autonomy: true }, renderWorkspaceIndicators(), renderLocalFolder(projects[0]))")
    assert page.run("codeMode()") is False and page.run(CODE) == ["none", "none", "none", ""]
    assert page.run("byId('autonomyBadge').style.display") == "none" and "Folder" not in page.run("headerWorkspaceBadgeEl.textContent")


def test_switching_hides_and_shows_what_belongs_to_coding(agent_page):
    page = agent_page  # noqa: F811
    pressed = "['chatModeBtn', 'codeModeBtn'].map(id => byId(id).getAttribute('aria-pressed'))"
    assert page.run(pressed) == ["false", "true"] and page.run(CODE) == ["", "none", "", "none"], "a project with a folder starts in Cortex Code"
    page.run("byId('chatModeBtn').click()")
    assert page.run(pressed) == ["true", "false"] and page.run(CODE) == ["none", "", "", "none"] and "Folder" not in page.run("headerWorkspaceBadgeEl.textContent")
    assert page.run("['newRepoSection', 'sandboxSection', 'githubSection', 'autonomySection'].map(id => byId(id).style.display)") == ["none"] * 4
    page.run("byId('codeHintBtn').click()")
    assert page.run(pressed) == ["false", "true"] and page.run(CODE)[:2] == ["", "none"] and page.run("localStorage.getItem(MODE_KEY)") == "code"


def test_switching_starts_a_new_chat_and_keeps_the_old_one(agent_page):
    page = agent_page  # noqa: F811
    page.run("byId('chatModeBtn').click()")
    page.send("Remember the fig tree")
    old, project = page.run("[conversationId, activeProjectId]")
    assert old and "fig tree" in page.chat
    page.run("(pendingFiles.push({ name: 'notes.txt' }), 0)")
    page.run("byId('codeModeBtn').click()")
    page.run("new Promise(r => setTimeout(r, 50))")
    assert page.run("conversationId") is None and "fig tree" not in page.chat and page.run("activeProjectId") == project
    assert page.run("pendingFiles.map(f => f.name)") == ["notes.txt"], "chosen for a message that was not sent yet"
    page.run("(pendingFiles = [], 0)")
    assert len(api.storage.get_messages(old)) == 2
    page.run(f"loadConversation('{old}', true)")
    page.run("new Promise(r => setTimeout(r, 50))")
    assert page.run("conversationId") == old and "fig tree" in page.chat and page.run("codeMode()") is True
    page.run("byId('codeModeBtn').click()")
    page.run("new Promise(r => setTimeout(r, 50))")
    assert page.run("conversationId") == old, "it was in this mode already"


def test_a_card_that_goes_on_in_cortex_code_stays_in_its_chat(agent_page):
    page = agent_page  # noqa: F811
    page.run("byId('chatModeBtn').click()")
    page.send("Hello")
    old = page.run("conversationId")
    page.run("continueAfter({ conversation_id: conversationId }, 'Approved. Go on.', true)")
    assert page.run("[conversationId, codeMode()]") == [old, True]


def test_the_desktop_and_the_vault_are_in_both(agent_page):
    page = agent_page  # noqa: F811
    page.run("byId('codeModeBtn').click()")
    before = page.run("['openVaultBtn', 'toggleDesktopBtn'].map(id => byId(id).style.display)")
    page.run("byId('chatModeBtn').click()")
    assert before == page.run("['openVaultBtn', 'toggleDesktopBtn'].map(id => byId(id).style.display)") == ["", ""]


def test_cortex_never_starts_the_coding_agent(agent_page, monkeypatch):
    page = agent_page  # noqa: F811
    monkeypatch.setattr(api.llm, "chat_tools", lambda *_, **__: pytest.fail("the coding agent was asked"))
    page.run("byId('chatModeBtn').click()")
    page.send("Fix it")
    assert "Read calc.py" not in page.chat and len(api.storage.get_messages(page.run("conversationId"))) == 2


def test_what_is_sent_is_what_the_switch_shows(agent_page):
    page = agent_page  # noqa: F811
    page.run("(globalThis.real = apiFetch, apiFetch = (url, o) => { if (url === '/chat/stream') globalThis.sent = JSON.parse(o.body).code; return real(url, o); }, 0)")
    page.run("byId('chatModeBtn').click()")
    page.send()
    assert page.run("sent") is False
    page.run("(chosenMode = null, projects = projects.map(p => ({ ...p, local_folder: undefined })), renderMode())")  # nothing chosen, and its details did not load
    page.send()
    assert page.run("sent") is False


@pytest.mark.parametrize("before, after", [("chat", "code"), ("code", "chat")])
def test_a_switch_after_sending_is_for_the_next_message(agent_page, before, after):
    """Files upload and models load before the message goes out. It keeps the mode in which it was sent."""
    page = agent_page  # noqa: F811
    page.run("(globalThis.real = apiFetch, apiFetch = (url, o) => { if (url === '/chat/stream') globalThis.sent = JSON.parse(o.body).code; return real(url, o); }, 0)")
    page.run(f"(setMode('{before}'), modelsLoaded = false, globalThis.load = loadModels, loadModels = async () => {{ setMode('{after}'); await load(); }}, 0)")
    page.send()
    assert page.run("[sent, chosenMode]") == [before == "code", after]


def test_the_hosted_page_never_asks_for_the_coding_agent(hosted):
    page = hosted  # noqa: F811
    page.run("(chosenMode = 'code', globalThis.real = apiFetch, apiFetch = (url, o) => { if (url === '/chat/stream') globalThis.sent = JSON.parse(o.body).code; return real(url, o); }, 0)")
    page.send()
    assert page.run("sent") is False


def test_the_badge_goes_with_the_run(agent_page):
    page = agent_page  # noqa: F811
    page.run("(projects[0].local_folder.autonomy = true, loadProjectDetail = async () => {}, renderWorkspaceIndicators())")
    badge = "byId('autonomyBadge').style.display"
    assert page.run(badge) == ""
    page.run("byId('chatModeBtn').click()")
    assert page.run(badge) == "none"
    page.run("(setAgentRun({ id: 'x' }), renderWorkspaceIndicators())")
    assert page.run(badge) == ""
    page.send()
    assert page.run(badge) == "none"


def test_a_card_of_the_agent_goes_on_in_cortex_code(agent_page, monkeypatch):
    page = agent_page  # noqa: F811
    page.run("byId('chatModeBtn').click()")
    page.run("(globalThis.sent = [], sendMessage = async (text) => { sent.push([text, chosenMode]); }, conversationId = 'c')")
    page.run("continueAfter({ conversation_id: 'c' }, 'In the browser')")
    page.run("continueAfterCommand({ conversation_id: 'c', command: 'pytest' })")
    sent = page.run("sent")
    assert [mode for _, mode in sent] == ["chat", "code"]


def test_the_server_leaves_the_folder_alone(agent_page, monkeypatch):
    """Also without the page: code=false never opens the folder."""
    page = agent_page  # noqa: F811
    monkeypatch.setattr(api, "Workspace", lambda *_: pytest.fail("the folder was opened"))
    project = page.run("activeProjectId")
    body = json.dumps({"message": "Hello", "workspace_id": project, "code": False})
    for path in ("/chat", "/chat/stream"):
        assert page.run(f"apiFetch('{path}', {{ method: 'POST', headers: {{ 'Content-Type': 'application/json' }}, body: {json.dumps(body)} }}).then(async r => (await r.text(), r.status))") == 200
