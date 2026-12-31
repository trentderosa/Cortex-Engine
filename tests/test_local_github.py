"""Branches, commits and pushes of the local agent: a real remote repository in a temporary folder, and a stand-in for gh. No network."""
import json
import os
import shutil

import pytest

from cortex_engine.core import local_github as lh
from cortex_engine.core.local_git import GitError, find_repo
from cortex_engine.core.local_github import GitHub, repo_name
from cortex_engine.core.local_workspace import Workspace, WorkspaceError
from tests.test_local_git import commit, git

pytestmark = pytest.mark.skipif(not shutil.which("git") or os.name == "nt", reason="needs git and a POSIX shell")

NAME = "trent/shop"
# Put together here, so that no scanner takes this file for a leak.
TOKEN = "ghp" + "_" + "a1B2" * 9


class Remote:
    """GitHub as gh and git see it."""

    def __init__(self, tmp_path):
        self.path = tmp_path / "github" / "trent" / "shop.git"
        self.state = tmp_path / "gh-state"
        self.state.mkdir()
        self.sign_in()
        self.describe()

    def set(self, **files):
        for name, text in files.items():
            (self.state / name).write_text(text)

    def sign_in(self, login="trent", email="trent@example.invalid"):
        self.set(account=json.dumps({"login": login, "id": 7, "email": email}))

    def describe(self, **changes):
        repo = {"nameWithOwner": NAME, "visibility": "PUBLIC", "defaultBranchRef": {"name": "main"}, "viewerPermission": "ADMIN", "isArchived": False}
        self.set(repo=json.dumps({**repo, **changes}))

    def pull_request(self, **changes):
        pr = {"number": 12, "title": "Fix add", "url": f"https://github.com/{NAME}/pull/12", "state": "OPEN", "isDraft": False, "headRefOid": "0" * 40,
              "headRepositoryOwner": {"login": "trent"}, "mergeStateStatus": "CLEAN", **changes}  # fmt: skip
        self.set(prs=json.dumps([pr]))

    def refuse_pushes(self, refuse=True):
        """GitHub answers, but turns every push down."""
        hook = self.path / "hooks/pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho 'GH007: not like this' >&2\nexit 1\n") if refuse else hook.unlink()
        hook.chmod(0o755) if refuse else None

    @property
    def calls(self):
        log = self.state / "calls"
        return log.read_text().splitlines() if log.exists() else []

    def branches(self):
        return dict(line.split()[::-1] for line in git(self.path, "for-each-ref", "--format=%(objectname) %(refname:lstrip=2)", "refs/heads").splitlines())


@pytest.fixture
def github(tmp_path, monkeypatch):
    remote = Remote(tmp_path)
    remote.path.mkdir(parents=True)
    git(remote.path, "init", "-q", "--bare", "-b", "main")
    program = tmp_path / "bin" / "gh"
    program.parent.mkdir()
    program.write_text(
        f'#!/bin/sh\ncd "{remote.state}"\necho "$*" >> calls\nif [ -n "$GH_TOKEN$OPENAI_API_KEY" ]; then echo "leaked" >> calls; fi\n'
        'case "$1 $2" in\n"api user") cat account;;\n"repo view") cat repo;;\n"pr list") cat prs 2>/dev/null || echo "[]";;\n'
        '"pr checks") cat checks 2>/dev/null || { echo "no checks reported on the branch" >&2; exit 1; };;\n'
        '"run view") for a in "$@"; do last=$a; done; cat "log$last" 2>/dev/null || { cat problem >&2; exit 1; };;\n'
        '"pr create") cat > body; for a in "$@"; do echo "$a"; done > created; echo "https://github.com/trent/shop/pull/12";;\n*) echo "unexpected: $*" >&2; exit 1;;\nesac\n'
    )
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}:{os.environ['PATH']}")
    monkeypatch.setattr(lh, "ADDRESS", str(tmp_path / "github") + "/{}.git")
    monkeypatch.setattr(lh, "PROTOCOL", "file")
    return remote


