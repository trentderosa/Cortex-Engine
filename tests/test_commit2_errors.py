# tests/test_commit2_errors.py
"""Tests for Commit 2: error handling, streaming, live updates, log safety."""

import json
import logging
import os
import re
from unittest.mock import MagicMock

import pytest

import cortex_engine.api as api
from cortex_engine.core.config import resolve_live_updates_enabled
from cortex_engine.core.llm_wrapper import (
    LLMError,
    LLMEmptyResponse,
    LLMModelMissing,
    LLMRateLimited,
    LLMRemoteModelRefused,
    LLMTimeout,
    LLMUnavailable,
    LLMUnsupported,
    LLMAuthError,
    LLMBadRequest,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SECRET = "SUPER-SECRET-PROMPT-XYZ-789"


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    """Parse SSE text into a list of (event_type, data_dict)."""
    events: list[tuple[str, dict]] = []
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        event_type = None
        data_str = None
        for line in block.split("\n"):
            if line.startswith("event: "):
                event_type = line[len("event: ") :]
            elif line.startswith("data: "):
                data_str = line[len("data: ") :]
        if event_type and data_str:
            events.append((event_type, json.loads(data_str)))
    return events


class FakeLLM:
    """Configurable fake LLM for injection into api.chat_service.llm."""

    def __init__(
        self,
        *,
        chat_response: str = "ok",
        chat_error: Exception | None = None,
        stream_tokens: list[str] | None = None,
        stream_error: Exception | None = None,
        stream_error_after: int = 0,
        provider: str = "ollama",
        model: str = "qwen4:35b-a3b",
    ):
        self.provider = provider
        self.model = model
        self._chat_response = chat_response
        self._chat_error = chat_error
        self._stream_tokens = stream_tokens or []
        self._stream_error = stream_error
        self._stream_error_after = stream_error_after
        self.chat_call_count = 0
        self.chat_stream_call_count = 0

    def chat(self, messages, temperature=0.2, max_tokens=2048, model=None, effort=None):
        self.chat_call_count += 1
        if self._chat_error:
            raise self._chat_error
        return self._chat_response

    def chat_stream(self, messages, temperature=0.2, max_tokens=2048, model=None, effort=None):
        self.chat_stream_call_count += 1
        if self._stream_error and not self._stream_tokens:
            raise self._stream_error  # fails before producing any token
        for i, token in enumerate(self._stream_tokens):
            yield token
            if self._stream_error and i >= self._stream_error_after:
                raise self._stream_error


class FakeImageLLM:
    """Fake LLM that only supports generate_image (for /image tests)."""

    provider = "ollama"
    model = "qwen4:35b-a3b"

    has_efforts = False

    def __init__(self, image_error: Exception | None = None):
        self._image_error = image_error

    def generate_image(self, *args, **kwargs):
        if self._image_error:
            raise self._image_error
        return b"fake-image-bytes"

    def chat(self, messages, temperature=0.2, max_tokens=2048, model=None, effort=None):
        return "ok"

    def chat_stream(self, messages, temperature=0.2, max_tokens=2048, model=None, effort=None):
        yield "ok"


# ---------------------------------------------------------------------------
# 1. Parametrized: each LLMError subclass on /chat maps to correct status + message
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc_factory, expected_status, expected_detail",
    [
        (lambda: LLMUnavailable(), 503, "Language model is unavailable"),
        (lambda: LLMTimeout(), 504, "Language model timed out"),
        (lambda: LLMModelMissing("qwen4:35b"), 503, "qwen4:35b"),
        (lambda: LLMUnsupported(), 400, "Unsupported operation"),
        (lambda: LLMAuthError(), 502, "Authentication failed"),
        (lambda: LLMRateLimited(), 429, "Rate limited"),
        (lambda: LLMBadRequest(), 400, "Bad request"),
        (lambda: LLMEmptyResponse(), 502, "Empty response"),
        (lambda: LLMRemoteModelRefused("llama3"), 400, "llama3"),
    ],
    ids=[
        "LLMUnavailable",
        "LLMTimeout",
        "LLMModelMissing",
        "LLMUnsupported",
        "LLMAuthError",
        "LLMRateLimited",
        "LLMBadRequest",
        "LLMEmptyResponse",
        "LLMRemoteModelRefused",
    ],
)
def test_chat_llm_error_subclass_maps_to_status_and_message(
    client, make_user, monkeypatch, exc_factory, expected_status, expected_detail
):
    """Each LLMError subclass raised by the LLM is caught and returned as the
    corresponding HTTP status code with user_message as the detail."""
    user = make_user()
    exc = exc_factory()
    fake = FakeLLM(chat_error=exc)
    monkeypatch.setattr(api.chat_service, "llm", fake)

    resp = client.post(
        "/chat",
        json={"message": "hello"},
        headers=user["headers"],
    )
    assert resp.status_code == expected_status == exc.status_code
    body = resp.json()
    assert body["detail"] == exc.user_message
    if expected_detail in ("qwen4:35b", "llama3"):
        assert expected_detail in body["detail"]


