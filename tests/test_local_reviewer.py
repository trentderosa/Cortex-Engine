"""The Reviewer Model, and what keeps fake tests from being merged. Real git, a stand-in for GitHub, a scripted reviewer. No network."""
import json
from dataclasses import replace

import pytest

from gpt_project import api
from gpt_project.core import local_review as lr
from gpt_project.core.config import resolve_llm_settings
from gpt_project.core.llm_wrapper import LLMUnavailable, LLMWrapper, OllamaBackend
from gpt_project.core.local_git import GitError
from gpt_project.core.stop_signal import StopSignal
from tests.test_local_agent import User, call, chat, local, owner, script  # noqa: F401
from tests.test_local_git import commit, git
from tests.test_local_github import NAME, TOKEN, folder, github, head, pytestmark  # noqa: F401
from tests.test_local_github_app import click, connect, project  # noqa: F401
from tests.test_local_merge import CLEAN, MERGE, REVIEW, merged, merger, ready, shop, store  # noqa: F401

OTHER = "second:14b"


@pytest.fixture
def installed(monkeypatch):
    """Two models, and what each one was asked."""
    models, asked = [api.DEFAULT_MODEL, OTHER], []
    monkeypatch.setattr(api.llm, "list_models", lambda: list(models))
    monkeypatch.setattr(api.llm, "efforts", lambda model: (("off", "on"), "off") if model == OTHER else (("low", "high"), "low"))
    monkeypatch.setattr(api.llm, "context", lambda model: 16_000 if model == OTHER else 32_768)
    models_asked = type("Installed", (), {"models": models, "asked": asked})
    return models_asked


def choose(local, user, project, model, **headers):  # noqa: F811
    return local.put(f"/workspaces/{project}/reviewer", json={"model": model}, headers={**user.headers, **headers})


def answer_as(monkeypatch, asked, *agent, review=CLEAN):
    """The agent's replies in turn. A question without tools is the reviewer's."""
    model = script(monkeypatch, *agent)
    real = model.chat_tools

    def chat_tools(messages, tools, max_tokens, model=None, stop=None, effort=None):
        if messages[0]["content"] == lr.REVIEW_PROMPT:
            asked.append((model, effort, messages[1]["content"]))
            yield "content", review
            yield "done", "stop"
        else:
            yield from real(messages, tools, max_tokens, model, stop, effort)

    monkeypatch.setattr(api.llm, "chat_tools", chat_tools)
    return model


# -- choosing ---------------------------------------------------------------------------------------------


def test_it_is_chosen_for_one_project(local, owner, project, installed):  # noqa: F811
    assert local.get(f"/workspaces/{project}", headers=owner.headers).json()["local_folder"]["reviewer"] is None
    assert choose(local, owner, project, OTHER).json()["local_folder"]["reviewer"] == OTHER
    response = choose(local, owner, project, "gone:7b")
    assert response.status_code == 400 and "not installed" in response.json()["detail"]
    assert local.get(f"/workspaces/{project}", headers=owner.headers).json()["local_folder"]["reviewer"] == OTHER
    assert choose(local, owner, project, None).json()["local_folder"]["reviewer"] is None


def test_only_the_owner_on_this_computer_may_choose(local, owner, project, installed, monkeypatch):  # noqa: F811
    assert choose(local, User(local), project, OTHER).status_code in (403, 404)
    assert choose(local, owner, project, OTHER, Origin="https://evil.example").status_code == 403
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    assert choose(local, owner, project, OTHER).status_code == 403


def test_without_ollama_nothing_is_saved(local, owner, project, monkeypatch):  # noqa: F811
    def gone():
        raise LLMUnavailable()

    monkeypatch.setattr(api.llm, "list_models", gone)
    assert choose(local, owner, project, OTHER).status_code == 503 and api._local_store().get_reviewer(project) is None


# -- the model that reviews ---------------------------------------------------------------------------------


