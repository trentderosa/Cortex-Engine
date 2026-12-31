"""Dictate: speech to text on this computer. Most tests use a stand-in for the speech model; the decoder's tests need requirements-local.txt."""
import io
import socket
import sys
import tempfile
import wave
from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from cortex_engine import api
from cortex_engine.core import speech
from tests.test_local_agent import local  # noqa: F401

URL = "/api/local/transcribe"
WEBM = {"Content-Type": "audio/webm;codecs=opus"}


class Stand_in:
    """Instead of the model. Notes what it was given."""

    def __init__(self, text="Fix the login page.", problem=None):
        self.text, self.trouble, self.heard, self.warmed = text, problem, [], 0

    def problem(self):
        return self.trouble

    def warm_up(self):
        self.warmed += 1

    def transcribe(self, audio, content_type):
        self.heard.append((audio, content_type))
        if isinstance(self.text, Exception):
            raise self.text
        return self.text


@pytest.fixture
def model(monkeypatch):
    model = Stand_in()
    monkeypatch.setattr(api, "dictation", model)
    return model


def sound(seconds=1.0, rate=48_000):
    import math
    import struct

    out = io.BytesIO()
    with wave.open(out, "wb") as file:
        file.setnchannels(1), file.setsampwidth(2), file.setframerate(rate)
        file.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(i / 20))) for i in range(int(seconds * rate))))
    return out.getvalue()


def test_a_recording_becomes_text(local, model):  # noqa: F811
    assert local.get(URL).json() == {"ready": True, "problem": None, "max_seconds": 300}
    answer = local.post(URL, content=b"sound", headers=WEBM)
    assert answer.json() == {"text": "Fix the login page."} and model.heard == [(b"sound", "audio/webm")]


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_the_hosted_app_refuses_before_it_reads_anything(local, model, monkeypatch, method):  # noqa: F811
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    answer = local.request(method, URL, headers=WEBM, content=b"sound" if method == "POST" else None)
    assert answer.status_code == 403 and "LOCAL_ONLY" in answer.json()["detail"] and model.heard == [] and model.warmed == 0


def test_only_local_cortex_lets_the_page_use_the_microphone(local, monkeypatch):  # noqa: F811
    assert "microphone=(self)" in local.get("/").headers["Permissions-Policy"]
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    assert local.get("/").headers["Permissions-Policy"] == "geolocation=(self), microphone=(), camera=()"


@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Origin": "http://127.0.0.1:9999"}, {"Host": "evil.example"}, {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}])
def test_other_pages_can_not_use_it(local, model, headers):  # noqa: F811
    answer = local.post(URL, content=b"sound", headers={**WEBM, **headers})
    assert answer.status_code == 403 and "Dictate" in answer.json()["detail"] and model.heard == []
    assert local.get(URL, headers=headers).status_code == 403 and model.warmed == 0


def test_another_computer_can_not_use_it(model):
    with TestClient(api.app, base_url="http://127.0.0.1", client=("192.168.1.20", 5000)) as other:
        assert other.post(URL, content=b"sound", headers=WEBM).status_code == 403 and model.heard == []


@pytest.mark.parametrize("kind", ["", "text/plain", "audio/mpegurl", "application/x-mpegurl", "application/json", "image/png", "audio/ogg"])
def test_other_content_is_refused(local, model, kind):  # noqa: F811
    assert local.post(URL, content=b"#EXTM3U", headers={"Content-Type": kind}).status_code == 415 and model.heard == []


@pytest.mark.parametrize("kind", speech.FORMATS)
def test_what_browsers_record_is_taken(local, model, kind):  # noqa: F811
    assert local.post(URL, content=b"x", headers={"Content-Type": kind.upper()}).status_code == 200 and model.heard == [(b"x", kind)]


def test_empty_and_too_large(local, model, monkeypatch):  # noqa: F811
    assert local.post(URL, content=b"", headers=WEBM).status_code == 400
    monkeypatch.setattr(api, "MAX_BYTES", 1000)
    assert local.post(URL, content=b"x" * 1000, headers=WEBM).status_code == 200
    refused = local.post(URL, content=iter([b"x" * 600, b"x" * 600]), headers=WEBM)  # without a Content-Length
    assert refused.status_code == 413 and "5 minutes" in refused.json()["detail"] and len(model.heard) == 1


@pytest.mark.parametrize("error, status", [(speech.BadAudio("Bad."), 400), (speech.TooLong(), 413), (speech.NotSetUp(), 503), (speech.SpeechError("Broken."), 503)])
def test_problems_are_explained(local, model, error, status):  # noqa: F811
    model.text = error
    answer = local.post(URL, content=b"x", headers=WEBM)
    assert answer.status_code == status and answer.json() == {"detail": str(error)}


def test_without_the_model_it_says_what_to_do_and_asks_nobody_else(local, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(api, "dictation", speech.Dictation(tmp_path / "missing"))
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("the network was used"))
    ready = local.get(URL).json()
    assert not ready["ready"] and "setup_dictation.py" in ready["problem"]
    answer = local.post(URL, content=b"x", headers=WEBM)
    assert answer.status_code == 503 and "setup_dictation.py" in answer.json()["detail"]


