"""Creator-only admin dashboard: who can reach it, what it counts, and what it must never contain."""
import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from cortex_engine import api
from cortex_engine.core.config import WEB_DIR
from cortex_engine.core.storage import ChatStorage

CREATOR = "dashboard-creator@example.com"
PASSWORD = "creator password 1"
ZERO = {"today": 0, "7d": 0, "30d": 0}
PLAN_BODY = {"email": "nobody@example.com", "plan": "free"}


def _admin_routes():
    """Every admin route the app really has, so a route added later without the guard fails here."""
    return sorted(
        (method, route.path)
        for route in api.app.routes
        if re.match(r"/(api/)?admin(/|$)", getattr(route, "path", ""))
        for method in route.methods - {"HEAD", "OPTIONS"}
    )


ROUTES = _admin_routes()


def _call(client, route, token=None):
    method, path = route
    client.cookies.clear()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.request(method, path, headers=headers, json=PLAN_BODY if method == "POST" else None)


@pytest.fixture()
def creator_token(client, monkeypatch):
    monkeypatch.setattr(api, "CREATOR_EMAIL", CREATOR)
    monkeypatch.setattr(api, "CREATOR_PASSWORD", PASSWORD)
    api._ensure_creator_account(reason="test")
    token = client.post("/auth/login", json={"email": CREATOR, "password": PASSWORD}).json()["token"]
    client.cookies.clear()
    return token


@pytest.fixture()
def store(tmp_path):
    return ChatStorage(tmp_path / "metrics.db")


@pytest.fixture()
def fake_llm(monkeypatch):
    monkeypatch.setattr(api.llm._backend, "chat", lambda *a, **_: "ok")
    monkeypatch.setattr(api.llm._backend, "chat_stream", lambda *a, **_: iter(["ok"]))


def _ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S")


def _user(store, email, plan="free", created_at=None):
    with store._connect() as conn:
        return conn.execute(
            "INSERT INTO users (email, password_hash, plan, created_at) VALUES (?, 'x', ?, ?)",
            (email, plan, created_at or _ago(days=100)),
        ).lastrowid


def _event(store, user_id, created_at, provider="ollama", model="qwen", event_type="chat_input"):
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO usage_events (user_id, event_type, provider, model, created_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, event_type, provider, model, created_at),
        )


def _anonymous(store, created_at, provider="ollama", model="qwen"):
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO anonymous_prompt_events (provider, model, created_at) VALUES (?, ?, ?)",
            (provider, model, created_at),
        )


# --- Access -----------------------------------------------------------------------------------
def test_the_expected_admin_routes_exist():
    assert {("GET", "/admin"), ("GET", "/api/admin/metrics"), ("GET", "/admin/stats"), ("POST", "/admin/users/plan")} <= set(ROUTES)


@pytest.mark.parametrize("route", ROUTES, ids=str)
def test_signed_out_gets_401(client, creator_token, route):
    assert _call(client, route).status_code == 401
    assert _call(client, route, "not-a-real-token").status_code == 401


@pytest.mark.parametrize("route", ROUTES, ids=str)
def test_expired_or_logged_out_creator_gets_401(client, creator_token, route):
    creator_id = api.storage.get_user_by_email(CREATOR)["id"]
    expired = api.storage.create_session(creator_id)
    with api.storage._connect() as conn:
        conn.execute("UPDATE user_sessions SET expires_at = '2020-01-01 00:00:00' WHERE token = ?", (hashlib.sha256(expired.encode()).hexdigest(),))
    assert _call(client, route, expired).status_code == 401
    client.post("/auth/logout", headers={"Authorization": f"Bearer {creator_token}"})
    assert _call(client, route, creator_token).status_code == 401


@pytest.mark.parametrize("plan", ["free", "pro5", "pro10", "creator"])
@pytest.mark.parametrize("route", ROUTES, ids=str)
def test_every_other_account_gets_403_whatever_its_plan(client, creator_token, make_user, route, plan):
    other = make_user()
    api.storage.set_user_plan_by_email(other["email"], plan)
    resp = _call(client, route, other["token"])
    assert resp.status_code == 403
    assert "recent_signups" not in resp.text and "/api/admin/metrics" not in resp.text


@pytest.mark.parametrize("setting, value", [("CREATOR_EMAIL", ""), ("CREATOR_PASSWORD", ""), ("CREATOR_PASSWORD", "short 7")])
@pytest.mark.parametrize("route", ROUTES, ids=str)
def test_nobody_gets_in_when_the_creator_is_not_fully_configured(client, creator_token, monkeypatch, route, setting, value):
    monkeypatch.setattr(api, setting, value)
    assert _call(client, route, creator_token).status_code == 403


