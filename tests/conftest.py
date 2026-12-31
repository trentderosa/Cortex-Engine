"""Shared pytest fixtures for Cortex Engine.

CRITICAL: this file sets environment variables *before* importing cortex_engine.api,
because cortex_engine.core.config / storage / api all read os.environ at *module import
time* to build module-level singletons (DB path, LLM client, search provider, etc).
Getting the import order wrong means tests would run against production defaults.

Tests never touch the real cortex.db — DB_PATH is forced to a fresh temp file
for the whole test session.
"""
import os
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

# Never load the developer's .env during tests (see cortex_engine/core/config.py).
os.environ["CORTEX_SKIP_DOTENV"] = "1"
_TEST_DB_DIR = Path(tempfile.mkdtemp(prefix="cortex_test_db_"))
os.environ["DB_PATH"] = str(_TEST_DB_DIR / "test_cortex.db")
# Never a developer's real Postgres: DATABASE_URL counts only together with CORTEX_TEST_USE_DATABASE_URL=1, as in CI. The
# server must be a throwaway one. The app under test then runs on it, and the tests create their databases there.
_TEST_SERVER_URL = os.environ.pop("DATABASE_URL", None)
if os.environ.pop("CORTEX_TEST_USE_DATABASE_URL", "") == "1":
    if not _TEST_SERVER_URL:
        raise RuntimeError("CORTEX_TEST_USE_DATABASE_URL=1 needs DATABASE_URL.")
    from psycopg.conninfo import conninfo_to_dict

    _host = conninfo_to_dict(_TEST_SERVER_URL).get("host") or "localhost"
    if _host not in ("localhost", "127.0.0.1", "::1") and not _host.startswith("/"):
        raise RuntimeError("The test server in DATABASE_URL must be on this machine.")
elif _TEST_SERVER_URL and os.environ.get("CI"):
    raise RuntimeError("CI set DATABASE_URL without CORTEX_TEST_USE_DATABASE_URL=1, so it would not be tested.")
else:
    _TEST_SERVER_URL = None
os.environ["OPENAI_API_KEY"] = "sk-test-dummy-not-a-real-key"
# Strict local-first defaults for the app under test; a developer's shell/.env can't change them.
os.environ["LOCAL_ONLY"] = "true"
os.environ["LLM_PROVIDER"] = "ollama"
for _key in ("LLM_MODEL", "OLLAMA_NUM_CTX", "OLLAMA_TIMEOUT", "ATTACHMENT_MAX_CHARS"):
    os.environ.pop(_key, None)
os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:9"  # nothing answers there, so an Ollama on this computer can't change a result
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

from cortex_engine import api  # noqa: E402
from cortex_engine.api import app  # noqa: E402
from cortex_engine.core import database  # noqa: E402
from cortex_engine.core.live_data_store import LiveDataStore  # noqa: E402
from cortex_engine.core.storage import ChatStorage  # noqa: E402


def _create_database(server_url: str) -> str:
    """Create a new, empty database and return its URL."""
    import psycopg

    name = f"t_{uuid.uuid4().hex}"
    with psycopg.connect(server_url, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    return urlunsplit(urlsplit(server_url)._replace(path=f"/{name}"))


def _close_database(url: str) -> None:
    pool = database._postgres.pop(url, None)
    if pool:
        pool.close()


if _TEST_SERVER_URL:
    _app_url = _create_database(_TEST_SERVER_URL)
    api.storage = ChatStorage(database_url=_app_url)
    api.live_store = api.chat_service.live_store = LiveDataStore(database_url=_app_url)


def pytest_report_header():
    return f"app under test uses: {'Postgres' if api.storage.db.is_postgres else 'SQLite'}"


def pytest_sessionfinish():
    database.close_databases()


@pytest.fixture(scope="session")
def api_client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _signed_out(api_client):
    """All tests share its cookies too, so one that signs in must not leave the next one signed in, whatever the order."""
    yield
    api_client.cookies.clear()


@pytest.fixture(autouse=True)
def _reset_rate_limiters():
    """All tests share one TestClient IP, so per-minute auth/chat limits would trip across tests.

    Tests that exercise a limiter itself should drive it explicitly within the test.
    """
    from cortex_engine import api

    for value in vars(api).values():
        if isinstance(value, api.SlidingWindowRateLimiter):
            with value._lock:
                value._events.clear()
    yield


@pytest.fixture(autouse=True)
def _agent_context(monkeypatch):
    """The real one asks Ollama for the model's window. tests/test_llm_backend.py tests it below this."""
    from cortex_engine.core.llm_wrapper import LLMWrapper

    monkeypatch.setattr(LLMWrapper, "agent_context", lambda self, model=None: self.settings.agent_num_ctx)


@pytest.fixture(autouse=True)
def _one_agent(monkeypatch):
    """The tests of the agent script the replies of one conversation. test_local_workers.py tests Auto and the workers."""
    from cortex_engine.core import local_workers

    monkeypatch.setattr(local_workers, "DEFAULT_MODE", "single")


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
    """The server CI provides, or a real, throwaway one on this machine (from requirements-dev.txt; no Docker needed)."""
    if _TEST_SERVER_URL:
        yield _TEST_SERVER_URL
        return
    import pixeltable_pgserver

    server = pixeltable_pgserver.get_server(tempfile.mkdtemp(prefix="cortex_pg_"), cleanup_mode="delete")
    yield server.get_uri()
    database.close_databases()
    server.cleanup()


@pytest.fixture()
def postgres_url(_postgres_server):
    """The URL of a new, empty Postgres database."""
    url = _create_database(_postgres_server)
    yield url
    _close_database(url)


@pytest.fixture(params=["sqlite", "postgres"])
def open_store(request, tmp_path):
    """Opens the test's database. Calling it again is what a restarted app does: new objects, same data."""
    if request.param == "sqlite":
        return lambda: ChatStorage(tmp_path / "store.db")
    url = request.getfixturevalue("postgres_url")

    def reopen():
        _close_database(url)
        return ChatStorage(database_url=url)

    return reopen


class FakeKeychain(dict):
    """Instead of the macOS Keychain. By account: the secret."""

    def set(self, account: str, secret: bytes) -> None:
        self[account] = secret

    def delete(self, account: str) -> None:
        self.pop(account, None)


@pytest.fixture(autouse=True)
def keychain(monkeypatch):
    """No test ever reaches the real Keychain, on a Mac or in CI."""
    made = FakeKeychain()
    monkeypatch.setattr(api, "_open_keychain", lambda *service: made)
    monkeypatch.setattr(api.google_account, "open_keychain", FakeKeychain)
    return made
