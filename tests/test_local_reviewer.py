"""The Reviewer Model, and what keeps fake tests from being merged. Real git, a stand-in for GitHub, a scripted reviewer. No network."""
import json
import re
from dataclasses import replace

import pytest

from cortex_engine import api
from cortex_engine.core import local_review as lr
from cortex_engine.core.config import resolve_llm_settings
from cortex_engine.core.llm_wrapper import LLMUnavailable, LLMWrapper, OllamaBackend
from cortex_engine.core.local_git import GitError
from cortex_engine.core.local_github import GitAction
from cortex_engine.core.stop_signal import StopSignal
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

    def chat_tools(messages, tools, max_tokens, model=None, stop=None, effort=None, num_ctx=None):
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
    from cortex_engine.core.llm_wrapper import _read_context as api_context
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
    m.request = lambda branch, files: f"Fix add with {TOKEN} on {branch}: {', '.join(files)}"
    m.review()
    question = m.asked[0][1]["content"]
    assert "1 tests were removed: test_zero" in question and "What the user asked for" in question and "Fix add with" in question
    assert "on feat/x: calc.py, tests/test_calc.py" in question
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


# -- the reviewer hears only about this pull request --------------------------------------------------------------


def did(message_id, kind, branch, status="done", files=()):
    return {"message_id": message_id, "kind": kind, "details": {"branch": branch, **({"files": list(files)} if files else {})}, "status": status}


def edited(message_id, path, status="applied"):
    return {"message_id": message_id, "path": path, "status": status}


TODO, EXPENSE = "Build a todo list in todo_cli.py", "Build an expense tracker"
FILES = ["expense_tracker.py", "tests/test_expense_tracker.py"]


