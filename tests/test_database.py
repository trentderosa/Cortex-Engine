"""The storage layer must behave the same on SQLite and on Postgres. Postgres here is a real server, not a mock."""
import hashlib
import inspect
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest

from cortex_engine.core import database
from cortex_engine.core.config import BASE_DIR, LLMConfigError, database_warning, resolve_database_url
from cortex_engine.core.database import Row, open_database, schema_to_postgres, to_postgres, utc_timestamp
from cortex_engine.core.live_data_store import LiveDataStore
from cortex_engine.core.storage import ChatStorage
from tests import conftest

PASSWORD = "correct horse battery"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f-]{27}")
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")


# --- Translation --------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "sql, expected",
    [
        ("a = ? AND b IN (?,?)", "a = %s AND b IN (%s,%s)"),
        ("a = '?' AND b = ?", "a = '?' AND b = %s"),
        ("a = 'it''s ?' AND b = ?", "a = 'it''s ?' AND b = %s"),
        ("a -- really?\n = ?", "a -- really?\n = %s"),
        ("a LIKE '50%' AND b % 2 = ?", "a LIKE '50%%' AND b %% 2 = %s"),
    ],
)
def test_placeholders(sql, expected):
    assert to_postgres(sql) == expected


def test_schema_translation():
    ddl = schema_to_postgres("id INTEGER PRIMARY KEY AUTOINCREMENT, n INTEGER, x REAL, e DATETIME NOT NULL, c DATETIME DEFAULT CURRENT_TIMESTAMP")
    assert not re.search(r"INTEGER|REAL|AUTOINCREMENT|DATETIME|CURRENT_TIMESTAMP", ddl)
    assert 'e TEXT COLLATE "C" NOT NULL,' in ddl  # no default: a session without an expiry must be refused


def test_row_works_like_a_sqlite_row():
    row = Row((7, "x"), {"id": 0, "name": 1})
    assert (row[0], row["name"], dict(row), [*row]) == (7, "x", {"id": 7, "name": "x"}, [7, "x"])
    with pytest.raises(KeyError):
        row["other"]


# --- Real Postgres --------------------------------------------------------------------------------
def test_connect_commits_and_rolls_back(postgres_url):
    db = open_database(database_url=postgres_url)
    with db.connect() as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES (?)", ("kept\x00",))  # Postgres refuses NUL characters
    with pytest.raises(RuntimeError), db.connect() as conn:
        conn.execute("INSERT INTO t VALUES ('lost')")
        raise RuntimeError
    with db.connect() as conn:
        assert [row["v"] for row in conn.execute("SELECT v FROM t").fetchall()] == ["kept\ufffd"]


def test_requests_at_the_same_time_never_share_a_connection(postgres_url):
    store = ChatStorage(database_url=postgres_url)
    users = [store.create_user(f"u{n}@example.com", PASSWORD)["id"] for n in range(4)]
    barrier = threading.Barrier(len(users))

    def work(user_id):
        barrier.wait()
        for n in range(15):
            conversation = store.create_conversation(user_id)
            store.add_message(conversation, "user", f"{user_id}:{n}")
        return [c["preview"] for c in store.list_conversations(user_id=user_id)]

    with ThreadPoolExecutor(len(users)) as pool:
        for user_id, previews in zip(users, pool.map(work, users)):
            assert sorted(previews) == sorted(f"{user_id}:{n}" for n in range(15))


def test_two_processes_can_create_the_schema_together(postgres_url):
    databases = [database.PostgresDatabase(postgres_url) for _ in range(4)]  # separate pools, as in separate processes

    def create(db):
        store = ChatStorage.__new__(ChatStorage)
        store.db = db
        store._init_db()

    try:
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(create, databases))
    finally:
        for db in databases:
            db.close()


def test_one_pool_per_url(postgres_url):
    assert open_database(database_url=postgres_url) is open_database(database_url=postgres_url)


