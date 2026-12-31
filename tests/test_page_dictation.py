"""Dictate on the page (see test_page_history.py), with a stand-in for the browser's microphone and for the speech model."""
import json

import pytest

from cortex_engine import api
from tests.test_dictation import Stand_in
from tests.test_page_history import open_page, page, pytestmark, server  # noqa: F401


@pytest.fixture
def local_only():
    return True


@pytest.fixture
def model(monkeypatch):
    model = Stand_in()
    monkeypatch.setattr(api, "dictation", model)
    return model


@pytest.fixture
def mic(page, model):  # noqa: F811
    page.run("""(globalThis.mic = { asked: 0, on: 0, error: null, wait: null },
      navigator.mediaDevices = { getUserMedia: async () => { mic.asked++; await mic.wait; if (mic.error) throw Object.assign(new Error('x'), { name: mic.error }); mic.on++; let live = true; return { getTracks: () => [{ stop() { if (live) mic.on--; live = false; } }] }; } },
      window.MediaRecorder = class { constructor(stream, options) { this.mimeType = options.mimeType; this.state = 'inactive'; mic.recorder = this; } static isTypeSupported(t) { return t === 'audio/webm'; } start() { this.state = 'recording'; }
        stop() { this.state = 'inactive'; mic.done = (async () => { this.ondataavailable({ data: new Blob(['sound']) }); await this.onstop(); })(); } }, 1)""")
    return page


def bar(page):  # noqa: F811
    return page.run("byId('dictation').style.display === 'none' ? null : byId('dictationText').textContent || null")


def click(page, name="dictateBtn"):  # noqa: F811
    page.run(f"byId('{name}').click()")
    page.run("mic.done")


def key(page, **event):  # noqa: F811
    page.run(f"document.fire('keydown', {json.dumps(event)})")
    page.run("(async () => { while (dictation && !dictation.startedAt) await new Promise(r => setTimeout(r, 5)); })()")
    page.run("mic.done")


def message(page):  # noqa: F811
    return page.run("promptEl.value")


def test_the_text_is_added_to_the_message_and_not_sent(mic, model):
    assert mic.run("[dictateBtnEl.style.display, formEl.classList.contains('can-dictate')]") == ["", True] and bar(mic) is None
    mic.run("(promptEl.value = 'Please', 1)")
    click(mic)
    assert "Listening" in bar(mic) and mic.run("[mic.on, dictateBtnEl.getAttribute('aria-pressed'), byId('dictationTime').textContent]") == [1, "true", "0:00"]
    click(mic, "dictationStopBtn")
    assert message(mic) == "Please Fix the login page." and bar(mic) is None and mic.run("mic.on") == 0
    assert model.heard == [(b"sound", "audio/webm")] and mic.run("chatEl.querySelectorAll('.user').length") == 0


def test_it_goes_where_the_cursor_is(mic):
    mic.run("(promptEl.value = 'First. Then run it.', promptEl.selectionStart = promptEl.selectionEnd = 6, 1)")
    click(mic), click(mic)
    assert message(mic) == "First. Fix the login page. Then run it."


@pytest.mark.parametrize("how", ["button", "escape"])
def test_cancel_throws_the_recording_away(mic, model, how):
    click(mic)
    click(mic, "dictationCancelBtn") if how == "button" else key(mic, key="Escape")
    assert bar(mic) is None and mic.run("mic.on") == 0 and model.heard == [] and message(mic) == ""
    click(mic), click(mic)
    assert message(mic) == "Fix the login page.", "it can be used again"


def test_cancel_while_the_browser_asks_for_permission(mic, model):
    mic.run("(mic.wait = new Promise(r => { mic.allow = r; }), globalThis.starting = startDictation(), 1)")
    mic.run("(async () => { while (!mic.asked) await new Promise(r => setTimeout(r, 5)); })()")
    click(mic, "dictationCancelBtn")
    mic.run("(mic.allow(), starting)")
    assert mic.run("mic.on") == 0 and bar(mic) is None and model.heard == []


