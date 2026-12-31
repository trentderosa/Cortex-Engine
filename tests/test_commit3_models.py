# tests/test_commit3_models.py
"""Tests for Commit 3 contract: list_models, /models endpoint, _resolve_model, cloud-model guards."""

import json
from unittest.mock import MagicMock

import httpx
import pytest

from cortex_engine.core.config import LLMSettings
from cortex_engine.core.llm_wrapper import (
    LLMError,
    LLMRemoteModelRefused,
    LLMTimeout,
    LLMUnavailable,
    OllamaBackend,
    OpenAIBackend,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_settings(**overrides) -> LLMSettings:
    """Build LLMSettings with safe test defaults; caller can override any field."""
    defaults = dict(
        provider="ollama",
        model="llama3",
        ollama_base_url="http://localhost:11434",
        ollama_timeout=10,
        ollama_num_ctx=4096,
        local_only=True,
    )
    defaults.update(overrides)
    return LLMSettings(**defaults)


def _recording_handler(
    *,
    tags_status: int = 200,
    tags_body: dict | None = None,
    tags_raw: str | None = None,
    show_status: int = 200,
    show_body: dict | None = None,
    show_raw: str | None = None,
    transport_exc: Exception | None = None,
):
    """Return (handler_fn, request_log).

    *handler_fn* is an httpx transport handler that records every request.
    *request_log* is a list of dicts with keys ``path`` and ``body``.
    """
    log: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except (json.JSONDecodeError, ValueError):
                body = request.content.decode("utf-8", errors="replace")
        log.append({"path": request.url.path, "body": body})

        if transport_exc is not None:
            raise transport_exc

        path = request.url.path

        if path == "/api/tags":
            if tags_raw is not None:
                return httpx.Response(tags_status, text=tags_raw)
            return httpx.Response(tags_status, json=tags_body if tags_body is not None else {"models": []})

        if path == "/api/show":
            if show_raw is not None:
                return httpx.Response(show_status, text=show_raw)
            return httpx.Response(show_status, json=show_body if show_body is not None else {})

        return httpx.Response(404, json={"error": "not found"})

    return handler, log


# ---------------------------------------------------------------------------
# 1. OllamaBackend.list_models
# ---------------------------------------------------------------------------


class TestOllamaListModels:
    """OllamaBackend.list_models contract."""

    def test_cloud_model_name_excluded_and_never_sent_to_api_show(self):
        """A model whose name matches is_cloud_model_name is excluded from the result
        and /api/show is never called for it."""
        handler, log = _recording_handler(
            tags_body={
                "models": [
                    {"name": "gpt-oss:120b-cloud"},
                    {"name": "llama3"},
                ]
            },
            show_body={},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert "gpt-oss:120b-cloud" not in result
        assert "llama3" in result
        # /api/show must never be called with the cloud model name
        show_calls = [e for e in log if e["path"] == "/api/show"]
        for call in show_calls:
            assert call["body"].get("model") != "gpt-oss:120b-cloud"

    def test_remote_host_in_tags_entry_excluded(self):
        """An entry with a non-empty remote_host field is excluded."""
        handler, log = _recording_handler(
            tags_body={
                "models": [
                    {"name": "llama3", "remote_host": "10.0.0.5"},
                    {"name": "safe-model"},
                ]
            },
            show_body={},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert "llama3" not in result
        assert "safe-model" in result

    def test_remote_model_in_tags_entry_excluded(self):
        """An entry with a non-empty remote_model field is excluded."""
        handler, log = _recording_handler(
            tags_body={
                "models": [
                    {"name": "llama3", "remote_model": "some-remote"},
                    {"name": "safe-model"},
                ]
            },
            show_body={},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert "llama3" not in result
        assert "safe-model" in result

    def test_remote_host_only_in_api_show_excluded(self):
        """Even if the tags entry looks clean, /api/show revealing remote_host causes exclusion."""
        handler, log = _recording_handler(
            tags_body={"models": [{"name": "sneaky-model"}]},
            show_body={"remote_host": "192.168.1.100"},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert "sneaky-model" not in result

    def test_embedding_only_model_excluded(self):
        """A model whose capabilities list is non-empty and lacks 'completion' is excluded."""
        handler, log = _recording_handler(
            tags_body={
                "models": [
                    {"name": "nomic-embed", "capabilities": ["embedding"]},
                    {"name": "llama3"},
                ]
            },
            show_body={},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert "nomic-embed" not in result
        assert "llama3" in result

    def test_missing_capabilities_kept(self):
        """A model entry without a 'capabilities' key is kept."""
        handler, log = _recording_handler(
            tags_body={"models": [{"name": "llama3"}]},
            show_body={},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert "llama3" in result

    def test_empty_capabilities_list_kept(self):
        """A model with capabilities=[] (empty list) is kept."""
        handler, log = _recording_handler(
            tags_body={"models": [{"name": "llama3", "capabilities": []}]},
            show_body={},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert "llama3" in result

    def test_sorted_unique_output(self):
        """Result is sorted alphabetically and contains no duplicates."""
        handler, log = _recording_handler(
            tags_body={
                "models": [
                    {"name": "zeta"},
                    {"name": "alpha"},
                    {"name": "zeta"},
                    {"name": "beta"},
                ]
            },
            show_body={},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert result == sorted(set(result))
        assert result == ["alpha", "beta", "zeta"]

    def test_non_dict_entries_skipped(self):
        """Entries that are not dicts are silently skipped."""
        handler, log = _recording_handler(
            tags_body={"models": ["string-entry", 42, None, {"name": "valid"}]},
            show_body={},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert result == ["valid"]

    def test_entry_without_name_skipped(self):
        """Entries missing the 'name' key are skipped."""
        handler, log = _recording_handler(
            tags_body={"models": [{"model": "wrong-key"}, {"name": "good"}]},
            show_body={},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert result == ["good"]

    def test_entry_with_empty_name_skipped(self):
        """Entries with name='' are skipped."""
        handler, log = _recording_handler(
            tags_body={"models": [{"name": ""}, {"name": "good"}]},
            show_body={},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert result == ["good"]

    def test_models_key_missing_returns_empty(self):
        """If the response body has no 'models' key, return []."""
        handler, log = _recording_handler(tags_body={"data": []})
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert result == []

    def test_models_key_not_a_list_returns_empty(self):
        """If 'models' is not a list, return []."""
        handler, log = _recording_handler(tags_body={"models": "not-a-list"})
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert result == []

    def test_non_200_raises_llm_error(self):
        """A non-200 response from /api/tags raises LLMError."""
        handler, log = _recording_handler(tags_status=500, tags_body={"error": "internal"})
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        with pytest.raises(LLMError):
            backend.list_models()

    def test_timeout_raises_llm_timeout(self):
        """httpx.TimeoutException during /api/tags raises LLMTimeout."""
        handler, log = _recording_handler(
            transport_exc=httpx.ReadTimeout("timed out")
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        with pytest.raises(LLMTimeout):
            backend.list_models()

    def test_http_error_raises_llm_unavailable(self):
        """httpx.ConnectError during /api/tags raises LLMUnavailable."""
        handler, log = _recording_handler(
            transport_exc=httpx.ConnectError("connection refused")
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        with pytest.raises(LLMUnavailable):
            backend.list_models()

    def test_malformed_json_body_raises_llm_error(self):
        """A non-JSON response body raises LLMError."""
        handler, log = _recording_handler(tags_raw="<html>not json</html>")
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        with pytest.raises(LLMError):
            backend.list_models()

    def test_json_body_not_a_dict_raises_llm_error(self):
        """A JSON body that is a list (not dict) raises LLMError."""
        handler, log = _recording_handler(tags_raw="[1, 2, 3]")
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        with pytest.raises(LLMError):
            backend.list_models()

    def test_list_models_never_calls_api_chat(self):
        """list_models must only call /api/tags and /api/show, never /api/chat."""
        handler, log = _recording_handler(
            tags_body={"models": [{"name": "llama3"}]},
            show_body={},
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        backend.list_models()

        paths = [e["path"] for e in log]
        assert "/api/chat" not in paths
        assert "/api/tags" in paths

    def test_broken_model_skipped_others_kept(self):
        """If _ensure_model raises LLMError for one model, that model is skipped but others survive."""
        call_count = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/tags":
                return httpx.Response(
                    200,
                    json={"models": [{"name": "broken"}, {"name": "good"}]},
                )
            if path == "/api/show":
                call_count["n"] += 1
                body = json.loads(request.content)
                if body.get("model") == "broken":
                    return httpx.Response(500, json={"error": "internal"})
                return httpx.Response(200, json={})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        result = backend.list_models()

        assert "broken" not in result
        assert "good" in result

    def test_llm_unavailable_from_show_reraised(self):
        """If _ensure_model raises LLMUnavailable (Ollama down mid-list), it propagates."""
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "llama3"}]})
            if path == "/api/show":
                raise httpx.ConnectError("connection refused")
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        with pytest.raises(LLMUnavailable):
            backend.list_models()

    def test_llm_timeout_from_show_reraised(self):
        """If _ensure_model raises LLMTimeout, it propagates."""
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "llama3"}]})
            if path == "/api/show":
                raise httpx.ReadTimeout("timed out")
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        with pytest.raises(LLMTimeout):
            backend.list_models()


# ---------------------------------------------------------------------------
# 2. OpenAIBackend.list_models
# ---------------------------------------------------------------------------


class TestOpenAIListModels:
    """OpenAIBackend.list_models returns the static constant with no network call."""

    def test_menu_order_without_network(self):
        from cortex_engine.core.llm_wrapper import OPENAI_MODELS

        backend = OpenAIBackend(
            _make_settings(provider="openai", local_only=False, model="gpt-6-luna"), api_key="sk-test-dummy"
        )
        backend._client = None  # any API use would raise AttributeError
        assert backend.list_models() == list(OPENAI_MODELS)

    def test_configured_model_is_listed(self):
        backend = OpenAIBackend(
            _make_settings(provider="openai", local_only=False, model="custom-model"), api_key="sk-test-dummy"
        )
        assert backend.list_models()[-1] == "custom-model"


# ---------------------------------------------------------------------------
# 3. LLMWrapper.list_models
# ---------------------------------------------------------------------------


class TestLLMWrapperListModels:
    """LLMWrapper.list_models delegates to the backend."""

    def test_delegates_to_backend(self):
        from cortex_engine.core.llm_wrapper import LLMWrapper

        mock_backend = MagicMock()
        mock_backend.list_models.return_value = ["alpha", "beta"]

        wrapper = LLMWrapper(backend=mock_backend)

        result = wrapper.list_models()

        assert result == ["alpha", "beta"]
        mock_backend.list_models.assert_called_once()


# ---------------------------------------------------------------------------
# 4. API: SUPPORTED_MODELS removed
# ---------------------------------------------------------------------------


class TestSupportedModelsRemoved:
    """SUPPORTED_MODELS must no longer exist in cortex_engine.api."""

    def test_supported_models_not_in_api_module(self):
        from cortex_engine import api

        assert not hasattr(api, "SUPPORTED_MODELS"), (
            "SUPPORTED_MODELS should have been removed from api.py"
        )


# ---------------------------------------------------------------------------
# 5. GET /models endpoint
# ---------------------------------------------------------------------------


class TestModelsEndpoint:
    """GET /models returns the expected shape and handles errors."""

    def test_response_shape(self, client, monkeypatch):
        """Response contains models, default, provider, local_only."""
        from cortex_engine import api

        monkeypatch.setattr(
            api.llm, "list_models", lambda: ["llama3", "mistral"]
        )

        resp = client.get("/models")

        assert resp.status_code == 200
        body = resp.json()
        assert "models" in body
        assert "default" in body
        assert "provider" in body
        assert "local_only" in body
        assert isinstance(body["models"], list)
        assert isinstance(body["default"], str)
        assert isinstance(body["provider"], str)
        assert isinstance(body["local_only"], bool)

    def test_default_is_default_model_when_listed(self, client, monkeypatch):
        """When DEFAULT_MODEL appears in the list, 'default' equals DEFAULT_MODEL."""
        from cortex_engine import api

        monkeypatch.setattr(
            api.llm, "list_models", lambda: ["llama3", "mistral"]
        )
        monkeypatch.setattr(api, "DEFAULT_MODEL", "llama3")

        resp = client.get("/models")

        assert resp.status_code == 200
        assert resp.json()["default"] == "llama3"

    def test_default_falls_back_to_latest_suffix(self, client, monkeypatch):
        """When DEFAULT_MODEL is absent but DEFAULT_MODEL+':latest' is present, use that."""
        from cortex_engine import api

        monkeypatch.setattr(
            api.llm, "list_models", lambda: ["llama3:latest", "mistral"]
        )
        monkeypatch.setattr(api, "DEFAULT_MODEL", "llama3")

        resp = client.get("/models")

        assert resp.status_code == 200
        assert resp.json()["default"] == "llama3:latest"

    def test_llm_error_returns_http_error(self, client, monkeypatch):
        """When list_models raises LLMError, the endpoint returns the mapped HTTP error."""
        from cortex_engine import api
        from cortex_engine.core.llm_wrapper import LLMUnavailable

        def boom():
            raise LLMUnavailable()

        monkeypatch.setattr(api.llm, "list_models", boom)

        resp = client.get("/models")

        assert resp.status_code == 503


# ---------------------------------------------------------------------------
# 6. _resolve_model helper
# ---------------------------------------------------------------------------


class TestResolveModel:
    """_resolve_model enforces model validity before any conversation is created."""

    def test_blank_returns_default_model(self, client, monkeypatch):
        from cortex_engine import api

        monkeypatch.setattr(api, "DEFAULT_MODEL", "llama3")

        result = api._resolve_model(None)
        assert result == "llama3"

        result = api._resolve_model("")
        assert result == "llama3"

        result = api._resolve_model("   ")
        assert result == "llama3"

    def test_openai_provider_rejects_unknown_model(self, client, monkeypatch):
        from cortex_engine import api
        from fastapi import HTTPException

        monkeypatch.setattr(api.llm, "provider", "openai")

        with pytest.raises(HTTPException) as exc_info:
            api._resolve_model("llama3")

        assert exc_info.value.status_code == 400
        assert "Unsupported model" in str(exc_info.value.detail)

    def test_openai_provider_accepts_known_model(self, client, monkeypatch):
        from cortex_engine import api

        monkeypatch.setattr(api.llm, "provider", "openai")

        assert api._resolve_model("gpt-6-luna") == "gpt-6-luna"

    @pytest.mark.parametrize("model", ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4.1-mini"])
    def test_retired_openai_models_are_refused(self, client, monkeypatch, model):
        from cortex_engine import api
        from fastapi import HTTPException

        monkeypatch.setattr(api.llm, "provider", "openai")
        with pytest.raises(HTTPException) as info:
            api._resolve_model(model)
        assert info.value.status_code == 400

    def test_ollama_provider_rejects_cloud_model(self, client, monkeypatch):
        from cortex_engine import api
        from fastapi import HTTPException

        monkeypatch.setattr(api.llm, "provider", "ollama")

        with pytest.raises(HTTPException) as exc_info:
            api._resolve_model("gpt-oss:120b-cloud")

        assert exc_info.value.status_code == 400

    def test_ollama_provider_accepts_local_model(self, client, monkeypatch):
        from cortex_engine import api

        monkeypatch.setattr(api.llm, "provider", "ollama")

        result = api._resolve_model("llama3")
        assert result == "llama3"


# ---------------------------------------------------------------------------
# 7. /chat and /chat/stream with cloud model → 400, no LLM call, no conversation
# ---------------------------------------------------------------------------


class TestChatCloudModelGuard:
    """/chat and /chat/stream reject cloud models with 400 before any side effect."""

    def test_chat_cloud_model_returns_400(self, client, make_user, monkeypatch):
        from cortex_engine import api

        user = make_user()
        monkeypatch.setattr(api.llm, "provider", "ollama")

        # Spy on the backend to prove it is never called
        mock_chat = MagicMock(side_effect=AssertionError("LLM.chat must not be called"))
        monkeypatch.setattr(api.llm._backend, "chat", mock_chat)

        resp = client.post(
            "/chat",
            json={"message": "hello", "model": "gpt-oss:120b-cloud"},
            headers=user["headers"],
        )

        assert resp.status_code == 400
        mock_chat.assert_not_called()

    def test_chat_stream_cloud_model_returns_400(self, client, make_user, monkeypatch):
        from cortex_engine import api

        user = make_user()
        monkeypatch.setattr(api.llm, "provider", "ollama")

        mock_stream = MagicMock(
            side_effect=AssertionError("LLM.chat_stream must not be called")
        )
        monkeypatch.setattr(api.llm._backend, "chat_stream", mock_stream)

        resp = client.post(
            "/chat/stream",
            json={"message": "hello", "model": "gpt-oss:120b-cloud"},
            headers=user["headers"],
        )

        assert resp.status_code == 400
        mock_stream.assert_not_called()

    @pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
    def test_cloud_model_creates_no_conversation(self, client, make_user, monkeypatch, path):
        from cortex_engine import api

        user = make_user()
        created = MagicMock(side_effect=AssertionError("conversation must not be created"))
        monkeypatch.setattr(api.storage, "create_conversation", created)
        resp = client.post(
            path, json={"message": "hello", "model": "gpt-oss:120b-cloud"}, headers=user["headers"]
        )
        assert resp.status_code == 400
        created.assert_not_called()


# ---------------------------------------------------------------------------
# 8. Ollama down → LLMUnavailable and /models 503
# ---------------------------------------------------------------------------


class TestOllamaDown:
    """When Ollama is unreachable, errors propagate correctly."""

    def test_list_models_raises_llm_unavailable(self):
        handler, _ = _recording_handler(
            transport_exc=httpx.ConnectError("connection refused")
        )
        transport = httpx.MockTransport(handler)
        backend = OllamaBackend(_make_settings(), transport=transport)

        with pytest.raises(LLMUnavailable):
            backend.list_models()

    def test_models_endpoint_returns_503(self, client, monkeypatch):
        from cortex_engine import api
        from cortex_engine.core.llm_wrapper import LLMUnavailable

        def boom():
            raise LLMUnavailable()

        monkeypatch.setattr(api.llm, "list_models", boom)

        resp = client.get("/models")

        assert resp.status_code == 503

# ===========================================================================
# Lead additions (Claude)
# ===========================================================================


def test_selected_model_reaches_the_backend(client, make_user, monkeypatch):
    from cortex_engine import api

    seen = []
    monkeypatch.setattr(api.llm._backend, "chat", lambda m, t, n, model, **_: seen.append(model) or "ok")
    resp = client.post("/chat", json={"message": "hello", "model": "llama3.2:latest"}, headers=make_user()["headers"])
    assert resp.status_code == 200
    # Answer AND title generation: a title must not load a second model.
    assert seen == ["llama3.2:latest", "llama3.2:latest"]


def test_listing_uses_short_timeouts():
    """A hung Ollama must not hold the model menu for the (long) chat timeout."""
    timeouts = {}

    def handler(request):
        timeouts[request.url.path] = request.extensions["timeout"]["read"]
        return httpx.Response(200, json={"models": [{"name": "llama3"}]} if request.url.path == "/api/tags" else {})

    OllamaBackend(_make_settings(ollama_timeout=180), transport=httpx.MockTransport(handler)).list_models()
    assert timeouts == {"/api/tags": 10, "/api/show": 10}


def test_page_has_no_hard_coded_model_options_and_hides_web_search(client):
    html = client.get("/").text
    assert "<option value=\"gpt" not in html
    assert '<label id="webSearchToggle" class="toggle" style="display:none"><input id="webSearch" type="checkbox" disabled>' in html
    assert "if (!webAvailable || !navigator.geolocation) return;" in html
    assert "if (!webAvailable || !navigator.geolocation) return null;" in html


def test_health_reports_what_the_ui_needs_to_hide_web_search(client):
    body = client.get("/health").json()
    assert body["local_only"] is True
    assert body["web_search_provider"] == "disabled"
