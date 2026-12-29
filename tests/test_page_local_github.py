"""Connect GitHub and the git cards on the page (see test_page_history.py)."""
import json

import pytest

from tests.test_local_agent import call
from tests.test_local_git import commit, git
from tests.test_local_github import NAME, folder, github, head, pushed  # noqa: F401
from tests.test_local_github_app import BRANCH, COMMIT
from tests.test_local_merge import MERGE, OPTIONAL, PASSED, REVIEW, merged, pull_request, shop, tell  # noqa: F401
from tests.test_page_history import open_page, page, pytestmark, server  # noqa: F401
from tests.test_page_local_agent import ask, attach, cards, click, local_only  # noqa: F401

SHOWN = "byId('githubSection').style.display"
TEXT = "byId('githubText').textContent"
BUTTONS = "['connectGithubBtn', 'disconnectGithubBtn'].map(id => byId(id).style.display)"


@pytest.fixture
def git_page(page, folder):  # noqa: F811
    page.run("createProject('Shop')")
    attach(page, folder)
    return page


@pytest.fixture
def connected(git_page):
    git_page.run("byId('connectGithubBtn').click()")
    return git_page


def test_connecting_and_disconnecting(git_page, github, tmp_path):  # noqa: F811
    assert git_page.run(f"[{SHOWN}, {BUTTONS}]") == ["", ["", "none"]]
    assert "not connected" in git_page.run(TEXT) and NAME in git_page.run(TEXT) and github.calls == []
    github.describe(viewerPermission="READ")
    git_page.run("byId('connectGithubBtn').click()")
    assert "can't push" in git_page.run("githubStatusEl.textContent") and git_page.run(BUTTONS) == ["", "none"]
    github.describe()
    git_page.run("byId('connectGithubBtn').click()")
    assert git_page.run(TEXT).startswith(f"GitHub: connected to {NAME} (PUBLIC) as trent.") and git_page.run(BUTTONS) == ["none", ""]
    git_page.run("byId('disconnectGithubBtn').click()")
    assert "not connected" in git_page.run(TEXT)
    plain = tmp_path / "plain"
    plain.mkdir()
    attach(git_page, plain)
    assert git_page.run(SHOWN) == "none"


def test_a_branch_is_made_after_a_click_and_the_agent_goes_on(connected, folder, monkeypatch):  # noqa: F811
    ask(connected, monkeypatch, [BRANCH], "Please approve.", "Now I can start.")
    (card,) = cards(connected)
    assert "Create this branch?" in card and "fix/add" in card and "From the latest main of trent/shop" in card
    click(connected, "approve")
    (card,) = cards(connected)
    assert "You are on the new branch fix/add" in card and git(folder, "branch", "--show-current").strip() == "fix/add"
    assert "Now I can start." in connected.run("chatEl.textContent")


def test_a_commit_card_shows_everything_that_goes_to_github(connected, folder, github, monkeypatch):  # noqa: F811
    commit(folder, {".github/workflows/ci.yml": "on: push\n"}, "Add CI")
    (folder / "calc.py").write_text("fixed <b>\u202e\n")
    ask(connected, monkeypatch, [COMMIT], "Please approve.", "Done.")
    (card,) = cards(connected)
    for text in ("Commit and push to GitHub?", "trent/shop (PUBLIC: everyone can see this)", "Branch: feat/x", "pushed as trent",
                 "Files (1): calc.py", "Also pushed: 1 earlier commit, shown at the end", "Also pushed: earlier commit", "Files (1): .github/workflows/ci.yml", "Add CI", "+on: push", "can run programs on GitHub", "Fix add"):  # fmt: skip
        assert text in card, text
    # .html is the raw text here: the stand-in page's textContent leaves out what looks like a tag
    assert "Author: Trent Tester <trent@example.invalid>, pushed as trent" in connected.run("chatEl.querySelectorAll('.git-card')[0].querySelector('.git-facts').children.map(l => l.html)")
    assert connected.run("chatEl.querySelectorAll('.git-card')[0].querySelectorAll('.added').map(r => r.html)") == ["+fixed <b>\u27e8U+202E\u27e9", "+on: push"]
    assert connected.run("['.approve', '.reject'].map(b => chatEl.querySelector('.git-card').querySelector(b).textContent)") == ["Commit & Push", "Reject"]
    assert connected.run("chatEl.querySelectorAll('.git-card')[0].querySelectorAll('.added').length") == 2
    click(connected, "approve")
    assert "was pushed to feat/x" in cards(connected)[0] and github.branches()["feat/x"] == head(folder)
    assert "innerHTML" not in connected.run("renderGitCard.toString() + fillDiff.toString()")


