from tests.conftest import DEFAULT_TEST_PASSWORD, unique_email


def test_register_then_me_returns_user(client, make_user):
    user = make_user("regcheck")
    resp = client.get("/auth/me", headers=user["headers"])
    assert resp.status_code == 200
    body = resp.json()
    assert body["user"]["email"] == user["email"]
    assert body["user"]["plan"] == "free"


def test_duplicate_registration_rejected(client, make_user):
    user = make_user("dupe")
    resp = client.post(
        "/auth/register",
        json={"email": user["email"], "password": DEFAULT_TEST_PASSWORD},
    )
    assert resp.status_code == 400


def test_login_with_wrong_password_rejected(client, make_user):
    user = make_user("wrongpw")
    resp = client.post(
        "/auth/login",
        json={"email": user["email"], "password": "definitely-not-the-password-1"},
    )
    assert resp.status_code == 401


def test_login_with_correct_password_succeeds(client, make_user):
    user = make_user("rightpw")
    resp = client.post(
        "/auth/login",
        json={"email": user["email"], "password": user["password"]},
    )
    assert resp.status_code == 200
    assert resp.json()["user"]["email"] == user["email"]


def test_unauthenticated_me_returns_401(client):
    resp = client.get("/auth/me")
    assert resp.status_code == 401


def test_logout_invalidates_session(client, make_user):
    user = make_user("logout")
    resp = client.post("/auth/logout", headers=user["headers"])
    assert resp.status_code == 200

    me_resp = client.get("/auth/me", headers=user["headers"])
    assert me_resp.status_code == 401


def test_nonexistent_login_rejected(client):
    resp = client.post(
        "/auth/login",
        json={"email": unique_email("ghost"), "password": DEFAULT_TEST_PASSWORD},
    )
    assert resp.status_code == 401


def test_a_new_password_ends_every_session_and_reset_link(client, make_user):
    """Somebody else who is signed in may be the reason for it."""
    from cortex_engine.api import storage

    user = make_user("newpw")
    other = client.post("/auth/login", json={"email": user["email"], "password": user["password"]}).json()["token"]
    link = storage.create_password_reset_token(user["email"])
    bystander = make_user("bystander")
    body = {"current_password": "wrong-password-1", "new_password": "another-password-2"}
    assert client.post("/auth/change_password", json=body, headers=user["headers"]).status_code == 400 and storage.get_user_by_token(other)
    assert client.post("/auth/change_password", json={**body, "current_password": user["password"]}, headers=user["headers"]).status_code == 200
    for token in (other, user["headers"]["Authorization"].removeprefix("Bearer ")):
        assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert not storage.reset_password_with_token(link, "a-third-password-3")
    assert client.get("/auth/me", headers=bystander["headers"]).status_code == 200
    assert client.post("/auth/login", json={"email": user["email"], "password": "another-password-2"}).status_code == 200


def test_only_what_the_user_does_renews_a_session(client, make_user, monkeypatch):
    from cortex_engine.api import storage

    renewed, user = [], make_user("renews")
    monkeypatch.setattr(storage, "touch_session", lambda *a, **k: renewed.append(1))
    assert client.get("/auth/me", headers={**user["headers"], "X-By-Itself": "1"}).status_code == 200 and renewed == []
    assert client.get("/auth/me", headers=user["headers"]).status_code == 200 and renewed == [1]


def test_a_new_creator_password_ends_old_reset_links_too(client, make_user):
    from cortex_engine.api import storage

    user = make_user("boss")
    link = storage.create_password_reset_token(user["email"])
    storage.upsert_creator_user(user["email"], "a-new-creator-password-1")
    assert not storage.reset_password_with_token(link, "a-third-password-3") and not storage.get_user_by_token(user["headers"]["Authorization"].removeprefix("Bearer "))