def test_the_creator_gets_in_by_header_and_by_cookie(client, creator_token):
    page = _call(client, ("GET", "/admin"), creator_token)
    assert page.status_code == 200 and "/api/admin/metrics" in page.text
    metrics = _call(client, ("GET", "/api/admin/metrics"), creator_token)
    assert metrics.status_code == 200 and metrics.headers["cache-control"] == "no-store"
    assert _call(client, ("GET", "/admin/stats"), creator_token).status_code == 200
    assert _call(client, ("POST", "/admin/users/plan"), creator_token).status_code == 404  # past the guard: no such user
    client.cookies.set(api.SESSION_COOKIE_NAME, creator_token)
    assert client.get("/admin").status_code == 200


def test_only_the_creator_is_told_it_is_admin(client, creator_token, make_user):
    impostor = make_user()
    api.storage.set_user_plan_by_email(impostor["email"], "creator")

    def is_admin(token):
        client.cookies.clear()
        return client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).json()["user"]["is_admin"]

    assert is_admin(creator_token) is True
    assert is_admin(impostor["token"]) is False


def test_password_reset_is_not_a_way_into_the_creator_account(client, creator_token):
    assert api.PASSWORD_RESET_DEV_MODE  # the risky mode, on in tests
    email = CREATOR.upper()
    answer = client.post("/auth/forgot_password", json={"email": email})
    assert answer.status_code == 501 and answer.json() == {"detail": api.NO_RESET_EMAIL}
    resp = client.post("/auth/reset_password_email", json={"email": email, "new_password": "taken over 123"})
    assert resp.status_code == 403
    assert client.post("/auth/login", json={"email": CREATOR, "password": PASSWORD}).status_code == 200


# --- Numbers ----------------------------------------------------------------------------------
def test_empty_database_is_all_zeros(store):
    metrics = store.admin_metrics(CREATOR)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", metrics.pop("generated_at"))
    assert metrics == {
        "users": {"total": 0, "new": ZERO, "recent_signups": []},
        "active_users": {"dau": 0, "wau": 0, "mau": 0},
        "prompts": {**ZERO, "anonymous": ZERO, "by_model": []},
        "plans": {"by_plan": {"free": 0, "pro5": 0, "pro10": 0, "creator": 0}, "free": 0, "paid": 0, "creator": 0},
    }


def test_windows_and_active_users(store):
    a, b, c, d = (_user(store, f"{name}@example.com") for name in "abcd")
    _event(store, a, _ago(hours=23))
    _event(store, a, _ago(hours=22))  # the same person twice
    _event(store, b, _ago(hours=25))
    _event(store, c, _ago(days=8))
    _event(store, d, _ago(days=31))
    _event(store, d, _ago(hours=1), event_type="image_generation")  # already counted as a prompt
    _anonymous(store, _ago(days=6))
    metrics = store.admin_metrics()
    assert metrics["active_users"] == {"dau": 1, "wau": 2, "mau": 3}
    assert {k: metrics["prompts"][k] for k in ZERO} == {"today": 2, "7d": 4, "30d": 5}
    assert metrics["prompts"]["anonymous"] == {"today": 0, "7d": 1, "30d": 1}


def test_models_add_up_to_the_totals(store):
    user = _user(store, "a@example.com")
    for hours in (1, 30, 200):
        _event(store, user, _ago(hours=hours))
    _anonymous(store, _ago(hours=1))
    _anonymous(store, _ago(hours=2), "openai", "gpt-4o")
    _event(store, user, _ago(hours=3), None, None)
    prompts = store.admin_metrics()["prompts"]
    assert prompts["by_model"][0] == {"provider": "ollama", "model": "qwen", "today": 2, "7d": 3, "30d": 4}
    assert {(m["provider"], m["model"]) for m in prompts["by_model"]} == {("ollama", "qwen"), ("openai", "gpt-4o"), (None, None)}
    for window in ZERO:
        assert sum(m[window] for m in prompts["by_model"]) == prompts[window]


def test_plans_and_recent_signups(store):
    plans = {"f@x.com": "free", "odd@x.com": "gold", "p5@x.com": " PRO5 ", "p10@x.com": "pro10", CREATOR: "free"}
    for index, (email, plan) in enumerate(plans.items()):
        _user(store, email, plan, _ago(days=index * 5))
    metrics = store.admin_metrics(f" {CREATOR.upper()} ", signup_limit=3)
    assert metrics["plans"] == {"by_plan": {"free": 2, "pro5": 1, "pro10": 1, "creator": 1}, "free": 2, "paid": 2, "creator": 1}
    assert metrics["users"]["total"] == 5
    assert metrics["users"]["new"] == {"today": 1, "7d": 2, "30d": 5}
    signups = metrics["users"]["recent_signups"]
    assert [(s["email"], s["plan"]) for s in signups] == [("f@x.com", "free"), ("odd@x.com", "free"), ("p5@x.com", "pro5")]
    assert all(set(s) == {"email", "plan", "created_at"} for s in signups)


