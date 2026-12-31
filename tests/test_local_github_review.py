"""Ways in which something could reach GitHub unseen, or the user's work could get lost. All found in review (see test_local_github.py)."""
import pytest

from cortex_engine.core.local_git import GitError
from tests.test_local_git import commit, git
from tests.test_local_github import TOKEN, branch, folder, github, head, hub, perform, propose, pytestmark  # noqa: F401


def subjects(action):
    return [c["message"].split("\n")[0] for c in action.details["earlier"]]


# -- what is on GitHub is asked, not remembered -----------------------------------------------------


def test_history_that_only_another_remote_had_is_shown(folder, github):  # noqa: F811
    """After 'git remote set-url', the refs of the old, private repository are still there."""
    commit(folder, {"inside.txt": "private plans\n"}, "Private history")
    git(folder, "update-ref", "refs/remotes/origin/feat/x", "HEAD")
    git(folder, "update-ref", "refs/remotes/origin/old", "HEAD")
    (folder / "calc.py").write_text("fixed\n")
    action = propose(folder, "calc.py")
    assert subjects(action) == ["Private history"] and "private plans" in action.details["earlier"][0]["diff"]


def test_a_leak_on_a_branch_that_was_deleted_on_github_is_found(folder, github):  # noqa: F811
    commit(folder, {"calc.py": f"key = '{TOKEN}'\n"}, "Oops")
    git(folder, "update-ref", "refs/remotes/origin/feat/x", "HEAD")
    (folder / "calc.py").write_text("fixed\n")
    with pytest.raises(GitError, match="looks like"):
        propose(folder, "calc.py")


@pytest.mark.parametrize("retry", [False, True])
def test_more_to_push_than_the_card_showed_is_refused(folder, github, retry):  # noqa: F811
    commit(folder, {"b.py": "b\n"}, "Pushed")
    git(folder, "push", "-q", str(github.path), "feat/x:other")
    (folder / "calc.py").write_text("fixed\n")
    action = propose(folder, "calc.py")
    assert subjects(action) == []
    if retry:
        github.refuse_pushes()
        with pytest.raises(GitError, match="GH007"):
            hub(folder).perform("commit", action.details, lambda d: None)
        github.refuse_pushes(False)
        assert head(folder) == action.details["commit"]
    git(github.path, "update-ref", "-d", "refs/heads/other")
    with pytest.raises(GitError, match="more commits would be pushed"):
        hub(folder).perform("commit", action.details, lambda d: None)
    assert "feat/x" not in github.branches()


def test_a_push_whose_answer_got_lost_can_be_repeated(folder, github):  # noqa: F811
    commit(folder, {"b.py": "b\n"}, "Earlier")
    (folder / "calc.py").write_text("fixed\n")
    action = propose(folder, "calc.py")
    hub(folder).perform("commit", action.details, lambda d: None)
    assert hub(folder).perform("commit", action.details, pytest.fail)["summary"].endswith("was pushed to feat/x.")


# -- the user's own index and files ----------------------------------------------------------------


def test_a_locked_index_never_leaves_the_old_content_staged(folder, github):  # noqa: F811
    (folder / "calc.py").write_text("fixed\n")
    action, before = propose(folder, "calc.py"), head(folder)
    (folder / ".git/index.lock").touch()
    with pytest.raises(GitError, match="another program"):
        hub(folder).perform("commit", action.details, lambda d: None)
    assert head(folder) == before
    (folder / ".git/index.lock").unlink()
    hub(folder).perform("commit", action.details, lambda d: None)
    assert git(folder, "status", "--porcelain") == ""


