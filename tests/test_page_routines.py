"""The Routines panel on the page (see test_page_history.py)."""
import json

import pytest

from cortex_engine import api
from cortex_engine.core import local_routines as lr
from tests.test_page_history import open_page, page, pytestmark, server  # noqa: F401
from tests.test_local_agent import script


@pytest.fixture
def local_only():
    return True


@pytest.fixture
def panel(page, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api.llm, "gate", lr.ModelGate(quiet=0))
    monkeypatch.setattr(api, "routine_scheduler", api._new_scheduler())
    page.run("(byId('routinesPane').showModal = function () { this.open = true; }, byId('routinesPane').close = function () { this.open = false; }, 1)")
    page.run("byId('openRoutinesBtn').click()")
    return page


def text(page, name):  # noqa: F811
    return page.run(f"byId('routine{name}').textContent")


def press(page, label):  # noqa: F811
    page.run(f"byId('routineList').children[0].querySelectorAll('*').filter(e => e.tag === 'button' && e.textContent === {json.dumps(label)})[0].click()")


def create(page, when, **fields):  # noqa: F811
    for name, value in {"Name": "Mail", "Prompt": "Any news?", "When": when, **fields}.items():
        page.run(f"(byId('routine{name}').value = {json.dumps(value)}, 1)")
    page.run("byId('routineWhen').fire('change')")
    page.run("byId('routineForm').fire('submit')")


@pytest.mark.parametrize("when, fields, saved, told", [
    ("daily", {"Time": "07:05"}, ("cron", "5 7 * * *"), "Daily at 07:05"), ("weekly", {"Time": "18:30", "Day": "fri"}, ("cron", "30 18 * * fri"), "Every Friday at 18:30"),
    ("interval", {"Minutes": "45"}, ("interval", "45"), "Every 45 minutes"), ("cron", {"Cron": "0 8 1 * *"}, ("cron", "0 8 1 * *"), "Cron: 0 8 1 * *"),
])  # fmt: skip
def test_creating_one(panel, when, fields, saved, told):
    assert panel.run("byId('openRoutinesBtn').style.display") == "" and text(panel, "Status") == "No routines yet."
    create(panel, when, **fields)
    assert text(panel, "Status") == "Created." and told in text(panel, "List") and "next:" in text(panel, "List")
    with api.storage.db.connect() as conn:
        row = conn.execute("SELECT schedule_type, schedule_expr FROM local_routines ORDER BY id DESC LIMIT 1").fetchone()
    assert (row["schedule_type"], row["schedule_expr"]) == saved


def test_run_pause_open_and_delete(panel, monkeypatch):
    create(panel, "interval", Minutes="60")
    press(panel, "Pause")
    assert "paused" in text(panel, "List")
    press(panel, "Resume")
    press(panel, "Run now")
    assert "starts when the model is free" in text(panel, "List")
    script(monkeypatch, "All quiet.")
    assert api.routine_scheduler.tick() is True
    panel.run("showRoutines()")
    assert "Last run: Done" in text(panel, "List") and "All quiet." in text(panel, "List")
    press(panel, "Open chat")
    assert panel.run("byId('routinesPane').open") is False and "All quiet." in panel.run("chatEl.textContent")
    panel.run("byId('openRoutinesBtn').click()")
    press(panel, "Delete")
    assert text(panel, "Status") == "Deleted." and panel.run("byId('routineList').children.length") == 0


SIDEBAR = "historyListEl.textContent"


def test_the_new_chat_is_in_the_sidebar_when_run_now_is_done(panel, monkeypatch):
    """Without anything that the user does, also if the panel was closed meanwhile."""
    create(panel, "interval", Name="Morning mail", Minutes="60")
    press(panel, "Run now")
    panel.run("byId('routineCloseBtn').click()")
    assert "Morning mail" not in panel.run(SIDEBAR) and panel.run("routinePoll !== null") is True
    script(monkeypatch, "All quiet.")
    assert api.routine_scheduler.tick() is True
    panel.run(f"(async () => {{ for (let k = 0; k < 800 && !{SIDEBAR}.includes('Morning mail'); k++) await new Promise(r => setTimeout(r, 5)); }})()")
    assert "Morning mail" in panel.run(SIDEBAR)


def test_a_run_at_its_set_time_shows_up_too_and_only_news_loads_the_list(panel, monkeypatch):
    create(panel, "interval", Name="Weekly report", Minutes="60")
    panel.run("byId('routineCloseBtn').click()")
    panel.run("(globalThis.lists = 0, globalThis.realList = refreshConversationList, refreshConversationList = () => { lists++; return realList(); }, 1)")
    panel.run("followRoutines()")
    assert panel.run("lists") == 0
    with api.storage.db.connect() as conn:
        conn.execute("UPDATE local_routines SET next_run_at = '2020-01-01T00:00:00Z'")
    script(monkeypatch, "All quiet.")
    assert api.routine_scheduler.tick() is True
    for _ in range(2):
        panel.run("followRoutines()")
    assert panel.run("lists") == 1 and "Weekly report" in panel.run(SIDEBAR)


def test_signed_out_it_looks_for_nothing(panel):
    panel.run("(currentUser = null, renderDesktop(), 1)")
    assert panel.run("[routinePoll, routineSeen]") == [None, None]
    panel.run("(globalThis.asked = 0, routineRequest = async () => { asked++; return { routines: [] }; }, followRoutines())")
    assert panel.run("[asked, routinePoll]") == [0, None]


def test_folders_are_offered_only_in_cortex_code(panel):
    projects = [{"id": "a", "name": "Calc", "role": "owner", "local_folder": {"path": "/x"}}, {"id": "b", "name": "Closed", "role": "owner", "local_folder": {"path": "/y"}, "sources_only": True}, {"id": "c", "name": "Plain", "role": "owner"}]
    panel.run(f"(projects = {json.dumps(projects)}, 1)")
    for mode, shown, offered in (("code", "", ["None", "Calc"]), ("cortex", "none", ["None"])):
        panel.run(f"(chosenMode = {json.dumps(mode)}, 1)")
        panel.run("byId('openRoutinesBtn').click()")
        assert panel.run("[byId('routineProjectField').style.display, byId('routineProject').children.map(o => o.textContent)]") == [shown, offered]


def test_a_wrong_schedule_is_explained(panel):
    create(panel, "cron", Cron="every day")
    assert "five parts" in text(panel, "Status") and panel.run("byId('routineName').value") == "Mail"


class TestHosted:
    @pytest.fixture
    def local_only(self):
        return False

    def test_the_hosted_page_shows_nothing_of_it(self, page):  # noqa: F811
        assert page.run("byId('openRoutinesBtn').style.display") == "none" and page.run("routinePoll") is None


def test_what_the_page_asks_by_itself_does_not_renew_the_session(panel, monkeypatch):
    """Otherwise a tab that was forgotten would stay signed in, also if only its routines run."""
    create(panel, "interval", Name="Morning mail", Minutes="60")
    renewed = []
    monkeypatch.setattr(api.storage, "touch_session", lambda *a, **k: renewed.append(1))
    script(monkeypatch, "All quiet.")
    api._local_store().change_routine(api._local_store().list_routines(api.storage.get_user_by_email(panel.run("currentUser.email"))["id"])[0]["id"], run_now=True)
    assert api.routine_scheduler.tick() is True
    panel.run("followRoutines()")
    assert "Morning mail" in panel.run(SIDEBAR), "it has loaded the list"
    panel.run("(macOn = true, checkMacControl())")
    assert renewed == []
    panel.run("refreshConversationList()")
    assert renewed
