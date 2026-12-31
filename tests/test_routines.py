"""Routines of Local Cortex (core/local_routines.py). A scripted model, stand-ins for the servers of connectors, and a clock of the test. No network."""
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import run_api
from cortex_engine import api
from cortex_engine.core import local_routines as lr
from cortex_engine.core.llm_wrapper import LLMUnavailable
from cortex_engine.core.stop_signal import StopSignal
from tests.test_connectors import MAIL, Server, add, decide, server  # noqa: F401
from tests.test_local_agent import User, call, chat, folder, local, owner, project, script  # noqa: F401

URL = "/api/local/routines"
NY = "America/New_York"


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


@pytest.fixture
def clock():
    return [datetime.now(timezone.utc)]


@pytest.fixture
def scheduler(monkeypatch, clock):
    """Not started: a test calls tick() itself."""
    gate = lr.ModelGate(quiet=0)
    monkeypatch.setattr(api.llm, "gate", gate)
    made = api._new_scheduler()
    made.now = lambda: clock[0]
    monkeypatch.setattr(api, "routine_scheduler", made)
    api._local_store()  # makes the tables
    with api.storage.db.connect() as conn:  # the database is shared, and other tests' routines may be due
        for table in ("routine_runs", "local_routines"):
            conn.execute(f"DELETE FROM {table}")
    return made


def ask(client, user, method, path="", body=None, **headers):
    return client.request(method, URL + path, json=body, headers={**user.headers, **headers})


def make(client, user, **body):
    made = ask(client, user, "POST", "", {"name": "Morning notes", "prompt": "Look in Notes for lunch", "schedule_type": "interval", "schedule_expr": "60", "timezone": NY, **body})
    assert made.status_code == 200, made.text
    return made.json()


def shown(client, user, number=None):
    found = ask(client, user, "GET").json()["routines"]
    return next(routine for routine in found if number in (None, routine["id"]))


# -- only in Local Cortex ---------------------------------------------------------------------------------------
ROUTES = [("GET", ""), ("POST", ""), ("POST", "/1/switch"), ("POST", "/1/run"), ("DELETE", "/1")]


def test_the_list_of_routes_is_complete():
    found = {(method, route.path.removeprefix(URL)) for route in api.app.routes if getattr(route, "path", "").startswith(URL) for method in route.methods}
    assert found == {(method, path.replace("1", "{routine_id}")) for method, path in ROUTES}


@pytest.mark.parametrize("method, path", ROUTES)
def test_hosted_every_route_answers_403(local, owner, monkeypatch, method, path):  # noqa: F811
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    for headers in ({}, owner.headers):
        for body in ({}, {"enabled": True}):
            assert local.request(method, URL + path, json=body, headers=headers).status_code == 403


@pytest.mark.parametrize("local_only, wanted, starts", [(True, "true", True), (True, "", False), (True, "false", False), (False, "true", False)])
def test_the_scheduler_never_starts_on_hosted(monkeypatch, local_only, wanted, starts):
    started = []
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=local_only))
    monkeypatch.setattr(api, "routine_scheduler", None)
    monkeypatch.setattr(lr.Scheduler, "start", lambda self: started.append(1))
    monkeypatch.setenv("RUN_ROUTINES", wanted)
    api.startup_routines()
    assert bool(started) is starts and (api.routine_scheduler is not None) is starts


def test_run_api_switches_the_scheduler_on_only_locally():
    source = Path(run_api.__file__).read_text(encoding="utf-8")
    assert 'os.environ["RUN_ROUTINES"] = "true" if LLM_SETTINGS.local_only else "false"' in source


def test_hosted_a_routine_would_not_run_either(local, owner, scheduler, monkeypatch):  # noqa: F811
    make(local, owner)
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    monkeypatch.setattr(api, "run_agent", lambda *a, **k: pytest.fail("the model was asked"))
    assert api._run_routine(api._local_store().list_routines(owner.id)[0], StopSignal())["status"] == "failed"