def test_the_shortcut(mic, model):
    key(mic, code="KeyD", key="d", altKey=False)
    assert bar(mic) is None
    key(mic, code="KeyD", key="∂", altKey=True)
    assert "Listening" in bar(mic)
    key(mic, code="KeyD", key="∂", altKey=True, repeat=True)
    assert "Listening" in bar(mic), "a key held down does not stop it"
    key(mic, code="KeyD", key="∂", altKey=True)
    assert message(mic) == "Fix the login page."


@pytest.mark.parametrize("error, words", [("NotAllowedError", "microphone is blocked"), ("NotFoundError", "No microphone was found"), ("NotReadableError", "Another app"), ("OddError", "could not be reached")])
def test_a_microphone_that_does_not_work_is_explained(mic, model, error, words):
    mic.run(f"(mic.error = '{error}', 1)")
    click(mic)
    assert words in bar(mic) and mic.run("[byId('dictationCancelBtn').textContent, dictateBtnEl.disabled, dictation]") == ["Close", False, None]
    click(mic, "dictationCancelBtn")
    assert bar(mic) is None


def test_not_set_up_is_said_before_anyone_speaks(mic, model):
    model.trouble = "Dictate is not set up."
    click(mic)
    assert bar(mic) == "Dictate is not set up." and mic.run("mic.asked") == 0


def test_a_browser_without_recording(page, model):  # noqa: F811
    page.run("dictateBtnEl.click()")
    assert "can't record" in bar(page)


def test_silence_and_errors_keep_the_message(mic, model):
    mic.run("(promptEl.value = 'Keep me', 1)")
    for text, words in (("", "No words"), (api.SpeechError("Broken <b>x</b>"), "Broken")):
        model.text = text
        click(mic), click(mic)
        assert words in bar(mic) and message(mic) == "Keep me" and mic.run("mic.on") == 0


def test_it_stops_by_itself_at_the_limit(mic):
    click(mic)
    mic.run("(dictation.startedAt -= 65000, tickDictation(dictation), 1)")
    assert mic.run("byId('dictationTime').textContent") == "1:05"
    mic.run("(dictation.startedAt -= 240000, tickDictation(dictation), mic.done)")
    assert message(mic) == "Fix the login page." and mic.run("mic.on") == 0


def test_an_unplugged_microphone_keeps_what_was_said(mic):
    click(mic)
    mic.run("(mic.recorder.stop(), mic.done)")
    assert message(mic) == "Fix the login page."


@pytest.mark.parametrize("how", ["logoutBtnEl.click()", "endSession()"])
def test_signing_out_turns_the_microphone_off(mic, model, how):
    click(mic)
    mic.run(how)
    mic.run("mic.done")
    assert mic.run("[mic.on, dictation]") == [0, None] and bar(mic) is None and message(mic) == "" and model.heard == []


def test_escape_for_a_menu_or_another_field_keeps_the_recording(mic):
    click(mic)
    mic.run("(projectMenu.id = 'x', 1)")
    key(mic, key="Escape")
    mic.run("(projectMenu.id = null, 1)")
    mic.run("document.fire('keydown', { key: 'Escape', target: { matches: () => true } })")
    assert "Listening" in bar(mic) and mic.run("mic.on") == 1


def test_send_waits_for_the_words(mic):
    mic.run("(promptEl.value = 'Please', 1)")
    click(mic)
    mic.run("formEl.fire('submit')")
    mic.run("mic.done")
    assert message(mic) == "Please Fix the login page." and mic.run("chatEl.querySelectorAll('.user').length") == 0


class TestHosted:
    @pytest.fixture
    def local_only(self):
        return False

    def test_the_hosted_page_has_no_dictation(self, mic, model):
        assert mic.run("[dictateBtnEl.style.display, formEl.classList.contains('can-dictate')]") == ["none", False]
        key(mic, code="KeyD", key="∂", altKey=True)
        click(mic)
        assert bar(mic) is None and mic.run("mic.asked") == 0 and model.heard == []
