"""Shared pytest fixtures for Cortex Engine.

CRITICAL: this file sets environment variables *before* importing gpt_project.api,
because gpt_project.core.config / storage / api all read os.environ at *module import
time* to build module-level singletons (DB path, LLM client, search provider, etc).
Getting the import order wrong means tests would run against production defaults.

Tests never touch the real gpt_project.db — DB_PATH is forced to a fresh temp file
for the whole test session.
"""
import os
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

# Never load the developer's .env during tests (see gpt_project/core/config.py).
os.environ["CORTEX_SKIP_DOTENV"] = "1"
_TEST_DB_DIR = Path(tempfile.mkdtemp(prefix="cortex_test_db_"))
os.environ["DB_PATH"] = str(_TEST_DB_DIR / "test_cortex.db")
os.environ.pop("DATABASE_URL", None)  # never a developer's real Postgres
os.environ["OPENAI_API_KEY"] = "sk-test-dummy-not-a-real-key"
# Strict local-first defaults for the app under test; a developer's shell/.env can't change them.
os.environ["LOCAL_ONLY"] = "true"
os.environ["LLM_PROVIDER"] = "ollama"
for _key in ("LLM_MODEL", "OLLAMA_BASE_URL", "OLLAMA_NUM_CTX", "OLLAMA_TIMEOUT", "ATTACHMENT_MAX_CHARS"):
    os.environ.pop(_key, None)
os.environ["LIVE_UPDATE_ENABLED"] = "false"
os.environ["RUN_UPDATER_IN_API"] = "false"
os.environ["WEB_SEARCH_PROVIDER"] = "disabled"
os.environ["PASSWORD_RESET_DEV_MODE"] = "true"
os.environ["ALLOWED_ORIGINS"] = ""
os.environ.pop("CREATOR_EMAIL", None)
os.environ.pop("CREATOR_PASSWORD", None)
os.environ.pop("CREATOR_BOOTSTRAP_SECRET", None)
os.environ.pop("STRIPE_SECRET_KEY", None)
os.environ.pop("STRIPE_WEBHOOK_SECRET", None)

from starlette.testclient import TestClient  # noqa: E402

from gpt_project.api import app  # noqa: E402
from gpt_project.core.database import close_databases  # noqa: E402
from gpt_project.core.storage import ChatStorage  # noqa: E402


@pytest.fixture(scope="session")
def api_client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _reset_rate_limiters():
    """All tests share one TestClient IP, so per-minute auth/chat limits would trip across tests.

    Tests that exercise a limiter itself should drive it explicitly within the test.
    """
    from gpt_project import api

    for value in vars(api).values():
        if isinstance(value, api.SlidingWindowRateLimiter):
            with value._lock:
                value._events.clear()
    yield


@pytest.fixture()
def client(api_client):
    # The TestClient is session-scoped, so cookies set by /auth/register or /auth/login in one
    # test would otherwise make later "anonymous" requests authenticated. Start each test clean.
    api_client.cookies.clear()
    return api_client


def unique_email(prefix: str = "user") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


DEFAULT_TEST_PASSWORD = "correct horse battery staple 1"


@pytest.fixture()
def make_user(client):
    """Factory fixture: register a fresh user and return their auth context."""

    def _make(prefix: str = "user") -> dict:
        email = unique_email(prefix)
        resp = client.post(
            "/auth/register",
            json={"email": email, "password": DEFAULT_TEST_PASSWORD},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        return {
            "email": email,
            "password": DEFAULT_TEST_PASSWORD,
            "token": body["token"],
            "user": body["user"],
            "headers": {"Authorization": f"Bearer {body['token']}"},
        }

    return _make


@pytest.fixture(scope="session")
def _postgres_server():
    """A real, throwaway Postgres on this machine (installed by requirements-dev.txt; no Docker needed)."""
    import pixeltable_pgserver

    server = pixeltable_pgserver.get_server(tempfile.mkdtemp(prefix="cortex_pg_"), cleanup_mode="delete")
    yield server.get_uri()
    close_databases()
    server.cleanup()


@pytest.fixture()
def postgres_url(_postgres_server):
    """The URL of a new, empty Postgres database."""
    import psycopg

    name = f"t_{uuid.uuid4().hex}"
    with psycopg.connect(_postgres_server, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    yield urlunsplit(urlsplit(_postgres_server)._replace(path=f"/{name}"))
    close_databases()


@pytest.fixture(params=["sqlite", "postgres"])
def open_store(request, tmp_path):
    """Opens the test's database. Calling it again is what a restarted app does: new objects, same data."""
    if request.param == "sqlite":
        return lambda: ChatStorage(tmp_path / "store.db")
    url = request.getfixturevalue("postgres_url")

    def reopen():
        close_databases()
        return ChatStorage(database_url=url)

    return reopen
