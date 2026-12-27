# Local team: reviewer (qwen4:35b-a3b)

## Verdict: **REQUEST CHANGES**

---

## Findings

### 1. Blocker — `llm_wrapper.py:6` — Hard import of OpenAI SDK

```python
from openai import APIConnectionError, APITimeoutError, OpenAI, RateLimitError
```

The entire module is unusable without the `openai` package installed. In a local-only deployment that never touches OpenAI, this is a mandatory dependency that should not exist.

**Fix:** Remove the top-level import. Introduce a backend abstraction (e.g., a `LocalOllamaBackend` class) that uses `httpx` or `requests` against `http://127.0.0.1:11434`. If OpenAI support is kept as an *opt-in* backend, make its import conditional and lazy.

---

### 2. Blocker — `llm_wrapper.py:14-16` — Hard requirement for `OPENAI_API_KEY`

```python
api_key = (os.getenv("OPENAI_API_KEY") or "").strip().strip('"').strip("'")
if not api_key:
    raise ValueError("OPENAI_API_KEY is not set. Add it to your .env file.")
```

Every caller of `LLMWrapper(...)` will crash with `ValueError` if the env var is absent. This makes the class **impossible to instantiate** in a local-only environment.

**Fix:** The local-only backend should not require any API key. If the class is kept for OpenAI, it should be a separate class or a backend selected by config, not the sole path.

---

### 3. Blocker — `llm_wrapper.py:17` — OpenAI client with cloud timeout/retry defaults

```python
self.client = OpenAI(api_key=api_key, timeout=45.0, max_retries=2)
```

`OpenAI()` connects to `https://api.openai.com/v1` by default. There is no `base_url` override, so **all traffic silently goes to the cloud**.

**Fix for Ollama:** Replace with an `httpx.Client(base_url="http://127.0.0.1:11434/v1")` (Ollama exposes an OpenAI-compatible endpoint) or use the native `/api/chat` endpoint. Set a local-appropriate timeout (e.g., 120 s for large models on CPU).

---

### 4. Blocker — `llm_wrapper.py:25-30` — `chat.completions.create` call shape

```python
response = self.client.chat.completions.create(
    model=active_model,
    messages=messages,
    temperature=temperature,
    max_tokens=max_tokens,
)
```

This is the OpenAI Chat Completions wire format. For a local Ollama backend using the **native API**, the equivalent is `POST /api/chat` with body `{"model": "...", "messages": [...], "options": {"temperature": ..., "num_predict": ...}}`. If using Ollama's OpenAI-compat layer (`/v1/chat/completions`), the shape is similar but `max_tokens` maps to `max_tokens` (supported) and the model name must be the Ollama tag (e.g., `qwen4:35b-a3b`).

**Fix:** Either target the Ollama OpenAI-compat endpoint with `base_url="http://127.0.0.1:11434/v1"` and `api_key="ollama"` (dummy), or rewrite to use the native API.

---

### 5. Blocker — `llm_wrapper.py:35` — OpenAI-specific exception types in retry logic

```python
except (APITimeoutError, APIConnectionError, RateLimitError) as exc:
```

These are `openai` SDK exceptions. A local backend would raise `httpx.ConnectError`, `httpx.TimeoutException`, or `ConnectionRefusedError`. `RateLimitError` is meaningless for a local model.

**Fix:** Catch backend-appropriate exceptions. For Ollama: `httpx.TimeoutException`, `httpx.ConnectError`, and check HTTP status codes for 5xx.

---

### 6. Blocker — `llm_wrapper.py:46-58` — Streaming format is OpenAI-specific

```python
stream = self.client.chat.completions.create(..., stream=True)
for chunk in stream:
    if chunk.choices and chunk.choices[0].delta.content:
        yield chunk.choices[0].delta.content
```

This relies on the OpenAI SDK's streaming iterator yielding `ChatCompletionChunk` objects with `.choices[0].delta.content`. Ollama's native streaming API returns **newline-delimited JSON** objects with shape `{"message": {"content": "..."}, "done": false}`. Ollama's OpenAI-compat layer does produce SSE chunks with a similar shape, but the SDK's iterator semantics differ.

**Fix:** For native Ollama: parse NDJSON lines from `httpx` streaming response. For compat layer: use `httpx` with SSE parsing or the `openai` SDK pointed at `base_url="http://127.0.0.1:11434/v1"`.