# ---------------------------------------------------------------------------
# 2. Unexpected RuntimeError on /chat -> 503 generic, no prompt in caplog
# ---------------------------------------------------------------------------


def test_chat_unexpected_exception_returns_503_generic(
    client, make_user, monkeypatch, caplog
):
    """A non-LLMError exception (e.g. RuntimeError) on /chat returns 503 with a
    generic message and does NOT leak the prompt text into logs."""
    user = make_user()
    fake = FakeLLM(chat_error=RuntimeError(f"internal: {SECRET}"))
    monkeypatch.setattr(api.chat_service, "llm", fake)

    with caplog.at_level(logging.DEBUG):
        resp = client.post(
            "/chat",
            json={"message": SECRET},
            headers=user["headers"],
        )

    assert resp.status_code == 503
    body = resp.json()
    assert body["detail"] == "Temporary server issue. Please try again."
    # Logs must not contain the secret prompt text
    full_log = caplog.text
    assert SECRET not in full_log


# ---------------------------------------------------------------------------
# 3. /image path -> 400 with local-only message
# ---------------------------------------------------------------------------


def test_image_path_llm_unsupported_returns_400(client, make_user, monkeypatch):
    """A message starting with '/image ' that triggers LLMUnsupported from
    generate_image returns 400 with the local-only message."""
    user = make_user()
    error = LLMUnsupported(
        "Image generation is not available in local-only mode."
    )
    fake_image = FakeImageLLM(image_error=error)
    monkeypatch.setattr(api, "llm", fake_image)

    resp = client.post(
        "/chat",
        json={"message": "/image a sunset over mountains"},
        headers=user["headers"],
    )
    assert resp.status_code == 400
    body = resp.json()
    assert "Image generation is not available" in body["detail"]


# ---------------------------------------------------------------------------
# 4. /chat/stream mid-stream LLMError after 2 tokens
# ---------------------------------------------------------------------------


def test_chat_stream_error_after_tokens_partial_true_no_done_no_persist(
    client, make_user, monkeypatch
):
    """When an LLMError occurs mid-stream after tokens have been yielded:
    - events are token, token, error (with partial=true)
    - NO done event
    - NO messages persisted for that conversation turn
    """
    user = make_user()
    error = LLMTimeout()
    fake = FakeLLM(
        stream_tokens=["Hel", "lo"],
        stream_error=error,
        stream_error_after=1,  # error after yielding index 1 (2 tokens)
    )
    monkeypatch.setattr(api.chat_service, "llm", fake)

    resp = client.post(
        "/chat/stream",
        json={"message": "tell me a story"},
        headers=user["headers"],
    )
    assert resp.status_code == 200

    events = _parse_sse(resp.text)
    event_types = [e[0] for e in events]

    # meta first, then exactly 2 token events, then 1 error event
    assert event_types == ["meta", "token", "token", "error"]

    # Error event data
    error_data = events[3][1]
    assert error_data["partial"] is True
    assert error_data["status"] == 504
    assert error_data["detail"] == error.user_message

    # No done event
    assert "done" not in event_types

    # Verify no messages persisted: get conversation_id from meta event
    meta_data = events[0][1]
    conv_id = meta_data.get("conversation_id")
    if conv_id:
        conv_resp = client.get(f"/conversations/{conv_id}", headers=user["headers"])
        assert conv_resp.status_code == 200
        messages = conv_resp.json().get("messages", [])
        # No user or assistant messages should be persisted for this turn
        assert len(messages) == 0