def test_the_chosen_model_reviews_and_is_named(local, owner, project, ready, shop, store, installed, monkeypatch):  # noqa: F811
    connect(local, owner, project)
    choose(local, owner, project, OTHER)
    agent = answer_as(monkeypatch, installed.asked, [REVIEW], [MERGE], "Please approve.")
    payload = chat(local, owner, workspace_id=project, message="Fix add and ship it")[-1][1]
    ((model, effort, question),) = installed.asked
    assert model == OTHER and effort == "off", "its own default, not the level of the other model"
    assert "Fix add and ship it" in question, "the reviewer knows what was asked for"
    review = payload["agent"]["steps"][0]
    assert review["summary"] == f"#12 clean, reviewed by {OTHER}" and f"by {OTHER}: clean" in agent.results[0]
    (action,) = payload["agent"]["git_actions"]
    assert action["kind"] == "merge" and action["details"]["reviewer"] == OTHER
    assert click(local, owner, action, "approve").json()["status"] == "done" and merged(shop)


def test_by_default_the_coding_model_reviews(local, owner, project, ready, shop, store, installed, monkeypatch):  # noqa: F811
    connect(local, owner, project)
    answer_as(monkeypatch, installed.asked, [REVIEW], "Done.")
    payload = chat(local, owner, workspace_id=project)[-1][1]
    assert installed.asked[0][0] == api.DEFAULT_MODEL and payload["agent"]["steps"][0]["summary"].endswith(f"reviewed by {api.DEFAULT_MODEL}")


def test_a_model_that_is_gone_is_replaced_and_that_is_said(local, owner, project, ready, shop, store, installed, monkeypatch):  # noqa: F811
    connect(local, owner, project)
    choose(local, owner, project, OTHER)
    installed.models.remove(OTHER)
    agent = answer_as(monkeypatch, installed.asked, [REVIEW], "Done.")
    chat(local, owner, workspace_id=project)
    assert installed.asked[0][0] == api.DEFAULT_MODEL and f"{OTHER} is not installed any more, so {api.DEFAULT_MODEL} reviewed instead" in agent.results[0]


def test_another_model_does_not_open_the_gate(ready, shop, store):
    """The review counts for its commit, whichever model wrote it, and a new model is no second try for the same commit."""
    blocked = json.dumps({"findings": [{"severity": "must_fix", "file": "calc.py", "line": 1, "problem": "Wrong", "fix": ""}], "summary": ""})
    m = merger(ready, store)
    m.chosen = "a:1b"
    m.choose = lambda: lr.Reviewer(m.chosen, "", 8000, lambda messages: {"a:1b": blocked, "b:1b": CLEAN}[m.chosen])
    assert m.review()[1] == "#12 1 to fix, reviewed by a:1b"
    m.chosen = "b:1b"
    text, summary = m.review()
    assert summary == "#12 1 to fix, reviewed by a:1b" and "b:1b that is chosen now reviews from the next commit on" in text
    with pytest.raises(GitError):
        m.propose("r")
    commit(ready, {"calc.py": "fixed\n"}, "Again")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    assert m.review()[1] == "#12 clean, reviewed by b:1b"
    commit(ready, {"calc.py": "sneaky\n"}, "More")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    with pytest.raises(GitError, match="has not been reviewed"):
        m.propose("r")


class Models:
    settings = resolve_llm_settings({})

    def __init__(self, context=32_768):
        self.size = context

    def list_models(self):
        return ["coder", "small"]

    def efforts(self, model):
        return (), None

    def context(self, model):
        return self.size


def test_a_model_that_can_read_too_little_is_refused():
    assert lr.choose(Models(), None, "coder", None, StopSignal()).model == "coder"
    chosen = lr.choose(Models(), "small", "coder", "high", StopSignal())
    assert (chosen.model, chosen.note) == ("small", "") and chosen.part_tokens == lr.part_tokens(32_768, None)
    with pytest.raises(lr.ReviewError, match="small can read too little at once"):
        lr.choose(Models(4096), "small", "coder", None, StopSignal())