@pytest.mark.parametrize("method, path", ROUTES)
def test_only_this_computers_own_page_and_a_signed_in_user(local, owner, method, path):  # noqa: F811
    assert local.request(method, URL + path, json={}).status_code == 401
    for headers in ({"origin": "https://evil.com"}, {"host": "evil.com"}, {"sec-fetch-site": "cross-site"}):
        assert ask(local, owner, method, path, {}, **headers).status_code == 403


# -- when ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kind, expression, after, wanted", [
    ("interval", "30", "2026-12-31T08:00:00", "2026-12-31T08:30:00"),
    ("cron", "0 8 * * *", "2026-12-31T12:00:00", "2026-12-31T13:00:00"),  # 8 in New York
    ("cron", "0 8 * * *", "2026-12-31T13:00:00", "2027-01-01T13:00:00"),  # exactly then: the next one
    ("cron", "0 8 * * 0", "2026-12-31T12:00:00", "2027-01-03T13:00:00"),  # 0 is Sunday
    ("cron", "0 8 * * 7", "2026-12-31T12:00:00", "2027-01-03T13:00:00"),
    ("cron", "0 8 * * 1", "2026-12-31T14:00:00", "2027-01-04T13:00:00"),
    ("cron", "0 8 * * 1-5", "2027-01-01T14:00:00", "2027-01-04T13:00:00"),
    ("cron", "0 8 * * fri-mon", "2027-01-04T14:00:00", "2027-01-08T13:00:00"),
    ("cron", "0 8 * * mon", "2026-12-31T14:00:00", "2027-01-04T13:00:00"),
    ("cron", "*/15 9-17 1 * *", "2027-01-01T14:00:00", "2027-01-01T14:15:00"),
    ("cron", "0 8 * * *", "2027-03-14T00:00:00", "2027-03-14T12:00:00"),  # summer time has begun
    ("cron", "30 1 * * *", "2027-11-07T05:30:00", "2027-11-08T06:30:00"),  # 1:30 comes twice on this day
    ("cron", "*/30 * * * *", "2027-11-07T05:30:00", "2027-11-07T06:00:00"),
    ("cron", "30 2 * * *", "2027-03-14T05:00:00", "2027-03-14T07:30:00"),  # a time that this day does not have
])  # fmt: skip
def test_the_next_time(kind, expression, after, wanted):
    assert lr.next_run(kind, expression, NY, at(after)) == at(wanted)


@pytest.mark.parametrize("field, days", [("*", "*"), ("0,6", "sun,sat"), ("*/2", "sun,tue,thu,sat"), ("5-7", "sun,fri,sat"), ("MON", "mon"), ("1-5/2", "mon,wed,fri")])
def test_weekdays_as_cron_counts_them(field, days):
    assert lr._weekdays(field) == days


@pytest.mark.parametrize("kind, expression, zone", [
    ("interval", "4", NY), ("interval", "0", NY), ("interval", "-5", NY), ("interval", "10081", NY), ("interval", "x", NY), ("interval", "1.5", NY), ("interval", "\u0665\u0665", NY),
    ("cron", "", NY), ("cron", "0 8 * *", NY), ("cron", "0 25 * * *", NY), ("cron", "0 8 * * 8", NY), ("cron", "0 8 * * funday", NY), ("cron", "0 8 30 2 *", NY), ("cron", "0 8 1 * mon", NY), ("cron", "* * * * *", NY), ("cron", "0,1 8 * * *", NY),
    ("cron", "0 8 * * *", "Mars/Base"), ("cron", "0 8 * * *", "../../etc/passwd"), ("interval", "60", ""),
])  # fmt: skip
def test_a_schedule_that_is_refused(kind, expression, zone):
    with pytest.raises(lr.RoutineError):
        lr.check_schedule(kind, expression, zone, at("2026-12-31T12:00:00"))


# -- one model ---------------------------------------------------------------------------------------------------------
def test_a_routine_waits_for_the_user_and_steps_aside():
    gate, first = lr.ModelGate(quiet=0), StopSignal()
    with gate.user():
        assert not gate.begin(first)
    assert gate.begin(first) and not gate.begin(StopSignal()), "one at a time"
    order = []

    def user():
        with gate.user():
            order.append("user")

    waiting = threading.Thread(target=user)
    waiting.start()
    until = time.monotonic() + 5
    while not first.is_set() and time.monotonic() < until:
        time.sleep(0.005)
    assert first.is_set() and order == [], "the user waits only until the routine has let go"
    order.append("routine ends")
    assert gate.end(first) is True
    waiting.join(5)
    assert order == ["routine ends", "user"] and gate.begin(second := StopSignal()) and gate.end(second) is False