def test_a_dropped_connection_is_replaced(postgres_url):
    """Hosted Postgres closes idle connections. The next request must not fail."""
    store = ChatStorage(database_url=postgres_url)
    import psycopg

    with psycopg.connect(postgres_url, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
    assert store.conversation_exists("nope") is False


# --- Every query, on both databases ---------------------------------------------------------------
class Recorder:
    """Calls the store and keeps every result, with random ids and times replaced so two runs can be compared."""

    def __init__(self, store):
        self.store, self.log, self.called, self.ids = store, [], set(), {}

    def __getattr__(self, name):
        def call(*args, **kwargs):
            result = getattr(self.store, name)(*args, **kwargs)
            self.called.add(name)
            self.log.append((name, self._stable(result)))
            return result

        return call

    def _stable(self, value):
        if isinstance(value, dict):
            return {key: self._stable(item) for key, item in value.items() if key != "generated_at"}
        if isinstance(value, (list, tuple)):
            return [self._stable(item) for item in value]
        if isinstance(value, str):
            if len(value) > 50 and " " not in value:
                return "<token>"
            value = UUID.sub(lambda m: self.ids.setdefault(m.group(), f"<id {len(self.ids)}>"), value)
            return TIMESTAMP.sub("<time>", value)
        return value


def use_everything(s):
    ada = s.create_user("Ada@Example.com ", PASSWORD)["id"]
    bob = s.create_user("bob@example.com", PASSWORD)["id"]
    s.upsert_creator_user("boss@example.com", PASSWORD)
    s.upsert_creator_user("boss@example.com", PASSWORD + "2")
    s.sync_creator_plan("boss@example.com")
    s.sync_creator_plan("nobody@example.com")
    for password in (PASSWORD, "wrong"):
        s.authenticate_user_detailed("ada@example.com", password)
        s.authenticate_user("ada@example.com", password)
    s.change_password(ada, "wrong", PASSWORD), s.change_password(ada, PASSWORD, PASSWORD)
    s.reset_password_with_token(s.create_password_reset_token("ada@example.com"), PASSWORD)
    s.reset_password_with_token("bad", PASSWORD)
    s.reset_password_by_email("ada@example.com", PASSWORD)
    token = s.create_session(ada)
    s.get_user_by_token(token, max_age_days=30), s.get_user_by_token(token), s.get_user_by_token("bad", max_age_days=1)
    s.touch_session(token), s.touch_session("bad")
    s.delete_session(token), s.create_session(ada), s.delete_sessions_for_user(ada)
    s.get_user_by_id(ada), s.get_user_by_id(999), s.get_user_by_email("ada@example.com")
    s.set_user_plan_by_email("ada@example.com", "pro5"), s.set_user_plan_by_id(bob, "pro10")
    s.set_user_billing_ids(ada, stripe_customer_id="cus_1"), s.set_user_billing_ids(ada, stripe_subscription_id="sub_1")
    s.set_user_plan_by_stripe_customer("cus_1", "pro10"), s.set_subscription_by_stripe_customer("cus_1", "sub_2")
    s.get_user_by_id(ada)

    for model in ("m1", "m1", None, "m2"):
        s.record_usage_event(ada, provider="openai" if model else None, model=model)
    s.record_usage_event(ada, event_type="image_generation")
    s.record_anonymous_prompt("openai", "m2"), s.record_anonymous_prompt()
    s.usage_count_last_hour(ada), s.usage_count_last_hour(ada, event_type="image_generation"), s.usage_count_last_hour(bob)

    chat, guest, empty = s.create_conversation(ada), s.create_conversation(), s.create_conversation(ada)
    s.add_message(chat, "user", "50% of 'what'? \u2603")
    answer = s.add_message(chat, "assistant", "Half", [{"label": "a.txt", "ordinal": 0}])
    s.add_turn(chat, "Why?", "Because", [{"label": "b.txt", "ordinal": 1}])
    s.add_message(guest, "user", "hello")
    s.get_messages(chat), s.get_messages(chat, limit=1), s.get_cited_messages(chat)
    s.get_message_citations(chat), s.get_message_citations(chat, answer), s.get_message_citations(chat, 999)
    s.set_conversation_title(chat, "A title")
    s.list_conversations(user_id=ada), s.list_conversations(user_id=ada, include_conversation_ids=[guest]), s.list_conversations(limit=1)
    s.claim_anonymous_conversation(guest, ada), s.claim_anonymous_conversations([guest, chat, "", "nope"], ada)
    s.get_conversation_record(chat), s.conversation_exists(chat), s.conversation_exists("nope")
    s.conversation_owner(chat), s.conversation_workspace(chat)
    for profile in ({"name": "Ada"}, {"name": "Ada L."}):
        s.upsert_user_profile(chat, profile), s.get_user_profile(chat)
        s.upsert_user_memory(ada, profile), s.get_user_memory(ada)

    team = s.create_workspace("Team", ada)["id"]
    s.update_workspace(team, sources_only=True, instructions="Be brief"), s.update_workspace(team, instructions=""), s.update_workspace("missing", True)
    s.add_workspace_member(team, bob), s.add_workspace_member(team, bob)
    s.get_workspace(team), s.get_workspace("nope"), s.get_workspace_member(team, bob), s.get_workspace_member(team, 999)
    team_chat, other_chat = s.create_conversation(ada, team), s.create_conversation(bob, team)
    message = s.add_message(team_chat, "user", "plan the launch")
    s.list_user_workspaces(bob), s.list_conversations(workspace_id=team)
    text = "The launch budget is 88,400 dollars. " * 60
    upload = s.add_uploaded_file(team_chat, "plan.txt", "text/plain", text, len(text) + 5)
    shared = s.add_user_knowledge_file(ada, "team.txt", text, workspace_id=team, total_chars=len(text))
    note = s.add_user_knowledge_file(ada, "private.txt", "my note")
    for source, file_id in (("upload", upload), ("knowledge", shared), ("knowledge", note), ("upload", 999)):
        s.get_document_text(source, file_id), s.get_document_chunks(source, file_id)
        for user in (ada, bob, None):
            s.can_read_document(source, file_id, other_chat, user)
    s.list_attached_documents(team_chat), s.list_project_documents(team, other_chat, 10), s.list_personal_documents(ada, 10)
    s.list_user_knowledge_files(ada), s.list_workspace_knowledge_files(team), s.get_workspace_knowledge_content(team)
    s.list_workspace_uploaded_files(team)
    decision = s.add_workspace_memory_item(team, ada, team_chat, message, "Decision", "Launch", "Launch in May", ["launch"], 0.9)
    budget = s.add_workspace_memory_item(team, bob, None, None, "fact", "Budget", "Budget is fixed", None, 5)
    s.list_workspace_memory_items(team), s.search_workspace_memory(team, "launch")
    s.add_workspace_memory_item(team, ada, team_chat, message, "summary", "Turn", "Asked about: launch in May", None, 0.5)
    file_memory = s.add_workspace_memory_item(team, ada, team_chat, None, "file", "File: plan.txt", "plan.txt: launch", None, 0.7)
    s.get_workspace_memory_item(team, decision), s.get_workspace_memory_item("nope", decision)
    s.update_workspace_memory_item(team, decision, "Launch in June", ["june"]), s.update_workspace_memory_item("nope", decision, "x", [])
    s.list_workspace_memory_items(team), s.delete_workspace_memory_item("nope", file_memory)
    s.delete_workspace_memory_item(team, budget), s.delete_workspace_memory_item(team, budget)
    s.list_conversations(user_id=ada, general_only=True)
    s.admin_stats(), s.admin_metrics("boss@example.com")

    s.delete_conversation(team_chat, bob), s.delete_conversation(team_chat, ada), s.delete_conversation(empty)
    s.list_workspace_memory_items(team)  # project memory outlives the chat, except for the chat's files
    s.delete_user_knowledge_file(shared, ada)
    s.delete_user_knowledge_file(note, bob), s.delete_user_knowledge_file(note, ada)
    s.list_conversations(user_id=ada)

    s.update_workspace(team, name="Launch team")
    s.add_turn(other_chat, "Why?", "Because", [{"label": "b.txt", "ordinal": 1}])
    s.add_uploaded_file(other_chat, "more.txt", "text/plain", text, len(text)), s.add_user_knowledge_file(ada, "again.txt", text, workspace_id=team, total_chars=len(text))
    s.upsert_user_profile(other_chat, {"name": "Bob"})
    s.delete_workspace("nope"), s.delete_workspace(team)
    s.get_workspace(team), s.list_user_workspaces(ada), s.list_workspace_memory_items(team), s.get_messages(other_chat), s.list_conversations(user_id=bob)


def test_every_storage_method_gives_the_same_result_on_both(postgres_url, tmp_path):
    runs = [Recorder(ChatStorage(tmp_path / "a.db")), Recorder(ChatStorage(database_url=postgres_url))]
    for run in runs:
        use_everything(run)
    on_sqlite, on_postgres = runs
    # SQLite keeps the id of a deleted chat, where Postgres clears it.
    source = {"source_conversation_id"}
    strip = lambda v: {k: strip(i) for k, i in v.items() if k not in source} if isinstance(v, dict) else [strip(i) for i in v] if isinstance(v, list) else v
    for expected, actual in zip(on_sqlite.log, on_postgres.log, strict=True):
        assert strip(actual[1]) == strip(expected[1]), expected[0]
    public = {name for name, _ in inspect.getmembers(ChatStorage, inspect.isfunction) if not name.startswith("_")}
    assert public - on_postgres.called == set(), "add these to use_everything, so they are checked on Postgres"


def test_sessions_and_resets_expire_on_both(open_store):
    store = open_store()
    user = store.create_user("a@example.com", PASSWORD)["id"]
    token = store.create_session(user)
    reset = store.create_password_reset_token("a@example.com")
    past = utc_timestamp(-timedelta(seconds=5))
    with store._connect() as conn:
        conn.execute("UPDATE user_sessions SET created_at = ?", (utc_timestamp(-timedelta(days=31)),))
    assert store.get_user_by_token(token, max_age_days=30) is None
    assert store.get_user_by_token(token, max_age_days=32)["id"] == user
    with store._connect() as conn:
        conn.execute("UPDATE user_sessions SET expires_at = ?", (past,))
        conn.execute("UPDATE password_reset_tokens SET expires_at = ?", (past,))
    assert store.get_user_by_token(token) is None
    assert store.touch_session(token) is False
    assert store.reset_password_with_token(reset, PASSWORD) is False


def stored_tokens(store):
    with store._connect() as conn:
        return [[row[0] for row in conn.execute(f"SELECT token FROM {table} ORDER BY token").fetchall()] for table in ("user_sessions", "password_reset_tokens")]


def test_only_hashes_of_tokens_are_stored_on_both(open_store):
    store = open_store()
    user = store.create_user("a@example.com", PASSWORD)["id"]
    token, second = store.create_session(user), store.create_session(user)
    reset = store.create_password_reset_token("a@example.com")
    sha = lambda text: hashlib.sha256(text.encode()).hexdigest()  # noqa: E731
    assert stored_tokens(store) == [sorted([sha(token), sha(second)]), [sha(reset)]]
    assert store.get_user_by_token(token)["id"] == user and store.touch_session(token)
    for wrong in ("", "nope", token[:-1], token + "x", token.swapcase(), sha(token), f" {token}", "\x00", "\udcff"):  # what is stored is no key either
        assert store.get_user_by_token(wrong) is None and store.touch_session(wrong) is False
        store.delete_session(wrong)
    assert store.reset_password_with_token(sha(reset), PASSWORD) is False
    store.delete_session(token)
    assert store.get_user_by_token(token) is None and store.get_user_by_token(second)["id"] == user
    assert store.reset_password_with_token(reset, PASSWORD) is True and stored_tokens(store) == [[], []]


def test_a_session_lasts_30_days_on_both(open_store):
    store = open_store()
    user = store.create_user("a@example.com", PASSWORD)["id"]
    token = store.create_session(user)

    def expiry():
        with store._connect() as conn:
            return str(conn.execute("SELECT expires_at FROM user_sessions").fetchone()[0])

    def age(days):
        with store._connect() as conn:
            conn.execute("UPDATE user_sessions SET expires_at = ?", (utc_timestamp(timedelta(days=30 - days)),))

    assert utc_timestamp(timedelta(days=30, minutes=-1)) < expiry() <= utc_timestamp(timedelta(days=30))
    age(29)
    assert store.get_user_by_token(token)["id"] == user and store.touch_session(token) and expiry() > utc_timestamp(timedelta(days=29))
    age(31)
    assert store.get_user_by_token(token) is None and store.touch_session(token) is False


def test_tokens_stored_before_they_were_hashed_are_ended_on_both(open_store):
    store = open_store()
    user = store.create_user("a@example.com", PASSWORD)["id"]
    kept = store.create_session(user)
    old = secrets.token_urlsafe(48)
    with store._connect() as conn:
        for table in ("user_sessions", "password_reset_tokens"):
            conn.execute(f"INSERT INTO {table} (token, user_id, expires_at) VALUES (?, ?, ?)", (old, user, utc_timestamp(timedelta(days=180))))
    assert store.get_user_by_token(old) is None, "also before the next start"
    for _ in range(2):
        store = open_store()
        assert stored_tokens(store) == [[hashlib.sha256(kept.encode()).hexdigest()], []]
        assert store.get_user_by_token(old) is None and store.get_user_by_token(kept)["id"] == user
        assert store.reset_password_with_token(old, PASSWORD) is False
    assert store.authenticate_user("a@example.com", PASSWORD)["id"] == user


def test_usage_older_than_an_hour_is_not_counted(open_store):
    store = open_store()
    user = store.create_user("a@example.com", PASSWORD)["id"]
    store.record_usage_event(user), store.record_usage_event(user)
    with store._connect() as conn:
        conn.execute("UPDATE usage_events SET created_at = ? WHERE id = 1", (utc_timestamp(-timedelta(minutes=61)),))
    assert store.usage_count_last_hour(user) == 1


def test_timestamps_are_utc_text_on_both(open_store):
    store = open_store()
    created = store.create_user("a@example.com", PASSWORD)["created_at"]
    assert abs(datetime.strptime(created, database.TIMESTAMP_FORMAT) - datetime.strptime(utc_timestamp(), database.TIMESTAMP_FORMAT)) < timedelta(seconds=5)


def test_newest_chat_is_first_even_within_one_second(open_store):
    store = open_store()
    user = store.create_user("a@example.com", PASSWORD)["id"]
    chats = [store.create_conversation(user) for _ in range(6)]
    for chat in chats:
        store.add_message(chat, "user", "hi")
    with store._connect() as conn:
        conn.execute("UPDATE messages SET created_at = '2026-01-01 00:00:00'")
    assert [c["conversation_id"] for c in store.list_conversations(user_id=user)] == chats[::-1]


def test_indexing_a_file_twice_is_harmless(open_store):
    """Two questions at the same moment can both index an older file."""
    store = open_store()
    file_id = store.add_uploaded_file(store.create_conversation(), "a.txt", "text/plain", "Some text.")
    with store._connect() as conn:
        store._index_document(conn, "upload", file_id, "a.txt", "text/plain", "Some text.")
    assert len(store.get_document_chunks("upload", file_id)) == 1


def test_live_data_on_both(postgres_url, tmp_path):
    for store in (LiveDataStore(tmp_path / "live.db"), LiveDataStore(database_url=postgres_url)):
        store.upsert_snapshot("stock", "SPY", {"price": 1})
        store.upsert_snapshot("stock", "SPY", {"price": 2})
        store.upsert_snapshot("stock", "QQQ", {"price": 3})
        assert [(r["source_key"], r["payload"]) for r in store.get_latest("stock")] == [("QQQ", {"price": 3}), ("SPY", {"price": 2})]


# --- Configuration --------------------------------------------------------------------------------
URL = "postgresql://user:s3cret@db.example.com/cortex"


def test_database_url_is_only_used_in_hosted_mode():
    assert resolve_database_url({"DATABASE_URL": URL}, local_only=True) is None
    assert resolve_database_url({"DATABASE_URL": f" {URL} "}, local_only=False) == URL
    assert resolve_database_url({"DATABASE_URL": " "}, local_only=False) is None
    assert resolve_database_url({"DATABASE_URL": "postgres://u:a%23b@db:5432/x?sslmode=require"}, local_only=False)


@pytest.mark.parametrize(
    "url",
    ["mysql://user:s3cret@db/x", *(f"postgresql://user:s3cret{c}more@db/x" for c in "/#?@ [")],
)
def test_a_malformed_database_url_is_refused_without_quoting_it(url):
    with pytest.raises(LLMConfigError) as error:
        resolve_database_url({"DATABASE_URL": url}, local_only=False)
    assert not re.search("s3cret|more", str(error.value)) and error.value.__suppress_context__ | (error.value.__context__ is None)


def test_an_unreadable_database_url_is_refused_without_quoting_it():
    with pytest.raises(ValueError) as error:
        database.PostgresDatabase("postgresql://user:s3cret%zz@db/x")
    assert "s3cret" not in str(error.value) and error.value.__suppress_context__


@pytest.mark.parametrize(
    "env, local_only, expected",
    [
        ({"RENDER": "true"}, False, "ERASED"),
        ({"RENDER": "true", "DATABASE_URL": URL}, False, None),
        ({}, False, None),
        ({"RENDER": "true"}, True, None),
        ({"DATABASE_URL": URL}, True, "ignored"),
    ],
)
def test_startup_warning(env, local_only, expected):
    warning = database_warning(env, local_only)
    assert (expected in warning and "s3cret" not in warning) if expected else warning is None


def test_the_app_under_test_is_on_the_database_ci_asked_for(client):
    assert client.get("/health").json()["database"] == ("postgres" if conftest._TEST_SERVER_URL else "sqlite")


def _import_app(tmp_path, **env):
    code = (
        "import sys, cortex_engine.api as api\n"
        "print('DRIVER', any(m.split('.')[0].startswith('psycopg') for m in sys.modules))\n"
        "print('STORE', api.storage.db_path, api.live_store.db.is_postgres, api.health()['database'])"
    )
    base = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "CORTEX_SKIP_DOTENV": "1", "LIVE_UPDATE_ENABLED": "false"}
    return subprocess.run([sys.executable, "-c", code], cwd=BASE_DIR, env={**base, **env}, capture_output=True, text=True, timeout=60)


