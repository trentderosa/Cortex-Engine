"""Mac Control without the model: simple messages for music and apps (core/mac_fast.py). Nothing here touches a real Mac."""
import time
from dataclasses import replace

import pytest

from cortex_engine import api
from cortex_engine.core import mac_control as mc
from cortex_engine.core import mac_fast, mac_native
from cortex_engine.core.local_workspace import WorkspaceError
from cortex_engine.core.mac_native import App, MacError, MacNative
from cortex_engine.core.stop_signal import Stopped, StopSignal
from tests.test_local_agent import chat, local, owner, script  # noqa: F401
from tests.test_mac_control import AGENT, CHROME, a_turn, app_mac, control, mac, on, quick, shows  # noqa: F401

SPOTIFY = App(20, "Spotify", "com.spotify.client")
APPS = {
    "google chrome": (App(0, "Google Chrome", "com.google.Chrome"), "/Applications/Google Chrome.app"), "spotify": (App(0, "Spotify", "com.spotify.client"), "/Applications/Spotify.app"),
    "notes": (App(0, "Notes", "com.apple.Notes"), "/System/Applications/Notes.app"), "terminal": (App(0, "Terminal", "com.apple.Terminal"), "/System/Applications/Utilities/Terminal.app"),
    "music": (App(0, "Music", "com.apple.Music"), "/System/Applications/Music.app"),
}  # fmt: skip
OWN = "Cortex Engine - Created by Trent"


def media(action, app=""):
    return mac_fast.Command("mac_media", (("action", action), *((("app", app),) if app else ())))


def opens(name):
    return mac_fast.Command("mac_open_app", (("app_name", name),))


@pytest.mark.parametrize("text, command", [
    ("play", media("play")), ("Pause.", media("pause")), ("Play/pause", media("play_pause")), ("next track", media("next")), ("Previous track!", media("previous")),
    ("pause the music", media("pause")), ("Okay, pause the music please.", media("pause")), ("Can you stop the music?", media("pause")), ("stop playing music", media("pause")), ("Pause Spotify", media("pause", "Spotify")),
    ("pause the song on Apple Music", media("pause", "Music")), ("Play music.", media("play")), ("resume the music", media("play")), ("skip the song", media("next")), ("Skip this one", media("next")),
    ("play the next song in Spotify", media("next", "Spotify")), ("go back to the previous song", media("previous")), ("toggle the music", media("play_pause")), ("Pause music, pause music.", media("pause")),
    ("China pause, pause music, pause music", media("pause")),
    ("Open Google Chrome", opens("Google Chrome")), ("open Google Chrome.", opens("Google Chrome")), ("Open Google Chrome, open Google Chrome!", opens("Google Chrome")), ("Alright, now switch to Chrome", opens("Google Chrome")),
    ("Hey Cortex, can you please go to Spotify for me?", opens("Spotify")), ("OpenSpotify", opens("Spotify")), ("launch the Notes app", opens("Notes")), ("Open Notes on my Mac", opens("Notes")), ("open Apple Music", opens("Music")), ("open VS Code", opens("Visual Studio Code")),
])  # fmt: skip
def test_what_is_understood(text, command):
    assert mac_fast.read(text) == command


@pytest.mark.parametrize("text", [
    "", "stop", "next", "skip", "continue", "yes", "Okay.", "Play the rearview romance playlist", "play Californication", "play the playlist", "pause the video", "Don't pause the music", "Should I pause the music?",
    "pause the music and open Chrome", "Pause the music. Then open Google Chrome.", "pause the music, and don't play it again", "Play. Pause.", "why does play not work", "what is the next song", "delete the song", "open /etc/passwd", "open https://github.com", "open -a Terminal",
    "Don't play, play, play", "Don't. Pause. Pause.", "Never open Terminal, open Notes, open Notes", "No, open Notes, open Notes", "China pause, play music, pause music", "pause music, pause music, and after that write a mail to Sam", "open " + "x" * 300,
])  # fmt: skip
def test_what_is_left_to_the_model(text):
    assert mac_fast.read(text) is None


