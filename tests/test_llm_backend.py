# tests/test_llm_backend.py
"""Tests for config (A), error types (B), OllamaBackend (C), OpenAIBackend (D), LLMWrapper (E).

No network, no real .env, no real DB.
"""

import json
import os
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

from cortex_engine.core.config import (
    LLMConfigError,
    LLMSettings,
    resolve_llm_settings,
)
from cortex_engine.core.llm_wrapper import (
    LLMError,
    LLMUnavailable,
    LLMTimeout,
    LLMModelMissing,
    LLMUnsupported,
    LLMAuthError,
    LLMRateLimited,
    LLMBadRequest,
    LLMEmptyResponse,
    LLMRemoteModelRefused,
    LLMWrapper,
    OllamaBackend,
    OpenAIBackend,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _base_env(**overrides) -> dict[str, str]:
    """Minimal env dict that passes validation (local-only, ollama)."""
    env = {
        "LOCAL_ONLY": "true",
        "LLM_PROVIDER": "ollama",
        "OLLAMA_BASE_URL": "http://127.0.0.1:11434",
    }
    env.update(overrides)
    return env


def _mock_transport(handler):
    """Return an httpx.MockTransport wrapping *handler*."""
    return httpx.MockTransport(handler)


# ===========================================================================
# A) resolve_llm_settings
# ===========================================================================

class TestResolveLLMSettingsDefaults:
    def test_defaults_local_only_ollama(self):
        env = {"LOCAL_ONLY": "true", "LLM_PROVIDER": "ollama",
               "OLLAMA_BASE_URL": "http://127.0.0.1:11434"}
        s = resolve_llm_settings(env)
        assert s.local_only is True
        assert s.provider == "ollama"
        assert s.model == "qwen4:35b-a3b"
        assert s.ollama_base_url == "http://127.0.0.1:11434"
        assert s.ollama_num_ctx == 32768
        assert s.ollama_timeout == 180.0

    def test_defaults_openai_provider(self):
        env = {"LOCAL_ONLY": "false", "LLM_PROVIDER": "openai"}
        s = resolve_llm_settings(env)
        assert s.provider == "openai"
        assert s.model == "gpt-6-luna"
        assert s.local_only is False


class TestResolveLLMSettingsBoolParsing:
    @pytest.mark.parametrize("val", ["1", "true", "yes", "on", "True", "YES", "ON", "  true  "])
    def test_truthy_values(self, val):
        env = _base_env(LOCAL_ONLY=val)
        s = resolve_llm_settings(env)
        assert s.local_only is True

    @pytest.mark.parametrize("val", ["0", "false", "no", "off", "False", "NO", "OFF", " false "])
    def test_falsy_values(self, val):
        env = _base_env(LOCAL_ONLY=val, LLM_PROVIDER="ollama")
        s = resolve_llm_settings(env)
        assert s.local_only is False

    @pytest.mark.parametrize("val", ["maybe", "2", "truthy", "y", "n"])
    def test_invalid_bool_raises(self, val):
        env = _base_env(LOCAL_ONLY=val)
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)


class TestResolveLLMSettingsProvider:
    def test_invalid_provider_raises(self):
        env = _base_env(LLM_PROVIDER="anthropic")
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)

    def test_provider_case_insensitive(self):
        env = _base_env(LLM_PROVIDER="OLLAMA")
        s = resolve_llm_settings(env)
        assert s.provider == "ollama"

    def test_local_only_with_openai_raises(self):
        env = _base_env(LOCAL_ONLY="true", LLM_PROVIDER="openai")
        with pytest.raises(LLMConfigError, match="LOCAL_ONLY=true cannot be combined"):
            resolve_llm_settings(env)


class TestResolveLLMSettingsOllamaURL:
    def test_trailing_slash_stripped(self):
        env = _base_env(OLLAMA_BASE_URL="http://127.0.0.1:11434/")
        s = resolve_llm_settings(env)
        assert not s.ollama_base_url.endswith("/")

    def test_https_scheme_allowed(self):
        env = _base_env(OLLAMA_BASE_URL="https://127.0.0.1:11434")
        s = resolve_llm_settings(env)
        assert s.ollama_base_url.startswith("https://")

    def test_invalid_scheme_raises(self):
        env = _base_env(OLLAMA_BASE_URL="ftp://127.0.0.1:11434")
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)

    @pytest.mark.parametrize("host", [
        "http://localhost:11434",
        "http://127.0.0.1:11434",
        "http://127.0.1.1:11434",
        "http://127.255.255.254:11434",
        "http://[::1]:11434",
    ])
    def test_loopback_allowed_in_local_only(self, host):
        env = _base_env(OLLAMA_BASE_URL=host)
        s = resolve_llm_settings(env)
        assert s.local_only is True

    def test_non_loopback_rejected_in_local_only(self):
        env = _base_env(OLLAMA_BASE_URL="http://192.168.1.100:11434")
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)

    def test_non_loopback_allowed_when_not_local_only(self):
        env = {"LOCAL_ONLY": "false", "LLM_PROVIDER": "ollama",
               "OLLAMA_BASE_URL": "http://192.168.1.100:11434"}
        s = resolve_llm_settings(env)
        assert s.ollama_base_url == "http://192.168.1.100:11434"


class TestResolveLLMSettingsCloudModel:
    @pytest.mark.parametrize("model", [
        "llama3:cloud",
        "mistral-cloud",
        "LLAMA3:CLOUD",
        "MIXED-Cloud",
    ])
    def test_cloud_model_rejected(self, model):
        env = _base_env(LLM_MODEL=model)
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)

    def test_cloud_model_rejected_even_when_not_local_only(self):
        """Cloud model check only applies when provider is ollama (spec says
        'When provider==ollama')."""
        env = {"LOCAL_ONLY": "false", "LLM_PROVIDER": "ollama",
               "OLLAMA_BASE_URL": "http://127.0.0.1:11434",
               "LLM_MODEL": "llama3:cloud"}
        # Spec says cloud check is unconditional for ollama provider
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)