# ---------------------------------------------------------------------------
# 5. /chat/stream error before any token -> partial false
# ---------------------------------------------------------------------------


def test_chat_stream_error_before_any_token_partial_false(
    client, make_user, monkeypatch
):
    """When an LLMError occurs before any token is yielded:
    - events are error (with partial=false)
    - NO done event
    """
    user = make_user()
    error = LLMUnavailable()
    fake = FakeLLM(
        stream_tokens=[],
        stream_error=error,
        stream_error_after=0,
    )
    monkeypatch.setattr(api.chat_service, "llm", fake)

    resp = client.post(
        "/chat/stream",
        json={"message": "hello"},
        headers=user["headers"],
    )
    assert resp.status_code == 200

    events = _parse_sse(resp.text)
    event_types = [e[0] for e in events]

    # Should have error event only (no tokens, no done)
    assert "error" in event_types
    assert "done" not in event_types
    assert "token" not in event_types

    error_event = next(e for e in events if e[0] == "error")
    assert error_event[1]["partial"] is False
    assert error_event[1]["status"] == 503


# ---------------------------------------------------------------------------
# 6. LLMEmptyResponse with zero tokens -> retry once -> replace + done
# ---------------------------------------------------------------------------


def test_chat_stream_empty_response_retries_and_yields_replace_done(
    client, make_user, monkeypatch
):
    """LLMEmptyResponse with zero tokens yielded triggers exactly one retry
    via chat() and yields a replace event followed by done."""
    user = make_user()
    fake = FakeLLM(
        chat_response="Retried full answer",
        stream_tokens=[],
        stream_error=LLMEmptyResponse(),
        stream_error_after=0,
    )
    monkeypatch.setattr(api.chat_service, "llm", fake)

    resp = client.post(
        "/chat/stream",
        json={"message": "what is 2+2?"},
        headers=user["headers"],
    )
    assert resp.status_code == 200

    events = _parse_sse(resp.text)
    event_types = [e[0] for e in events]

    # Should have replace then done (no error)
    assert "replace" in event_types
    assert "done" in event_types
    assert "error" not in event_types

    # Verify the replace event contains the retried answer
    replace_event = next(e for e in events if e[0] == "replace")
    assert replace_event[1]["answer"] == "Retried full answer"

    # Verify chat() was called exactly once (the retry)
    assert fake.chat_call_count == 1


# ---------------------------------------------------------------------------
# 7. LLMUnavailable mid-stream is NOT retried (chat() never called)
# ---------------------------------------------------------------------------


def test_chat_stream_unavailable_midstream_not_retried(
    client, make_user, monkeypatch
):
    """LLMUnavailable raised mid-stream (after tokens) is re-raised immediately;
    chat() is never called as a fallback."""
    user = make_user()
    error = LLMUnavailable()
    fake = FakeLLM(
        stream_tokens=["Hi"],
        stream_error=error,
        stream_error_after=0,  # error after first token
    )
    monkeypatch.setattr(api.chat_service, "llm", fake)

    resp = client.post(
        "/chat/stream",
        json={"message": "hello"},
        headers=user["headers"],
    )
    assert resp.status_code == 200

    events = _parse_sse(resp.text)
    event_types = [e[0] for e in events]

    # Should have token then error (no replace, no done)
    assert "token" in event_types
    assert "error" in event_types
    assert "replace" not in event_types
    assert "done" not in event_types

    # chat() must NOT have been called (no retry for LLMUnavailable)
    assert fake.chat_call_count == 0


