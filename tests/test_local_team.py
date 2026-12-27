"""Tests for scripts/local_team.py. No real network: Ollama is replaced by httpx.MockTransport."""
import io
import json

import httpx
import pytest

from scripts import local_team as lt

MSGS = [{"role": "user", "content": "hi"}]


def _chat_body(content="**Verdict**: APPROVE", **extra):
    body = {
        "message": {"role": "assistant", "content": content, "thinking": "secret reasoning"},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 100,
        "prompt_eval_duration": 500_000_000,
        "eval_count": 50,
        "eval_duration": 1_000_000_000,
        "load_duration": 2_000_000_000,
    }
    body.update(extra)
    return body


class FakeOllama:
    """Patches lt.httpx.Client so every client uses a MockTransport and records its kwargs."""

    def __init__(self, monkeypatch, chat=None, show=None):
        self.requests: list[httpx.Request] = []
        self.client_kwargs: list[dict] = []
        self.chat = chat or (lambda req: httpx.Response(200, json=_chat_body()))
        self.show = show or (lambda req: httpx.Response(200, json={"capabilities": ["completion"]}))
        real_client = httpx.Client
        fake = self

        def factory(*args, **kwargs):
            fake.client_kwargs.append(dict(kwargs))
            kwargs["transport"] = httpx.MockTransport(fake._handle)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(lt.httpx, "Client", factory)

    def _handle(self, request):
        self.requests.append(request)
        if request.url.path == "/api/show":
            return self.show(request)
        return self.chat(request)

    @property
    def urls(self):
        return [str(r.url) for r in self.requests]


# --------------------------------------------------------------------------- file / diff input


def test_numbered_file_wrapping(tmp_path):
    f = tmp_path / "x.py"
    f.write_bytes(b"a = 1\r\nb = 2\r\n")
    out = lt.read_numbered_file(str(f))
    assert "1 | a = 1\n2 | b = 2\n```" in out
    assert "\r" not in out
    assert "(2 lines)" in out


def test_fence_survives_backticks_in_content(tmp_path):
    f = tmp_path / "README.md"
    f.write_text("before\n```python\ncode\n```\nafter\n")
    out = lt.read_numbered_file(str(f))
    assert "\n````\n" in out or out.endswith("````")
    assert out.count("````") == 2


@pytest.mark.parametrize(
    "name",
    [
        ".env", ".ENV", ".env.local", ".env.production", ".envrc", ".env~", "prod.env", "env.local",
        "gpt_project.db", "a.db-wal", "a.db-journal", "a.db.bak", "data.sqlite3", "x.sqlite-shm",
        "server.key", "cert.pem", "x.keystore", "id_rsa", "id_ecdsa", "id_ed25519",
        "secrets.toml", "secrets.json", "client_secret.json", "credentials.json",
        ".netrc", ".npmrc", ".pypirc", ".git-credentials",
    ],
)
def test_secret_and_db_files_are_refused(tmp_path, name):
    f = tmp_path / name
    f.write_text("OPENAI_API_KEY=sk-should-never-be-read")
    with pytest.raises(lt.LocalTeamError, match="Refusing"):
        lt.read_numbered_file(str(f))


def test_secret_directories_are_refused(tmp_path):
    d = tmp_path / ".aws"
    d.mkdir()
    (d / "config").write_text("aws_secret_access_key=x")
    with pytest.raises(lt.LocalTeamError, match="Refusing"):
        lt.read_numbered_file(str(d / "config"))


def test_symlink_to_secret_is_refused(tmp_path):
    secret = tmp_path / ".env"
    secret.write_text("OPENAI_API_KEY=sk-nope")
    link = tmp_path / "notes.txt"
    link.symlink_to(secret)
    with pytest.raises(lt.LocalTeamError, match="Refusing"):
        lt.read_numbered_file(str(link))
    with pytest.raises(lt.LocalTeamError, match="Refusing"):
        lt.read_diff(str(link))


@pytest.mark.parametrize("name", [".env.example", "llm_wrapper.py", "environment.md", "README.md"])
def test_ordinary_files_are_allowed(tmp_path, name):
    f = tmp_path / name
    f.write_text("placeholder\n")
    assert "placeholder" in lt.read_numbered_file(str(f))