def test_a_website_or_an_unknown_app_is_left_to_the_model(control, mac):  # noqa: F811
    mac.apps = APPS
    for text, fits in (("Go to GitHub", False), ("open Spotify and play music", False), ("Go to Notes", True), ("pause the music", False)):
        command = mac_fast.read(text)
        assert mac_fast.fits(a_turn(control), command) is fits, text
    mac.music = {"Music": "paused"}
    assert mac_fast.fits(a_turn(control), media("pause")) and not mac_fast.fits(a_turn(control), media("play", "Spotify"))
    mac.players = lambda: (_ for _ in ()).throw(MacError("no"))
    assert not mac_fast.fits(a_turn(control), media("pause"))


@pytest.mark.parametrize("music, action, app, pressed, said", [
    ({"Spotify": "playing"}, "pause", "", ("Spotify", "pause"), "Spotify is paused."), ({"Spotify": "paused"}, "pause", "", None, "Spotify is already paused."),
    ({"Spotify": "paused"}, "play", "", ("Spotify", "play"), "Spotify is playing."), ({"Spotify": "playing"}, "play", "", None, "Spotify is already playing."),
    ({"Spotify": "playing"}, "play_pause", "", ("Spotify", "pause"), "Spotify is paused."), ({"Spotify": "paused"}, "play_pause", "", ("Spotify", "play"), "Spotify is playing."),
    ({"Spotify": "paused", "Music": "playing"}, "pause", "", ("Music", "pause"), "Music is paused."), ({"Spotify": "paused", "Music": "playing"}, "next", "spotify", ("Spotify", "next"), "Next track in Spotify."),
    ({"Spotify": "playing"}, "previous", "", ("Spotify", "previous"), "Previous track in Spotify."),
])  # fmt: skip
def test_music_without_a_click(control, mac, music, action, app, pressed, said):  # noqa: F811
    mac.music = music
    hand = a_turn(control)
    hand.mac_media(action, app)
    assert hand.said == said and mac.done == ([("player", *pressed)] if pressed else []) and mac.pictures == 0


def test_pausing_again_and_again_never_starts_it(control, mac):  # noqa: F811
    mac.music = {"Spotify": "playing"}
    for _ in range(5):
        a_turn(control).mac_media("pause")
    assert mac.music == {"Spotify": "paused"} and mac.done == [("player", "Spotify", "pause")]


@pytest.mark.parametrize("action, app, words", [("louder", "", "must be"), ("state", "", "must be"), ("pause", "Terminal", "must be Spotify or Music"), ("pause", "Music", "Music is not open")])
def test_what_music_can_not_do(control, mac, action, app, words):  # noqa: F811
    mac.music = {"Spotify": "playing"}
    with pytest.raises(WorkspaceError, match=words):
        a_turn(control).mac_media(action, app)
    assert mac.done == []


def test_it_does_not_say_that_it_is_done_if_the_player_did_not_react(control, mac, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mc, "PLAYER_SECONDS", 0.05)
    mac.music, mac.reacts = {"Spotify": "playing"}, False
    with pytest.raises(WorkspaceError, match="does not show that it did"):
        a_turn(control).mac_media("pause")


def test_music_needs_the_switch_and_ends_with_it(control, mac):  # noqa: F811
    mac.music = {"Spotify": "playing"}
    hand = a_turn(control)
    control.switch_off()
    with pytest.raises(Stopped):
        hand.mac_media("pause")
    assert mac.done == []


def run(control, mac, text):  # noqa: F811
    hand, signal = a_turn(control), StopSignal()
    command = mac_fast.read(text)
    assert command and mac_fast.fits(hand, command), text
    with control.work(signal, hands=False):
        events = list(mac_fast.fast_turn(hand, command, signal))
    return events[-1][1]


def test_from_spotify_to_chrome_every_time(control, mac):  # noqa: F811
    """The reported bug: after Spotify, "Open Google Chrome" opened Spotify again and played music. Nothing of an earlier message is known here."""
    mac.apps = APPS
    for _ in range(10):
        mac.music, mac.done = {"Spotify": "playing"}, []
        assert run(control, mac, "Open Spotify")["answer"] == "Spotify is in front."
        assert run(control, mac, "pause the music")["answer"] == "Spotify is paused."
        made = run(control, mac, "Open Google Chrome")
        assert made["answer"] == "Google Chrome is in front." and mac.focused.app.name == "Google Chrome" and mac.music == {"Spotify": "paused"}
        assert mac.done == [("open", "/Applications/Spotify.app"), ("player", "Spotify", "pause"), ("open", "/Applications/Google Chrome.app")]
        assert [(step["tool"], step["target"], step["ok"]) for step in made["steps"]] == [("mac_open_app", "Google Chrome", True)]