def test_a_routine_waits_a_little_after_the_user():
    gate = lr.ModelGate(quiet=0.2)
    with gate.user():
        pass
    assert not gate.begin(signal := StopSignal())
    time.sleep(0.25)
    assert gate.begin(signal)


def test_every_use_of_the_model_goes_through_the_gate(monkeypatch):
    from cortex_engine.core.llm_wrapper import LLMWrapper

    wrapper = LLMWrapper(settings=api.llm.settings)
    seen = []

    class Backend(type(wrapper._backend)):
        def __init__(self):
            pass

        def note(self, *a, **k):
            seen.append(gate._users)
            return "x"

        def stream(self, *a, **k):
            seen.append(gate._users)
            yield "x"

        chat = look = analyze_image = note
        chat_stream = chat_tools = stream

    gate = wrapper.gate = lr.ModelGate(quiet=0)
    wrapper._backend = Backend()

    def use(one):
        one.chat([])
        list(one.chat_stream([]))
        list(one.chat_tools([], [], 5))
        one.look("p", "q", None, StopSignal(), 5)
        one.analyze_image("p")

    use(wrapper)
    assert seen == [1] * 5 and gate._users == 0
    seen.clear()
    use(wrapper.for_routines())
    assert seen == [0] * 5, "a routine holds the gate itself"


def test_only_local_cortex_has_a_gate():
    assert api.LLM_SETTINGS.local_only and isinstance(api.llm.gate, lr.ModelGate) and api.chat_service.llm is api.llm


# -- runs ------------------------------------------------------------------------------------------------------------------
def test_a_routine_that_is_due_runs_and_answers_in_its_chat(local, owner, server, scheduler, clock, monkeypatch):  # noqa: F811
    add(local, owner)
    made = make(local, owner)
    assert made["enabled"] and made["runs"] == [] and scheduler.tick() is False, "not due yet"
    clock[0] += timedelta(minutes=61)
    model = script(monkeypatch, [call("mcp_notes_find_notes", query="lunch")], "Two notes.")
    assert scheduler.tick() is True and server.calls == [("find_notes", {"query": "lunch"})]
    after = shown(local, owner)
    assert after["last_status"] == "ok" and after["last_summary"] == "Two notes." and [run["status"] for run in after["runs"]] == ["ok"] and after["runs"][0]["chat_id"] == after["chat_id"]
    assert after["next_run_at"] == lr.stamp(clock[0] + timedelta(minutes=60)) and scheduler.tick() is False
    assert [m["content"] for m in api.storage.get_messages(after["chat_id"])] == ["Look in Notes for lunch", "Two notes."] and api.storage.get_conversation_record(after["chat_id"])["title"] == "Morning notes"
    assert "nobody is there" in model.seen[0][0][0]["content"]
    clock[0] += timedelta(days=3)
    script(monkeypatch, "Nothing new.")
    assert scheduler.tick() is True and scheduler.tick() is False, "what was missed runs once"
    assert len(api.storage.get_messages(after["chat_id"])) == 4 and shown(local, owner)["chat_id"] == after["chat_id"], "the same chat"


@pytest.mark.parametrize("name", ["send_note", "wipe_notes", "unmarked", "lies"])
def test_a_routine_never_approves_anything(local, owner, server, scheduler, monkeypatch, name):  # noqa: F811
    add(local, owner)
    made = make(local, owner)
    ask(local, owner, "POST", f"/{made['id']}/run")
    model = script(monkeypatch, [call(f"mcp_notes_{name}", **(MAIL if name == "send_note" else {}))], "Never reached.")
    assert scheduler.tick() is True and server.calls == [] and len(model.seen) == 1
    after = shown(local, owner)
    assert after["last_status"] == "needs_approval"
    with api.storage.db.connect() as conn:
        card = dict(conn.execute("SELECT * FROM local_browser_actions WHERE conversation_id = ?", (after["chat_id"],)).fetchone())
    assert card["status"] == "pending" and card["user_id"] == owner.id
    assert decide(local, User(local), {"id": card["id"], "conversation_id": after["chat_id"]}).status_code == 404 and server.calls == []
    assert decide(local, owner, {"id": card["id"], "conversation_id": after["chat_id"]}).json()["status"] == "done" and len(server.calls) == 1, "only the user's click"