@pytest.mark.parametrize("said, actions, changes, kept", [
    # Merged, closed, or only opened: another pull request is another task.
    ([(1, TODO), (3, EXPENSE)], [did(2, "branch", "feat/todo"), did(2, "merge", "feat/todo"), did(4, "pr", "feat/expense")], [], [EXPENSE]),
    ([(1, TODO), (3, EXPENSE)], [did(2, "pr", "feat/todo"), did(4, "pr", "feat/expense")], [], [EXPENSE]),
    ([(1, EXPENSE), (3, "Also close the old todo pull request"), (5, "Handle empty files too")],
     [did(2, "pr", "feat/expense"), did(4, "close", "feat/todo"), did(6, "commit", "feat/expense")], [], [EXPENSE, "Handle empty files too"]),
    # Back to this one after some other work.
    ([(1, EXPENSE), (3, TODO), (5, "Round to cents")], [did(2, "commit", "feat/expense"), did(4, "commit", "feat/todo"), did(6, "commit", "feat/expense")], [], [EXPENSE, "Round to cents"]),
    # Without git there are the edited files. Rejected edits say nothing about the request.
    ([(1, TODO), (3, EXPENSE)], [], [edited(2, "todo_cli.py"), edited(4, "expense_tracker.py")], [EXPENSE]),
    ([(1, EXPENSE)], [], [edited(2, "wrong.py", "rejected")], [EXPENSE]),
    ([(1, EXPENSE)], [], [edited(2, "README.md"), edited(2, "expense_tracker.py")], [EXPENSE]),
    # The same branch name again, after the first one was merged.
    ([(1, TODO), (3, EXPENSE)], [did(2, "merge", "feat/expense"), did(4, "branch", "feat/expense")], [], [EXPENSE]),
    # Several messages before the branch, one that waits, and only looking at another branch.
    ([(1, EXPENSE), (3, "In euros"), (5, "Now make a branch")], [did(2, "branch", "feat/a", "rejected"), did(4, "checkout", "main"), did(6, "branch", "feat/expense")], [], [EXPENSE, "In euros", "Now make a branch"]),
    # One message for two pull requests, where the second one began after a click on the first one's card.
    ([(1, "Merge the todo list, then build an expense tracker"), (3, "Approved. Pull request #1 was merged\nContinue if there is more to do.")],
     [did(2, "merge", "feat/todo"), did(4, "branch", "feat/expense")], [], ["Merge the todo list, then build an expense tracker"]),
    # Asked for later and edited, but not in the pull request: that is what the reviewer has to notice.
    ([(1, EXPENSE), (3, "Also document it in README.md")], [did(2, "branch", "feat/expense"), did(2, "pr", "feat/expense")], [edited(4, "README.md")], [EXPENSE, "Also document it in README.md"]),
    ([(1, EXPENSE), (3, "Also document it in README.md"), (5, "Now commit it on a new branch")], [did(6, "branch", "feat/expense")],
     [edited(2, "expense_tracker.py"), edited(4, "README.md")], [EXPENSE, "Also document it in README.md", "Now commit it on a new branch"]),
    # The other task's commit was never approved.
    ([(1, TODO), (3, EXPENSE)], [did(2, "commit", "feat/todo", "pending"), did(4, "branch", "feat/expense")], [], [EXPENSE]),
    ([(1, TODO), (3, EXPENSE)], [did(2, "commit", "feat/todo", "rejected"), did(4, "branch", "feat/expense")], [], [EXPENSE]),
    # Two tasks in one message, and the branch for the second one comes only after the next message.
    ([(1, "Merge the todo list, then build an expense tracker"), (3, "Now put it on a branch")], [did(2, "merge", "feat/todo"), did(4, "branch", "feat/expense")],
     [edited(2, "expense_tracker.py")], ["Merge the todo list, then build an expense tracker", "Now put it on a branch"]),
    ([(1, "Fix and commit the todo list, then build an expense tracker"), (3, "Now commit that")],
     [did(2, "commit", "feat/todo", files=["todo_cli.py"]), did(4, "branch", "feat/expense")], [edited(2, "todo_cli.py"), edited(2, "expense_tracker.py")],
     ["Fix and commit the todo list, then build an expense tracker", "Now commit that"]),
    ([(1, EXPENSE), (3, "No, use a new branch")], [did(2, "commit", "feat/todo", "rejected", ["expense_tracker.py"]), did(4, "branch", "feat/expense")],
     [edited(2, "expense_tracker.py")], [EXPENSE, "No, use a new branch"]),
    # A file that both tasks change does not bring the other task in, also if that was committed only after another message.
    ([(1, TODO), (3, "Commit it"), (5, EXPENSE)], [did(4, "commit", "feat/todo", files=["todo_cli.py", FILES[1]]), did(6, "branch", "feat/expense")],
     [edited(2, "todo_cli.py"), edited(2, FILES[1])], [EXPENSE]),
    # Closed and opened again on the same branch, in one answer.
    ([(1, TODO), (3, "Close it and open a new one with a total")], [did(2, "pr", "feat/expense"), did(4, "close", "feat/expense"), did(4, "pr", "feat/expense")], [],
     ["Close it and open a new one with a total"]),
    # What the running turn did (a negative number) does not take earlier messages away.
    ([(1, EXPENSE)], [did(-7, "commit", "feat/todo")], [], [EXPENSE]),
    # The page's own messages are not requests, but the user may well start with "Approved."
    ([(1, EXPENSE), (3, "Approved. Commit 1 was pushed\nContinue if there is more to do."), (5, "Approved. Add a total too")], [], [], [EXPENSE, "Approved. Add a total too"]),
])  # fmt: skip
def test_only_messages_about_this_pull_request_count(said, actions, changes, kept):
    assert lr.own_messages("feat/expense", FILES, said, "Ship it", actions, changes) == [*kept, "Ship it"]


@pytest.mark.parametrize("stream", [True, False])
def test_an_earlier_task_and_project_memory_never_reach_the_reviewer(stream, local, owner, project, ready, shop, store, installed, monkeypatch):  # noqa: F811
    """What happened in real use: a pull request was refused because it did not contain the todo list from an earlier one."""
    local.patch(f"/workspaces/{project}", json={"instructions": "Every app needs a TODO-LIST-RULE."}, headers=owner.headers).raise_for_status()
    connect(local, owner, project)
    answer_as(monkeypatch, installed.asked, "Built and merged the todo list.")
    first = chat(local, owner, workspace_id=project, message="Build a todo list in todo_cli.py and ship it")[-1][1]
    talk = first["conversation_id"]
    answered = api.storage.get_cited_messages(talk)[-1]["id"]
    action = store.add_git_action(project, talk, answered, str(ready), GitAction("merge", "r", {"branch": "feat/todo", "number": 1, "base": "main"}))
    store.settle_git_action(action, "done", {"summary": "Pull request #1 was merged into main."})

    agent = answer_as(monkeypatch, installed.asked, [REVIEW], "It is clean.")
    answer = chat(local, owner, stream=stream, conversation_id=talk, message="add() should add. Review the pull request.")
    payload = answer[-1][1] if stream else answer.json()
    assert payload["agent"]["steps"][0]["summary"].startswith("#12 clean"), payload["agent"]["steps"]
    ((_, _, question),) = installed.asked
    assert "add() should add. Review the pull request." in question and "calc.py" in question
    known = json.dumps(agent.seen[0][0])
    assert "todo_cli.py" in known and "TODO-LIST-RULE" in known, "the agent itself knows both, so there was something to leak"
    assert "todo" not in question.casefold(), question
    assert question.count("add() should add. Review") == 1