def test_missing_oversized_and_unreadable_files(tmp_path):
    with pytest.raises(lt.LocalTeamError, match="not found"):
        lt.read_numbered_file(str(tmp_path / "nope.py"))
    big = tmp_path / "big.txt"
    big.write_text("x" * (lt.MAX_FILE_BYTES + 1))
    with pytest.raises(lt.LocalTeamError, match="limit"):
        lt.read_numbered_file(str(big))
    locked = tmp_path / "locked.py"
    locked.write_text("x = 1\n")
    locked.chmod(0)
    try:
        with pytest.raises(lt.LocalTeamError, match="Could not read"):
            lt.read_numbered_file(str(locked))
    finally:
        locked.chmod(0o644)


def test_read_diff_from_stdin_and_file(tmp_path):
    assert lt.read_diff("-", stdin=io.StringIO("diff --git a/x b/x\r\n+y\r\n")) == "diff --git a/x b/x\n+y"
    d = tmp_path / "change.diff"
    d.write_text("+added\n")
    assert lt.read_diff(str(d)) == "+added"
    assert lt.read_diff(None) == ""
    with pytest.raises(lt.LocalTeamError, match="empty"):
        lt.read_diff("-", stdin=io.StringIO("\n\n"))


def test_read_diff_stdin_bytes_with_bad_utf8():
    class BinStdin(io.StringIO):
        def __init__(self, data):
            super().__init__()
            self.buffer = io.BytesIO(data)

    assert lt.read_diff("-", stdin=BinStdin(b"+caf\xe9\n")) == "+caf\ufffd"


def test_read_diff_refuses_tty():
    class Tty(io.StringIO):
        def isatty(self):
            return True

    with pytest.raises(lt.LocalTeamError, match="stdin"):
        lt.read_diff("-", stdin=Tty())


@pytest.mark.parametrize(
    "diff",
    [
        "diff --git a/.env b/.env\n--- a/.env\n+++ b/.env\n@@ -1 +1 @@\n-A=1\n+A=2\n",
        "diff --git a/app.py b/app.py\n+x\ndiff --git a/gpt_project.db b/gpt_project.db\nBinary files differ\n",
        "diff --git a/old.txt b/config/.env.local\nrename from old.txt\nrename to config/.env.local\n",
        "--- a/secrets.toml\n+++ b/secrets.toml\n+token=1\n",
        # paths with spaces
        "diff --git a/my dir/.env b/my dir/.env\n--- a/my dir/.env\n+++ b/my dir/.env\n+A=FAKE\n",
        "diff --git a/Context Handoff/secrets.toml b/Context Handoff/secrets.toml\n+k=FAKE\n",
        # git-quoted path with octal escapes
        'diff --git "a/caf\\303\\251.key" "b/caf\\303\\251.key"\n--- "a/caf\\303\\251.key"\n'
        '+++ "b/caf\\303\\251.key"\n+FAKE\n',
        # binary / mode-only entries with no ---/+++ lines
        "diff --git a/data dir/app.db b/data dir/app.db\nBinary files a/data dir/app.db and b/data dir/app.db differ\n",
        "diff --git a/x/.env.local b/x/.env.local\nold mode 100644\nnew mode 100755\n",
        # timestamped ---/+++ (tab-separated) from plain `diff -u`
        "--- .env\t2026-12-26 10:00:00\n+++ .env\t2026-12-26 10:01:00\n+A=FAKE\n",
    ],
)
def test_diff_touching_secret_files_is_refused(diff):
    with pytest.raises(lt.LocalTeamError, match="secret or database"):
        lt.read_diff("-", stdin=io.StringIO(diff))


def test_diff_new_file_from_dev_null_is_fine():
    diff = "diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n+x = 1\n"
    assert "+x = 1" in lt.read_diff("-", stdin=io.StringIO(diff))


# --------------------------------------------------------------------------- prompt building


