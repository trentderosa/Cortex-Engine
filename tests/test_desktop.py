"""The Linux desktop: its life cycle, what it can reach, and who can reach its screen. The tool is a stand-in; scripts/live_desktop_check.py uses the real one."""
import json
import logging
import re
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from cortex_engine import api
from cortex_engine.core import desktop as dt
from cortex_engine.core.desktop import Desktop, DesktopError, image_name
from cortex_engine.core.sandbox import Sandbox
from tests.test_local_agent import User, local, owner  # noqa: F401
from tests.test_sandbox import values

ORIGIN = {"origin": "http://127.0.0.1:8000"}
SCREEN = "ws://127.0.0.1:8000/desktop/screen"  # whole, because the test client would connect as another host
POSTS = ("start", "stop", "reset", "browser", "paste")


class Tool:
    def __init__(self, folder):
        self.folder, self.path = folder, folder / "container"
        folder.mkdir()
        self.path.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("fake_desktop_tool.py").read_text())
        self.path.chmod(0o755)

    def does(self, **behaviour):
        (self.folder / "behaviour.json").write_text(json.dumps(behaviour))

    def has(self, kind):
        return [p.name for p in self.folder.glob(f"{kind}-*")]

    @property
    def log(self):
        path = self.folder / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    @property
    def calls(self):
        return [call["args"] for call in self.log]

    @property
    def desktops(self):
        return [args for args in self.calls if args[0] == "run" and "--detach" in args]


@pytest.fixture
def machine(tmp_path, monkeypatch):
    made = Tool(tmp_path / "machine")
    monkeypatch.setattr(dt, "find_container_cli", lambda: str(made.path))
    monkeypatch.setattr(api, "_desktops", {})
    return made


def settle(desktop):
    desktop._starting.join(20)
    assert not desktop._starting.is_alive()
    return desktop.status()


def running(machine):
    desktop = Desktop("someone")
    desktop.start()
    assert settle(desktop) == {"state": "running", "message": ""}
    return desktop


# -- what the VM can reach ------------------------------------------------------------------------------