class TestResolveLLMSettingsNumCtxTimeout:
    def test_custom_num_ctx(self):
        env = _base_env(OLLAMA_NUM_CTX="8192")
        s = resolve_llm_settings(env)
        assert s.ollama_num_ctx == 8192

    def test_num_ctx_zero_raises(self):
        env = _base_env(OLLAMA_NUM_CTX="0")
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)

    def test_num_ctx_negative_raises(self):
        env = _base_env(OLLAMA_NUM_CTX="-1")
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)

    def test_num_ctx_non_numeric_raises(self):
        env = _base_env(OLLAMA_NUM_CTX="abc")
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)

    def test_custom_timeout(self):
        env = _base_env(OLLAMA_TIMEOUT="60.5")
        s = resolve_llm_settings(env)
        assert s.ollama_timeout == 60.5

    def test_timeout_zero_raises(self):
        env = _base_env(OLLAMA_TIMEOUT="0")
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)

    def test_timeout_negative_raises(self):
        env = _base_env(OLLAMA_TIMEOUT="-5")
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)

    def test_timeout_non_numeric_raises(self):
        env = _base_env(OLLAMA_TIMEOUT="fast")
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(env)


class TestResolveLLMSettingsModelOverride:
    def test_llm_model_override(self):
        env = _base_env(LLM_MODEL="my-custom-model")
        s = resolve_llm_settings(env)
        assert s.model == "my-custom-model"

    def test_llm_model_empty_string_uses_default(self):
        """Empty LLM_MODEL should fall back to default (or raise — spec says
        'LLM_MODEL overrides model; default ...'). We test that empty string
        is treated as not-set."""
        env = _base_env(LLM_MODEL="")
        s = resolve_llm_settings(env)
        assert s.model == "qwen4:35b-a3b"


# ===========================================================================
# B) Error types
# ===========================================================================

class TestErrorTypes:
    def test_llm_error_base_status(self):
        e = LLMError("test")
        assert e.status_code == 503

    def test_llm_unavailable(self):
        e = LLMUnavailable("unreachable")
        assert e.status_code == 503
        assert "isn't running" in e.user_message or "unreachable" in e.user_message.lower()

    def test_llm_timeout(self):
        e = LLMTimeout("timed out")
        assert e.status_code == 504

    def test_llm_model_missing(self):
        e = LLMModelMissing("model not found")
        assert e.status_code == 503
        assert "ollama pull" in e.user_message

    def test_llm_unsupported(self):
        e = LLMUnsupported("not available")
        assert e.status_code == 400

    def test_llm_auth_error(self):
        e = LLMAuthError("bad key")
        assert e.status_code == 502  # never 401: the page would take it for an ended session

    def test_llm_rate_limited(self):
        e = LLMRateLimited("slow down")
        assert e.status_code == 429

    def test_llm_bad_request(self):
        e = LLMBadRequest("bad input")
        assert e.status_code == 400

    def test_llm_empty_response(self):
        e = LLMEmptyResponse("empty")
        assert e.status_code == 502

    def test_llm_remote_model_refused(self):
        e = LLMRemoteModelRefused("remote")
        assert e.status_code == 400

    def test_error_hierarchy(self):
        """All errors inherit from LLMError."""
        for cls in (LLMUnavailable, LLMTimeout, LLMModelMissing, LLMUnsupported,
                    LLMAuthError, LLMRateLimited, LLMBadRequest, LLMEmptyResponse,
                    LLMRemoteModelRefused):
            assert issubclass(cls, LLMError)



# ===========================================================================
# C) OllamaBackend
# ===========================================================================

def _make_ollama_settings(**overrides) -> LLMSettings:
    defaults = dict(
        local_only=True,
        provider="ollama",
        model="qwen4:35b-a3b",
        ollama_base_url="http://127.0.0.1:11434",
        ollama_num_ctx=32768,
        ollama_timeout=180.0,
    )
    defaults.update(overrides)
    return LLMSettings(**defaults)


class TestOllamaBackendConstruction:
    def test_no_request_on_construction(self):
        """Constructing OllamaBackend must not make any HTTP request."""
        request_log = []

        def handler(request: httpx.Request) -> httpx.Response:
            request_log.append(request)
            return httpx.Response(200, json={})

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)
        assert len(request_log) == 0

    def test_client_trust_env_false(self):
        """The internal httpx.Client must have trust_env=False."""
        transport = _mock_transport(lambda r: httpx.Response(200, json={}))
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)
        assert backend._client._transport is not None
        # We verify via the client's trust_env attribute
        assert backend._client._trust_env is False or not backend._client._trust_env

    def test_client_follow_redirects_false(self):
        transport = _mock_transport(lambda r: httpx.Response(200, json={}))
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)
        # httpx.Client stores follow_redirects
        assert backend._client.follow_redirects is False


