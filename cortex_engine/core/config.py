from __future__ import annotations

import ipaddress
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

from dotenv import load_dotenv

# Shell environment wins over .env (override=False). Tests set CORTEX_SKIP_DOTENV=1 so a developer's
# .env can never refill variables the test suite deliberately unset (real keys, the real database).
if os.getenv("CORTEX_SKIP_DOTENV", "").strip() != "1":
    load_dotenv(override=False)


BASE_DIR = Path(__file__).resolve().parents[2]
KNOWLEDGE_DIR = BASE_DIR / "knowledge"  # optional: .txt and .md notes that every chat can use
WEB_DIR = BASE_DIR / "cortex_engine" / "web"

TOP_K = 4
CHUNK_SIZE = 700
MIN_SCORE = 1.5



# ---------------------------------------------------------------------------------------------
# LLM provider settings (local-first). See root CLAUDE.md "Privacy rule".
# ---------------------------------------------------------------------------------------------
OLLAMA_DEFAULT_MODEL = "qwen4:35b-a3b"
OPENAI_DEFAULT_MODEL = "gpt-6-luna"
_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


class LLMConfigError(ValueError):
    """Invalid or unsafe LLM configuration. Raised at startup: never a silent switch."""


@dataclass(frozen=True)
class LLMSettings:
    local_only: bool
    provider: str
    model: str
    ollama_base_url: str
    ollama_num_ctx: int
    ollama_timeout: float
    ollama_agent_num_ctx: int = 0  # for the local agent, which has to keep whole files in view. 0: like ollama_num_ctx

    @property
    def agent_num_ctx(self) -> int:
        return max(self.ollama_agent_num_ctx, self.ollama_num_ctx) if self.ollama_agent_num_ctx else self.ollama_num_ctx


def is_cloud_model_name(model: str) -> bool:
    """Ollama cloud models (e.g. `gpt-oss:120b-cloud`, `gemma4:cloud`) run on ollama.com."""
    name = (model or "").strip().lower()
    tag = name.rsplit(":", 1)[1] if ":" in name else ""
    return tag == "cloud" or tag.endswith("-cloud") or name.endswith("-cloud")


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _parse_bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in _TRUTHY:
        return True
    if value in _FALSY:
        return False
    raise LLMConfigError(f"{key} must be true or false, got {raw!r}.")


def _parse_positive(env: Mapping[str, str], key: str, default, cast):
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = cast(raw.strip())
    except ValueError as exc:
        raise LLMConfigError(f"{key} must be a positive number, got {raw!r}.") from exc
    if value <= 0 or not math.isfinite(value):
        raise LLMConfigError(f"{key} must be a positive number, got {raw!r}.")
    return value


def resolve_llm_settings(env: Mapping[str, str]) -> LLMSettings:
    """Build LLM settings from an environment mapping. Pure: no network, no os.environ."""
    local_only = _parse_bool(env, "LOCAL_ONLY", True)

    provider = (env.get("LLM_PROVIDER") or "ollama").strip().lower()
    if provider not in {"ollama", "openai"}:
        raise LLMConfigError(f"LLM_PROVIDER must be 'ollama' or 'openai', got {provider!r}.")
    if local_only and provider == "openai":
        raise LLMConfigError(
            "LOCAL_ONLY=true cannot be combined with LLM_PROVIDER=openai. "
            "Set LOCAL_ONLY=false to opt in to the hosted OpenAI provider."
        )

    base_url = (env.get("OLLAMA_BASE_URL") or "http://127.0.0.1:11434").strip().rstrip("/")
    try:
        parsed = urlparse(base_url)
        parsed.port  # noqa: B018  (raises ValueError on a malformed port)
    except ValueError as exc:
        raise LLMConfigError(f"OLLAMA_BASE_URL is not a valid URL: {base_url!r}.") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise LLMConfigError(f"OLLAMA_BASE_URL must be an http(s) URL, got {base_url!r}.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise LLMConfigError(
            "OLLAMA_BASE_URL must be scheme://host:port only (no credentials, path, query or fragment)."
        )
    if local_only and not is_loopback_host(parsed.hostname):
        raise LLMConfigError(
            f"OLLAMA_BASE_URL must point at this machine (localhost/127.0.0.1/::1) when LOCAL_ONLY=true, "
            f"got {base_url!r}."
        )

    default_model = OLLAMA_DEFAULT_MODEL if provider == "ollama" else OPENAI_DEFAULT_MODEL
    model = (env.get("LLM_MODEL") or "").strip() or default_model
    if provider == "ollama" and is_cloud_model_name(model):
        raise LLMConfigError(
            f"LLM_MODEL={model!r} is an Ollama cloud model, which sends prompts off this machine."
        )

    num_ctx = _parse_positive(env, "OLLAMA_NUM_CTX", 32768, int)
    return LLMSettings(
        local_only=local_only,
        provider=provider,
        model=model,
        ollama_base_url=base_url,
        ollama_num_ctx=num_ctx,
        ollama_timeout=_parse_positive(env, "OLLAMA_TIMEOUT", 180.0, float),
        # Who chose a small window has a reason, such as little memory, so the agent gets no larger one then.
        ollama_agent_num_ctx=_parse_positive(env, "OLLAMA_AGENT_NUM_CTX", 65536 if num_ctx >= 32768 else num_ctx, int),
    )


LLM_SETTINGS = resolve_llm_settings(os.environ)
DEFAULT_MODEL = LLM_SETTINGS.model


@dataclass(frozen=True)
class AttachmentLimits:
    per_file: int
    total: int  # all files together
    context_tokens: int | None = None  # the model's window, when prompts can overflow it (Ollama)


