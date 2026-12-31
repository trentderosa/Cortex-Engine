"""What signing in and forgetting a password really do: no promise of an email, and no token in the logs or the database."""
import hashlib
import os
import subprocess
import sys

import pytest

from cortex_engine import api
from tests.conftest import DEFAULT_TEST_PASSWORD, unique_email
from tests.test_page_history import open_page, server  # noqa: F401
from tests.test_page_history import pytestmark as needs_node


@pytest.fixture
def local_only():
    return False


@pytest.fixture
def account():
    email = unique_email()
    api.storage.create_user(email, DEFAULT_TEST_PASSWORD)
    return email


def reset_tokens():
    with api.storage._connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM password_reset_tokens").fetchone()[0]


def test_forgot_password_never_claims_an_email(client, account, monkeypatch):
    monkeypatch.setattr(api, "PASSWORD_RESET_DEV_MODE", False)
    before = reset_tokens()
    answers = [client.post("/auth/forgot_password", json={"email": email}) for email in (account, unique_email())]
    for answer in answers:  # the same whether or not the account exists
        assert answer.status_code == 501 and answer.json() == {"detail": api.NO_RESET_EMAIL}
    assert "not set up" in api.NO_RESET_EMAIL and "no email was sent" in api.NO_RESET_EMAIL and reset_tokens() == before
    direct = client.post("/auth/reset_password_email", json={"email": account, "new_password": "another one 1"})
    assert direct.status_code == 403 and "forgot" not in direct.json()["detail"]


def test_the_developer_mode_still_gives_a_token(client, account):
    assert api.PASSWORD_RESET_DEV_MODE
    answer = client.post("/auth/forgot_password", json={"email": account})
    assert answer.status_code == 200 and "email" not in answer.json()["detail"]
    done = client.post("/auth/reset_password", json={"token": answer.json()["reset_token"], "new_password": "another one 1"})
    assert done.status_code == 200 and client.post("/auth/login", json={"email": account, "password": "another one 1"}).status_code == 200
    assert client.post("/auth/forgot_password", json={"email": unique_email()}).status_code == 501


@needs_node
def test_the_page_says_so(open_page, account, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api, "PASSWORD_RESET_DEV_MODE", False)
    page = open_page()
    assert page.run("[resetPasswordBtnEl.textContent, resetPasswordBtnEl.style.display, resetNewPasswordEl.style.display]") == ["Forgot password?", "", "none"]
    page.run("submitPasswordReset()")
    assert "Enter your email" in page.status
    page.run(f"(authEmailEl.value = '{account}', submitPasswordReset())")
    assert page.status == api.NO_RESET_EMAIL
    page.sign_in(account)
    assert page.run("resetPasswordBtnEl.style.display") == "none"


def test_tokens_are_never_logged_or_stored(client, account, caplog):
    with caplog.at_level("DEBUG"):
        token = client.post("/auth/login", json={"email": account, "password": DEFAULT_TEST_PASSWORD}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        assert client.get("/auth/me", headers=headers).status_code == 200
        with api.storage._connect() as conn:
            stored = [row[0] for row in conn.execute("SELECT token FROM user_sessions").fetchall()]
        assert token not in stored and hashlib.sha256(token.encode()).hexdigest() in stored
        reset = client.post("/auth/forgot_password", json={"email": account}).json()["reset_token"]
        client.post("/auth/logout", headers=headers)
        assert client.get("/auth/me", headers=headers).status_code == 401
    assert token not in caplog.text and reset not in caplog.text


def test_sessions_last_30_days_unless_set_otherwise():
    code = "from cortex_engine import api; print(api.SESSION_TTL_DAYS)"
    env = {key: value for key, value in os.environ.items() if key != "SESSION_TTL_DAYS"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert out.stdout.split()[-1:] == ["30"], out.stderr[-500:]