def test_chrome_with_its_own_page_is_said_honestly(control, mac):  # noqa: F811
    mac.apps = APPS
    mac.open_app = lambda path: shows(mac, CHROME, OWN)
    assert "with this page of Cortex Engine" in run(control, mac, "open Google Chrome")["answer"] and mac.pictures == 0


def test_the_rules_for_apps_stay(control, mac):  # noqa: F811
    mac.apps = APPS
    made = run(control, mac, "open Terminal")
    assert made["answer"] == mc.WAITS and made["browser_actions"][0]["details"]["app"] == "Terminal" and mac.done == []
    shows(mac, AGENT)
    mac.music = {"Spotify": "playing"}
    for text in ("open Notes", "pause the music"):
        made = run(control, mac, text)
        assert made["answer"].startswith("I stopped here.") and made["steps"][-1]["waits"] and mac.done == []


def test_it_can_be_stopped(control, mac):  # noqa: F811
    mac.apps = APPS
    mac.comes = False
    hand, signal = a_turn(control), StopSignal()
    mac.on = lambda what: signal.stop()
    made = list(mac_fast.fast_turn(hand, opens("Notes"), signal))[-1][1]
    assert made["stopped"] and made["answer"].startswith("Stopped by you") and made["browser_actions"] == []


def test_it_does_not_wait_for_hands_that_did_nothing(control, mac, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mc, "QUIET_SECONDS", 1.0)
    mac.apps, mac.music = APPS, {"Spotify": "playing"}
    began = time.monotonic()
    run(control, mac, "pause the music"), run(control, mac, "open Google Chrome")
    assert time.monotonic() - began < 0.5


# -- what the model is told ------------------------------------------------------------------------------------


def test_the_steps_of_an_earlier_message_are_over(control):  # noqa: F811
    from datetime import datetime

    before = [{"tool": "mac_open_app", "target": "Spotify", "ok": True}, {"tool": "stop", "target": "", "ok": False}]
    messages = mc.mac_messages("Open Google Chrome and look something up", [], datetime.now(), 40, (), before)
    assert "were for an earlier message, so don't repeat them" in messages[-1]["content"] and "in their newest message" in messages[0]["content"] and "mac_media" in messages[0]["content"]


def test_the_model_can_use_it_too(control, mac, monkeypatch):  # noqa: F811
    from cortex_engine.core.local_agent import run_agent
    from tests.test_local_agent import call

    mac.music = {"Spotify": "playing"}
    script(monkeypatch, [call("mac_media", action="pause")], "Paused.")
    made = list(run_agent(api.llm, None, [{"role": "user", "content": "x"}], browser=a_turn(control)))[-1][1]
    assert mac.done == [("player", "Spotify", "pause")] and made["steps"][0] == {"tool": "mac_media", "target": "Spotify", "ok": True, "summary": "done"}


# -- the server ------------------------------------------------------------------------------------------------


ORDINARY = {"answer": "I can't.", "hits": [], "web_results": []}


def test_from_the_message_to_the_app_without_the_model(local, owner, app_mac, mac, monkeypatch):  # noqa: F811
    for name in ("chat", "chat_tools"):
        monkeypatch.setattr(api.llm, name, lambda *a, **k: pytest.fail("the model was asked"), raising=False)
    mac.apps, mac.music = APPS, {"Spotify": "playing"}
    done = chat(local, owner, message="pause the music", mac=True, **on(local, owner))[-1][1]
    assert done["answer"] == "Spotify is paused." and [step["tool"] for step in done["agent"]["steps"]] == ["mac_media"]
    done = chat(local, owner, message="Open Google Chrome", conversation_id=done["conversation_id"], mac=True)[-1][1]
    assert done["answer"] == "Google Chrome is in front." and mac.done == [("player", "Spotify", "pause"), ("open", "/Applications/Google Chrome.app")]
    assert len(api.storage.get_messages(done["conversation_id"])) == 4


def test_without_the_switch_it_is_an_ordinary_message(local, owner, app_mac, mac, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mac_fast, "read", lambda *a: pytest.fail("the Mac was used"))
    monkeypatch.setattr(api.chat_service, "ask_stream", lambda **k: iter([("done", ORDINARY)]))
    mac.apps, mac.music = APPS, {"Spotify": "playing"}
    assert chat(local, owner, message="pause the music")[-1][1]["answer"] == "I can't." and mac.done == []
    on(local, owner)
    assert local.post("/chat/stream", json={"message": "pause the music", "mac": True}, headers=owner.headers).status_code == 409 and mac.done == [], "another chat than the one it is on for"