def test_a_database_from_before_this_feature_keeps_its_prompts(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE usage_events (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,"
        " event_type TEXT NOT NULL, created_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
    )
    conn.execute("INSERT INTO usage_events (user_id, event_type) VALUES (1, 'chat_input')")
    conn.commit()
    conn.close()
    ChatStorage(path)
    prompts = ChatStorage(path).admin_metrics()["prompts"]  # opening it twice is safe
    assert prompts["by_model"] == [{"provider": None, "model": None, "today": 1, "7d": 1, "30d": 1}]


# --- Recording --------------------------------------------------------------------------------
def _rows(table):
    with api.storage._connect() as conn:
        return [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id")]


@pytest.mark.parametrize("signed_in", [True, False])
@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_each_prompt_is_counted_once_with_its_model(client, make_user, fake_llm, path, signed_in):
    headers = make_user()["headers"] if signed_in else {}
    client.cookies.clear()
    table, other = ("usage_events", "anonymous_prompt_events")[:: 1 if signed_in else -1]
    before, other_before = len(_rows(table)), len(_rows(other))
    assert client.post(path, json={"message": "hello", "model": "llama3.2"}, headers=headers).status_code == 200
    added = _rows(table)[before:]
    assert [(row["provider"], row["model"]) for row in added] == [("ollama", "llama3.2")]
    assert len(_rows(other)) == other_before


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_an_image_request_counts_as_one_prompt_for_the_image_model(client, make_user, monkeypatch, path):
    monkeypatch.setattr(api.llm, "provider", "openai")
    monkeypatch.setattr(api.llm._backend, "generate_image", lambda *a, **k: "data:image/png;base64,AAAA")
    headers = make_user()["headers"]
    client.cookies.clear()
    before = len(_rows("usage_events"))
    resp = client.post(path, json={"message": "/image a red square"}, headers=headers)
    assert resp.status_code == 200 and "data:image/png" in resp.text
    added = _rows("usage_events")[before:]
    assert [(row["event_type"], row["model"]) for row in added] == [("chat_input", api.IMAGE_MODEL), ("image_generation", None)]


# --- Privacy ----------------------------------------------------------------------------------
def test_chat_text_titles_and_file_contents_never_appear(client, creator_token, make_user, fake_llm):
    canary = "zebra-canary-7731"
    headers = make_user()["headers"]
    client.cookies.clear()
    chat = client.post("/chat", json={"message": f"my secret is {canary}"}, headers=headers)
    assert chat.status_code == 200
    conversation_id = chat.json()["conversation_id"]
    api.storage.set_conversation_title(conversation_id, f"title {canary}")
    upload = client.post(
        "/upload",
        data={"conversation_id": conversation_id},
        files={"file": (f"{canary}.txt", f"file {canary}".encode(), "text/plain")},
        headers=headers,
    )
    assert upload.status_code == 200
    metrics = _call(client, ("GET", "/api/admin/metrics"), creator_token)
    assert metrics.status_code == 200
    assert canary not in metrics.text


def test_metrics_only_read_the_tables_they_need(store):
    read = set()

    def authorize(action, table, column, *_):
        if action == sqlite3.SQLITE_READ:
            read.add((table, column))
        return sqlite3.SQLITE_OK

    connect = store._connect

    def watched():
        conn = connect()
        conn.set_authorizer(authorize)
        return conn

    store._connect = watched
    store.admin_metrics(CREATOR)
    tables = {"users": {"id", "email", "plan", "created_at"}}
    events = {"", "user_id", "event_type", "provider", "model", "created_at"}
    tables.update(usage_events=events, anonymous_prompt_events=events)
    real = {(t, c) for t, c in read if t in {"users", "messages", "conversations", "uploaded_files", "user_memory"} or t in tables}
    assert ("users", "email") in real
    assert all(column in tables.get(table, set()) for table, column in real), real


# --- Pages ------------------------------------------------------------------------------------
def test_the_page_cannot_inject_html_from_emails_or_load_anything_external():
    html = (WEB_DIR / "admin.html").read_text(encoding="utf-8")
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", html)
    assert not re.search(r"""(src|href)=["'](https?:)?//|@import|url\(""", html)


def test_the_sidebar_button_starts_hidden_and_follows_is_admin(client):
    html = client.get("/").text
    assert re.search(r'<a id="adminLink"[^>]*href="/admin"[^>]*display:none', html)
    assert 'adminLinkEl.style.display = currentUser?.is_admin ? "" : "none"' in html