@pytest.mark.parametrize("then", ["retry", "leave"])
def test_a_crash_before_the_index_was_updated_is_repaired(folder, github, monkeypatch, then):  # noqa: F811
    (folder / "calc.py").write_text("fixed\n")
    (folder / "src/a.py").write_text("also\n")
    action = propose(folder, "calc.py", "src/a.py")
    broken = hub(folder)

    class Crash(Exception):
        pass

    monkeypatch.setattr(broken, "_settle_index", lambda details: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        broken.perform("commit", action.details, lambda d: None)
    (folder / "src/a.py").write_text("staged since\n")
    git(folder, "add", "src/a.py")
    if then == "retry":
        hub(folder).perform("commit", action.details, pytest.fail)
    else:
        hub(folder).leave(action.details)
    assert git(folder, "status", "--porcelain") == "M  src/a.py\n"  # only what the user staged since


def test_a_partly_staged_file_is_refused(folder):  # noqa: F811
    (folder / "calc.py").write_text("chosen part\n")
    git(folder, "add", "calc.py")
    assert propose(folder, "calc.py")
    (folder / "calc.py").write_text("chosen part\nand the rest\n")
    with pytest.raises(GitError, match="partly staged"):
        propose(folder, "calc.py")


def test_a_new_branch_does_not_overwrite_ignored_files(folder, github, tmp_path):  # noqa: F811
    (folder / ".git/info").mkdir(exist_ok=True)
    (folder / ".git/info/exclude").write_text("local.cfg\n")
    (folder / "local.cfg").write_text("mine\n")
    git(tmp_path, "clone", "-q", str(github.path), "other")
    commit(tmp_path / "other", {"local.cfg": "theirs\n"}, "Theirs")
    git(tmp_path / "other", "push", "-q", "origin", "main")
    with pytest.raises(GitError, match="local.cfg"):
        perform(folder, branch(folder, "fix/y"))
    assert (folder / "local.cfg").read_text() == "mine\n" and git(folder, "branch", "--show-current").strip() == "feat/x"


# -- everything is on the card ----------------------------------------------------------------------


@pytest.mark.parametrize("attribute", ["-diff", "binary"])
def test_text_that_git_would_not_show_is_shown(folder, attribute):  # noqa: F811
    commit(folder, {".gitattributes": f"*.lock {attribute}\n"}, "Attributes")
    (folder / "x.lock").write_text("hidden text\n")
    assert "+hidden text" in propose(folder, "x.lock").details["diff"]


@pytest.mark.parametrize("content", [b"PK\x03\x04\x00\x00.env", "token".encode("utf-16"), b"SQLite format 3\x00", b"\xff\xfe\xfa"])
def test_files_that_are_not_text_are_refused(folder, content):  # noqa: F811
    (folder / "app.db.bak").write_bytes(content)
    with pytest.raises(GitError, match="not a text file"):
        propose(folder, "app.db.bak")


@pytest.mark.parametrize("content", [TOKEN.encode("utf-16"), b"SQLite format 3\x00 rows"])
def test_earlier_commits_with_hidden_secrets_are_refused(folder, content):  # noqa: F811
    (folder / "x.bin").write_bytes(content)
    git(folder, "add", "x.bin")
    git(folder, "commit", "-qm", "Oops")
    (folder / "calc.py").write_text("fixed\n")
    with pytest.raises(GitError, match="looks like"):
        propose(folder, "calc.py")


def test_earlier_commits_are_shown_completely(folder):  # noqa: F811
    commit(folder, {f"f{n:03}.txt": f"{n}\n" for n in range(110)} | {".github/z.yml": "on: push\n"}, "Many\n\nWith a long story.")
    (folder / "logo.png").write_bytes(b"\x89PNG\0\1")
    git(folder, "add", "logo.png")
    git(folder, "commit", "-qm", "Logo")
    (folder / "calc.py").write_text("fixed\n")
    details = propose(folder, "calc.py").details
    many, logo = details["earlier"]
    assert many["message"] == "Many\n\nWith a long story." and many["author"] == "Test <t@example.invalid>" and len(many["files"]) == 111
    assert "+109" in many["diff"] and details["workflows"] and many["not_shown"] == [] and logo["not_shown"] == ["logo.png"]


def test_text_that_git_hides_in_an_earlier_commit_is_shown(folder):  # noqa: F811
    commit(folder, {".gitattributes": "*.lock -diff\n", "x.lock": "hidden text\n"}, "Lock")
    (folder / "x.lock").unlink()
    git(folder, "commit", "-qam", "Gone")
    (folder / "calc.py").write_text("fixed\n")
    lock, gone = propose(folder, "calc.py").details["earlier"]
    assert "+hidden text" in lock["diff"] and lock["not_shown"] == [] and gone["not_shown"] == ["x.lock"]


@pytest.mark.parametrize("public", [None, "trent@example.invalid"])
def test_an_earlier_commit_with_a_hidden_address(folder, github, public):  # noqa: F811
    github.sign_in(email=public)
    (folder / "b.py").write_text("b\n")
    git(folder, "add", "b.py")
    git(folder, "commit", "-qm", "Mine", "--author", "Trent Tester <trent@example.invalid>")
    (folder / "calc.py").write_text("fixed\n")
    if public:
        assert propose(folder, "calc.py").details["earlier"][0]["author"] == "Trent Tester <trent@example.invalid>, committed by Test <t@example.invalid>"
        return
    with pytest.raises(GitError, match="hidden on GitHub") as refused:
        propose(folder, "calc.py")
    assert "trent@example.invalid" not in str(refused.value) and "7+trent@users.noreply.github.com" in str(refused.value)


def test_earlier_commits_that_do_not_fit_on_a_card_are_refused(folder):  # noqa: F811
    commit(folder, {"big.txt": "line\n" * 60_000}, "Big")
    (folder / "calc.py").write_text("fixed\n")
    with pytest.raises(GitError, match="user has to push"):
        propose(folder, "calc.py")


def test_secrets_in_names_are_refused(folder):  # noqa: F811
    (folder / f"{TOKEN}.txt").write_text("x\n")
    with pytest.raises(GitError, match="looks like"):
        propose(folder, f"{TOKEN}.txt")
    with pytest.raises(GitError, match="looks like"):
        branch(folder, f"fix/{TOKEN}")


# -- after the push, and odd repositories -----------------------------------------------------------


def test_a_push_counts_as_done_even_if_the_notes_about_it_fail(folder, github):  # noqa: F811
    git(folder, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")  # as after clone --single-branch
    (folder / "calc.py").write_text("fixed\n")
    result, _ = perform(folder, propose(folder, "calc.py"))
    assert "was pushed" in result["summary"] and github.branches()["feat/x"] == head(folder)


def test_a_tag_named_like_the_branch_does_not_unprotect_it(folder):  # noqa: F811
    git(folder, "switch", "-q", "main")
    git(folder, "tag", "main")
    (folder / "calc.py").write_text("fixed\n")
    with pytest.raises(GitError, match="protected"):
        propose(folder, "calc.py")


def test_a_branch_card_for_another_repository_is_refused(folder):  # noqa: F811
    action = branch(folder, "fix/y")
    action.details["repo"] = "trent/other"
    with pytest.raises(GitError, match="Ask for a new card"):
        perform(folder, action)


def test_a_submodule_is_not_committed(folder, tmp_path):  # noqa: F811
    git(folder, "update-index", "--add", "--cacheinfo", f"160000,{head(folder)},lib")
    git(folder, "commit", "-qm", "Submodule")
    git(folder, "rm", "-q", "--cached", "lib")
    with pytest.raises(GitError):
        propose(folder, "lib")


def test_leaving_a_commit_waits_until_git_is_free(folder, github, monkeypatch):  # noqa: F811
    (folder / "calc.py").write_text("fixed\n")
    action = propose(folder, "calc.py")
    broken = hub(folder)
    monkeypatch.setattr(broken, "_settle_index", lambda details: (_ for _ in ()).throw(GitError("crash")))
    with pytest.raises(GitError):
        broken.perform("commit", action.details, lambda d: None)
    (folder / ".git/index.lock").touch()
    with pytest.raises(GitError, match="index.lock"):
        hub(folder).leave(action.details)
    (folder / ".git/index.lock").unlink()
    hub(folder).leave(action.details)
    assert git(folder, "status", "--porcelain") == ""
    git(folder, "config", "filter.x.clean", "false")
    with pytest.raises(GitError, match="could run a program"):
        hub(folder).leave(action.details)
