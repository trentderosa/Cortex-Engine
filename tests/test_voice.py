"""Live Voice: reading answers aloud on this Mac (core/voice.py), and the page's loop with stand-ins for the microphone, the speech model and `say`."""
import json
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from gpt_project import api
from gpt_project.core import voice
from gpt_project.core.mac_control import OWN_WINDOW, MacControl
from gpt_project.core.voice import Speaker, VoiceError, plain
from tests.test_dictation import Stand_in
from tests.test_local_projects import local  # noqa: F401
from tests.test_mac_control import Stand_in as Mac
from tests.test_page_history import open_page, page, server  # noqa: F401
from tests.test_page_history import pytestmark as needs_node

SPEAK = "/api/local/speak"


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
        self.said, self.stopped, self.wait = [], [], None

    def problem(self):
        return None

    def speak(self, text, number):
        self.said.append(text)
        return self.wait.wait(5) if self.wait else True

    def stop(self, number=0):
        self.stopped.append(number)
        if self.wait:
            self.wait.set()


@pytest.fixture
def speaker(monkeypatch):
    made = Voice()
    monkeypatch.setattr(api, "speaker", made)
    return made


CALLS = [("GET", SPEAK, None), ("POST", SPEAK, {"text": "hi", "number": 1}), ("DELETE", SPEAK, {"number": 1}), ("GET", SPEAK + "/corner", None)]


@pytest.mark.parametrize("method, path, body", CALLS)
def test_the_hosted_app_has_no_voice(local, speaker, monkeypatch, method, path, body):  # noqa: F811
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    answer = local.request(method, path, json=body)
    assert answer.status_code == 403 and "Live Voice" in answer.json()["detail"] and speaker.said == speaker.stopped == []


@pytest.mark.parametrize("method, path, body", CALLS)
@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Host": "evil.example"}, {"Sec-Fetch-Site": "cross-site"}])
def test_other_pages_can_not_use_it(local, speaker, headers, method, path, body):  # noqa: F811
    assert local.request(method, path, json=body, headers=headers).status_code == 403 and speaker.said == speaker.stopped == []


def test_it_can_be_quiet_while_mac_control_is_at_work():
    assert api._stops_the_mac(SPEAK) and not api._stops_the_mac("/api/local/transcribe") and not api._stops_the_mac("/browser-actions/1/approve")


@pytest.mark.parametrize("method, path, body", CALLS)
def test_a_guest_can_not_use_it(local, speaker, method, path, body):  # noqa: F811
    assert local.request(method, path, json=body).status_code == 401 and speaker.said == speaker.stopped == []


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
    monkeypatch.setattr(api, "CORNER_WAIT", 0.3)
    return made


@pytest.fixture
def talk(page, model, speaker, mac):  # noqa: F811
    page.run("""(globalThis.mic = { on: 0, closed: 0 },
      navigator.mediaDevices = { getUserMedia: async () => { if (mic.error) throw Object.assign(new Error('x'), { name: mic.error }); mic.on++; let live = true; mic.track = { stop() { if (live) mic.on--; live = false; } }; return { getTracks: () => [mic.track] }; } },
      window.AudioContext = class { constructor() { this.sampleRate = 16000; this.destination = {}; } createScriptProcessor() { return (mic.node = { connect() {} }); } createMediaStreamSource() { return { connect() {} }; } async resume() {} close() { mic.closed++; } },
      globalThis.hear = (level, seconds) => { for (let k = 0; k < seconds * 16000 / 1024; k++) mic.node.onaudioprocess?.({ inputBuffer: { getChannelData: () => new Float32Array(1024).fill(level) } }); },
      globalThis.reach = async (...states) => { for (let k = 0; k < 600 && !states.includes(voice?.state ?? null); k++) await new Promise(r => setTimeout(r, 5)); return voice?.state ?? null; },
      globalThis.count = async (n) => { for (let k = 0; k < 600 && chatEl.querySelectorAll('.user').length < n; k++) await new Promise(r => setTimeout(r, 5)); return chatEl.querySelectorAll('.user').length; }, 1)""")
    return page


def on(talk):
    talk.run("startVoice()")
    assert talk.run("voice?.state") == "listening", talk.run("byId('voiceText').textContent")


def ask(talk):
    talk.run("(hear(0.002, 1), hear(0.2, 1), hear(0.002, 1.6), 1)")


def sent(talk):
    return talk.run("chatEl.querySelectorAll('.user').map(e => e.textContent)")