def test_hosted_it_is_never_reached(local, owner, app_mac, mac, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    monkeypatch.setattr(mac_fast, "read", lambda *a: pytest.fail("the Mac was used"))
    monkeypatch.setattr(api.chat_service, "ask_stream", lambda **k: iter([("done", ORDINARY)]))
    assert chat(local, owner, message="pause the music", mac=True)[-1][1]["answer"] == "I can't." and mac.done == []


# -- macOS -----------------------------------------------------------------------------------------------------


class Ax:
    """Accessibility of a player: its menus as {title of the menu: [names of the items]}."""

    def __init__(self, menus, disabled=()):
        self.menus, self.disabled, self.pressed = menus, disabled, []

    def install(self, monkeypatch, open_=("com.spotify.client",)):
        import types

        running = types.SimpleNamespace(processIdentifier=lambda: 5)
        monkeypatch.setitem(mac_native.sys.modules, "ApplicationServices", types.SimpleNamespace(
            AXUIElementCreateApplication=lambda pid: "app", AXUIElementSetMessagingTimeout=lambda *a: 0, AXUIElementPerformAction=lambda item, what: self.pressed.append((item, what)) or 0))  # fmt: skip
        monkeypatch.setitem(mac_native.sys.modules, "AppKit", types.SimpleNamespace(NSRunningApplication=types.SimpleNamespace(runningApplicationsWithBundleIdentifier_=lambda bundle: [running] if bundle in open_ else [])))
        native = MacNative()
        monkeypatch.setattr(native, "_ask", self.ask)
        return native

    def ask(self, element, name):
        if element == "app":
            return "bar" if name == "AXMenuBar" else None
        if element == "bar":
            return [("top", title) for title in self.menus] if name == "AXChildren" else None
        kind, title = element
        if name == "AXChildren":
            return [("menu", title)] if kind == "top" else [("item", item) for item in self.menus[title]]
        return title if name == "AXTitle" else (title not in self.disabled) if name == "AXEnabled" else None


def test_the_menu_of_a_player(monkeypatch):
    ax = Ax({"File": ["New Playlist"], "Playback": ["Play", "", "Next", "Previous"]}, disabled=("Previous",))
    native = ax.install(monkeypatch)
    assert native.players() == ["Spotify"] and native.player_state("Spotify") == "paused" and native.player_state("Music") == ""
    native.press_player("Spotify", "next"), native.press_player("Spotify", "play")
    assert ax.pressed == [(("item", "Next"), "AXPress"), (("item", "Play"), "AXPress")]
    for action in ("pause", "previous"):  # Pause is not there, and Play is never pressed instead
        with pytest.raises(MacError, match="can't do that now"):
            native.press_player("Spotify", action)
    assert len(ax.pressed) == 2
    ax.menus["Playback"][0] = "Pause"
    assert native.player_state("Spotify") == "playing"


def test_a_player_in_another_language_is_left_to_the_model(monkeypatch):
    native = Ax({"Wiedergabe": ["Abspielen"]}).install(monkeypatch)
    assert native.players() == [] and native.player_state("Spotify") == ""


def test_a_process_number_that_was_used_before_is_another_app(monkeypatch):
    """macOS gives them out again. Terminal must never count as the app that had its number before."""
    import types

    running = {5: types.SimpleNamespace(localizedName=lambda: "Notes", bundleIdentifier=lambda: "com.apple.Notes")}
    monkeypatch.setitem(mac_native.sys.modules, "AppKit", types.SimpleNamespace(NSRunningApplication=types.SimpleNamespace(runningApplicationWithProcessIdentifier_=running.get)))
    native = MacNative()
    assert native._app(5, "Notes") == App(5, "Notes", "com.apple.Notes")
    running[5] = types.SimpleNamespace(localizedName=lambda: "Terminal", bundleIdentifier=lambda: "com.apple.Terminal")
    assert native._app(5, "Terminal") == App(5, "Terminal", "com.apple.Terminal") == native._app(5)
    del running[5]
    assert native._app(5, "gone") == App(5, "gone", "")