@pytest.fixture
def folder(tmp_path, github):
    """On feat/x, made from main, which is on GitHub. No commits of its own yet."""
    root = (tmp_path / "project").resolve()
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    commit(root, {"calc.py": "def add(a, b):\n    return a - b\n", "src/a.py": "a\n"}, "First")
    git(root, "remote", "add", "origin", str(github.path))
    git(root, "push", "-q", "-u", "origin", "main")
    git(root, "remote", "set-url", "origin", f"https://github.com/{NAME}.git")
    git(root, "config", "user.name", "Trent Tester")
    git(root, "config", "user.email", "trent@example.invalid")
    git(root, "switch", "-q", "-c", "feat/x")
    return root


CONNECTION = {"repo": NAME, "account": "trent", "public": True}


def hub(folder, waiting=(), **connection):
    return GitHub(find_repo(Workspace(str(folder))), {**CONNECTION, **connection}, set(waiting))


def propose(folder, *files, message="Fix it", **more):
    return hub(folder, **more).propose("git_commit_and_push", {"files": list(files), "message": message, "reason": "r"}, set())


def perform(folder, action):
    """As after the click, with what was saved with the card."""
    saved = []
    details = json.loads(json.dumps(action.details))
    return hub(folder).perform(action.kind, details, lambda d: saved.append(json.loads(json.dumps(d)))), saved


def head(folder, ref="HEAD"):
    return git(folder, "rev-parse", ref).strip()


def pushed(folder):
    """One commit on the branch, and it is on GitHub."""
    commit(folder, {"work.py": "work\n"}, "Work")
    git(folder, "push", "-q", str(folder.parent / "github/trent/shop.git"), "feat/x")


# -- commit and push --------------------------------------------------------------------------------


def test_exactly_the_named_files_are_committed_and_pushed(folder, github):
    (folder / "calc.py").write_text("fixed\n")
    (folder / "src/a.py").unlink()
    (folder / "src/ü new.py").write_text("new\n")
    (folder / "notes.txt").write_text("mine\n")
    git(folder, "add", "notes.txt")  # staged by the user, for another commit
    before, start = head(folder), github.branches()
    action = propose(folder, "calc.py", "src/a.py", "src/ü new.py", message="Fix add\n\nIt subtracted.")
    details = action.details
    assert head(folder) == before and github.branches() == start  # nothing has happened yet
    assert "+fixed" in details["diff"] and "+new" in details["diff"] and "mine" not in details["diff"]
    assert (details["branch"], details["public"], details["account"], details["earlier"]) == ("feat/x", True, "trent", [])
    assert details["author"] == "Trent Tester <trent@example.invalid>" and not details["workflows"] and not details["hooks"]

    result, _ = perform(folder, action)
    assert github.branches() == {**start, "feat/x": head(folder)} and head(folder)[:9] in result["summary"]
    assert git(folder, "show", "-s", "--format=%an <%ae>|%cn|%P|%B").strip() == f"Trent Tester <trent@example.invalid>|Trent Tester|{before}|Fix add\n\nIt subtracted."
    assert git(folder, "-c", "core.quotePath=false", "show", "--format=", "--name-status").split("\n")[:-1] == ["M\tcalc.py", "D\tsrc/a.py", "A\tsrc/ü new.py"]
    assert git(folder, "status", "--porcelain") == "A  notes.txt\n"  # still staged, and not committed
    assert git(folder, "rev-parse", "--abbrev-ref", "@{upstream}").strip() == "origin/feat/x"
    assert "leaked" not in github.calls