def test_the_reviewer_is_told_what_is_not_its_business():
    assert "only by its own title, description, changes and request" in lr.REVIEW_PROMPT and "never call it incomplete" in " ".join(lr.REVIEW_PROMPT.split())
    assert "do report what this change breaks elsewhere" in lr.REVIEW_PROMPT
    material = lr.Material("Add expenses", "", ["todo_cli.py", "expense_tracker.py"], [("expense_tracker.py", "+x = 1")])
    assert "most of them not part of this change" in lr._question(material, material.diffs, 1, 1) and "What the user asked for" not in lr._question(material, material.diffs, 1, 1)


# -- large pull requests ------------------------------------------------------------------------------


def added(path, *lines, old=()):
    body = "\n".join([*(f"-{line}" for line in old), *(f"+{line}" for line in lines)])
    return path, f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,{len(old)} +1,{len(lines)} @@\n{body}\n"


def material_of(*diffs):
    return lr.Material("T", "", [path for path, _ in diffs], list(diffs))


def test_every_changed_line_is_in_a_part_with_its_own_line_number():
    lines = [f"value_{n} = {n}" for n in range(3000)]
    material = material_of(added("big.py", *lines), added("small.py", "x = 1"))
    parts = lr.split(material, 4000)
    assert len(parts) > 3 and material.unread == [] and all(sum(lr.estimate_tokens(d) + 20 for _, d in part) <= 4000 for part in parts)
    seen = {}
    for part in parts:
        for path, piece in part:
            if path != "big.py":
                continue
            assert piece.startswith("diff --git a/big.py") and "of this file's changes)" in piece
            number = 0
            for line in piece.splitlines()[4:]:
                if at := re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", line):
                    number = int(at[1])
                elif line.startswith("+"):
                    assert seen.setdefault(line[1:], number) == number
                    number += 1
    assert [seen[line] for line in lines] == list(range(1, 3001))


def test_removed_lines_are_read_too():
    old = [f"gone_{n} = {n}" for n in range(1500)]
    parts = lr.split(material_of(added("big.py", "x = 1", old=old)), 4000)
    got = {line[1:] for part in parts for _, piece in part for line in piece.splitlines()[4:] if line.startswith("-")}
    assert len(parts) > 1 and got == set(old)


def test_one_endless_line_is_read_too():
    text = "".join(f"a{n};" for n in range(20_000))
    parts = lr.split(material_of(added("app.min.js", text)), 4000)
    got = "".join(line[1:] for part in parts for _, piece in part for line in piece.splitlines()[4:] if line.startswith("+"))
    assert got == text


def test_a_file_is_read_together_with_its_tests():
    filler = [f"line_{n} = {n}" for n in range(250)]
    diffs = [added("tests/test_shop.py", *filler), added("a.py", *filler), added("b.py", *filler), added("src/shop.py", *filler)]
    parts = lr.split(material_of(*diffs), 10_000)
    assert len(parts) > 1 and ["src/shop.py", "tests/test_shop.py"] in [[path for path, _ in part][:2] for part in parts]


def test_each_part_knows_what_the_others_define():
    filler = [f"line_{n} = {n}" for n in range(700)]
    asked = []
    result = lr.review(material_of(added("cart.py", "def total(items):", *filler), added("report.py", "class Report:", *filler)), 6000, lambda m: asked.append(m[1]["content"]) or CLEAN)
    assert result["clean"] and len(asked) > 1
    first = next(text for text in asked if "+def total(items):" in text)
    assert "report.py (+701 -0) defines: class Report:" in first and "+class Report:" not in first and "never report that something is missing" in first


def test_a_pull_request_that_is_too_large_gets_no_verdict_at_all(monkeypatch):
    monkeypatch.setattr(lr, "MAX_PARTS", 2)
    result = lr.review(material_of(added("big.py", *[f"value_{n} = {n}" for n in range(3000)])), 4000, lambda m: pytest.fail("half of it was reviewed"))
    text, summary = lr.report({**result}, 7, "a" * 40)
    assert not result["clean"] and result["findings"] == [] and summary == "#7 not complete" and "too large for one review" in text
