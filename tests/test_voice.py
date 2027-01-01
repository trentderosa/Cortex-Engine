"""Live Voice: reading answers aloud on this Mac (core/voice.py), and the page's loop with stand-ins for the microphone, the speech model and `say`."""
import asyncio
import json
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from cortex_engine import api
from cortex_engine.core import listening, voice
from cortex_engine.core.listening import BLOCK, RATE, Ear, Heard, ListenError, Listener, Session
from cortex_engine.core.mac_control import OWN_WINDOW, MacControl
from cortex_engine.core.voice import Speaker, VoiceError, plain
from tests.test_dictation import Stand_in
from tests.test_local_agent import User
from tests.test_local_projects import local  # noqa: F401
from tests.test_mac_control import Stand_in as Mac
from tests.test_page_history import open_page, page, server  # noqa: F401
from tests.test_page_history import pytestmark as needs_node

SPEAK, LISTEN = "/api/local/speak", "/api/local/listen"


@pytest.fixture
def local_only():
    return True


def until(done, seconds=5):
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, "it did not happen"
        time.sleep(0.01)


# -- reading aloud ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text, words", [
    ("Done.\nAll  good\x07", "Done. All good"), ("a [[volm 1]] b", "a volm 1 b"), ("[[[[rate 500]]]] x", "rate 500 x"), ("[[slnc 9]", "slnc 9]"), ("Grüße 你好", "Grüße 你好"), ("x " * 900, ("x " * 200).strip()),
])  # fmt: skip
def test_only_words_are_spoken(text, words):
    assert plain(text) == words and "[[" not in plain(text)


class Say:
    """Instead of the program: keeps how it was started."""

    def __init__(self, monkeypatch, body="import sys; sys.stdin.read()"):
        self.calls, real = [], subprocess.Popen

        def start(command, **options):
            self.calls.append((command, options))
            return real([voice.sys.executable, "-c", body], **options)

        monkeypatch.setattr(voice.Speaker, "problem", lambda self: None)
        monkeypatch.setattr(voice.subprocess, "Popen", start)


LONG = "import time; time.sleep(30)"