# ---------------------------------------------------------------------------
# 8. caplog during /chat and /chat/stream never contains secret message text
# ---------------------------------------------------------------------------


def test_caplog_chat_never_contains_secret(client, make_user, monkeypatch, caplog):
    """Logs during a /chat request never contain the user's message text."""
    user = make_user()
    fake = FakeLLM(chat_response="I cannot help with that.")
    monkeypatch.setattr(api.chat_service, "llm", fake)

    with caplog.at_level(logging.DEBUG):
        client.post(
            "/chat",
            json={"message": SECRET},
            headers=user["headers"],
        )

    assert SECRET not in caplog.text


def test_caplog_chat_stream_never_contains_secret(
    client, make_user, monkeypatch, caplog
):
    """Logs during a /chat/stream request never contain the user's message text."""
    user = make_user()
    fake = FakeLLM(stream_tokens=["Hello", " world"])
    monkeypatch.setattr(api.chat_service, "llm", fake)

    with caplog.at_level(logging.DEBUG):
        client.post(
            "/chat/stream",
            json={"message": SECRET},
            headers=user["headers"],
        )

    assert SECRET not in caplog.text


# ---------------------------------------------------------------------------
# 9. Validation error log has no input text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [{"nested": SECRET}, SECRET + "x" * (api.MAX_MESSAGE_CHARS + 1)],
    ids=["wrong-type", "too-long"],
)
@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_validation_error_log_has_no_input_text(client, make_user, caplog, path, message):
    """The rejected input contains SECRET; the log keeps only field locations and types."""
    user = make_user()
    with caplog.at_level(logging.DEBUG):
        resp = client.post(path, json={"message": message}, headers=user["headers"])
    assert resp.status_code == 422
    assert "validation_error" in caplog.text  # the log line really was emitted
    assert SECRET not in caplog.text
    assert SECRET not in resp.text


# ---------------------------------------------------------------------------
# 10. resolve_live_updates_enabled truth table
# ---------------------------------------------------------------------------


class TestResolveLiveUpdatesEnabled:
    """Truth table for resolve_live_updates_enabled."""

    @pytest.mark.parametrize(
        "env_value, local_only, expected",
        [
            # Explicit true values win over local_only
            ("true", True, True),
            ("True", True, True),
            ("TRUE", True, True),
            ("1", True, True),
            ("yes", True, True),
            ("Yes", True, True),
            ("on", True, True),
            ("ON", True, True),
            # Explicit false values win over local_only
            ("false", False, False),
            ("False", False, False),
            ("FALSE", False, False),
            ("0", False, False),
            ("no", False, False),
            ("No", False, False),
            ("off", False, False),
            ("OFF", False, False),
            # Unset or blank -> default is not local_only
            (None, True, False),  # local_only=True -> default OFF
            (None, False, True),  # local_only=False -> default ON
            ("", True, False),  # blank -> default OFF
            ("", False, True),  # blank -> default ON
            ("   ", True, False),  # whitespace -> default OFF
            ("   ", False, True),  # whitespace -> default ON
        ],
    )
    def test_valid_values(self, env_value, local_only, expected):
        env = {}
        if env_value is not None:
            env["LIVE_UPDATE_ENABLED"] = env_value
        result = resolve_live_updates_enabled(env, local_only)
        assert result is expected

    @pytest.mark.parametrize(
        "junk_value",
        ["maybe", "2", "enabled", "disabled", "tru", "flase", "yess", "!!", "01"],
    )
    def test_junk_raises_config_error(self, junk_value):
        """Junk values for LIVE_UPDATE_ENABLED raise LLMConfigError."""
        from cortex_engine.core.config import LLMConfigError

        env = {"LIVE_UPDATE_ENABLED": junk_value}
        with pytest.raises(LLMConfigError):
            resolve_live_updates_enabled(env, local_only=True)