class TestOllamaBackendChat:
    def test_chat_payload_shape(self):
        """POST /api/chat with correct payload including think=False, num_predict, num_ctx."""
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={
                "message": {"role": "assistant", "content": "  hello world  "},
                "done": True,
            })

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        # Pre-cache model check to isolate chat test
        with patch.object(backend, "_ensure_model", return_value=None):
            result = backend.chat(
                [{"role": "user", "content": "hi"}],
                temperature=0.5,
                max_tokens=1024,
            )

        assert result == "hello world"
        body = captured["body"]
        assert body["model"] == "qwen4:35b-a3b"
        assert body["stream"] is False
        assert body["think"] is False
        assert body["options"]["temperature"] == 0.5
        assert body["options"]["num_predict"] == 1024
        assert body["options"]["num_ctx"] == 32768
        assert body["messages"] == [{"role": "user", "content": "hi"}]

    def test_chat_empty_content_raises(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "message": {"role": "assistant", "content": "   "},
                "done": True,
            })

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            with pytest.raises(LLMEmptyResponse):
                backend.chat([{"role": "user", "content": "hi"}])

    def test_chat_connect_error_maps_to_unavailable(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            with pytest.raises(LLMUnavailable):
                backend.chat([{"role": "user", "content": "hi"}])

    def test_chat_timeout_maps_to_llm_timeout(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("read timed out")

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            with pytest.raises(LLMTimeout):
                backend.chat([{"role": "user", "content": "hi"}])

    def test_chat_404_maps_to_model_missing(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"error": "model not found"})

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            with pytest.raises(LLMModelMissing):
                backend.chat([{"role": "user", "content": "hi"}])

    def test_chat_500_with_error_field(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": "internal server error details"})

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            with pytest.raises(LLMError) as exc_info:
                backend.chat([{"role": "user", "content": "hi"}])
            assert exc_info.value.status_code == 503
            # Upstream text is kept in .detail only; it may echo request content.
            assert "internal server error" in exc_info.value.detail
            assert "internal server error" not in str(exc_info.value)

    def test_chat_500_error_field_truncated_to_200(self):
        long_error = "x" * 500

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": long_error})

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            with pytest.raises(LLMError) as exc_info:
                backend.chat([{"role": "user", "content": "hi"}])
            assert len(exc_info.value.detail) == 200
            assert "xxx" not in str(exc_info.value)

    def test_chat_non_json_response_raises(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="not json at all")

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            with pytest.raises(LLMError):
                backend.chat([{"role": "user", "content": "hi"}])

    def test_chat_model_override(self):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={
                "message": {"role": "assistant", "content": "ok"},
                "done": True,
            })

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            backend.chat(
                [{"role": "user", "content": "hi"}],
                model="custom-model",
            )
        assert captured["body"]["model"] == "custom-model"


class TestOllamaBackendEnsureModel:
    def test_show_called_once_per_model(self):
        """/api/show is called once per model and cached."""
        show_calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            if "/api/show" in str(request.url):
                show_calls.append(json.loads(request.content))
                return httpx.Response(200, json={"model": "qwen4:35b-a3b"})
            if "/api/chat" in str(request.url):
                return httpx.Response(200, json={
                    "message": {"role": "assistant", "content": "ok"},
                    "done": True,
                })
            return httpx.Response(404)

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        # First chat call triggers /api/show
        backend.chat([{"role": "user", "content": "hi"}])
        # Second chat call should NOT trigger /api/show again
        backend.chat([{"role": "user", "content": "hi again"}])

        assert len(show_calls) == 1
        assert show_calls[0] == {"model": "qwen4:35b-a3b"}

    def test_cloud_model_name_refused_before_any_request(self):
        """A model name with :cloud or -cloud tag is refused with zero HTTP requests."""
        request_log = []

        def handler(request: httpx.Request) -> httpx.Response:
            request_log.append(request)
            return httpx.Response(200, json={})

        transport = _mock_transport(handler)
        settings = _make_ollama_settings(model="llama3:cloud")
        backend = OllamaBackend(settings, transport=transport)

        with pytest.raises(LLMRemoteModelRefused):
            backend.chat([{"role": "user", "content": "hi"}])

        assert len(request_log) == 0

    def test_chat_response_with_remote_host_raises(self):
        """Even if /api/show passes, a chat response with remote_host is refused."""
        call_count = [0]

        def handler(request: httpx.Request) -> httpx.Response:
            if "/api/show" in str(request.url):
                return httpx.Response(200, json={"model": "qwen4:35b-a3b"})
            # Chat response includes remote_host
            return httpx.Response(200, json={
                "message": {"role": "assistant", "content": "ok"},
                "done": True,
                "remote_host": "https://ollama.com",
            })

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with pytest.raises(LLMRemoteModelRefused):
            backend.chat([{"role": "user", "content": "hi"}])


class TestOllamaBackendStreaming:
    def test_stream_yields_tokens(self):
        ndjson_lines = [
            json.dumps({"message": {"role": "assistant", "content": "Hello"}, "done": False}),
            json.dumps({"message": {"role": "assistant", "content": " world"}, "done": False}),
            json.dumps({"message": {"role": "assistant", "content": ""}, "done": True}),
        ]
        body = "\n".join(ndjson_lines)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=body, headers={"content-type": "application/x-ndjson"})

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            tokens = list(backend.chat_stream([{"role": "user", "content": "hi"}]))

        assert tokens == ["Hello", " world"]

    def test_stream_error_line_raises(self):
        ndjson_lines = [
            json.dumps({"message": {"role": "assistant", "content": "ok"}, "done": False}),
            json.dumps({"error": "something went wrong"}),
        ]
        body = "\n".join(ndjson_lines)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=body)

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            with pytest.raises(LLMError):
                list(backend.chat_stream([{"role": "user", "content": "hi"}]))

    def test_stream_skips_blank_lines(self):
        ndjson_lines = [
            "",
            json.dumps({"message": {"role": "assistant", "content": "tok"}, "done": False}),
            "",
            json.dumps({"message": {"role": "assistant", "content": ""}, "done": True}),
        ]
        body = "\n".join(ndjson_lines)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=body)

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            tokens = list(backend.chat_stream([{"role": "user", "content": "hi"}]))

        assert tokens == ["tok"]

    def test_stream_non_200_handled(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": "server error"})

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            with pytest.raises(LLMError):
                list(backend.chat_stream([{"role": "user", "content": "hi"}]))


class TestOllamaBackendAnalyzeImage:
    def test_analyze_image_sends_b64(self):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={
                "message": {"role": "assistant", "content": "A cat sitting on a mat."},
                "done": True,
            })

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            result = backend.analyze_image(
                "data:image/png;base64,iVBORw0KGgo="
            )

        assert result == "A cat sitting on a mat."
        body = captured["body"]
        messages = body["messages"]
        assert messages[0]["role"] == "user"
        assert messages[0]["images"] == ["iVBORw0KGgo="]
        assert body["options"]["num_predict"] == 600
        assert body["options"]["temperature"] == 0.2

    def test_analyze_image_empty_response_returns_fallback(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "message": {"role": "assistant", "content": "  "},
                "done": True,
            })

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            result = backend.analyze_image("data:image/png;base64,abc")

        assert result == "Image uploaded. No detailed analysis was produced."

    def test_analyze_image_rejects_http_url(self):
        """HTTP URLs are rejected with LLMBadRequest and zero requests made."""
        request_log = []

        def handler(request: httpx.Request) -> httpx.Response:
            request_log.append(request)
            return httpx.Response(200, json={})

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with pytest.raises(LLMBadRequest):
            backend.analyze_image("https://example.com/image.png")

        assert len(request_log) == 0

    def test_analyze_image_rejects_non_data_url(self):
        request_log = []

        def handler(request: httpx.Request) -> httpx.Response:
            request_log.append(request)
            return httpx.Response(200, json={})

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with pytest.raises(LLMBadRequest):
            backend.analyze_image("not-a-valid-url")

        assert len(request_log) == 0

    def test_analyze_image_accepts_jpeg(self):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={
                "message": {"role": "assistant", "content": "A photo."},
                "done": True,
            })

        transport = _mock_transport(handler)
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with patch.object(backend, "_ensure_model", return_value=None):
            result = backend.analyze_image("data:image/jpeg;base64,/9j/4AAQ")

        assert result == "A photo."
        assert captured["body"]["messages"][0]["images"] == ["/9j/4AAQ"]