def test_speaking_through_the_server(page, server, speaker, mac):  # noqa: F811
    ask_server = lambda method, path="", body=None: page.run(f"apiFetch('{SPEAK}{path}', {{ method: '{method}', headers: {{ 'Content-Type': 'application/json' }}, body: {json.dumps(json.dumps(body)) if body else 'undefined'} }}).then(async r => [r.status, await r.json()])")  # noqa: E731
    assert ask_server("GET") == [200, {"ready": True, "problem": None}]
    assert ask_server("POST", body={"text": "Done.", "number": 3}) == [200, {"finished": True}] and speaker.said == ["Done."]
    assert ask_server("DELETE", body={"number": 3})[0] == 200 and speaker.stopped == [3]
    for wrong in ({"text": "", "number": 1}, {"text": "x" * 4001, "number": 1}, {"text": "x", "number": 0}):
        assert ask_server("POST", body=wrong)[0] == 422
    assert ask_server("GET", "/corner") == [200, {"corner": False}]
    mac.pointer = (1, 1)
    assert ask_server("GET", "/corner") == [200, {"corner": True}] and speaker.stopped == [3, 0], "also while Mac Control is off"
    mac.mouse_place = lambda: 1 / 0
    assert ask_server("GET", "/corner") == [200, {"corner": None}]


@needs_node
def test_listen_send_speak_and_listen_again(talk, model, speaker):
    assert talk.run("[byId('voiceBtn').style.display, byId('voiceBtn').textContent, voice]") == ["", "Live Voice: off", None]
    on(talk)
    speaker.wait = threading.Event()
    talk.run("(hear(0.002, 1), hear(0.2, 1), hear(0.002, 1.3), 1)")
    assert talk.run("voice.state") == "listening" and model.heard == [], "a short pause is not the end"
    talk.run("(hear(0.002, 0.3), 1)")
    assert talk.run("reach('speaking')") == "speaking"
    until(lambda: speaker.said == ["It is sunny."])
    assert "What is the weather like?" in sent(talk)[0]
    ((sound, kind),) = model.heard
    assert kind == "audio/wav" and sound[:4] == b"RIFF" and 2.5 < (len(sound) - 44) / 32000 < 3.5
    speaker.wait.set()
    assert talk.run("reach('listening')") == "listening" and talk.run("mic.on") == 1
    ask(talk)
    assert talk.run("count(2)") == 2


@needs_node
@pytest.mark.parametrize("sound", ["hear(0.2, 0.05)", "hear(0.004, 30)", "hear(0.2, 0.15)"])
def test_noise_is_no_message(talk, model, sound):
    on(talk)
    talk.run(f"(hear(0.002, 1), {sound}, hear(0.002, 2), 1)")
    assert talk.run("voice.state") == "listening" and model.heard == []


@needs_node
def test_a_fan_does_not_keep_it_listening_for_ever(talk, model):
    model.text = ""
    on(talk)
    talk.run("(hear(0.002, 1), hear(0.03, 3), 1)")
    assert talk.run("reach('listening')") == "listening" and sent(talk) == []
    talk.run("(hear(0.03, 30), 1)")
    assert talk.run("voice.heard") is None, "now it knows how loud the room is"
    model.text = "Hello"
    talk.run("(hear(0.3, 1), hear(0.03, 2), 1)")
    assert talk.run("count(1)") == 1


@needs_node
def test_the_user_interrupts_it_by_speaking(talk, model, speaker):
    on(talk)
    speaker.wait = threading.Event()
    ask(talk)
    assert talk.run("reach('speaking')") == "speaking"
    talk.run("(hear(0.05, 3), 1)")
    assert talk.run("voice.state") == "speaking", "its own voice from the loudspeaker"
    talk.run("(hear(0.2, 0.5), 1)")
    assert talk.run("[voice.state, !!voice.heard]") == ["listening", True]
    until(lambda: speaker.stopped)
    model.text = "Stop that please"
    talk.run("(hear(0.002, 1.6), 1)")
    assert talk.run("count(2)") == 2 and "Stop that please" in sent(talk)[1]


@needs_node
@pytest.mark.parametrize("words", ["it is sunny", "Sunny."])
def test_its_own_words_are_not_sent(talk, model, words):
    on(talk)
    ask(talk)
    talk.run("count(1)"), talk.run("reach('listening')")
    model.text = words
    talk.run("(hear(0.2, 1), hear(0.002, 1.6), 1)")
    until(lambda: len(model.heard) == 2)
    assert talk.run("reach('listening')") == "listening" and len(sent(talk)) == 1 and "not sent" in talk.run("byId('voiceText').textContent")
    talk.run("(voice.saidAt = 0, 1)")
    ask(talk)
    assert talk.run("count(2)") == 2, "later the user can say the same words, such as continue"