def test_the_text_is_input_and_never_an_option(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    say = Say(monkeypatch)
    assert Speaker().speak("-v Bells; echo $(HOME)", 1) is True
    ((command, options),) = say.calls
    assert command == ["/usr/bin/say", "-f", "-"] and not options.get("shell") and "OPENAI_API_KEY" not in options["env"]


@pytest.mark.parametrize("by", ["stop", "the next one"])
def test_it_ends_at_once(monkeypatch, by):
    say, speaker, done = Say(monkeypatch, LONG), Speaker(), []
    thread = threading.Thread(target=lambda: done.append(speaker.speak("a long text", 5)))
    thread.start()
    until(lambda: say.calls and speaker._process)
    first, began = speaker._process, time.monotonic()
    if by == "stop":
        speaker.stop(5)
    else:
        threading.Thread(target=lambda: speaker.speak("another", 6), daemon=True).start()
    thread.join(5)
    assert done == [False] and first.poll() is not None and time.monotonic() - began < 3
    speaker.stop(9)


@pytest.mark.parametrize("body", ["import sys; sys.stdin.read()", "raise SystemExit(1)", LONG])
def test_it_tells_whether_it_speaks(monkeypatch, body):
    say, speaker = Say(monkeypatch, body), Speaker()
    assert speaker.speaking() is False
    thread = threading.Thread(target=lambda: speaker.speak("hi", 1))
    thread.start()
    if body == LONG:
        until(speaker.speaking)
        speaker.stop(1)
    thread.join(5)
    assert say.calls and speaker.speaking() is False


def test_a_stop_that_arrives_first_counts(monkeypatch):
    say, speaker = Say(monkeypatch), Speaker()
    speaker.stop(7)
    assert speaker.speak("too late", 7) is False and say.calls == []
    assert speaker.speak("the next answer", 8) is True


def test_what_can_not_be_spoken(monkeypatch):
    monkeypatch.setattr(voice.sys, "platform", "linux")
    monkeypatch.setattr(voice.subprocess, "Popen", lambda *a, **k: pytest.fail("it was started"))
    with pytest.raises(VoiceError, match="macOS"):
        Speaker().speak("hi", 1)
    monkeypatch.setattr(voice.Speaker, "problem", lambda self: None)
    with pytest.raises(VoiceError, match="nothing to say"):
        Speaker().speak("... [[ ]] !", 1)


# -- the server ---------------------------------------------------------------------------------------------


class Voice:
    def __init__(self):
        self.said, self.stopped, self.wait, self.busy = [], [], None, False

    def speaking(self):
        return self.busy

    def problem(self):
        return None

    def speak(self, text, number):
        self.busy = True
        self.said.append(text)
        try:
            return self.wait.wait(5) if self.wait else True
        finally:
            self.busy = False

    def stop(self, number=0):
        self.stopped.append(number)
        if self.wait:
            self.wait.set()


@pytest.fixture
def speaker(monkeypatch):
    made = Voice()
    monkeypatch.setattr(api, "speaker", made)
    return made


class Mic:
    """Instead of the Mac's microphone. on: how many are open."""

    def __init__(self):
        self.on, self.opened, self.trouble, self._take = 0, 0, None, None

    def open(self, take):
        if self.trouble:
            raise ListenError(self.trouble)
        self.on, self.opened, self._take = self.on + 1, self.opened + 1, take
        mic = self

        class Stream:
            def close(self):
                mic.on -= 1

        return Stream()

    def hear(self, level, seconds):
        for block in sound(level, seconds):
            self._take(block)


def sound(level, seconds):
    """Blocks as loud as level, from 0 to 1."""
    block = int(level * 32768).to_bytes(2, "little", signed=True) * BLOCK
    return [block] * round(seconds * RATE / BLOCK)


@pytest.fixture(autouse=True)
def mic(monkeypatch):
    """No test ever opens a real microphone."""
    made = Mic()
    monkeypatch.setattr(listening, "GONE", 60.0)  # the stand-in is only heard when a test makes a sound
    monkeypatch.setattr(api, "listener", Listener(lambda *a: api.dictation.transcribe(*a), lambda: api.speaker.stop(), lambda: api.mac_control.in_corner(), lambda: api.speaker.speaking(), made.open))
    return made


CALLS = [("GET", SPEAK, None), ("POST", SPEAK, {"text": "hi", "number": 1}), ("DELETE", SPEAK, {"number": 1}), ("GET", LISTEN, None), ("POST", LISTEN, None), ("POST", LISTEN + "/mode", {"key": "x", "mode": "idle", "number": 1}), ("DELETE", LISTEN, {"key": "x"})]


@pytest.mark.parametrize("method, path, body", CALLS)
def test_the_hosted_app_has_no_voice(local, speaker, mic, monkeypatch, method, path, body):  # noqa: F811
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    answer = local.request(method, path, json=body)
    assert answer.status_code == 403 and "Live Voice" in answer.json()["detail"] and speaker.said == speaker.stopped == [] and mic.opened == 0


@pytest.mark.parametrize("method, path, body", CALLS)
@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Host": "evil.example"}, {"Sec-Fetch-Site": "cross-site"}])
def test_other_pages_can_not_use_it(local, speaker, mic, headers, method, path, body):  # noqa: F811
    assert local.request(method, path, json=body, headers=headers).status_code == 403 and speaker.said == speaker.stopped == [] and mic.opened == 0


def test_it_can_be_quiet_while_mac_control_is_at_work():
    assert api._stops_the_mac(SPEAK) and api._stops_the_mac(LISTEN) and not api._stops_the_mac("/api/local/transcribe") and not api._stops_the_mac("/browser-actions/1/approve")


@pytest.mark.parametrize("method, path, body", CALLS)
def test_a_guest_can_not_use_it(local, speaker, mic, method, path, body):  # noqa: F811
    assert local.request(method, path, json=body).status_code == 401 and speaker.said == speaker.stopped == [] and mic.opened == 0


# -- the page -----------------------------------------------------------------------------------------------


@pytest.fixture
def model(monkeypatch):
    made = Stand_in("What is the weather like?")
    monkeypatch.setattr(api, "dictation", made)
    return made


@pytest.fixture
def mac(monkeypatch):
    made = Mac()
    monkeypatch.setattr(api, "mac_control", MacControl(made))
    return made


@pytest.fixture
def talk(page, model, speaker, mac, mic):  # noqa: F811
    page.run("""(globalThis.reach = async (...states) => { for (let k = 0; k < 600 && !states.includes(voice?.state ?? null); k++) await new Promise(r => setTimeout(r, 5)); return voice?.state ?? null; },
      globalThis.count = async (n) => { for (let k = 0; k < 600 && chatEl.querySelectorAll('.user').length < n; k++) await new Promise(r => setTimeout(r, 5)); return chatEl.querySelectorAll('.user').length; }, 1)""")
    page.hear = mic.hear
    yield page
    page.run("(stopVoice('', false), 1)")
    until(lambda: mic.on == 0)


def on(talk):
    talk.run("startVoice()")
    assert talk.run("voice?.state") == "listening", talk.run("byId('voiceText').textContent")


def aloud(talk):
    talk.run("(byId('voiceSpeakInput').checked = true, byId('voiceSpeakInput').fire('change'))")


def settle(mode):
    """Until the app has heard what the page wants, and has taken it over."""
    session = api.listener._session
    until(lambda: session.mode == mode)
    time.sleep(0.05)


def ask(talk, *levels):
    for level, seconds in levels or ((0.002, 1), (0.2, 1), (0.002, 1.7)):
        talk.hear(level, seconds)


def sent(talk):
    return talk.run("chatEl.querySelectorAll('.user').map(e => e.textContent)")


def test_speaking_through_the_server(page, server, speaker, mac):  # noqa: F811
    ask_server = lambda method, path="", body=None: page.run(f"apiFetch('{SPEAK}{path}', {{ method: '{method}', headers: {{ 'Content-Type': 'application/json' }}, body: {json.dumps(json.dumps(body)) if body else 'undefined'} }}).then(async r => [r.status, await r.json()])")  # noqa: E731
    assert ask_server("GET") == [200, {"ready": True, "problem": None}]
    assert ask_server("POST", body={"text": "Done.", "number": 3}) == [200, {"finished": True}] and speaker.said == ["Done."]
    assert ask_server("DELETE", body={"number": 3})[0] == 200 and speaker.stopped == [3]
    for wrong in ({"text": "", "number": 1}, {"text": "x" * 4001, "number": 1}, {"text": "x", "number": 0}):
        assert ask_server("POST", body=wrong)[0] == 422


@pytest.fixture
def ear():
    return Ear()


def hears(ear, *levels):
    """What was said."""
    return [found for level, seconds in levels for block in sound(level, seconds) if (found := ear.hear(block))]


def test_a_message_ends_with_a_pause(ear):
    assert hears(ear, (0.002, 1), (0.2, 1), (0.002, 1.3)) == [], "a short pause is not the end"
    (said,) = hears(ear, (0.002, 0.4))
    assert 2.5 < said.seconds < 3.5 and ear.mode == "idle"
    assert said.wav()[:4] == b"RIFF" and len(said.wav()) == 44 + 2 * round(said.seconds * RATE)
    assert hears(ear, (0.2, 1), (0.002, 2)) == [], "until the page says what comes next"
    ear.set("listening")
    assert len(hears(ear, (0.2, 1), (0.002, 1.7))) == 1


@pytest.mark.parametrize("noise", [(0.2, 0.05), (0.004, 30), (0.2, 0.15)])
def test_noise_is_no_message(ear, noise):
    assert hears(ear, (0.002, 1), noise, (0.002, 2)) == [] and ear.mode == "listening"


def test_a_fan_does_not_keep_it_listening_for_ever(ear):
    hears(ear, (0.002, 1), (0.03, 3))
    ear.set("listening")
    assert hears(ear, (0.03, 30)) == [], "now it knows how loud the room is"
    assert len(hears(ear, (0.3, 1), (0.03, 2))) == 1


def test_the_longest_message(ear):
    said = hears(ear, (0.002, 1), *[(0.2, 0.5), (0.05, 0.5)] * 61)
    assert 59 < said[0].seconds < 61


# -- the microphone -----------------------------------------------------------------------------------------


class Room:
    """A listener with stand-ins, and what it gives."""

    def __init__(self):
        self.mic, self.corner, self.hushed, self.text, self.speaks = Mic(), False, 0, "Hello.", False
        self.listener = Listener(self.transcribe, self.hush, lambda: self.corner() if callable(self.corner) else self.corner, lambda: self.speaks, self.mic.open)

    def transcribe(self, wav, kind):
        assert kind == "audio/wav"
        if callable(self.text):
            return self.text()
        return self.text

    def hush(self):
        self.hushed += 1

    def begin(self):
        session = Session()
        events = self.listener.listen(session)
        assert next(events) == {"ready": True, "key": session.key} and self.mic.on == 1
        return session, events


@pytest.fixture
def room():
    return Room()


def news(events, *kinds):
    """The next event that is one of these. The others in between are only how loud it is."""
    for event in events:
        if set(event) & {*kinds, "ended"}:
            return event
        assert set(event) <= {"level", "hint"}, event


def test_the_microphone_is_on_only_while_somebody_listens(room):
    session, events = room.begin()
    events.close()
    assert room.mic.on == 0 and session.over.is_set() and not room.listener.set_mode(session.key, "listening", 1)


def test_from_sound_to_text(room):
    session, events = room.begin()
    room.mic.hear(0.2, 1), room.mic.hear(0.002, 1.7)
    assert news(events, "transcribing") == {"transcribing": True} and news(events, "text") == {"text": "Hello."}
    room.mic.hear(0.2, 1), room.mic.hear(0.002, 1.7)
    assert room.listener.set_mode(session.key, "listening", 1)
    assert news(events, "text", "transcribing") == {"transcribing": True}
    events.close()


def test_it_hears_nothing_while_this_mac_speaks(room):
    """Whatever the page says: an answer that is read aloud, and its end in the room, never become a message."""
    session, events = room.begin()
    room.speaks = True
    room.mic.hear(0.3, 2)
    for _ in range(3):  # until all of it was thrown away
        next(events)
    until(lambda: next(events) and session.blocks.empty())
    room.speaks = False
    room.mic.hear(0.3, listening.AFTER_ANSWER - 0.1), room.mic.hear(0.002, 3)
    until(lambda: (event := next(events)) and set(event) == {"level"} and session.blocks.empty())
    room.mic.hear(0.2, 1), room.mic.hear(0.002, 1.7)
    assert news(events, "transcribing") == {"transcribing": True} and news(events, "text") == {"text": "Hello."}
    events.close()


def test_what_was_half_said_before_an_answer_is_gone(room):
    session, events = room.begin()
    room.mic.hear(0.2, 1)
    until(lambda: next(events) and session.blocks.empty())
    room.speaks = True
    room.mic.hear(0.002, 0.1)
    until(lambda: next(events) and session.blocks.empty())
    room.speaks = False
    room.mic.hear(0.002, 5)
    until(lambda: (event := next(events)) and set(event) == {"level"} and session.blocks.empty())
    events.close()


def test_a_text_is_dropped_if_the_user_did_something_else_meanwhile(room):
    session, events = room.begin()
    room.text = lambda: room.listener.set_mode(session.key, "listening", 3) and "too late"
    room.mic.hear(0.2, 1), room.mic.hear(0.002, 1.7)
    news(events, "transcribing")
    assert set(next(events)) == {"level"}
    room.listener.set_mode(session.key, "idle", 2)
    assert session.mode == "listening", "an older wish that arrives late does not count"
    events.close()


def test_the_corner_ends_it_at_once(room):
    session, events = room.begin()
    room.corner = True
    assert session.over.wait(2) and room.mic.on == 0, "also while nobody reads the answer"
    assert news(events, "ended") == {"ended": listening.CORNER, "by_user": True} and list(events) == []
    until(lambda: room.hushed == 1)


def test_it_does_not_listen_without_the_watch_for_the_corner(room):
    session, events = room.begin()
    room.corner = lambda: 1 / 0
    assert session.over.wait(2) and room.mic.on == 0 and "could not be watched" in news(events, "ended")["ended"]


def test_a_second_window_takes_over(room):
    first, events = room.begin()
    second, others = room.begin()
    assert room.mic.on == 1 and "another window" in news(events, "ended")["ended"]
    room.listener.stop(first.key)
    assert not second.over.is_set(), "an old page can't switch off a new one"
    room.listener.stop(second.key)
    assert room.mic.on == 0 and news(others, "ended") == {"ended": "", "by_user": False}


# 0 seconds: also the last event comes when a check is due. Only the check notices a new password.
@pytest.mark.parametrize("how, seconds", [("/auth/logout", 0), ("/auth/logout", 60), ("/auth/logout_all", 0), ("/auth/logout_all", 60), ("password", 0), ("password", 0.05)])
def test_signing_out_anywhere_switches_the_microphone_off(local, mic, mac, monkeypatch, how, seconds):  # noqa: F811
    monkeypatch.setattr(api, "SIGNED_IN_SECONDS", seconds)
    user = User(local)
    request = api.Request({"type": "http", "method": "POST", "path": LISTEN, "headers": [(k.lower().encode(), v.encode()) for k, v in user.headers.items()]})
    stream = api.listen(request)
    parts = stream.body_iterator

    async def read():
        found = [await parts.__anext__()]
        assert mic.on == 1
        if how == "password":
            api.storage.delete_sessions_for_user(user.id)
        else:
            assert local.post(how, headers=user.headers).status_code == 200 and mic.on == 0
        async for part in parts:
            found.append(part)
        return found

    last = asyncio.run(asyncio.wait_for(read(), 5))[-1]
    assert '"ended"' in last and mic.on == 0 and (how != "password" or "signed out" in last)


def test_problems_of_the_microphone(room, monkeypatch):
    monkeypatch.setattr(listening, "GONE", 0.1)
    _, events = room.begin()
    assert "disconnected" in news(events, "ended")["ended"] and room.mic.on == 0
    room.mic.trouble = "No microphone."
    assert list(room.listener.listen(Session())) == [{"ended": "No microphone.", "by_user": False}]


def test_macos_gives_only_silence_without_the_permission(room):
    _, events = room.begin()
    room.mic.hear(0, 21)
    assert next(event for event in events if "hint" in event) == {"hint": listening.NO_SOUND}
    assert news(events, "ended")["ended"] == listening.NO_SOUND and "Privacy" in listening.NO_SOUND
    _, events = room.begin()
    room.mic.hear(0.001, 1), room.mic.hear(0, 25)
    room.listener.stop(room.listener._session.key)
    assert not [event for event in events if "hint" in event], "a microphone that was heard once is allowed"


def test_the_speech_model_fails(room):
    _, events = room.begin()
    room.text = lambda: (_ for _ in ()).throw(listening.SpeechError("Not today."))
    room.mic.hear(0.2, 1), room.mic.hear(0.002, 1.7)
    news(events, "transcribing")
    assert next(events) == {"ended": "Not today.", "by_user": False} and room.mic.on == 0


def test_only_on_a_mac_with_the_package(monkeypatch):
    here = Listener(None, None, None)
    monkeypatch.setattr(listening.sys, "platform", "linux")
    assert "macOS" in here.problem()
    monkeypatch.setattr(listening.sys, "platform", "darwin")
    monkeypatch.setitem(listening.sys.modules, "sounddevice", None)
    assert "Live Voice is not set up" in here.problem() and "setup_dictation.py" in here.problem()
    with pytest.raises(ListenError, match="could not be opened"):
        listening.open_microphone(print)


def test_nothing_it_hears_is_logged(room, caplog):
    caplog.set_level("DEBUG")
    _, events = room.begin()
    room.mic.hear(0.2, 1), room.mic.hear(0.002, 1.7)
    news(events, "text", "transcribing"), news(events, "text")
    events.close()
    assert "Hello" not in caplog.text


# -- the page and the server --------------------------------------------------------------------------------


@needs_node
def test_listen_send_speak_and_listen_again(talk, model, speaker, mic):
    aloud(talk)
    assert talk.run("[byId('voiceBtn').style.display, byId('voiceBtn').textContent, voice]") == ["", "Live Voice: off", None] and mic.on == 0
    on(talk)
    assert mic.on == 1
    speaker.wait = threading.Event()
    ask(talk)
    assert talk.run("reach('speaking')") == "speaking"
    until(lambda: speaker.said == ["It is sunny."])
    assert "What is the weather like?" in sent(talk)[0]
    ((heard, kind),) = model.heard
    assert kind == "audio/wav" and heard[:4] == b"RIFF"
    speaker.wait.set()
    assert talk.run("reach('listening')") == "listening" and mic.on == 1
    settle("listening")
    ask(talk)
    assert talk.run("count(2)") == 2


@needs_node
def test_the_page_never_uses_the_browsers_microphone(talk):
    """A browser slows down a page behind other windows, so it would not hear the user while Spotify is in front."""
    talk.run("(navigator.mediaDevices = { getUserMedia: async () => { globalThis.used = true; } }, 1)")
    on(talk)
    ask(talk)
    assert talk.run("count(1)") == 1 and talk.run("globalThis.used ?? null") is None


@needs_node
def test_closing_the_page_switches_the_microphone_off(talk, open_page, mic):  # noqa: F811
    other = open_page()
    other.sign_in(talk.email)
    other.run("startVoice()")
    assert mic.on == 1
    other.close()
    until(lambda: mic.on == 0)


BUSY = """(globalThis.paths = [], globalThis.real = apiFetch, apiFetch = (path, o) => { paths.push(path); if (path.endsWith('/stop')) return Promise.resolve({ ok: true, json: async () => ({}) });
  if (path !== '/chat/stream') return real(path, o);
  const say = (name, data) => new TextEncoder().encode(`event: ${name}\\ndata: ${JSON.stringify(data)}\\n\\n`); let k = 0;
  return Promise.resolve({ ok: true, body: { getReader: () => ({ read: async () => { k++; if (k === 1) { await new Promise(r => { globalThis.begin = r; }); return { value: say('meta', { conversation_id: 'c1', run_id: 'r1', browser: true }) }; } if (k === 2) { await new Promise(r => { globalThis.finish = r; }); return { value: say('done', { answer: 'All is done.', conversation_id: 'c1' }) }; } return { done: true }; } }) } }); }, 1)"""
STOPPED = "paths.includes('/browser-runs/r1/stop')"


@needs_node
@pytest.mark.parametrize("how, ends", [("byId('voiceStopBtn').click()", True), ("byId('voiceOffBtn').click()", True), ("document.fire('keydown', { key: 'Escape' })", True), ("startNewChat()", False), ("(heardVoice(voice, { ended: 'The microphone was disconnected.', by_user: false }), 1)", False), ("(heardVoice(voice, { ended: 'The corner', by_user: true }), 1)", True), ("(setConversationId('other'), 1)", False)])
@pytest.mark.parametrize("early", [False, True])
def test_only_the_user_ends_the_agents_work(talk, how, ends, early):
    """Looking at another chat switches the voice off, and the agent works on. Stop counts also before the server has told the number of the run."""
    talk.run(BUSY)
    on(talk)
    ask(talk)
    assert talk.run("count(1)") == 1 and talk.run("reach('working')") == "working"
    talk.run("(async () => { while (!globalThis.begin) await new Promise(r => setTimeout(r, 5)); })()")
    if not early:
        talk.run("(async () => { begin(); while (!agentRun) await new Promise(r => setTimeout(r, 5)); })()")
    talk.run(how)
    if early:
        talk.run("(async () => { begin(); while (!agentRun) await new Promise(r => setTimeout(r, 5)); await new Promise(r => setTimeout(r, 20)); })()")
    assert talk.run(STOPPED) is ends


@needs_node
def test_an_answer_of_another_chat_is_not_read_aloud(talk, speaker):
    aloud(talk)
    talk.run(BUSY)
    talk.run("(promptEl.value = 'work', formEl.fire('submit'), 1)")
    talk.run("(async () => { while (!globalThis.begin) await new Promise(r => setTimeout(r, 5)); begin(); while (!agentRun) await new Promise(r => setTimeout(r, 5)); })()")
    talk.run("startNewChat()")
    talk.run("startVoice()")
    assert talk.run("voice.state") == "working"
    talk.run("byId('voiceStopBtn').click()")
    assert talk.run(STOPPED) is False
    talk.run("(async () => { while (!globalThis.finish) await new Promise(r => setTimeout(r, 5)); finish(); })()")
    assert talk.run("reach('listening')") == "listening" and speaker.said == []


@needs_node
def test_it_goes_off_when_the_app_is_gone(talk, mic):
    on(talk)
    talk.run("(network.fail = (url) => url.endsWith('/mode') ? 500 : null, listenVoice(voice), 1)")
    assert talk.run("reach(null)") is None and "does not listen any more" in talk.run("byId('voiceText').textContent")
    until(lambda: mic.on == 0)


@needs_node
@pytest.mark.parametrize("how", ["voiceOffBtn", "voiceBtn", "escape", "corner", "new chat", "other chat"])
@pytest.mark.parametrize("state", ["listening", "speaking"])
def test_it_can_be_switched_off_at_any_time(talk, speaker, mac, mic, how, state):
    aloud(talk)
    on(talk)
    if state == "speaking":
        speaker.wait = threading.Event()
        ask(talk)
        assert talk.run("reach('speaking')") == "speaking"
    if how == "corner":
        mac.pointer = (2, 2)
    else:
        talk.run({"escape": "document.fire('keydown', { key: 'Escape' })", "new chat": "startNewChat()", "other chat": "(setConversationId('b'), 1)"}.get(how, f"byId('{how}').click()"))
    assert talk.run("reach(null)") is None
    until(lambda: mic.on == 0)
    if state == "speaking":
        until(lambda: speaker.stopped)
    before = len(sent(talk))
    ask(talk)
    assert len(sent(talk)) == before


@needs_node
def test_it_is_silent_until_speak_replies_is_on(talk, model, speaker):
    assert talk.run("byId('voiceSpeakInput').checked") is False and talk.run("localStorage.getItem('cortex_voice_speak')") is None
    on(talk)
    ask(talk)
    assert talk.run("count(1)") == 1 and talk.run("reach('listening')") == "listening" and speaker.said == []
    aloud(talk)
    assert talk.run("localStorage.getItem('cortex_voice_speak')") == "1"
    settle("listening")
    ask(talk)
    assert talk.run("count(2)") == 2 and talk.run("reach('listening')") == "listening" and speaker.said == ["It is sunny."]


@needs_node
def test_the_microphone_is_muted_while_it_speaks(talk, model, speaker, mic):
    aloud(talk)
    on(talk)
    speaker.wait = threading.Event()
    ask(talk)
    assert talk.run("reach('speaking')") == "speaking" and api.listener._session.mode == "idle"
    ask(talk, (0.3, 2), (0.002, 1.7))
    speaker.wait.set()
    assert talk.run("reach('listening')") == "listening" and speaker.stopped == []
    settle("listening")
    assert len(sent(talk)) == 1 and len(model.heard) == 1


@needs_node
def test_switching_speak_replies_off_ends_the_answer(talk, speaker):
    aloud(talk)
    on(talk)
    speaker.wait = threading.Event()
    ask(talk)
    talk.run("reach('speaking')")
    talk.run("(byId('voiceSpeakInput').checked = false, byId('voiceSpeakInput').fire('change'))")
    assert talk.run("voice.state") == "listening"
    until(lambda: speaker.stopped)


@needs_node
def test_without_a_voice_a_waiting_card_is_still_told(talk):
    on(talk)
    talk.run("(voice.turn = 'x', showVoice('working'), voiceAnswers('x', 'All of it.', voiceWaits({ browser_actions: [{ status: 'pending' }] })))")
    assert talk.run("byId('voiceText').textContent") == "A card is waiting for your click."


@needs_node
def test_stop_while_it_speaks_goes_back_to_listening(talk, speaker):
    aloud(talk)
    on(talk)
    speaker.wait = threading.Event()
    ask(talk)
    talk.run("reach('speaking')")
    talk.run("byId('voiceStopBtn').click()")
    assert talk.run("voice.state") == "listening"
    until(lambda: speaker.stopped)


@needs_node
def test_problems_with_the_microphone(talk, mic):
    mic.trouble = "The microphone could not be opened."
    talk.run("startVoice()")
    assert talk.run("voice") is None and "could not be opened" in talk.run("byId('voiceText').textContent") and mic.on == 0


@needs_node
def test_dictate_waits_while_it_is_on(talk):
    on(talk)
    talk.run("startDictation()")
    assert talk.run("[dictation, dictateBtnEl.disabled]") == [None, True]


@needs_node
@pytest.mark.parametrize("answer, agent, words", [
    ("## Done\n\n- **Spotify** is open. See [GitHub](https://github.com/x). More text.", None, "Done Spotify is open."),
    ("Here:\n```\nls -la\n```\nThat is all.", None, "Here: That is all."),
    ("I made a card.", {"browser_actions": [{"status": "pending"}]}, "I made a card. A card is waiting for your click."),
    ("I made a card.", {"browser_actions": [{"status": "done"}]}, "I made a card."),
    ("I stopped here. A dialog is open. Please handle it.", {"steps": [{"waits": True}]}, 'I stopped here. A dialog is open. Say "continue" when you are ready.'),
    ("```\nx\n```", None, ""),
])  # fmt: skip
def test_what_is_read_aloud(talk, answer, agent, words):
    assert talk.run(f"spokenAnswer({json.dumps(answer)}, {json.dumps(agent)})") == words
    assert len(talk.run("spokenAnswer('word '.repeat(500))")) <= 241


@needs_node
def test_saying_yes_never_approves_a_card(talk, model, monkeypatch):
    """There is no way from the voice to a card: it only sends messages."""
    monkeypatch.setattr(api, "do_approved", lambda *a: pytest.fail("a card was approved"))
    talk.run("(globalThis.paths = [], globalThis.real = apiFetch, apiFetch = (path, o) => { paths.push(path); return real(path, o); }, 1)")
    on(talk)
    model.text = "Yes, approve it. Click approve."
    talk.run("(chatEl.appendChild(renderBrowserCard({ id: 5, kind: 'mac', status: 'pending', conversation_id: 'x', details: { how: 'click', app: 'Terminal', label: 'Run', why: 'x' } })), 1)")
    ask(talk)
    assert talk.run("count(1)") == 1 and talk.run("reach('listening')") == "listening"
    assert "/chat/stream" in talk.run("paths") and not [p for p in talk.run("paths") if "approve" in p or "browser-actions" in p]


@needs_node
def test_the_companion_window(talk):
    talk.run("(globalThis.opened = [], window.open = (...a) => { opened.push(a); return { closed: false }; }, 1)")
    on(talk)
    talk.run("byId('companionBtn').click()")
    assert talk.run("opened") == [["/?companion=1", "cortex-companion", "popup=yes,width=380,height=560"]] and talk.run("voice") is None


def test_mac_control_knows_the_companion_by_its_title():
    """It is the same page, so the rules for Cortex Engine's own window hold for it (test_mac_control.py)."""
    html = Path(api.__file__).with_name("web").joinpath("index.html").read_text(encoding="utf-8")
    assert OWN_WINDOW.search(html.split("<title>")[1].split("</title>")[0]) and "document.title" not in html


class TestHostedPage:
    @pytest.fixture
    def local_only(self):
        return False

    @needs_node
    def test_there_is_no_voice_and_no_companion(self, page):  # noqa: F811
        page.run("startVoice()")
        assert page.run("[byId('voiceBtn').style.display, byId('companionBtn').style.display, voice, document.body.classList.contains('companion')]") == ["none", "none", None, False]