class TestOllamaBackendGenerateImage:
    def test_generate_image_raises_unsupported(self):
        transport = _mock_transport(lambda r: httpx.Response(200, json={}))
        settings = _make_ollama_settings()
        backend = OllamaBackend(settings, transport=transport)

        with pytest.raises(LLMUnsupported) as exc_info:
            backend.generate_image("a cat")

        assert exc_info.value.status_code == 400


# ===========================================================================
# D) OpenAIBackend
# ===========================================================================

class TestOpenAIBackend:
    def test_missing_api_key_raises_config_error(self):
        settings = LLMSettings(
            local_only=False,
            provider="openai",
            model="gpt-6-luna",
            ollama_base_url="http://127.0.0.1:11434",
            ollama_num_ctx=32768,
            ollama_timeout=180.0,
        )
        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("OPENAI_API_KEY", None)
            with pytest.raises(LLMConfigError):
                OpenAIBackend(settings, api_key=None)

    def test_explicit_api_key_accepted(self):
        """OpenAIBackend can be constructed with an explicit api_key."""
        settings = LLMSettings(
            local_only=False,
            provider="openai",
            model="gpt-6-luna",
            ollama_base_url="http://127.0.0.1:11434",
            ollama_num_ctx=32768,
            ollama_timeout=180.0,
        )
        # Should not raise
        with patch("openai.OpenAI"):
            backend = OpenAIBackend(settings, api_key="sk-test-key")
        assert backend is not None