@pytest.mark.parametrize("branch", ["main", "master", "Main", "MASTER", "trunk"])
def test_nothing_is_committed_to_a_protected_branch(folder, github, branch):
    git(folder, "switch", "-q", "-C", branch) if branch.lower() != "main" else git(folder, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    github.describe(defaultBranchRef={"name": "trunk"})
    (folder / "calc.py").write_text("fixed\n")
    with pytest.raises(GitError) as refused:  # where Main and main differ, Main has no commits here
        propose(folder, "calc.py")
    assert "protected branch" in str(refused.value) or (branch == "Main" and "no commits" in str(refused.value))


def test_switching_to_main_after_the_card_was_shown_stops_it(folder, github):
    (folder / "calc.py").write_text("fixed\n")
    action, start = propose(folder, "calc.py"), github.branches()
    git(folder, "switch", "-q", "main")
    with pytest.raises(GitError, match="protected"):
        perform(folder, action)
    github.describe(defaultBranchRef={"name": "feat/x"})  # it became the main branch on GitHub
    git(folder, "switch", "-q", "feat/x")
    with pytest.raises(GitError, match="protected"):
        perform(folder, action)
    assert github.branches() == start and head(folder) == head(folder, "origin/main")


@pytest.mark.parametrize("name", [".env", "sub/.env.local", "id_rsa", "server.pem", "data.db", "app.sqlite3", "app.DB-wal", ".git/config", "../outside.txt"])
def test_secret_and_private_files_are_refused(folder, name):
    if not name.startswith((".git", "..")):
        (folder / name).parent.mkdir(exist_ok=True)
        (folder / name).write_text("x\n")
    (folder / "calc.py").write_text("fixed\n")
    with pytest.raises(WorkspaceError):
        propose(folder, "calc.py", name)


@pytest.mark.parametrize("content", [TOKEN, "-----BEGIN RSA " + "PRIVATE KEY-----", "AKIA" + "ABCDEFGH12345678", "sk-" + "proj-" + "a1B2" * 9])
def test_secrets_in_ordinary_files_and_texts_are_refused(folder, content):
    (folder / "calc.py").write_text(f"key = '{content}'\n")
    with pytest.raises(GitError, match="looks like") as refused:
        propose(folder, "calc.py")
    assert content not in str(refused.value)
    (folder / "calc.py").write_text("fixed\n")
    with pytest.raises(GitError, match="commit message contains"):
        propose(folder, "calc.py", message=f"Use {content}")


def test_taking_a_secret_out_is_possible(folder):
    commit(folder, {"calc.py": f"key = '{TOKEN}'\n"}, "Oops")
    git(folder, "push", "-q", str(folder.parent / "github/trent/shop.git"), "feat/x")
    (folder / "calc.py").write_text("key = os.environ['KEY']\n")
    assert propose(folder, "calc.py").details["earlier"] == []


@pytest.mark.parametrize("files, what", [({".env": "A=1\n"}, "contains a file"), ({"private.db": "x"}, "contains a file"), ({"calc.py": TOKEN}, "looks like")])
def test_a_secret_in_an_earlier_commit_is_found_even_when_deleted_since(folder, files, what):
    commit(folder, files, "Oops")
    git(folder, "rm", "-q", *files)
    git(folder, "commit", "-qm", "Take it out")
    (folder / "src/a.py").write_text("fixed\n")
    with pytest.raises(GitError, match=what) as refused:
        propose(folder, "src/a.py")
    assert ".env" not in str(refused.value) and TOKEN not in str(refused.value)


def test_earlier_commits_are_listed_and_pushed_along(folder, github):
    commit(folder, {".github/workflows/ci.yml": "on: push\n"}, "Add CI")
    (folder / "calc.py").write_text("fixed\n")
    action = propose(folder, "calc.py")
    (earlier,) = action.details["earlier"]
    assert (earlier["message"], earlier["files"]) == ("Add CI", [".github/workflows/ci.yml"]) and action.details["workflows"]
    perform(folder, action)
    assert git(github.path, "rev-list", "--count", "main..feat/x").strip() == "2"


def test_a_merge_of_main_does_not_count_as_own_work(folder, github):
    git(folder, "switch", "-q", "main")
    commit(folder, {".env.example": "A=\n"}, "On main")
    git(folder, "push", "-q", str(github.path), "main")
    git(folder, "update-ref", "refs/remotes/origin/main", "main")
    git(folder, "switch", "-q", "feat/x")
    commit(folder, {"b.py": "b\n"}, "Mine")
    git(folder, "merge", "-q", "--no-edit", "main")
    (folder / "calc.py").write_text("fixed\n")
    assert [(c["message"][:5].strip(), c["files"]) for c in propose(folder, "calc.py").details["earlier"]] == [("Mine", ["b.py"]), ("Merge", [])]


def test_a_file_that_replaced_a_folder_does_not_take_its_files_along(folder):
    commit(folder, {"deploy/.env": "A=1\n", "deploy/run.sh": "x\n"}, "Deploy")
    git(folder, "push", "-q", str(folder.parent / "github/trent/shop.git"), "feat/x")
    shutil.rmtree(folder / "deploy")
    (folder / "deploy").write_text("plain\n")
    with pytest.raises(GitError, match="never committed"):
        propose(folder, "deploy")


@pytest.mark.parametrize(
    "files, problem",
    [(["src"], "folder"), (["src/a.py"], "has not changed"), (["nope.py"], "has not changed"), ([], "1 to"), (["link.py"], "not an ordinary file")],
)  # fmt: skip
def test_only_changed_ordinary_files(folder, files, problem):
    (folder / "calc.py").write_text("fixed\n")
    (folder / "link.py").symlink_to("calc.py")
    with pytest.raises(GitError, match=problem):
        propose(folder, *files)


def test_large_or_filtered_files_and_large_diffs_are_refused(folder, monkeypatch):
    (folder / "calc.py").write_text("line\n" * 1000)
    monkeypatch.setattr(lh, "MAX_CARD_DIFF_CHARS", 1000)
    with pytest.raises(GitError, match="too large to show"):
        propose(folder, "calc.py")
    monkeypatch.setattr(lh, "MAX_FILE_BYTES", 1000)
    with pytest.raises(GitError, match="too large to commit"):
        propose(folder, "calc.py")
    (folder / ".gitattributes").write_text("*.py filter=lfs\n")
    (folder / "calc.py").write_text("x\n")
    with pytest.raises(GitError, match="filter"):
        propose(folder, "calc.py")


def test_files_with_waiting_edits_are_refused(folder):
    (folder / "calc.py").write_text("fixed\n")
    with pytest.raises(GitError, match="not approved yet"):
        propose(folder, "calc.py", waiting=["calc.py"])


@pytest.mark.parametrize("change", ["file", "commit", "deleted", "secret"])
def test_what_changed_after_the_card_is_not_committed(folder, github, change):
    (folder / "calc.py").write_text("fixed\n")
    action, start = propose(folder, "calc.py"), github.branches()
    if change == "commit":
        commit(folder, {"b.py": "b\n"}, "Newer")
    elif change == "deleted":
        (folder / "calc.py").unlink()
    else:
        (folder / "calc.py").write_text("fixed more\n" if change == "file" else TOKEN)
    before = head(folder)
    with pytest.raises(GitError, match="Ask for a new card"):
        perform(folder, action)
    assert head(folder) == before and github.branches() == start


def test_work_of_others_on_github_is_never_overwritten(folder, github, tmp_path):
    (folder / "calc.py").write_text("fixed\n")
    action = propose(folder, "calc.py")
    git(tmp_path, "clone", "-q", str(github.path), "other")
    git(tmp_path / "other", "switch", "-q", "-c", "feat/x")
    commit(tmp_path / "other", {"theirs.py": "x\n"}, "Theirs")
    git(tmp_path / "other", "push", "-q", "origin", "feat/x")
    theirs = github.branches()["feat/x"]
    with pytest.raises(GitError, match="could not be pushed"):
        perform(folder, action)
    assert github.branches()["feat/x"] == theirs


def test_a_failed_push_is_repeated_with_the_same_commit(folder, github):
    (folder / "calc.py").write_text("fixed\n")
    action = propose(folder, "calc.py")
    github.refuse_pushes()
    saved = []
    with pytest.raises(GitError, match="was made on this computer, but it could not be pushed.*GH007"):
        hub(folder).perform("commit", action.details, lambda d: saved.append(json.loads(json.dumps(d))))
    github.refuse_pushes(False)
    made = head(folder)
    assert [d["commit"] for d in saved] == [made]
    (folder / "calc.py").write_text("edited since\n")
    hub(folder).perform("commit", saved[0], pytest.fail)
    assert github.branches()["feat/x"] == made == head(folder)


def test_without_a_connection_nothing_is_committed(folder, github):
    (folder / "calc.py").write_text("fixed\n")
    action, before = propose(folder, "calc.py"), head(folder)
    github.path.rename(github.path.with_name("away.git"))
    with pytest.raises(GitError):
        perform(folder, action)
    assert head(folder) == before


def test_after_a_crash_between_making_and_using_the_commit(folder, github):
    (folder / "calc.py").write_text("fixed\n")
    action = propose(folder, "calc.py")

    class Crash(Exception):
        pass

    def crash(details):
        raise Crash

    with pytest.raises(Crash):
        hub(folder).perform("commit", action.details, crash)
    assert head(folder) == action.details["parent"] and action.details["commit"]
    hub(folder).perform("commit", action.details, pytest.fail)
    assert github.branches()["feat/x"] == head(folder) == action.details["commit"]
    assert git(folder, "status", "--porcelain") == ""


def test_hooks_are_not_run_but_mentioned(folder, tmp_path):
    for name in ("pre-commit", "commit-msg", "pre-push", "post-checkout", "reference-transaction", "post-index-change"):
        (folder / ".git/hooks" / name).parent.mkdir(exist_ok=True)
        (folder / ".git/hooks" / name).write_text(f'#!/bin/sh\ntouch "{tmp_path}/ran"\nexit 1\n')
        (folder / ".git/hooks" / name).chmod(0o755)
    (folder / "calc.py").write_text("fixed\n")
    action = propose(folder, "calc.py")
    assert action.details["hooks"]
    perform(folder, action)
    perform(folder, hub(folder).propose("git_create_branch", {"name": "feat/y", "reason": "r"}, set()))
    assert not (tmp_path / "ran").exists()


# -- branches ---------------------------------------------------------------------------------------


def branch(folder, name):
    return hub(folder).propose("git_create_branch", {"name": name, "reason": "r"}, set())


def test_a_branch_starts_from_the_latest_main_and_keeps_uncommitted_work(folder, github, tmp_path):
    git(tmp_path, "clone", "-q", str(github.path), "other")
    commit(tmp_path / "other", {"theirs.py": "x\n"}, "Theirs")
    git(tmp_path / "other", "push", "-q", "origin", "main")
    (folder / "calc.py").write_text("mine\n")
    (folder / "new.py").write_text("new\n")
    action = branch(folder, "fix/y")
    assert git(folder, "branch", "--show-current").strip() == "feat/x"
    result, _ = perform(folder, action)
    assert git(folder, "branch", "--show-current").strip() == "fix/y" and "latest main" in result["summary"]
    assert head(folder) == github.branches()["main"] and (folder / "theirs.py").exists()
    assert (folder / "calc.py").read_text() == "mine\n" and (folder / "new.py").exists()
    assert perform(folder, action)[0]["summary"] == "You are on the new branch fix/y."  # again after a crash
    assert "fix/y" not in github.branches()


def test_a_branch_that_would_overwrite_work_is_not_made(folder, github, tmp_path):
    git(tmp_path, "clone", "-q", str(github.path), "other")
    commit(tmp_path / "other", {"calc.py": "theirs\n"}, "Theirs")
    git(tmp_path / "other", "push", "-q", "origin", "main")
    (folder / "calc.py").write_text("mine\n")
    with pytest.raises(GitError, match="overwritten"):
        perform(folder, branch(folder, "fix/y"))
    assert (folder / "calc.py").read_text() == "mine\n" and git(folder, "branch", "--show-current").strip() == "feat/x"


@pytest.mark.parametrize(
    "name", ["main", "Main", "master", "feat/x", "FEAT/X", "feat", "feat/x/y", "-f", "--force", "a b", "a..b", "a.lock", "origin/x", "refs/heads/x", "HEAD", "x/", "@{-1}", "a:main", "+x", ""]
)  # fmt: skip
def test_unusable_and_taken_branch_names(folder, name):
    with pytest.raises(GitError):
        branch(folder, name)


# -- who and where ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change, problem",
    [
        ({"account": "samantha"}, "gh auth switch --user trent"),
        ({"viewerPermission": "READ"}, "can't push"),
        ({"isArchived": True}, "can't push"),
        ({"nameWithOwner": "trent/renamed"}, "now called"),
        ({"defaultBranchRef": None}, "empty"),
    ],
)
def test_another_account_or_repository_is_refused_also_after_the_card(folder, github, change, problem):
    (folder / "calc.py").write_text("fixed\n")
    action, start = propose(folder, "calc.py"), github.branches()
    github.sign_in(change["account"]) if "account" in change else github.describe(**change)
    for use in (lambda: propose(folder, "calc.py"), lambda: perform(folder, action), lambda: branch(folder, "fix/y")):
        with pytest.raises(GitError, match=problem):
            use()
    assert github.branches() == start