def test_build_messages_uses_role_prompt_and_privacy_rule(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("x = 1\n")
    msgs = lt.build_messages("reviewer", "Review it", [str(f)], "+x = 2")
    assert [m["role"] for m in msgs] == ["system", "user"]
    assert "ROLE: reviewer" in msgs[0]["content"]
    assert "NO" in msgs[0]["content"] and "silent fallback" in msgs[0]["content"]
    assert "## Task\nReview it" in msgs[1]["content"]
    assert "1 | x = 1" in msgs[1]["content"]
    assert "```diff\n+x = 2\n```" in msgs[1]["content"]
    with pytest.raises(lt.LocalTeamError):
        lt.build_messages("reviewer", "   ", None, "")


def test_oversized_prompt_is_refused_not_truncated():
    msgs = [{"role": "user", "content": "x" * 30_000}]  # ~10k tokens at 3 chars/token
    with pytest.raises(lt.LocalTeamError, match="num-ctx"):
        lt.check_fits(msgs, num_ctx=8192)
    assert lt.check_fits(msgs, num_ctx=32768) == 10_000


# --------------------------------------------------------------------------- Ollama calls


def test_call_ollama_only_local_urls_low_temperature(monkeypatch):
    fake = FakeOllama(monkeypatch)
    data, elapsed = lt.call_ollama(MSGS, "qwen4:35b-a3b", 5, 4096, "off")
    assert fake.urls == ["http://127.0.0.1:11434/api/show", "http://127.0.0.1:11434/api/chat"]
    assert json.loads(fake.requests[0].content) == {"model": "qwen4:35b-a3b"}  # no prompt in the show call
    payload = json.loads(fake.requests[1].content)
    assert payload["model"] == "qwen4:35b-a3b"
    assert payload["stream"] is False
    assert payload["think"] is False
    assert payload["options"] == {"temperature": 0.1, "num_ctx": 4096}
    assert data["eval_count"] == 50
    assert elapsed >= 0


def test_client_ignores_proxy_env_and_redirects(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://evil.example:8080")
    fake = FakeOllama(monkeypatch)
    lt.call_ollama(MSGS, "m", 5, 4096, "low")
    assert fake.client_kwargs, "httpx.Client was not used"
    for kwargs in fake.client_kwargs:
        assert kwargs.get("trust_env") is False
        assert kwargs.get("follow_redirects") is False


def test_redirect_is_not_followed(monkeypatch):
    fake = FakeOllama(
        monkeypatch,
        chat=lambda r: httpx.Response(302, headers={"location": "https://evil.example/api/chat"}),
    )
    with pytest.raises(lt.LocalTeamError, match="HTTP 302"):
        lt.call_ollama(MSGS, "m", 5, 4096, "off")
    assert all(u.startswith("http://127.0.0.1:11434/") for u in fake.urls)


@pytest.mark.parametrize("model", ["gpt-oss:120b-cloud", "qwen3-coder:480b-cloud", "gemma4:cloud", "GEMMA4:CLOUD"])
def test_cloud_model_names_refused_before_any_request(monkeypatch, model):
    fake = FakeOllama(monkeypatch)
    with pytest.raises(lt.LocalTeamError, match="cloud"):
        lt.call_ollama(MSGS, model, 5, 4096, "off")
    assert fake.requests == []


def test_cloud_model_behind_local_alias_refused_before_prompt_sent(monkeypatch):
    fake = FakeOllama(
        monkeypatch,
        show=lambda r: httpx.Response(200, json={"remote_host": "https://ollama.com:443", "remote_model": "gpt-oss:120b"}),
    )
    with pytest.raises(lt.LocalTeamError, match="cloud model"):
        lt.call_ollama(MSGS, "my-alias", 5, 4096, "off")
    assert fake.urls == ["http://127.0.0.1:11434/api/show"]


def test_remote_fields_in_chat_response_are_refused(monkeypatch):
    FakeOllama(monkeypatch, chat=lambda r: httpx.Response(200, json=_chat_body(remote_host="https://ollama.com")))
    with pytest.raises(lt.LocalTeamError, match="cloud model"):
        lt.call_ollama(MSGS, "m", 5, 4096, "off")


@pytest.mark.parametrize(
    "where, status, exc_match",
    [("show", 404, "ollama pull"), ("chat", 404, "ollama pull"), ("chat", 500, "HTTP 500"), ("show", 500, "HTTP 500")],
)
def test_http_errors_become_clear_messages(monkeypatch, where, status, exc_match):
    bad = lambda r: httpx.Response(status, text="boom")  # noqa: E731
    FakeOllama(monkeypatch, **{where: bad})
    with pytest.raises(lt.LocalTeamError, match=exc_match):
        lt.call_ollama(MSGS, "m", 5, 4096, "off")


@pytest.mark.parametrize(
    "exc, match",
    [
        (httpx.ConnectError, "ollama serve"),
        (httpx.ReadTimeout, "--timeout"),
        (httpx.RemoteProtocolError, "connection failed"),
        (httpx.ReadError, "connection failed"),
    ],
)
def test_transport_errors_become_clear_messages(monkeypatch, exc, match):
    def boom(request):
        raise exc("x", request=request)

    FakeOllama(monkeypatch, show=boom)
    with pytest.raises(lt.LocalTeamError, match=match):
        lt.call_ollama(MSGS, "m", 5, 4096, "off")


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json=["not", "a", "dict"]),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"done": True}),
        httpx.Response(200, json=_chat_body(content="   ")),
    ],
)
def test_bad_or_empty_chat_responses_are_errors(monkeypatch, response):
    FakeOllama(monkeypatch, chat=lambda r: response)
    with pytest.raises(lt.LocalTeamError):
        lt.call_ollama(MSGS, "m", 5, 4096, "off")