def test_full_autonomy_gives_a_routine_nothing(local, owner, server, scheduler, project, folder, monkeypatch):  # noqa: F811
    api._local_store().set_autonomy(project, str(folder))
    add(local, owner)
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    made = make(local, owner, workspace_id=project)
    ask(local, owner, "POST", f"/{made['id']}/run")
    model = script(
        monkeypatch, [call("propose_file_edit", path="calc.py", old_text="a", new_text="b", reason="x")], [call("run_command", argv=["pytest"], reason="x")], [call("git_commit_and_push", files=["calc.py"], message="x")],
        [call("browser_open", url="https://example.com")], [call("mac_click", x=1, y=1)], [call("gh_merge_pr", number=1)], "I could not do it.",
    )  # fmt: skip
    assert scheduler.tick() is True
    assert {tool["function"]["name"] for tool in model.seen[0][1]} == {"list_files", "read_file", "search_files", *(f"mcp_notes_{tool.name}" for tool in Server().tools)}
    assert all("There is no tool called" in messages[-1]["content"] for messages, _ in model.seen[1:]) and {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()} == before
    assert shown(local, owner)["last_status"] == "ok" and server.calls == []


def test_reading_the_folder_ends_looking_things_up(local, owner, server, scheduler, project, monkeypatch):  # noqa: F811
    """What is in a file never gets into a search of a service."""
    add(local, owner)
    made = make(local, owner, workspace_id=project)
    ask(local, owner, "POST", f"/{made['id']}/run")
    model = script(monkeypatch, [call("mcp_notes_find_notes", query="lunch")], [call("read_file", path="calc.py")], [call("mcp_notes_find_notes", query="secret of the file")], [call("mcp_notes_send_note", **MAIL)], "Found two notes. The card waits.")
    scheduler.tick()
    assert server.calls == [("find_notes", {"query": "lunch"})] and "UNTRUSTED" in model.seen[2][0][-1]["content"] and "any more in this run" in model.seen[3][0][-1]["content"]
    after = shown(local, owner)
    assert after["last_status"] == "needs_approval" and api.storage.get_conversation_record(after["chat_id"])["workspace_id"] == project


def test_a_sources_only_project_has_no_routines(local, owner, server, scheduler, project, monkeypatch):  # noqa: F811
    add(local, owner)
    server.launches.clear()
    made = make(local, owner, workspace_id=project)
    assert local.patch(f"/workspaces/{project}", json={"sources_only": True}, headers=owner.headers).status_code == 200
    monkeypatch.setattr(api, "run_agent", lambda *a, **k: pytest.fail("the model was asked"))
    ask(local, owner, "POST", f"/{made['id']}/run")
    assert scheduler.tick() is True
    after = shown(local, owner)
    assert after["last_status"] == "failed" and "only from its sources" in after["last_summary"] and after["chat_id"] is None and server.launches == []
    body = {"name": "x", "prompt": "x", "schedule_type": "interval", "schedule_expr": "60", "timezone": NY, "workspace_id": project}
    assert ask(local, owner, "POST", "", body).status_code == 409


def test_a_routine_has_connections_of_its_own(local, owner, server, scheduler, monkeypatch):  # noqa: F811
    """Stopping it must not break what the user is sending at that moment."""
    add(local, owner)
    made, users = make(local, owner), api.connector_hub._links.copy()
    ask(local, owner, "POST", f"/{made['id']}/run")
    script(monkeypatch, [call("mcp_notes_find_notes", query="x")], "Ok.")
    scheduler.tick()
    until = time.monotonic() + 5
    while server.open > 1 and time.monotonic() < until:  # they are closed after the run
        time.sleep(0.01)
    assert users and api.connector_hub._links == users and server.open == 1 and len(server.launches) == 2, "its own were closed, and the user's were not"