def test_local_mode_never_loads_the_postgres_driver(tmp_path):
    result = _import_app(tmp_path, DATABASE_URL=URL)
    assert "DRIVER False" in result.stdout, result.stderr
    assert f"STORE {tmp_path / '.cortex-engine' / 'cortex.db'} False sqlite" in result.stdout
    assert "DATABASE_URL is ignored" in result.stderr


def test_hosted_app_warns_on_render_without_a_database_url(tmp_path):
    hosted = {"LOCAL_ONLY": "false", "LLM_PROVIDER": "openai", "OPENAI_API_KEY": "sk-dummy", "RENDER": "true", "DB_PATH": str(tmp_path / "x.db")}
    result = _import_app(tmp_path, **hosted)
    assert result.returncode == 0, result.stderr
    assert "DATABASE_URL is not set" in result.stderr


def test_existing_sqlite_files_are_upgraded(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY, created_at DATETIME DEFAULT CURRENT_TIMESTAMP)")
        conn.execute("INSERT INTO conversations (id) VALUES ('old')")
    assert ChatStorage(path).get_conversation_record("old")["title"] is None


def test_other_accounts_of_the_computer_can_not_read_the_local_database(tmp_path):
    import os
    import sqlite3

    from cortex_engine.core.database import keep_private

    if os.name == "nt":
        return
    new, old = tmp_path / "a" / "new.db", tmp_path / "old.db"
    with sqlite3.connect(old) as conn:
        conn.execute("CREATE TABLE t (x)")
    old.chmod(0o644), (tmp_path / "old.db-wal").touch(0o644)
    keep_private(new), keep_private(old)
    assert [path.stat().st_mode & 0o777 for path in (new, old, tmp_path / "old.db-wal")] == [0o600] * 3
    with sqlite3.connect(old) as conn:
        conn.execute("INSERT INTO t VALUES (1)")
    with sqlite3.connect(new) as conn:
        conn.execute("CREATE TABLE t (x)")