# ---------------------------------------------------------------------------
# 11. /health exposes required fields
# ---------------------------------------------------------------------------


def test_health_exposes_required_fields(client, monkeypatch):
    """/health endpoint exposes local_only, llm_provider, llm_model,
    and live_updates_enabled with correct values under test env."""
    # Ensure the fake LLM attributes are set for health reporting
    fake = FakeLLM()
    monkeypatch.setattr(api, "llm", fake)

    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()

    assert "local_only" in body
    assert "llm_provider" in body
    assert "llm_model" in body
    assert "live_updates_enabled" in body

    # conftest sets LOCAL_ONLY=true and LIVE_UPDATE_ENABLED=false
    assert body["local_only"] is True
    assert body["llm_provider"] == "ollama"
    assert body["llm_model"] == "qwen4:35b-a3b"
    assert body["live_updates_enabled"] is False


# ---------------------------------------------------------------------------
# Additional edge-case: unexpected exception on /chat/stream -> 503 generic
# ---------------------------------------------------------------------------


def test_chat_stream_unexpected_exception_returns_503_generic(
    client, make_user, monkeypatch, caplog
):
    """A non-LLMError exception during /chat/stream produces an error event
    with status 503 and generic detail, and logs only the type name."""
    user = make_user()
    fake = FakeLLM(
        stream_tokens=["Hi"],
        stream_error=RuntimeError(f"crash: {SECRET}"),
        stream_error_after=0,
    )
    monkeypatch.setattr(api.chat_service, "llm", fake)

    with caplog.at_level(logging.DEBUG):
        resp = client.post(
            "/chat/stream",
            json={"message": SECRET},
            headers=user["headers"],
        )

    assert resp.status_code == 200  # SSE always returns 200
    events = _parse_sse(resp.text)
    event_types = [e[0] for e in events]

    assert "error" in event_types
    error_event = next(e for e in events if e[0] == "error")
    assert error_event[1]["status"] == 503
    assert error_event[1]["detail"] == "Temporary server issue. Please try again."
    assert error_event[1]["partial"] is True  # one token was yielded

    # Secret must not appear in logs
    assert SECRET not in caplog.text


# ---------------------------------------------------------------------------
# Additional: LLMEmptyResponse with tokens already yielded -> re-raise (no retry)
# ---------------------------------------------------------------------------


def test_chat_stream_empty_response_with_tokens_not_retried(
    client, make_user, monkeypatch
):
    """LLMEmptyResponse when tokens have already been yielded is re-raised
    (not retried), because the retry policy only applies when zero tokens
    have been yielded."""
    user = make_user()
    fake = FakeLLM(
        stream_tokens=["Partial"],
        stream_error=LLMEmptyResponse(),
        stream_error_after=0,  # error after first token yielded
    )
    monkeypatch.setattr(api.chat_service, "llm", fake)

    resp = client.post(
        "/chat/stream",
        json={"message": "hello"},
        headers=user["headers"],
    )
    assert resp.status_code == 200

    events = _parse_sse(resp.text)
    event_types = [e[0] for e in events]

    # Should have token then error (no replace, no done)
    assert "token" in event_types
    assert "error" in event_types
    assert "replace" not in event_types
    assert "done" not in event_types

    # chat() must NOT have been called
    assert fake.chat_call_count == 0

    # Error event should have partial=true
    error_event = next(e for e in events if e[0] == "error")
    assert error_event[1]["partial"] is True


# ===========================================================================
# Lead additions (Claude)
# ===========================================================================
import builtins  # noqa: E402
from pathlib import Path  # noqa: E402

import requests  # noqa: E402

from cortex_engine import cli as cli_module  # noqa: E402
from cortex_engine.core import config as cfg  # noqa: E402
from cortex_engine.jobs import updater  # noqa: E402