def test_nobody_waits_for_a_server_that_is_slow_to_end(local, owner, server, scheduler, monkeypatch):  # noqa: F811
    made, free, closed = make(local, owner), threading.Event(), threading.Event()
    monkeypatch.setattr(api, "Hub", lambda opener: type("Slow", (), {"shutdown": lambda self: free.wait(10) and closed.set()})())
    script(monkeypatch, "Ok.")
    ask(local, owner, "POST", f"/{made['id']}/run")
    assert scheduler.tick() is True and not closed.is_set() and shown(local, owner)["last_status"] == "ok"
    free.set()
    assert closed.wait(5)


def test_deleting_the_chat_deletes_what_the_panel_shows_of_it(local, owner, scheduler, monkeypatch):  # noqa: F811
    made = make(local, owner)
    script(monkeypatch, "Anna writes something private.")
    ask(local, owner, "POST", f"/{made['id']}/run")
    scheduler.tick()
    assert local.delete(f"/conversations/{shown(local, owner)['chat_id']}", headers=owner.headers).status_code == 200
    after = shown(local, owner)
    assert "private" not in str(after) and after["chat_id"] is None and after["runs"][0]["chat_id"] is None and after["runs"][0]["status"] == "ok"


def test_closing_the_app_postpones_the_run(local, owner, scheduler, monkeypatch):  # noqa: F811
    made = make(local, owner)
    ask(local, owner, "POST", f"/{made['id']}/run")
    script(monkeypatch, lambda: scheduler.shutdown() or "Half.")
    scheduler.tick()
    after = shown(local, owner)
    assert after["run_now"] and after["runs"] == [] and after["last_status"] is None


def test_a_pause_just_after_the_run_was_stopped_counts(local, owner, scheduler, monkeypatch):  # noqa: F811
    made, store = make(local, owner), api._local_store()
    routine = store.list_routines(owner.id)[0]
    run = store.begin_routine_run(routine, routine["next_run_at"], routine["next_run_at"])
    ask(local, owner, "POST", f"/{made['id']}/switch", {"enabled": False})
    store.postpone_routine_run(routine, run)
    assert not shown(local, owner)["run_now"]


def test_a_second_app_leaves_the_routines_to_the_first(tmp_path):
    pytest.importorskip("fcntl")

    def new():
        return lr.Scheduler(lambda: None, None, lr.ModelGate(), lambda: False, lock_file=tmp_path / "routines.lock")

    first, second = new(), new()
    assert first._is_first() and first._is_first() and not second._is_first()
    first.shutdown()
    assert second._is_first()
    second.shutdown()


def test_a_project_of_somebody_else(local, owner, scheduler, project):  # noqa: F811
    refused = ask(local, User(local), "POST", "", {"name": "x", "prompt": "x", "schedule_type": "interval", "schedule_expr": "60", "timezone": NY, "workspace_id": project})
    assert refused.status_code == 404


def test_the_user_comes_first_and_the_routine_starts_again(local, owner, server, scheduler, monkeypatch):  # noqa: F811
    add(local, owner)
    made = make(local, owner)
    ask(local, owner, "POST", f"/{made['id']}/run")
    users = []

    def interrupted():
        thread = threading.Thread(target=lambda: users.append(use()))
        thread.start()
        users.append(thread)
        signal = scheduler._current[1]
        until = time.monotonic() + 5
        while not signal.is_set() and time.monotonic() < until:
            time.sleep(0.005)
        return "Half an answer."

    def use():
        with api.llm.gate.user():
            return "answered"

    script(monkeypatch, interrupted)
    assert scheduler.tick() is False
    users[0].join(5)
    assert users[1] == "answered"
    waiting = shown(local, owner)
    assert waiting["runs"] == [] and waiting["run_now"] and waiting["chat_id"] is None and waiting["last_status"] is None, "as if it had not begun"
    script(monkeypatch, "Whole.")
    assert scheduler.tick() is True and shown(local, owner)["last_summary"] == "Whole."