@pytest.mark.parametrize(
    "model, options",
    [
        ("gpt-6-luna", {"max_completion_tokens": 50, "reasoning_effort": "none"}),
        ("gpt-4.1", {"max_completion_tokens": 50, "temperature": 0.3}),
        ("gpt-6.2-sol", {"max_completion_tokens": 50}),  # an LLM_MODEL we know nothing about: its own defaults
    ],
)
def test_openai_requests_only_carry_options_the_model_accepts(model, options):
    """`max_tokens` is rejected by reasoning models, and so is `temperature` while they reason."""
    sent = []

    def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        if body.get("stream"):
            chunk = {"id": "1", "object": "chat.completion.chunk", "created": 1, "model": model,
                     "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}]}
            return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n", headers={"content-type": "text/event-stream"})
        message = {"role": "assistant", "content": "Hi"}
        return httpx.Response(200, json={"id": "1", "object": "chat.completion", "created": 1, "model": model,
                                         "choices": [{"index": 0, "message": message, "finish_reason": "stop"}]})

    backend = OpenAIBackend(_make_ollama_settings(local_only=False, provider="openai", model=model), api_key="sk-test")
    backend._client = openai.OpenAI(api_key="sk-test", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    question = [{"role": "user", "content": "Hello"}]
    assert backend.chat(question, temperature=0.3, max_tokens=50) == "Hi"
    assert list(backend.chat_stream(question, temperature=0.3, max_tokens=50)) == ["Hi"]
    assert backend.analyze_image("data:image/png;base64,AA==") == "Hi"
    extras = [{k: v for k, v in body.items() if k not in ("model", "messages", "stream")} for body in sent]
    image = options | {"max_completion_tokens": 600} | ({"temperature": 0.2} if "temperature" in options else {})
    assert extras == [options, options, image]


# ===========================================================================
# E) LLMWrapper facade
# ===========================================================================

class TestLLMWrapperFacade:
    def test_default_provider_is_ollama(self):
        settings = _make_ollama_settings()
        transport = _mock_transport(lambda r: httpx.Response(200, json={}))
        wrapper = LLMWrapper(settings=settings, backend=OllamaBackend(settings, transport=transport))
        assert wrapper.provider == "ollama"

    def test_openai_with_local_only_raises(self):
        """LLMWrapper with provider=openai and local_only=True must raise."""
        settings = LLMSettings(
            local_only=True,
            provider="openai",
            model="gpt-6-luna",
            ollama_base_url="http://127.0.0.1:11434",
            ollama_num_ctx=32768,
            ollama_timeout=180.0,
        )
        with pytest.raises(LLMConfigError):
            LLMWrapper(settings=settings)

    def test_no_fallback_when_ollama_down(self):
        """When Ollama is down, the OpenAI backend is never constructed."""
        settings = _make_ollama_settings()

        def failing_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        transport = _mock_transport(failing_handler)
        ollama_backend = OllamaBackend(settings, transport=transport)

        wrapper = LLMWrapper(settings=settings, backend=ollama_backend)

        # Patch openai.OpenAI to detect if it's ever called
        with patch("openai.OpenAI") as mock_openai:
            with pytest.raises(LLMUnavailable):
                wrapper.chat([{"role": "user", "content": "hi"}])
            mock_openai.assert_not_called()

    def test_model_attribute_uses_settings_default(self):
        settings = _make_ollama_settings()
        transport = _mock_transport(lambda r: httpx.Response(200, json={}))
        wrapper = LLMWrapper(settings=settings, backend=OllamaBackend(settings, transport=transport))
        assert wrapper.model == "qwen4:35b-a3b"

    def test_model_override(self):
        settings = _make_ollama_settings()
        transport = _mock_transport(lambda r: httpx.Response(200, json={}))
        wrapper = LLMWrapper(
            model="custom-model",
            settings=settings,
            backend=OllamaBackend(settings, transport=transport),
        )
        assert wrapper.model == "custom-model"

    def test_delegates_chat_to_backend(self):
        settings = _make_ollama_settings()
        mock_backend = MagicMock()
        mock_backend.chat.return_value = "mocked response"

        wrapper = LLMWrapper(settings=settings, backend=mock_backend)
        result = wrapper.chat([{"role": "user", "content": "hi"}])

        assert result == "mocked response"
        mock_backend.chat.assert_called_once()

    def test_delegates_chat_stream_to_backend(self):
        settings = _make_ollama_settings()
        mock_backend = MagicMock()
        mock_backend.chat_stream.return_value = iter(["tok1", "tok2"])

        wrapper = LLMWrapper(settings=settings, backend=mock_backend)
        tokens = list(wrapper.chat_stream([{"role": "user", "content": "hi"}]))

        assert tokens == ["tok1", "tok2"]
        mock_backend.chat_stream.assert_called_once()

    def test_delegates_analyze_image_to_backend(self):
        settings = _make_ollama_settings()
        mock_backend = MagicMock()
        mock_backend.analyze_image.return_value = "analysis"

        wrapper = LLMWrapper(settings=settings, backend=mock_backend)
        result = wrapper.analyze_image("data:image/png;base64,abc")

        assert result == "analysis"
        mock_backend.analyze_image.assert_called_once()

    def test_delegates_generate_image_to_backend(self):
        settings = _make_ollama_settings()
        mock_backend = MagicMock()
        mock_backend.generate_image.side_effect = LLMUnsupported("nope")

        wrapper = LLMWrapper(settings=settings, backend=mock_backend)
        with pytest.raises(LLMUnsupported):
            wrapper.generate_image("a cat")

        mock_backend.generate_image.assert_called_once()

    def test_exposes_provider_attribute(self):
        settings = _make_ollama_settings()
        mock_backend = MagicMock()
        wrapper = LLMWrapper(settings=settings, backend=mock_backend)
        assert hasattr(wrapper, "provider")
        assert wrapper.provider == "ollama"


# ===========================================================================
# Lead additions (Claude): gaps found reviewing the drafted suite
# ===========================================================================
import sys  # noqa: E402


PROMPT = "TOP-SECRET-PROJECT-NOTE"
_MSGS = [{"role": "user", "content": PROMPT}]


class _Recorder:
    def __init__(self, show=None, chat=None):
        self.paths: list[str] = []
        self.show = show or (lambda r: httpx.Response(200, json={"capabilities": ["completion"]}))
        self.chat = chat or (lambda r: httpx.Response(200, json={"message": {"content": "ok"}, "done": True}))

    def __call__(self, request):
        self.paths.append(request.url.path)
        return self.show(request) if request.url.path == "/api/show" else self.chat(request)


def _backend(recorder):
    return OllamaBackend(_make_ollama_settings(), transport=httpx.MockTransport(recorder))


class TestLeadConfigEdges:
    def test_blank_local_only_means_default_true(self):
        assert resolve_llm_settings(_base_env(LOCAL_ONLY="")).local_only is True

    def test_empty_env_gives_strict_local_default(self):
        s = resolve_llm_settings({})
        assert (s.local_only, s.provider, s.model, s.ollama_base_url) == (
            True, "ollama", "qwen4:35b-a3b", "http://127.0.0.1:11434"
        )

    @pytest.mark.parametrize("url", ["http://[::1]:11434", "http://127.0.0.2:11434", "http://LOCALHOST:11434"])
    def test_other_loopback_forms_allowed(self, url):
        assert resolve_llm_settings(_base_env(OLLAMA_BASE_URL=url)).ollama_base_url == url

    @pytest.mark.parametrize(
        "url",
        ["http://localhost.evil.com:11434", "http://127.0.0.1.nip.io:11434", "http://0.0.0.0:11434",
         "http://192.168.1.5:11434", "http://user@evil.com:11434", "ftp://127.0.0.1"],
    )
    def test_lookalike_or_remote_urls_rejected_in_local_only(self, url):
        with pytest.raises(LLMConfigError):
            resolve_llm_settings(_base_env(OLLAMA_BASE_URL=url))

    def test_hosted_mode_is_explicit_opt_in(self):
        s = resolve_llm_settings({"LOCAL_ONLY": "false", "LLM_PROVIDER": "openai"})
        assert (s.local_only, s.provider, s.model) == (False, "openai", "gpt-6-luna")


class TestLeadOllamaGuards:
    def test_show_unreachable_blocks_chat(self):
        rec = _Recorder(show=lambda r: (_ for _ in ()).throw(httpx.ConnectError("down", request=r)))
        with pytest.raises(LLMUnavailable):
            _backend(rec).chat(_MSGS)
        assert rec.paths == ["/api/show"]

    def test_show_server_error_blocks_chat(self):
        rec = _Recorder(show=lambda r: httpx.Response(500, json={"error": "boom"}))
        with pytest.raises(LLMError):
            _backend(rec).chat(_MSGS)
        assert rec.paths == ["/api/show"]

    def test_chat_404_names_the_model(self):
        rec = _Recorder(chat=lambda r: httpx.Response(404, json={"error": "not found"}))
        with pytest.raises(LLMModelMissing, match="ollama pull qwen4:35b-a3b"):
            _backend(rec).chat(_MSGS)

    @pytest.mark.parametrize("body", [{"message": None, "done": True}, {"done": True}, {"message": "str"}])
    def test_missing_or_null_message_is_empty_response(self, body):
        rec = _Recorder(chat=lambda r: httpx.Response(200, json=body))
        with pytest.raises(LLMEmptyResponse):
            _backend(rec).chat(_MSGS)

    @pytest.mark.parametrize(
        "chat",
        [
            lambda r: (_ for _ in ()).throw(httpx.ConnectError("x", request=r)),
            lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("x", request=r)),
            lambda r: (_ for _ in ()).throw(httpx.RemoteProtocolError("x", request=r)),
            lambda r: httpx.Response(404),
            lambda r: httpx.Response(500, text="oops"),
            lambda r: httpx.Response(200, json={"message": {"content": ""}}),
        ],
    )
    def test_errors_never_contain_prompt_text(self, chat):
        with pytest.raises(LLMError) as info:
            _backend(_Recorder(chat=chat)).chat(_MSGS)
        assert PROMPT not in str(info.value) and PROMPT not in info.value.user_message

    def test_stream_malformed_line_raises(self):
        rec = _Recorder(chat=lambda r: httpx.Response(200, text='{"message":{"content":"a"}}\nnot-json\n'))
        gen = _backend(rec).chat_stream(_MSGS)
        assert next(gen) == "a"
        with pytest.raises(LLMError):
            next(gen)

    def test_stream_refuses_remote_fields(self):
        body = json.dumps({"message": {"content": "a"}, "remote_host": "https://ollama.com"}) + "\n"
        rec = _Recorder(chat=lambda r: httpx.Response(200, text=body))
        with pytest.raises(LLMRemoteModelRefused):
            list(_backend(rec).chat_stream(_MSGS))

    def test_stream_connection_drop_maps_to_unavailable(self):
        rec = _Recorder(chat=lambda r: (_ for _ in ()).throw(httpx.ReadError("drop", request=r)))
        with pytest.raises(LLMUnavailable):
            list(_backend(rec).chat_stream(_MSGS))


class TestLeadNoFallback:
    def test_local_mode_works_without_openai_sdk_or_key(self, monkeypatch):
        """Default wrapper path: Ollama chosen from settings, openai never imported, no key needed."""
        monkeypatch.setitem(sys.modules, "openai", None)  # any `import openai` now raises
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        wrapper = LLMWrapper(settings=_make_ollama_settings())
        assert isinstance(wrapper._backend, OllamaBackend)
        rec = _Recorder(chat=lambda r: (_ for _ in ()).throw(httpx.ConnectError("down", request=r)))
        wrapper._backend._client = httpx.Client(base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(rec))
        with pytest.raises(LLMUnavailable):
            wrapper.chat(_MSGS)
        assert rec.paths == ["/api/show", "/api/chat"]

    def test_openai_backend_refuses_local_only_settings_directly(self):
        with pytest.raises(LLMConfigError):
            OpenAIBackend(_make_ollama_settings(provider="openai"), api_key="sk-test")

    def test_ollama_generate_image_is_400_with_zero_requests(self):
        rec = _Recorder()
        with pytest.raises(LLMUnsupported) as info:
            _backend(rec).generate_image("a cat")
        assert info.value.status_code == 400 and rec.paths == []


def _openai_settings():
    return _make_ollama_settings(local_only=False, provider="openai", model="gpt-6-luna")


_REQ = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")


@pytest.mark.parametrize(
    "exc, expected, status",
    [
        (openai.APITimeoutError(request=_REQ), LLMTimeout, 504),  # subclass of APIConnectionError
        (openai.APIConnectionError(request=_REQ), LLMUnavailable, 503),
        (openai.AuthenticationError("bad key", response=httpx.Response(401, request=_REQ), body=None), LLMAuthError, 502),
        (openai.RateLimitError("slow down", response=httpx.Response(429, request=_REQ), body=None), LLMRateLimited, 429),
        (openai.BadRequestError("bad", response=httpx.Response(400, request=_REQ), body=None), LLMBadRequest, 400),
    ],
)
def test_openai_errors_map_to_llm_errors(monkeypatch, exc, expected, status):
    monkeypatch.setattr("time.sleep", lambda s: None)
    backend = OpenAIBackend(_openai_settings(), api_key="sk-test")
    create = MagicMock(side_effect=exc)
    monkeypatch.setattr(backend._client.chat.completions, "create", create)
    with pytest.raises(expected) as info:
        backend.chat(_MSGS)
    assert info.value.status_code == status
    retried = isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError, openai.RateLimitError))
    assert create.call_count == (3 if retried else 1)