@pytest.mark.parametrize(
    "public, own, used",
    [
        (None, "me@home.example", "7+trent@users.noreply.github.com"),
        ("other@example.invalid", "me@home.example", "7+trent@users.noreply.github.com"),
        ("Me@home.example", "me@home.example", "me@home.example"),
        (None, "1+trent@users.noreply.github.com", "1+trent@users.noreply.github.com"),
    ],
)
def test_an_address_that_is_hidden_on_github_is_not_published(folder, github, public, own, used):
    github.sign_in(email=public)
    git(folder, "config", "user.email", own)
    (folder / "calc.py").write_text("fixed\n")
    action = propose(folder, "calc.py")
    assert action.details["author"] == f"Trent Tester <{used}>"
    perform(folder, action)
    assert git(folder, "show", "-s", "--format=%ae %ce").split() == [used, used]


def test_a_repository_that_became_public_is_refused(folder, github):
    (folder / "calc.py").write_text("fixed\n")
    with pytest.raises(GitError, match="become public"):
        propose(folder, "calc.py", public=False)


def test_another_origin_is_refused(folder):
    (folder / "calc.py").write_text("fixed\n")
    git(folder, "remote", "set-url", "origin", "https://github.com/evil/shop.git")
    with pytest.raises(GitError, match="another GitHub repository"):
        propose(folder, "calc.py")