---

### 7. Blocker — `llm_wrapper.py:60-75` — Image generation via OpenAI `images.generate`

```python
response = self.client.images.generate(
    model="gpt-image-1",
    ...
)
b64 = response.data[0].b64_json
```

- `gpt-image-1` is an OpenAI-only model.
- `images.generate` is an OpenAI-only endpoint.
- Ollama has **no image generation API**.

**Fix:** This feature must be explicitly disabled in local-only mode (raise a clear "not supported in local-only mode" error) or routed to a separate local image-generation backend (e.g., Stable Diffusion via ComfyUI/A1111 API) as an opt-in.

---

### 8. Blocker — `llm_wrapper.py:81-94` — Vision input shape is OpenAI-specific

```python
"content": [
    {"type": "text", "text": prompt},
    {"type": "image_url", "image_url": {"url": image_data_url}},
]
```

This is the OpenAI vision message format. Ollama's native API uses `{"role": "user", "content": "...", "images": ["<base64>"]}`. Ollama's OpenAI-compat layer does support the `image_url` content-part format, but only for models that advertise vision capability (e.g., `llava`). `qwen4:35b-a3b` may not be a vision model.

**Fix:** For native Ollama: use the `images` field with base64-encoded data. For compat layer: verify the model supports vision before sending this shape. If the model doesn't support vision, raise a clear error rather than silently failing.

---

### 9. Major — `llm_wrapper.py:9` — `load_dotenv(override=True)` at module level

```python
load_dotenv(override=True)
```

This runs at **import time** and overrides existing env vars. In a local-only deployment this is unnecessary and potentially dangerous (a stale `.env` with `OPENAI_API_KEY` could silently re-enable cloud assumptions elsewhere).

**Fix:** Remove or make conditional. Local-only mode should not load `.env` with cloud credentials.

---

### 10. Major — `llm_wrapper.py:47` — Docstring explicitly names OpenAI

```python
"""Yield content tokens from the OpenAI streaming API."""
```

Misleading in a local-only context. Indicates the module was designed exclusively for OpenAI.

**Fix:** Update docstring to reflect the actual backend.

---

### 11. Major — No privacy guard: no mechanism to prevent accidental cloud calls

There is no config flag, no assertion, no network guard that ensures data stays local. If someone adds `base_url="https://api.openai.com"` or the default is used, prompts leave the machine silently.

**Fix:** Add a `LOCAL_ONLY` config flag (default `True`). When set, assert that the backend URL is `127.0.0.1`/`localhost`. Log a warning if any non-local URL is detected. Never fall back to a cloud endpoint on failure.

---

## What callers would break if `OPENAI_API_KEY` were absent

| Caller (likely location) | Breakage |
|---|---|
| Any code that instantiates `LLMWrapper(model=...)` | `ValueError` at line 16 — **immediate crash** |
| `api.py` route handlers that lazily create `LLMWrapper` | 500 Internal Server Error on first request |
| `chat_stream` endpoint (SSE) | Connection drops before any token is yielded |
| `analyze_image` / `generate_image` endpoints | 500 error |
| Any test that doesn't mock `OPENAI_API_KEY` | Collection-time or runtime `ValueError` |
| `conftest.py` fixtures that construct `LLMWrapper` | All tests using the fixture fail |

In short: **every single caller** breaks. The class cannot be instantiated without the key.

---

## Missing tests

- Test that `LLMWrapper` can be instantiated **without** `OPENAI_API_KEY` when configured for local-only mode.
- Test that no HTTP request is made to any non-localhost address when `LOCAL_ONLY=True`.
- Test that `chat()` against a local Ollama endpoint returns content correctly.
- Test that `chat_stream()` yields tokens from a local streaming endpoint.
- Test that `generate_image()` raises a clear, user-facing error (not a stack trace) in local-only mode.
- Test that `analyze_image()` raises a clear error if the local model doesn't support vision.
- Test that retry logic works with local connection errors (e.g., Ollama not running).
- Test that `load_dotenv` does not override a pre-set `LOCAL_ONLY` flag.

---
_elapsed 41.0s · prompt 1783 tok @ 408.9 tok/s · output 2253 tok @ 74.0 tok/s · model load 6.2s_