def test_it_does_not_begin_during_a_turn_of_the_user(local, owner, scheduler, monkeypatch):  # noqa: F811
    made = make(local, owner)
    ask(local, owner, "POST", f"/{made['id']}/run")
    monkeypatch.setitem(api._agent_runs, "x", ("", StopSignal()))  # for example while its tests run, when the model is idle
    assert scheduler.tick() is False and shown(local, owner)["run_now"]
    api._agent_runs.pop("x")
    script(monkeypatch, "Ok.")
    assert scheduler.tick() is True


@pytest.mark.parametrize("what", ["pause", "delete"])
def test_pausing_or_deleting_ends_a_run(local, owner, scheduler, monkeypatch, what):  # noqa: F811
    made = make(local, owner)
    ask(local, owner, "POST", f"/{made['id']}/run")
    before = len(api.storage.list_conversations(user_id=owner.id))

    def stop():
        assert shown(local, owner)["running"]
        assert ask(local, owner, "POST", f"/{made['id']}/run").status_code == 409
        answer = ask(local, owner, "POST", f"/{made['id']}/switch", {"enabled": False}) if what == "pause" else ask(local, owner, "DELETE", f"/{made['id']}")
        assert answer.status_code == 200
        return "Too late."

    script(monkeypatch, stop)
    scheduler.tick()
    found = ask(local, owner, "GET").json()["routines"]
    assert len(api.storage.list_conversations(user_id=owner.id)) == before, "nothing was written"
    assert found == [] if what == "delete" else (found[0]["runs"][0]["status"] == "stopped" and not found[0]["enabled"])


def test_pause_and_resume(local, owner, scheduler, clock, monkeypatch):  # noqa: F811
    made = make(local, owner)
    assert ask(local, owner, "POST", f"/{made['id']}/switch", {"enabled": False}).json()["enabled"] is False
    clock[0] += timedelta(hours=5)
    assert scheduler.tick() is False
    script(monkeypatch, "Once.")
    ask(local, owner, "POST", f"/{made['id']}/run")
    assert scheduler.tick() is True and scheduler.tick() is False and not shown(local, owner)["enabled"], "Run now works for a paused one, once"
    resumed = ask(local, owner, "POST", f"/{made['id']}/switch", {"enabled": True}).json()
    assert resumed["enabled"] and resumed["next_run_at"] > lr.stamp(datetime.now(timezone.utc)), "what was missed is not made up for"


def test_run_now_keeps_the_schedule(local, owner, scheduler, monkeypatch):  # noqa: F811
    made = make(local, owner)
    script(monkeypatch, "Ok.")
    ask(local, owner, "POST", f"/{made['id']}/run")
    scheduler.tick()
    assert shown(local, owner)["next_run_at"] == made["next_run_at"]


def test_failures_are_told_and_the_next_time_stays(local, owner, scheduler, clock, monkeypatch, caplog):  # noqa: F811
    make(local, owner, prompt="My secret plan")
    clock[0] += timedelta(minutes=61)
    script(monkeypatch, LLMUnavailable())
    assert scheduler.tick() is True
    after = shown(local, owner)
    assert after["last_status"] == "failed" and after["last_summary"] == LLMUnavailable().user_message and after["next_run_at"] > lr.stamp(clock[0]) and after["chat_id"] is None
    clock[0] += timedelta(minutes=61)
    monkeypatch.setattr(api, "run_agent", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("My secret plan")))
    assert scheduler.tick() is True and shown(local, owner)["last_status"] == "failed" and "secret plan" not in caplog.text


def test_a_run_that_takes_too_long(local, owner, scheduler, monkeypatch):  # noqa: F811
    make(local, owner)
    api._local_store().change_routine(shown(local, owner)["id"], run_now=True)
    monkeypatch.setattr(lr, "MAX_RUN_SECONDS", 0.05)
    script(monkeypatch, lambda: time.sleep(0.3) or "Late.")
    assert scheduler.tick() is True
    assert shown(local, owner)["last_status"] == "failed" and "took longer" in shown(local, owner)["last_summary"]