@pytest.mark.parametrize(
    "address, name",
    [
        ("https://github.com/a/b.git", "a/b"), ("https://github.com/a/b", "a/b"), ("git@github.com:a/b.c.git", "a/b.c"), ("ssh://git@github.com/a/b", "a/b"),
        ("https://user:pw@github.com/a/b.git", "a/b"), ("https://github.com.evil.example/a/b", None), ("https://evil.example/github.com/a/b", None),
        ("/tmp/x", None), ("ext::sh -c x", None), ("https://github.com/a/b/c", None), ("--upload-pack=x", None),
    ],
)  # fmt: skip
def test_the_name_on_github(folder, address, name):
    git(folder, "config", "remote.origin.url", address)
    assert repo_name(find_repo(Workspace(str(folder)))) == name


def test_only_https_to_github_with_ghs_sign_in(folder, monkeypatch):
    monkeypatch.undo()
    seen = []
    repo = find_repo(Workspace(str(folder)))
    monkeypatch.setattr(lh, "_gh_path", lambda: "/a b/gh")
    monkeypatch.setattr(repo, "run", lambda args, **more: seen.append(args) or (0, "", False))
    lh._network(repo, "push")
    assert lh.ADDRESS.format(NAME) == "https://github.com/trent/shop.git"
    assert seen == [["-c", "protocol.allow=never", "-c", "protocol.https.allow=always", "-c", "credential.helper=", "-c", "credential.helper=!'/a b/gh' auth git-credential", "push"]]