def resolve_attachment_limits(env: Mapping[str, str], settings: LLMSettings) -> AttachmentLimits:
    """How much attached text each prompt may carry. ATTACHMENT_MAX_CHARS changes the per-file part."""
    per_file = _parse_positive(env, "ATTACHMENT_MAX_CHARS", 24_000 if settings.local_only else 16_000, int)
    return AttachmentLimits(
        per_file=per_file,
        total=max(48_000, per_file),
        context_tokens=settings.ollama_num_ctx if settings.provider == "ollama" else None,
    )


ATTACHMENT_LIMITS = resolve_attachment_limits(os.environ, LLM_SETTINGS)


def resolve_db_path(env: Mapping[str, str], local_only: bool) -> Path:
    """Where accounts, chats and memory live. DB_PATH always wins."""
    configured = (env.get("DB_PATH") or "").strip()
    if configured:
        return Path(configured).expanduser()
    # On Render, use the mounted persistent disk.
    if (env.get("RENDER") or "").strip().lower() == "true":
        return Path("/var/data/cortex.db")
    if local_only:
        # Not in the repo folder: that may be synced to a cloud drive.
        return Path.home() / ".cortex-engine" / "cortex.db"
    return BASE_DIR / "cortex.db"


DB_PATH = resolve_db_path(os.environ, LLM_SETTINGS.local_only)


def resolve_database_url(env: Mapping[str, str], local_only: bool) -> str | None:
    """The Postgres database of the hosted app, or None for the SQLite file at DB_PATH. When set, it wins over DB_PATH.

    Always None in local-only mode: accounts, chats and files must not leave the machine, whatever the environment says.
    """
    url = (env.get("DATABASE_URL") or "").strip()
    if local_only or not url:
        return None
    if not url.startswith(("postgres://", "postgresql://")):
        # Never include the value: it contains the password.
        raise LLMConfigError("DATABASE_URL must start with postgres:// or postgresql://.")
    # Unescaped, these split the URL inside the password, and connection errors would then log pieces of it.
    try:
        parts = urlparse(url)
        parts.port  # noqa: B018  (raises ValueError on a malformed port)
        valid = url.count("@") == parts.netloc.count("@") <= 1 and not parts.fragment and not re.search(r"\s", url)
    except ValueError:
        valid = False
    if not valid:
        raise LLMConfigError("DATABASE_URL is malformed. Percent-encode special characters in the password, e.g. %23 for #.") from None
    return url


def database_warning(env: Mapping[str, str], local_only: bool) -> str | None:
    """What the operator should know about where data is stored, or None if all is well."""
    has_url = bool((env.get("DATABASE_URL") or "").strip())
    if local_only:
        return "DATABASE_URL is ignored because LOCAL_ONLY=true. Data stays in the local SQLite file." if has_url else None
    if has_url or (env.get("RENDER") or "").strip().lower() != "true":
        return None
    return (
        "DATABASE_URL is not set, so accounts, sessions and chats are in a SQLite file on this Render server. Without a "
        "persistent disk they are ERASED on every deploy, restart and spin-down. Set DATABASE_URL to a Postgres database."
    )


DATABASE_URL = resolve_database_url(os.environ, LLM_SETTINGS.local_only)


# ---------------------------------------------------------------------------------------------
# Web search. In local-only mode it is OFF and no search keys are used, whatever the
# environment or .env says: a search query is user text leaving the machine. Hosted mode
# (LOCAL_ONLY=false) keeps the previous behaviour.
# ---------------------------------------------------------------------------------------------
def resolve_web_search_settings(env: Mapping[str, str], local_only: bool) -> dict:
    if local_only:
        return {
            "provider": "disabled",
            "priority": "",
            "brave_api_key": "",
            "tavily_api_key": "",
            "always": False,
        }
    return {
        "provider": (env.get("WEB_SEARCH_PROVIDER") or "multi").strip().lower(),
        "priority": (env.get("WEB_SEARCH_PROVIDER_PRIORITY") or "brave,tavily,ddg,wikipedia").strip(),
        "brave_api_key": (env.get("BRAVE_SEARCH_API_KEY") or "").strip(),
        "tavily_api_key": (env.get("TAVILY_API_KEY") or "").strip(),
        # When True, the server forces web search on all non-exempt queries regardless of the
        # client's use_web_search flag. Set ALWAYS_WEB_SEARCH=false to disable.
        "always": (env.get("ALWAYS_WEB_SEARCH") or "true").strip().lower() not in ("0", "false", "no", "off"),
    }


_WEB = resolve_web_search_settings(os.environ, LLM_SETTINGS.local_only)
WEB_SEARCH_PROVIDER: str = _WEB["provider"]
WEB_SEARCH_PROVIDER_PRIORITY: str = _WEB["priority"]
BRAVE_SEARCH_API_KEY: str = _WEB["brave_api_key"]
TAVILY_API_KEY: str = _WEB["tavily_api_key"]
ALWAYS_WEB_SEARCH: bool = _WEB["always"]


# ---------------------------------------------------------------------------------------------
# Live data updater (stocks / RSS). Outbound traffic, so OFF by default in local-only mode; an
# explicit LIVE_UPDATE_ENABLED=true still turns it on. Hosted mode keeps the old default (on).
# ---------------------------------------------------------------------------------------------
def resolve_live_updates_enabled(env: Mapping[str, str], local_only: bool) -> bool:
    return _parse_bool(env, "LIVE_UPDATE_ENABLED", not local_only)


LIVE_UPDATES_ENABLED: bool = resolve_live_updates_enabled(os.environ, LLM_SETTINGS.local_only)