def test_openai_empty_content_is_error(monkeypatch):
    backend = OpenAIBackend(_openai_settings(), api_key="sk-test")
    reply = MagicMock()
    reply.choices = [MagicMock(message=MagicMock(content="  "))]
    monkeypatch.setattr(backend._client.chat.completions, "create", MagicMock(return_value=reply))
    with pytest.raises(LLMEmptyResponse):
        backend.chat(_MSGS)



# --- /api/show guard: must block BEFORE any prompt is sent (reviewer finding) ---------------
_PNG_URL = "data:image/png;base64,iVBORw0KGgo="
_CALLS = {
    "chat": lambda b: b.chat(_MSGS),
    "chat_stream": lambda b: list(b.chat_stream(_MSGS)),
    "analyze_image": lambda b: b.analyze_image(_PNG_URL, PROMPT),
}


@pytest.mark.parametrize("call", sorted(_CALLS))
@pytest.mark.parametrize(
    "show, expected",
    [
        (lambda r: httpx.Response(200, json={"remote_host": "https://ollama.com:443"}), LLMRemoteModelRefused),
        (lambda r: httpx.Response(200, json={"remote_model": "gpt-oss:120b"}), LLMRemoteModelRefused),
        (lambda r: httpx.Response(404, json={"error": "model not found"}), LLMModelMissing),
    ],
)
def test_show_guard_blocks_before_prompt_is_sent(call, show, expected):
    rec = _Recorder(show=show)
    with pytest.raises(expected):
        _CALLS[call](_backend(rec))
    assert rec.paths == ["/api/show"], "the prompt must never reach /api/chat"