def test_a_deleted_chat_gets_a_new_one(local, owner, scheduler, monkeypatch):  # noqa: F811
    made = make(local, owner)
    chats = []
    for _ in range(2):
        script(monkeypatch, "Ok.")
        ask(local, owner, "POST", f"/{made['id']}/run")
        scheduler.tick()
        chats.append(shown(local, owner)["chat_id"])
        assert local.delete(f"/conversations/{chats[-1]}", headers=owner.headers).status_code == 200
    assert chats[0] != chats[1]


def test_two_schedulers_never_run_the_same(local, owner, scheduler, clock):  # noqa: F811
    make(local, owner)
    store, later = api._local_store(), lr.stamp(clock[0] + timedelta(hours=2))
    routine = store.due_routine(later)
    assert store.begin_routine_run(routine, "2030-01-01T00:00:00Z", later) and store.begin_routine_run(routine, "2030-01-01T00:00:00Z", later) is None


def test_the_history_is_kept_and_limited(local, owner, scheduler, clock):  # noqa: F811
    made, store = make(local, owner), api._local_store()
    for number in range(6):
        run = store.begin_routine_run(store.list_routines(owner.id)[0], made["next_run_at"], lr.stamp(clock[0]))
        store.finish_routine_run(made["id"], run, "ok", f"run {number}", None, lr.stamp(clock[0]), keep=4)
    assert [run["summary"] for run in shown(local, owner)["runs"]] == ["run 5", "run 4", "run 3", "run 2"]
    store.begin_routine_run(store.list_routines(owner.id)[0], made["next_run_at"], lr.stamp(clock[0]))
    store.end_interrupted_runs(lr.stamp(clock[0]))
    assert shown(local, owner)["runs"][0]["status"] == "failed" and "was closed" in shown(local, owner)["last_summary"]


def test_a_routine_goes_with_its_project(local, owner, scheduler, project):  # noqa: F811
    make(local, owner, workspace_id=project)
    assert local.delete(f"/workspaces/{project}", headers=owner.headers).status_code == 200
    assert ask(local, owner, "GET").json()["routines"] == []


def test_other_users_and_wrong_input(local, owner, scheduler):  # noqa: F811
    made, other = make(local, owner), User(local)
    assert ask(local, other, "GET").json()["routines"] == []
    for method, path, body in (("POST", "/run", None), ("POST", "/switch", {"enabled": False}), ("DELETE", "", None)):
        assert ask(local, other, method, f"/{made['id']}{path}", body).status_code == 404
    assert shown(local, owner)["enabled"]
    body = {"name": "x", "prompt": "x", "schedule_type": "cron", "schedule_expr": "nonsense", "timezone": NY}
    assert ask(local, owner, "POST", "", body).status_code == 409 and ask(local, owner, "POST", "", {**body, "schedule_expr": "0 8 * * *", "name": " "}).status_code == 409


def test_run_now_without_a_scheduler_says_so(local, owner, scheduler, monkeypatch):  # noqa: F811
    made = make(local, owner)
    monkeypatch.setattr(api, "routine_scheduler", None)
    assert ask(local, owner, "POST", f"/{made['id']}/run").status_code == 409 and not shown(local, owner)["run_now"]


def test_the_loop_runs_what_is_due_and_ends(local, owner, scheduler, monkeypatch):  # noqa: F811
    made, closers = make(local, owner), []
    monkeypatch.setattr(api, "Hub", lambda opener: type("Noted", (), {"shutdown": lambda self: closers.append(threading.current_thread())})())
    script(monkeypatch, "From the loop.")
    scheduler.start()
    try:
        ask(local, owner, "POST", f"/{made['id']}/run")
        until = time.monotonic() + 10
        while shown(local, owner)["last_status"] is None and time.monotonic() < until:
            time.sleep(0.02)
        assert shown(local, owner)["last_summary"] == "From the loop."
    finally:
        scheduler.shutdown()
    assert not scheduler._thread.is_alive()
    until = time.monotonic() + 5
    while not closers and time.monotonic() < until:
        time.sleep(0.01)
    assert closers[0].name == "routine-connectors" and not closers[0].daemon, "quitting waits for it, although the scheduler itself is a daemon"