@needs_node
def test_a_cough_does_not_make_it_deaf(talk, speaker):
    on(talk)
    speaker.wait = threading.Event()
    ask(talk)
    talk.run("reach('speaking')")
    talk.run("(hear(0.3, 0.2), hear(0.05, 6), 1)")
    assert talk.run("voice.state") == "speaking"
    talk.run("(hear(0.2, 0.2), hear(0.05, 0.07), hear(0.2, 0.3), 1)")
    assert talk.run("voice.state") == "listening"


BUSY = """(globalThis.paths = [], globalThis.real = apiFetch, apiFetch = (path, o) => { paths.push(path); if (path.endsWith('/stop')) return Promise.resolve({ ok: true, json: async () => ({}) });
  if (path !== '/chat/stream') return real(path, o);
  const say = (name, data) => new TextEncoder().encode(`event: ${name}\\ndata: ${JSON.stringify(data)}\\n\\n`); let k = 0;
  return Promise.resolve({ ok: true, body: { getReader: () => ({ read: async () => { k++; if (k === 1) { await new Promise(r => { globalThis.begin = r; }); return { value: say('meta', { conversation_id: 'c1', run_id: 'r1', browser: true }) }; } if (k === 2) { await new Promise(r => { globalThis.finish = r; }); return { value: say('done', { answer: 'All is done.', conversation_id: 'c1' }) }; } return { done: true }; } }) } }); }, 1)"""
STOPPED = "paths.includes('/browser-runs/r1/stop')"


@needs_node
@pytest.mark.parametrize("how, ends", [("byId('voiceStopBtn').click()", True), ("byId('voiceOffBtn').click()", True), ("document.fire('keydown', { key: 'Escape' })", True), ("startNewChat()", False), ("mic.track.onended()", False), ("(network.fail = (url) => url.endsWith('/corner') ? 500 : null, reach(null))", False), ("(setConversationId('other'), 1)", False)])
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
def test_it_does_not_listen_without_the_watch_for_the_corner(talk):
    on(talk)
    talk.run("(network.fail = (url) => url.endsWith('/corner') ? 500 : null, 1)")
    assert talk.run("reach(null)") is None and "could not be reached" in talk.run("byId('voiceText').textContent") and talk.run("mic.on") == 0


@needs_node
@pytest.mark.parametrize("how", ["voiceOffBtn", "voiceBtn", "escape", "corner", "new chat", "other chat"])
@pytest.mark.parametrize("state", ["listening", "speaking"])
def test_it_can_be_switched_off_at_any_time(talk, speaker, mac, how, state):
    on(talk)
    if state == "speaking":
        speaker.wait = threading.Event()
        ask(talk)
        assert talk.run("reach('speaking')") == "speaking"
    if how == "corner":
        mac.pointer = (2, 2)
    else:
        talk.run({"escape": "document.fire('keydown', { key: 'Escape' })", "new chat": "startNewChat()", "other chat": "(setConversationId('b'), 1)"}.get(how, f"byId('{how}').click()"))
    assert talk.run("reach(null)") is None and talk.run("[mic.on, mic.closed]") == [0, 1]
    if state == "speaking":
        until(lambda: speaker.stopped)
    before = len(sent(talk))
    talk.run("(hear(0.2, 1), hear(0.002, 2), 1)")
    assert len(sent(talk)) == before


@needs_node
def test_muted_answers_are_not_spoken(talk, speaker):
    on(talk)
    talk.run("byId('voiceMuteBtn').click()")
    ask(talk)
    talk.run("count(1)")
    assert talk.run("reach('listening')") == "listening" and speaker.said == []
    assert talk.run("[byId('voiceMuteBtn').textContent, localStorage.getItem('cortex_voice_muted')]") == ["Unmute answers", "1"]


@needs_node
def test_stop_while_it_speaks_goes_back_to_listening(talk, speaker):
    on(talk)
    speaker.wait = threading.Event()
    ask(talk)
    talk.run("reach('speaking')")
    talk.run("byId('voiceStopBtn').click()")
    assert talk.run("voice.state") == "listening"
    until(lambda: speaker.stopped)


@needs_node
def test_problems_with_the_microphone(talk):
    talk.run("(mic.error = 'NotAllowedError', startVoice())")
    assert talk.run("voice") is None and "microphone is blocked" in talk.run("byId('voiceText').textContent") and talk.run("mic.closed") == 1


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