def test_show_is_cached_per_model_across_methods():
    stream_body = json.dumps({"message": {"content": "a"}, "done": True}) + "\n"
    rec = _Recorder(chat=lambda r: httpx.Response(200, text=stream_body) if b'"stream": true' in r.content
                    else httpx.Response(200, json={"message": {"content": "ok"}, "done": True}))
    b = _backend(rec)
    b.chat(_MSGS)
    list(b.chat_stream(_MSGS))
    b.analyze_image(_PNG_URL)
    assert rec.paths.count("/api/show") == 1


# --- stream completeness ------------------------------------------------------------------
def test_stream_without_done_is_cut_off_error():
    rec = _Recorder(chat=lambda r: httpx.Response(200, text=json.dumps({"message": {"content": "partial"}}) + "\n"))
    tokens = []
    with pytest.raises(LLMError, match="cut off"):
        for tok in _backend(rec).chat_stream(_MSGS):
            tokens.append(tok)
    assert tokens == ["partial"]


def test_stream_with_no_content_is_empty_response():
    rec = _Recorder(chat=lambda r: httpx.Response(200, text=json.dumps({"message": {"content": ""}, "done": True}) + "\n"))
    with pytest.raises(LLMEmptyResponse):
        list(_backend(rec).chat_stream(_MSGS))


# --- upstream error text never becomes the user-facing message -----------------------------
def test_ollama_error_body_kept_out_of_user_message():
    echo = f"bad request near: {PROMPT}"
    rec = _Recorder(chat=lambda r: httpx.Response(400, json={"error": echo}))
    with pytest.raises(LLMError) as info:
        _backend(rec).chat(_MSGS)
    assert PROMPT not in str(info.value) and PROMPT in info.value.detail


def test_ollama_inline_error_in_200_kept_out_of_user_message():
    rec = _Recorder(chat=lambda r: httpx.Response(200, json={"error": PROMPT}))
    with pytest.raises(LLMError) as info:
        _backend(rec).chat(_MSGS)
    assert PROMPT not in str(info.value)


def test_openai_bad_request_message_kept_out_of_user_message(monkeypatch):
    backend = OpenAIBackend(_openai_settings(), api_key="sk-test")
    exc = openai.BadRequestError(f"content policy: {PROMPT}", response=httpx.Response(400, request=_REQ), body=None)
    monkeypatch.setattr(backend._client.chat.completions, "create", MagicMock(side_effect=exc))
    with pytest.raises(LLMBadRequest) as info:
        backend.chat(_MSGS)
    assert PROMPT not in str(info.value) and PROMPT in info.value.detail


@pytest.mark.parametrize("method", ["chat_stream", "analyze_image", "generate_image"])
def test_openai_other_methods_map_errors(monkeypatch, method):
    backend = OpenAIBackend(_openai_settings(), api_key="sk-test")
    exc = openai.AuthenticationError("bad key", response=httpx.Response(401, request=_REQ), body=None)
    monkeypatch.setattr(backend._client.chat.completions, "create", MagicMock(side_effect=exc))
    monkeypatch.setattr(backend._client, "with_options", lambda **_: backend._client)
    monkeypatch.setattr(backend._client.images, "generate", MagicMock(side_effect=exc))
    calls = {
        "chat_stream": lambda: list(backend.chat_stream(_MSGS)),
        "analyze_image": lambda: backend.analyze_image("data:image/png;base64,AAAA"),
        "generate_image": lambda: backend.generate_image("a cat"),
    }
    with pytest.raises(LLMAuthError):
        calls[method]()