def test_the_models_own_limit_counts(monkeypatch):
    llm = LLMWrapper(resolve_llm_settings({"LOCAL_ONLY": "true"}))
    assert isinstance(llm._backend, OllamaBackend)
    info = {"model_info": {"gemma.context_length": 8192, "gemma.block_count": 3}, "capabilities": ["completion"]}
    monkeypatch.setattr(llm._backend, "_ensure_model", lambda model, timeout: llm._backend._contexts.__setitem__(model, api_context(info)))
    from gpt_project.core.llm_wrapper import _read_context as api_context
    assert llm.context("gemma") == 8192
    info["model_info"]["gemma.context_length"] = 10**6
    assert llm.context("gemma") == llm.settings.ollama_num_ctx, "never more than Ollama is told to use"
    info["model_info"] = None
    assert llm.context("gemma") == llm.settings.ollama_num_ctx


def test_the_review_says_what_it_reads(ready, shop, store):  # noqa: F811
    m, notes = merger(ready, store, CLEAN), []
    m.tell = notes.append
    m.review()
    assert notes[0].startswith("Commit ") and "2 files" in notes[0] and notes[1] == "Reading part 1 of 1: calc.py, tests/test_calc.py" and notes[-1] == "Part 1 of 1 read: 0 findings"
    m.checks()
    assert notes[-1] == "#12 open, 1 pass, 1 skipping"


# -- fake tests -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("code, said", [
    ("from calc import add\n\ndef test_add():\n    add(1, 2)\n    assert True\n", "can't fail"),
    ("import pytest\nfrom calc import add\n\n@pytest.mark.skip\ndef test_add():\n    assert add(1, 2) == 3\n", "never counts"),
])
def test_a_planted_fake_test_blocks_even_if_the_reviewer_likes_it(local, owner, project, ready, shop, store, installed, monkeypatch, code, said):  # noqa: F811
    commit(ready, {"tests/test_calc.py": code}, "Test add")
    git(ready, "push", "-q", str(shop.path), "feat/x")
    git(ready, "update-ref", "refs/remotes/origin/feat/x", "HEAD")
    connect(local, owner, project)
    agent = answer_as(monkeypatch, installed.asked, [REVIEW], [MERGE], "It is blocked.")
    payload = chat(local, owner, workspace_id=project)[-1][1]
    review, merge = payload["agent"]["steps"]
    assert review["summary"].startswith("#12 1 to fix") and "tests/test_calc.py:" in agent.results[0] and said in agent.results[0]
    assert not merge["ok"] and payload["agent"]["git_actions"] == [] and not merged(shop)


def test_the_reviewer_hears_what_happened_to_the_tests(ready, shop, store):
    real = "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n\ndef test_zero():\n    assert add(0, 0) == 0\n"
    git(ready, "switch", "-q", "main")
    commit(ready, {"tests/test_calc.py": real}, "Tests")
    git(ready, "push", "-q", str(shop.path), "main")
    git(ready, "update-ref", "refs/remotes/origin/main", "main")
    git(ready, "switch", "-q", "-C", "feat/x")
    commit(ready, {"tests/test_calc.py": real.partition("\ndef test_zero")[0], "calc.py": "def add(a, b):\n    return a + b\n"}, "Fix add")
    git(ready, "push", "-q", "-f", str(shop.path), "feat/x")
    git(ready, "update-ref", "refs/remotes/origin/feat/x", "HEAD")
    m = merger(ready, store, CLEAN)
    m.request = f"Fix add with {TOKEN}"
    m.review()
    question = m.asked[0][1]["content"]
    assert "1 tests were removed: test_zero" in question and "What the user asked for" in question and "Fix add with" in question
    assert TOKEN not in question


def test_the_prompt_names_every_kind_of_fake_test():
    prompt = lr.REVIEW_PROMPT
    for part in ("assert True", "skipped", "mock", "removed, or checks less than before", "hides a failure", "a way it can fail", "edge case", "must_fix", "something the user asked for"):
        assert part in prompt, part


def test_the_request_is_the_users_own_words():
    asked = lr.request_text(["Add a CLI", "Approved. Commit 1 was pushed\nContinue if there is more to do.", "The command has run: pytest\nContinue with its result.", "", "Also handle empty files"])
    assert asked == "Add a CLI\n---\nAlso handle empty files" and lr.request_text([]) == ""
    long = lr.request_text(["first " * 2000, *(f"{n} " + "x" * 900 for n in range(9)), "the newest"])
    assert len(long) <= lr.MAX_REQUEST_CHARS and long.startswith("first") and long.endswith("the newest")