def test_a_missing_library_or_file_means_not_set_up(monkeypatch, tmp_path):
    for name in speech.MODEL_FILES:
        (tmp_path / name).write_text("x")
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    assert "setup_dictation.py" in speech.Dictation(tmp_path).problem()
    (tmp_path / "tokenizer.json").unlink()  # the library would download one
    with pytest.raises(speech.NotSetUp):
        speech.Dictation(tmp_path).transcribe(b"x", "audio/webm")


def test_nothing_is_written_to_disk_or_logged(local, model, monkeypatch, caplog):  # noqa: F811
    for name in ("mkstemp", "TemporaryFile", "NamedTemporaryFile", "SpooledTemporaryFile", "mkdtemp"):
        monkeypatch.setattr(tempfile, name, lambda *a, **k: pytest.fail("a temporary file"))
    with caplog.at_level("DEBUG"):
        assert local.post(URL, content=b"SECRET-SOUND" * 200_000, headers=WEBM).status_code == 200  # more than a form would keep in memory
    assert "login page" not in caplog.text and "SECRET-SOUND" not in caplog.text


# -- the decoder, and how the model is used ---------------------------------------------------------------


@pytest.fixture
def libraries():
    pytest.importorskip("av", reason="requirements-local.txt is not installed")
    pytest.importorskip("faster_whisper")


def test_decoding(libraries):
    samples = speech.decode(sound(1.0), "audio/wav")
    assert samples.dtype == "float32" and abs(len(samples) - speech.SAMPLE_RATE) < 200 and 0.2 < abs(samples).max() < 0.4


def test_a_long_recording_is_refused(libraries, monkeypatch):
    monkeypatch.setattr(speech, "MAX_SECONDS", 1)
    assert len(speech.decode(sound(2, 8000), "audio/wav"))
    with pytest.raises(speech.TooLong):
        speech.decode(sound(12, 8000), "audio/wav")


@pytest.mark.parametrize("kind", ["audio/webm", "audio/mp4", "audio/wav"])
def test_only_the_named_format_is_opened(libraries, kind, tmp_path):
    """A playlist would make the decoder open other files or addresses."""
    (tmp_path / "secret.wav").write_bytes(sound(0.2))
    playlist = f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nfile://{tmp_path}/secret.wav\n#EXT-X-ENDLIST\n".encode()
    for content in (playlist, b"ffconcat version 1.0\nfile secret.wav\n", b"nonsense", sound(0.2)[:30]):
        with pytest.raises(speech.BadAudio):
            speech.decode(content, kind)
    if kind != "audio/wav":
        with pytest.raises(speech.BadAudio):  # it would be read if the format were guessed
            speech.decode(sound(0.2), kind)


def test_the_format_is_always_named(libraries, monkeypatch):
    import av

    given = []
    monkeypatch.setattr(av, "open", lambda file, **options: given.append(options.get("format")) or (_ for _ in ()).throw(ValueError()))
    for kind in speech.FORMATS:
        with pytest.raises(speech.BadAudio):
            speech.decode(b"x", kind)
    assert given == list(speech.FORMATS.values()) and set(given) == {"matroska", "mp4", "wav"}


def test_the_model_part_writes_and_logs_nothing(libraries, monkeypatch, tmp_path, caplog):
    import builtins
    import faster_whisper

    class Model:
        def __init__(self, *_, **__):
            self.fails = False

        def transcribe(self, *_, **__):
            if self.fails:
                raise MemoryError("SECRET WORDS")
            return iter([type("Part", (), {"text": "SECRET WORDS"})]), None

    monkeypatch.setattr(faster_whisper, "WhisperModel", Model)
    for name in speech.MODEL_FILES:
        (tmp_path / name).write_text("x")
    dictation = speech.Dictation(tmp_path)
    dictation.warm_up()
    real = builtins.open
    monkeypatch.setattr(builtins, "open", lambda file, mode="r", *a, **k: real(file, mode, *a, **k) if "r" in mode and "+" not in mode else pytest.fail(f"wrote {file}"))
    for name in ("mkstemp", "TemporaryFile", "NamedTemporaryFile", "SpooledTemporaryFile", "mkdtemp"):
        monkeypatch.setattr(tempfile, name, lambda *a, **k: pytest.fail("a temporary file"))
    with caplog.at_level("DEBUG"):
        assert dictation.transcribe(sound(0.2), "audio/wav") == "SECRET WORDS"
        dictation._model.fails = True
        with pytest.raises(speech.SpeechError, match="could not be turned into text"):
            dictation.transcribe(sound(0.2), "audio/wav")
    assert "SECRET" not in caplog.text and "MemoryError" in caplog.text


def test_the_model_is_loaded_once_from_its_folder_only(libraries, monkeypatch, tmp_path):
    import faster_whisper

    made, asked = [], []

    class Model:
        def __init__(self, path, **options):
            made.append((path, options))

        def transcribe(self, samples, **options):
            asked.append(options)
            return iter([type("Part", (), {"text": t}) for t in (" Hello  there.", " Bye.")]), None

    monkeypatch.setattr(faster_whisper, "WhisperModel", Model)
    for name in speech.MODEL_FILES:
        (tmp_path / name).write_text("x")
    dictation = speech.Dictation(tmp_path)
    dictation.warm_up()
    assert [dictation.transcribe(sound(0.2), "audio/wav") for _ in range(2)] == ["Hello there. Bye."] * 2
    ((path, options),) = made
    assert path == str(tmp_path) and options["local_files_only"] is True and options["device"] == "cpu" and asked[0]["language"] == "en"