def _image_backend(handler):
    backend = OpenAIBackend(_openai_settings(), api_key="sk-test")
    backend._client = openai.OpenAI(api_key="sk-test", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    return backend


def test_openai_image_request():
    sent = []

    def handler(request):
        sent.append((request.url.path, json.loads(request.content), request.extensions["timeout"]["read"]))
        return httpx.Response(200, json={"created": 1, "data": [{"b64_json": "QUJD"}]})

    assert _image_backend(handler).generate_image("a cat") == "data:image/png;base64,QUJD"
    body = {"model": "gpt-image-2.6-flare", "prompt": "a cat", "size": "1024x1024", "quality": "medium", "complexity": "medium"}
    assert sent == [("/v1/images/generations", body, 150.0)]


@pytest.mark.parametrize("failure, error, message", [
    ("timeout", LLMTimeout, "too long"),
    (500, LLMError, "failed"),
    (403, LLMError, "cannot use this model"),  # for example, OpenAI has not verified the organization
    (404, LLMError, "cannot use this model"),  # for example, the model was retired
])
def test_a_failed_image_is_never_bought_twice(failure, error, message):
    calls = []

    def handler(request):
        calls.append(1)
        if failure == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(failure, json={"error": {"message": PROMPT}})

    with pytest.raises(error, match=message) as info:
        _image_backend(handler).generate_image("a cat")
    assert len(calls) == 1 and PROMPT not in str(info.value)


@pytest.mark.parametrize("body", [{"created": 1}, {"created": 1, "data": []}, {"created": 1, "data": [{}]}])
def test_an_answer_without_an_image_is_a_clean_error(body):
    with pytest.raises(LLMEmptyResponse, match="no image data"):
        _image_backend(lambda request: httpx.Response(200, json=body)).generate_image("a cat")


# --- context window warning: counts only ---------------------------------------------------
def test_context_full_warning_logs_counts_not_content(caplog):
    body = {"message": {"content": "ok"}, "done": True, "prompt_eval_count": 32000}
    with caplog.at_level("WARNING", logger="cortex_engine.core.llm_wrapper"):
        _backend(_Recorder(chat=lambda r: httpx.Response(200, json=body))).chat(_MSGS)
    assert "ollama_context_nearly_full prompt_tokens=32000 num_ctx=32768" in caplog.text
    assert PROMPT not in caplog.text


# --- config: URL hardening, finite numbers ---------------------------------------------------
@pytest.mark.parametrize(
    "url",
    ["http://user:pass@127.0.0.1:11434", "http://127.0.0.1:11434/?x=1", "http://127.0.0.1:11434/#f",
     "http://127.0.0.1:11434/some/path", "http://127.0.0.1:abc", "http://[::1]@evil.com"],
)
def test_ollama_url_must_be_plain_host_port(url):
    with pytest.raises(LLMConfigError):
        resolve_llm_settings(_base_env(OLLAMA_BASE_URL=url))


@pytest.mark.parametrize("key", ["OLLAMA_TIMEOUT", "OLLAMA_NUM_CTX"])
@pytest.mark.parametrize("val", ["nan", "inf", "-inf"])
def test_non_finite_numbers_rejected(key, val):
    with pytest.raises(LLMConfigError):
        resolve_llm_settings(_base_env(**{key: val}))


# --- web search is forced off in local-only mode (privacy) ------------------------------------
from cortex_engine.core.config import resolve_web_search_settings  # noqa: E402

_SEARCH_ENV = {
    "WEB_SEARCH_PROVIDER": "multi", "BRAVE_SEARCH_API_KEY": "brave-FAKE", "TAVILY_API_KEY": "tavily-FAKE",
    "ALWAYS_WEB_SEARCH": "true", "WEB_SEARCH_PROVIDER_PRIORITY": "brave,tavily",
}


def test_local_only_forces_web_search_off_even_with_keys():
    web = resolve_web_search_settings(_SEARCH_ENV, local_only=True)
    assert web == {"provider": "disabled", "priority": "", "brave_api_key": "", "tavily_api_key": "", "always": False}


def test_hosted_mode_keeps_web_search_settings():
    web = resolve_web_search_settings(_SEARCH_ENV, local_only=False)
    assert web["provider"] == "multi" and web["brave_api_key"] == "brave-FAKE" and web["always"] is True
    assert resolve_web_search_settings({}, local_only=False)["provider"] == "multi"


def test_app_under_test_has_search_disabled():
    from cortex_engine.core import config as cfg
    assert cfg.LLM_SETTINGS.local_only is True
    assert (cfg.WEB_SEARCH_PROVIDER, cfg.BRAVE_SEARCH_API_KEY, cfg.TAVILY_API_KEY, cfg.ALWAYS_WEB_SEARCH) == (
        "disabled", "", "", False
    )


# --- .env loading: shell wins, tests can skip it ----------------------------------------------
def _load_config_copy_recording_dotenv(monkeypatch):
    """Execute config.py as a throwaway module so the real one (and its classes) stay untouched."""
    import importlib.util

    import dotenv

    from cortex_engine.core import config as cfg

    calls = []
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: calls.append(k) or True)
    spec = importlib.util.spec_from_file_location("_cortex_config_copy", cfg.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)  # dataclasses look the module up here
    spec.loader.exec_module(module)
    return calls


def test_dotenv_loaded_without_override(monkeypatch):
    monkeypatch.delenv("CORTEX_SKIP_DOTENV", raising=False)
    assert _load_config_copy_recording_dotenv(monkeypatch) == [{"override": False}]


def test_dotenv_skipped_when_flag_set(monkeypatch):
    monkeypatch.setenv("CORTEX_SKIP_DOTENV", "1")
    assert _load_config_copy_recording_dotenv(monkeypatch) == []


def test_real_config_module_untouched_by_dotenv_tests():
    from cortex_engine.core import config as cfg
    from cortex_engine.core import llm_wrapper as w
    assert w.LLMConfigError is cfg.LLMConfigError is LLMConfigError


def test_the_agents_window_is_the_models_at_most():
    settings = resolve_llm_settings({})
    for most, expected in ((1_048_576, 65536), (40_000, 40_000)):
        def handler(request, most=most):
            if request.url.path == "/api/show":
                return httpx.Response(200, json={"model_info": {"x.context_length": most}})
            sent.append(json.loads(request.content)["options"]["num_ctx"])
            return httpx.Response(200, content=b'{"message": {"content": "x"}, "done": true}\n')

        sent = []
        backend = OllamaBackend(settings, transport=httpx.MockTransport(handler))
        assert backend.agent_context("m") == expected and backend.context("m") == 32768
        list(backend.chat_tools([], [], 10, "m", num_ctx=expected))
        list(backend.chat_tools([], [], 10, "m"))
        assert sent == [expected, 32768]