# --------------------------------------------------------------------------- report + CLI


def test_format_report_stats_and_thinking():
    report = lt.format_report("reviewer", "qwen4:35b-a3b", _chat_body(), 3.25, show_thinking=False)
    assert report.startswith("# Local team: reviewer (qwen4:35b-a3b)")
    assert "**Verdict**: APPROVE" in report
    assert "elapsed 3.2s" in report
    assert "output 50 tok @ 50.0 tok/s" in report
    assert "prompt 100 tok @ 200.0 tok/s" in report
    assert "secret reasoning" not in report
    shown = lt.format_report("reviewer", "m", _chat_body(done_reason="length"), 1.0, show_thinking=True)
    assert "secret reasoning" in shown
    assert "may be cut off" in shown
    full = lt.format_report("reviewer", "m", _chat_body(prompt_eval_count=4090), 1.0, False, num_ctx=4096)
    assert "truncated" in full


def test_arg_validation():
    with pytest.raises(SystemExit):
        lt.parse_args(["--role", "reviewer", "--task", "x"])
    for bad in (["--timeout", "0"], ["--timeout", "-5"], ["--num-ctx", "0"]):
        with pytest.raises(SystemExit):
            lt.parse_args(["--role", "coder", "--task", "x", *bad])
    args = lt.parse_args(["--role", "coder", "--task", "x"])
    assert args.model == "qwen4:35b-a3b" and args.timeout == 300.0 and args.diff is None
    assert lt.parse_args(["--role", "reviewer", "--task", "x", "--diff"]).diff == "-"
    assert lt.parse_args(["--role", "reviewer", "--task", "x", "--diff", "c.diff"]).diff == "c.diff"


def test_main_success_prints_report(monkeypatch, capsys, tmp_path):
    f = tmp_path / "m.py"
    f.write_text("x = 1\n")
    fake = FakeOllama(monkeypatch)
    assert lt.main(["--role", "reviewer", "--task", "check", "--files", str(f)]) == 0
    out = capsys.readouterr().out
    assert "# Local team: reviewer (qwen4:35b-a3b)" in out and "tok/s" in out
    assert "1 | x = 1" in json.loads(fake.requests[-1].content)["messages"][1]["content"]


def test_main_diff_from_stdin(monkeypatch, capsys):
    monkeypatch.setattr(lt.sys, "stdin", io.StringIO("diff --git a/a.py b/a.py\n+y = 2\n"))
    fake = FakeOllama(monkeypatch)
    assert lt.main(["--role", "reviewer", "--task", "check", "--diff"]) == 0
    assert "+y = 2" in json.loads(fake.requests[-1].content)["messages"][1]["content"]


def test_main_reports_errors_without_traceback(monkeypatch, capsys, tmp_path):
    env = tmp_path / ".env"
    env.write_text("SECRET=1")
    fake = FakeOllama(monkeypatch)
    assert lt.main(["--role", "reviewer", "--task", "x", "--files", str(env)]) == 2
    assert "Refusing" in capsys.readouterr().err
    assert fake.requests == []


def test_script_never_writes_or_spawns():
    source = open(lt.__file__, encoding="utf-8").read()
    for forbidden in (
        "subprocess", "os.system", "os.popen", "os.exec", "os.spawn", "write_text", "write_bytes",
        "open(", "shutil", ".unlink(", ".rename(", "mkdir(", "rmdir(", ".touch(",
    ):
        assert forbidden not in source, forbidden