def test_a_failed_push_offers_to_try_again_also_after_a_reload(connected, folder, github, monkeypatch):  # noqa: F811
    (folder / "calc.py").write_text("fixed\n")
    ask(connected, monkeypatch, [COMMIT], "Please approve.", "Done.")
    github.refuse_pushes()
    click(connected, "approve")
    (card,) = cards(connected)
    assert "could not be pushed" in card and "Retry push" in card and "Don't push" in card
    connected.run("loadConversation(conversationId)")
    (card,) = cards(connected)
    assert "is not pushed yet" in card and "Retry push" in card
    github.refuse_pushes(False)
    click(connected, "approve")
    assert "was pushed to feat/x" in cards(connected)[0]


def test_a_refused_click_explains_and_the_buttons_work_again(connected, folder, github, monkeypatch):  # noqa: F811
    (folder / "calc.py").write_text("fixed\n")
    ask(connected, monkeypatch, [COMMIT], "Please approve.")
    (folder / "calc.py").write_text("edited since\n")
    click(connected, "approve")
    assert "Ask for a new card" in cards(connected)[0] and "feat/x" not in github.branches()
    click(connected, "reject")
    assert "Rejected. Nothing was done." in cards(connected)[0]


def test_a_two_file_diff_is_colored_right(connected, folder, monkeypatch):  # noqa: F811
    (folder / "calc.py").write_text("fixed\n")
    (folder / "src/a.py").write_text("b\n")
    ask(connected, monkeypatch, [call("git_commit_and_push", files=["calc.py", "src/a.py"], message="m", reason="r")], "Ok?")
    rows = "chatEl.querySelectorAll('.git-card')[0].querySelectorAll('.{}').map(r => r.textContent)"
    assert connected.run(rows.format("added")) == ["+fixed", "+b"]
    assert json.dumps(connected.run(rows.format("removed"))) == json.dumps(["-def add(a, b):", "-    return a - b", "-a"])


def test_a_pull_request_card_and_its_link(connected, folder, github, monkeypatch):  # noqa: F811
    pushed(folder)
    pr = call("gh_open_pr", title="Fix add", body="It subtracted.", reason="Ready.", draft=True)
    ask(connected, monkeypatch, [pr], "Please approve.", "The tests are running.")
    (card,) = cards(connected)
    for text in ("Open this pull request?", "trent/shop (PUBLIC", "From feat/x into main, as a draft, opened as trent", " Work", "Fix add\n\nIt subtracted."):
        assert text in card, text
    assert connected.run("chatEl.querySelector('.git-card').querySelector('.approve').textContent") == "Open pull request"
    click(connected, "approve")
    (card,) = cards(connected)
    assert "Pull request #12 is open." in card and "Open on GitHub" in card and "The tests are running." in connected.run("chatEl.textContent")
    links = "renderGitCard({...%s, result: {summary: 's', url: %s}}).textContent.includes('Open on GitHub')"
    action = json.dumps({"kind": "branch", "reason": "r", "status": "done", "details": {"branch": "b", "base": "main", "repo": NAME}})
    assert [connected.run(links % (action, json.dumps(u))) for u in ("https://github.com/a/b/pull/1", "javascript:alert(1)//https://github.com/a/b/pull/1", "https://evil.example/a/b/pull/1")] == [True, False, False]


def test_a_merge_card_shows_what_it_rests_on(connected, folder, shop, monkeypatch):  # noqa: F811
    commit(folder, {"calc.py": "fixed\n"}, "Fix add")
    git(folder, "push", "-q", str(shop.path), "feat/x")
    git(folder, "update-ref", "refs/remotes/origin/feat/x", "HEAD")
    pull_request(shop, title="Fix <b>add</b>")
    tell(shop, checks=[PASSED])
    ask(connected, monkeypatch, [REVIEW], OPTIONAL, [MERGE], "Please approve.", "All done.")
    (card,) = cards(connected)
    for text in ("Merge this pull request?", "Merges feat/x into main (squash), as trent", "Independent review: clean", "Checks passed: Tests", "Optional remark of the reviewer: calc.py: No docstring",
                 "deletes the branch feat/x on GitHub and here"):  # fmt: skip
        assert text in card, text
    assert connected.run("['.approve', '.reject'].map(b => chatEl.querySelector('.git-card').querySelector(b).textContent)") == ["Merge", "Reject"]
    assert "Independent review of the pull request" in connected.run("chatEl.textContent") and not merged(shop)
    click(connected, "approve")
    assert "was merged into main" in cards(connected)[0] and git(folder, "branch", "--show-current").strip() == "main"
    assert "All done." in connected.run("chatEl.textContent")