def test_the_vm_sees_no_folder_of_this_computer_and_opens_no_port(machine, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent")
    desktop = running(machine)
    runs = [args for args in machine.calls if args[0] == "run"]
    assert len(runs) == 2  # preparing the storage, and the desktop
    for args in runs:
        for mount in values(args, "--mount"):
            assert mount.startswith("type=tmpfs,") or mount == f"type=volume,source={desktop.volume},target=/data"
        assert not {"-v", "--volume", "-p", "--publish", "--publish-socket", "--ssh", "--virtualization", "--privileged"} & set(args)
        assert "--read-only" in args and values(args, "--cap-drop") == ["ALL"]
        assert str(Path.home()) not in " ".join(args)
    setup, args = runs
    assert values(setup, "--network") == ["none"] and values(setup, "--cap-add") == ["CAP_CHOWN"] and setup[-3:] == ["chown", "1000:1000", "/data"]
    assert values(args, "--user") == ["1000:1000"] and "--cap-add" not in args and args[-1] == "cortex-start"
    assert values(args, "--memory") == ["4g"] and values(args, "--cpus") == ["4"] and "--rm" in args
    for call in machine.log:
        assert not {"OPENAI_API_KEY", "SSH_AUTH_SOCK", "DB_PATH"} & set(call["env"])


def test_only_the_files_of_the_image_are_sent_to_the_builder(machine):
    running(machine)
    (build,) = [args for args in machine.calls if args[0] == "build"]
    assert build[-1] == str(dt.FILES) and values(build, "--tag") == [image_name()] and not {"--secret", "--ssh"} & set(build)
    assert {p.name for p in dt.FILES.iterdir()} - {".DS_Store", "__pycache__"} == set(dt.IMAGE_FILES)


def test_nothing_in_the_image_listens_or_weakens_chromium():
    text = {name: "\n".join(line for line in (dt.FILES / name).read_text().splitlines() if not line.startswith("#")) for name in dt.IMAGE_FILES}
    everything = "\n".join(text.values())
    assert "--no-sandbox" not in everything and "remote-debugging-port" not in everything and "AF_INET" not in everything and "-LISTEN" not in everything and "rfbport" not in everything and "EXPOSE" not in everything
    assert "-nosel " in text["cortex-view"]  # what is copied in the VM stays there
    assert "-nolisten tcp" in text["cortex-start"] and "x11vnc -inetd" in text["cortex-view"] and "socat STDIO" in text["cortex-view"]
    policies = json.loads(text["policies.json"])
    assert policies["SyncDisabled"] is True and policies["BrowserSignin"] == 0 and policies["RestoreOnStartup"] == 1


def test_the_sandboxes_never_see_the_desktops_storage(machine, monkeypatch):
    desktop = Desktop("someone")
    volume = {"configuration": {"name": desktop.volume, "labels": {dt.LABEL: desktop.name}}}
    removed = []
    sandbox = Sandbox(str(machine.path))
    monkeypatch.setattr(sandbox, "_call", lambda args, seconds=60: removed.append(args) or subprocess.CompletedProcess(args, 0, json.dumps([volume]).encode(), b""))
    sandbox.sweep("someone", set())
    sandbox.remove(desktop.volume)
    assert not any(args[:2] == ["volume", "delete"] for args in removed)


# -- its life ---------------------------------------------------------------------------------------------


def test_start_stop_and_start_again_keep_the_data(machine):
    desktop = running(machine)
    assert machine.has("volume") and machine.has("container") and machine.has("image")
    desktop.stop()
    assert desktop.status() == {"state": "stopped", "message": ""} and machine.has("container") == [] and machine.has("volume")
    (stop,) = [args for args in machine.calls if args[0] == "stop"]
    assert stop == ["stop", "--time", "20", desktop.name]  # long enough for Chromium to save its cookies
    desktop.start()
    assert settle(desktop)["state"] == "running"
    assert sum(args[0] == "build" for args in machine.calls) == 1 and sum(args[:2] == ["volume", "create"] for args in machine.calls) == 1


def test_reset_deletes_only_its_own_data(machine):
    other = Desktop("another")
    (machine.folder / f"volume-{other.volume}").touch()
    desktop = running(machine)
    desktop.reset()
    assert desktop.status()["state"] == "stopped" and machine.has("volume") == [f"volume-{other.volume}"] and machine.has("container") == []
    desktop.reset()  # nothing there is no problem
    touched = {args[-1] for args in machine.calls if args[0] in ("stop", "delete") or args[:2] == ["volume", "delete"]}
    assert touched <= {desktop.name, desktop.volume}


def test_reset_never_claims_what_it_did_not_do(machine):
    """After a restart of the Mac, Apple's service is off, and every question to the tool fails."""
    desktop = running(machine)
    desktop.stop()
    machine.does(off=True)
    assert desktop.status()["state"] == "stopped"
    desktop.reset()  # starts the service
    assert machine.has("volume") == []
    desktop = running(machine)
    machine.does(fails=["volume list"])
    with pytest.raises(DesktopError, match="could not be looked up"):
        desktop.reset()
    machine.does(fails=["volume delete"])
    with pytest.raises(DesktopError, match="could not be deleted"):
        desktop.reset()
    assert machine.has("volume")


@pytest.mark.parametrize("trouble", [{"answers": False}, {"fails": ["inspect"]}, {"fails": ["system status", "system start"]}])
def test_a_failed_start_never_ends_a_desktop_that_was_running(machine, trouble):
    desktop = running(machine)
    machine.does(**trouble)
    desktop.start()
    assert settle(desktop)["state"] == "error" or "system start" in trouble["fails"]
    assert machine.has("container")


def test_the_status_starts_nothing(machine):
    assert Desktop("someone").status() == {"state": "stopped", "message": ""}
    assert {args[0] for args in machine.calls} == {"inspect"}


def test_update_builds_again_and_keeps_the_data(machine):
    desktop = running(machine)
    desktop.start(update=True)
    assert settle(desktop)["state"] == "running" and machine.has("volume")
    builds = [args for args in machine.calls if args[0] == "build"]
    assert ["--no-cache" in args for args in builds] == [False, True]
    assert [args for args in machine.calls if args[0] == "builder"] == [["builder", "stop"]] * 2


def test_only_old_images_of_the_desktop_are_deleted(machine):
    old = ["cortex-desktop:0123456789ab", "cortex-desktop@sha256:" + "a" * 64]
    machine.does(images=[*old, image_name(), "cortex-desktop-mine:0123456789ab", "cortex-desktop:mine", "alpine:latest"])
    running(machine)
    assert [args[-1] for args in machine.calls if args[:2] == ["image", "delete"]] == old


def test_the_builder_stays_on_if_the_user_had_it_on(machine):
    (machine.folder / "container-buildkit").touch()
    running(machine)
    assert not any(args[0] == "builder" for args in machine.calls)


@pytest.mark.parametrize("fails, said", [
    ("image pull", "base image could not be downloaded"), ("build", "could not be built"), ("volume create", "storage could not be created"), ("run", "storage could not be prepared"),
])
def test_a_failed_start_is_shown_and_leaves_nothing_running(machine, fails, said):
    machine.does(fails=[fails])
    desktop = Desktop("someone")
    desktop.start()
    status = settle(desktop)
    assert status["state"] == "error" and said in status["message"] and machine.has("container") == [] and machine.has("volume") == []
    machine.does()
    desktop.start()
    assert settle(desktop)["state"] == "running"


def test_a_screen_that_never_appears_is_an_error(machine, monkeypatch):
    monkeypatch.setattr(dt, "READY_SECONDS", 0)
    machine.does(fails=["exec"])
    desktop = Desktop("someone")
    desktop.start()
    assert "screen did not appear" in settle(desktop)["message"] and machine.has("container") == []


def test_stop_ends_a_start_that_is_still_downloading(machine):
    machine.does(slow=["image pull"])
    desktop = Desktop("someone")
    desktop.start()
    while not any(args[:2] == ["image", "pull"] for args in machine.calls):
        time.sleep(0.02)
    assert desktop.status() == {"state": "starting", "message": dt.FIRST_TIME}
    desktop.start()  # a second click starts nothing more
    began = time.monotonic()
    desktop.stop()
    assert time.monotonic() - began < 10 and desktop.status() == {"state": "stopped", "message": ""} and machine.desktops == []


def test_without_the_tool(monkeypatch):
    monkeypatch.setattr(dt, "find_container_cli", lambda: None)
    desktop = Desktop("someone")
    assert "not installed" in desktop.status()["message"]
    desktop.stop()
    desktop.reset()
    for action in (desktop.start, desktop.open_browser, desktop.view_command):
        with pytest.raises(DesktopError):
            action()


def test_an_answer_that_is_not_understood_is_never_taken_for_stopped(machine):
    desktop = running(machine)
    machine.does(answers=False)
    assert desktop.status()["state"] == "error"
    with pytest.raises(DesktopError):
        desktop.stop()
    assert machine.has("container")


# -- who can use it -----------------------------------------------------------------------------------------


def wait_for(client, user, state):
    end = time.monotonic() + 20
    while (found := client.get("/desktop", headers=user.headers).json())["state"] != state:
        assert time.monotonic() < end, found
        time.sleep(0.05)
    return found


@pytest.fixture
def on(machine, local, owner):  # noqa: F811
    assert local.post("/desktop/start", json={}, headers=owner.headers).status_code == 200
    wait_for(local, owner, "running")
    return local


def test_the_buttons(machine, on, owner):  # noqa: F811
    assert on.post("/desktop/browser", headers=owner.headers).json()["state"] == "running" and machine.calls[-2][-1] == "cortex-browser"
    assert on.post("/desktop/stop", headers=owner.headers).json() == {"state": "stopped", "message": ""}
    refused = on.post("/desktop/browser", headers=owner.headers)
    assert refused.status_code == 502 and refused.json()["detail"] == "The desktop is not running."
    assert on.post("/desktop/reset", headers=owner.headers).json()["state"] == "stopped" and machine.has("volume") == []


def test_pasted_text_is_only_ever_input(machine, on, owner, caplog):  # noqa: F811
    text = "p\u00e4ssw\u00f6rd \U0001f511\n"
    with caplog.at_level(logging.DEBUG):
        assert on.post("/desktop/paste", json={"text": text}, headers=owner.headers).json()["state"] == "running"
        for wrong in ("", "geheim" * 4000):
            assert on.post("/desktop/paste", json={"text": wrong}, headers=owner.headers).status_code == 422
    assert (machine.folder / "pasted").read_text(encoding="utf-8") == text
    assert "ssw" not in json.dumps(machine.calls) + caplog.text and "geheim" not in caplog.text


def test_hosted_mode_has_no_desktop(machine, local, owner, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    assert local.get("/desktop", headers=owner.headers).status_code == 403
    for action in POSTS:
        assert local.post(f"/desktop/{action}", json={}, headers=owner.headers).status_code == 403
    assert local.get("/novnc/core/rfb.js").status_code == 403
    refused(local, {**ORIGIN, **owner.headers})
    assert machine.calls == [] and api._desktops == {}


@pytest.mark.parametrize("headers, status", [({}, 401), ({"origin": "https://evil.example"}, 403), ({"origin": "http://127.0.0.1:3000"}, 403), ({"host": "evil.example"}, 403)])
def test_only_the_signed_in_user_on_the_apps_own_page(machine, local, owner, headers, status):  # noqa: F811
    if status != 401:
        headers = {**headers, **owner.headers}
    assert local.get("/desktop", headers=headers).status_code == status
    for action in POSTS:
        assert local.post(f"/desktop/{action}", json={}, headers=headers).status_code == status
    assert machine.calls == []


def test_other_computers_are_refused(machine, local, owner):  # noqa: F811
    far = TestClient(api.app, base_url="http://127.0.0.1:8000", client=("192.168.1.20", 50000))
    assert far.get("/desktop", headers=owner.headers).status_code == 403 and far.get("/novnc/core/rfb.js").status_code == 403
    refused(far, {**ORIGIN, **owner.headers})
    assert machine.calls == []


def test_every_user_has_a_desktop_of_their_own(machine, on, owner):  # noqa: F811
    other = User(on)
    assert on.get("/desktop", headers=other.headers).json()["state"] == "stopped"
    refused(on, {**ORIGIN, **other.headers})
    on.post("/desktop/reset", headers=other.headers)
    assert on.get("/desktop", headers=owner.headers).json()["state"] == "running" and len({d.volume for d in api._desktops.values()}) == 2


def refused(client, headers):
    with pytest.raises(WebSocketDisconnect) as caught:
        with client.websocket_connect(SCREEN, headers=headers):
            pass
    assert caught.value.code == 1008


def views(machine):
    return [args for args in machine.calls if args[-1] == "cortex-view"]


def test_the_screen_goes_through_the_app(machine, on, owner, caplog):  # noqa: F811
    with caplog.at_level(logging.DEBUG):
        with on.websocket_connect(SCREEN, headers={**ORIGIN, **owner.headers}) as screen:
            assert screen.receive_bytes() == b"RFB 003.008\n"
            screen.send_bytes(b"my password")
            assert screen.receive_bytes() == b"got my password"
    assert "password" not in caplog.text
    end = time.monotonic() + 5
    while api._ending_views and time.monotonic() < end:
        time.sleep(0.02)
    assert not api._ending_views
    (view,) = views(machine)
    assert view[:2] == ["exec", "--interactive"] and view[-1] == "cortex-view"


@pytest.mark.parametrize("headers", [{}, {"origin": "https://evil.example"}, {"origin": "http://127.0.0.1:3000"}, {"origin": "null"}, {**ORIGIN, "host": "evil.example"}])
def test_the_screen_refuses_other_pages_and_programs(machine, on, owner, headers):  # noqa: F811
    refused(on, {**headers, **owner.headers})
    assert views(machine) == []


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer made-up"}, {"X-Signed-In": "1"}])
def test_the_screen_needs_a_session(machine, on, headers):
    refused(on, {**ORIGIN, **headers})
    assert views(machine) == []


def test_the_screen_works_with_the_pages_cookie(machine, on, owner):  # noqa: F811
    on.cookies.set(api.SESSION_COOKIE_NAME, owner.headers["Authorization"].split()[1])
    with on.websocket_connect(SCREEN, headers=ORIGIN) as screen:
        assert screen.receive_bytes()


def test_no_screen_while_it_is_stopped(machine, local, owner):  # noqa: F811
    refused(local, {**ORIGIN, **owner.headers})


def test_signing_out_ends_the_screen(machine, on, owner, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api, "SCREEN_CHECK_SECONDS", 0.05)
    with on.websocket_connect(SCREEN, headers={**ORIGIN, **owner.headers}) as screen:
        screen.receive_bytes()
        on.post("/auth/logout", headers=owner.headers)
        with pytest.raises(WebSocketDisconnect):
            screen.receive_bytes()


def test_closing_the_app_stops_the_desktop(machine, monkeypatch):
    with TestClient(api.app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        user = User(client)
        client.post("/desktop/start", json={}, headers=user.headers)
        wait_for(client, user, "running")
    assert machine.has("container") == [] and machine.has("volume")


def test_novnc_is_complete_and_nothing_else_is_served(local):  # noqa: F811
    assert local.get("/novnc/core/rfb.js").headers["content-type"].startswith("text/javascript")
    for name, path in api.NOVNC.items():  # every import leads to a file that is served
        for target in re.findall(r"""^(?:(?:import|export)\b[^;'"]*?\bfrom|import)\s*["'](\.[^"']+)["']""", path.read_text(encoding="utf-8"), re.MULTILINE):
            assert (path.parent / target).resolve().relative_to(api.WEB_DIR.resolve() / "novnc").as_posix() in api.NOVNC, (name, target)
    for path in ("core/../../index.html", "..%2findex.html", "README.md", "", "%2e%2e/%2e%2e/api.py"):
        assert local.get(f"/novnc/{path}").status_code == 404


def test_the_coding_agent_has_no_tool_for_the_desktop():
    from cortex_engine.core import local_agent

    tools = json.dumps([local_agent.TOOLS, local_agent.RUN_COMMAND, local_agent.GIT_TOOLS, local_agent.GITHUB_TOOLS]).lower()
    assert "desktop" not in tools and "browser_" not in tools


def test_no_tool_starts_stops_or_controls_it():
    from cortex_engine.core.local_agent import BROWSER_TOOLS

    assert {tool["function"]["name"] for tool in BROWSER_TOOLS} == {"browser_status", "browser_open_url", "browser_snapshot", "browser_click", "browser_scroll", "browser_back", "browser_type", "browser_fill_login", "vault_list_domains", "screen_look", "screen_click", "screen_double_click", "screen_drag", "screen_scroll", "screen_type", "screen_key"}
    assert [name for tool in BROWSER_TOOLS for name in tool["function"]["parameters"]["properties"]] == ["url", "element_id", "direction", "element_id", "text", "domain", "question", "x", "y", "x", "y", "x", "y", "direction", "x", "y", "text", "x1", "y1", "x2", "y2", "key"]


def test_two_starts_at_once_make_one_desktop(machine):
    desktop = Desktop("someone")
    clicks = [threading.Thread(target=desktop.start) for _ in range(5)]
    [c.start() for c in clicks]
    [c.join() for c in clicks]
    assert settle(desktop)["state"] == "running" and len(machine.desktops) == 1