def test_local_only_default_disables_live_updates():
    assert cfg.resolve_live_updates_enabled({}, local_only=True) is False
    assert cfg.resolve_live_updates_enabled({}, local_only=False) is True
    assert cfg.resolve_live_updates_enabled({"LIVE_UPDATE_ENABLED": "true"}, local_only=True) is True  # explicit opt-in
    assert cfg.resolve_live_updates_enabled({"LIVE_UPDATE_ENABLED": " "}, local_only=True) is False


def test_worker_does_not_fetch_when_live_updates_disabled(monkeypatch):
    calls = []
    monkeypatch.setattr(cfg, "LIVE_UPDATES_ENABLED", False)
    monkeypatch.setattr(requests, "get", lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError("fetch")))
    monkeypatch.setattr(updater, "run_once", lambda *a, **k: calls.append("run_once"))
    updater.run_worker()
    assert calls == []


@pytest.mark.parametrize("explicit, expected_starts", [(None, 0), ("true", 1)])
def test_embedded_scheduler_follows_local_only_default(monkeypatch, explicit, expected_starts):
    """RUN_UPDATER_IN_API is on, so only the live-updates setting decides."""
    env = {} if explicit is None else {"LIVE_UPDATE_ENABLED": explicit}
    scheduler = MagicMock()
    monkeypatch.setenv("RUN_UPDATER_IN_API", "true")
    monkeypatch.setattr(api, "LIVE_UPDATES_ENABLED", cfg.resolve_live_updates_enabled(env, local_only=True))
    monkeypatch.setattr(api, "BackgroundScheduler", lambda: scheduler)
    monkeypatch.setattr(api, "embedded_scheduler", None)
    api.startup_live_updates()
    assert scheduler.start.call_count == expected_starts


@pytest.mark.parametrize("route", ["/knowledge", "/upload"])
def test_image_upload_maps_llm_error(client, make_user, monkeypatch, route):
    user = make_user()

    def fail(*a, **k):
        raise LLMUnavailable()

    monkeypatch.setattr(api.llm, "analyze_image", fail)
    data = {}
    if route == "/upload":
        conv = client.post("/conversations", json={}, headers=user["headers"])
        data = {"conversation_id": conv.json()["conversation_id"]}
    resp = client.post(
        route, files={"file": ("a.png", b"\x89PNG fake", "image/png")}, data=data, headers=user["headers"]
    )
    assert resp.status_code == LLMUnavailable().status_code
    assert resp.json()["detail"] == LLMUnavailable().user_message


def test_api_and_cli_no_longer_import_openai():
    for rel in ("cortex_engine/api.py", "cortex_engine/cli.py"):
        source = (Path(api.__file__).resolve().parents[1] / rel).read_text(encoding="utf-8")
        assert "import openai" not in source and "from openai" not in source, rel


def test_cli_prints_user_message_on_llm_error(monkeypatch, capsys):
    class FailingChat:
        def __init__(self, *a, **k):
            pass

        def ask(self, *a, **k):
            raise LLMUnavailable()

    monkeypatch.setattr(cli_module, "LLMWrapper", lambda *a, **k: object())
    monkeypatch.setattr(cli_module, "ChatService", FailingChat)
    monkeypatch.setattr(cli_module, "load_knowledge_chunks", lambda d: [("a.txt", "x")])
    monkeypatch.setattr("sys.argv", ["cli"])
    answers = iter(["what is in my notes about apollo?", "exit"])
    monkeypatch.setattr(builtins, "input", lambda prompt="": next(answers))
    cli_module.main()
    out = capsys.readouterr().out
    assert LLMUnavailable().user_message in out
    assert "OpenAI" not in out


def test_web_page_loads_nothing_from_external_hosts(client):
    """Opening the UI must not make the browser contact a third party (fonts, CDNs, analytics)."""
    html = client.get("/").text
    assert "<html" in html
    external = re.findall(r"""(?:src|href)\s*=\s*["'](?:https?:)?//[^"']+|url\(\s*["']?(?:https?:)?//[^)]+|@import[^;]+""", html)
    assert external == []
