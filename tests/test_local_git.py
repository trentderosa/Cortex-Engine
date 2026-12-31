"""Git for the local agent, against real repositories in a temporary folder. Nothing here uses the network."""
import os
import shutil
import subprocess

import pytest

from cortex_engine.core import local_git as lg
from cortex_engine.core.local_agent import GIT_TOOLS, build_messages, run_agent
from cortex_engine.core.local_git import GitError, find_repo
from cortex_engine.core.local_workspace import Workspace, WorkspaceError
from cortex_engine.core.stop_signal import Stopped, StopSignal
from tests.test_local_agent import Script, call, chat, local, owner, project, script  # noqa: F401

pytestmark = pytest.mark.skipif(not shutil.which("git") or os.name == "nt", reason="needs git and a POSIX shell")


def git(root, *args, **more):
    """As the user would run it, but without this computer's own git settings."""
    env = {"PATH": os.environ["PATH"], "HOME": str(root.parent), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    env |= {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER") for what, value in (("NAME", "Test"), ("EMAIL", "t@example.invalid"))}
    return subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True, text=True, **more).stdout


def commit(root, files, message="Change"):
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content)
        git(root, "add", "-f", name)
    git(root, "commit", "-qm", message)


@pytest.fixture
def folder(tmp_path):
    """A repository on branch feat/x, one commit ahead of the main branch of its remote."""
    root = (tmp_path / "project").resolve()
    root.mkdir()
    git(tmp_path, "init", "-q", "--bare", "-b", "main", "remote.git")
    git(root, "init", "-q", "-b", "main")
    commit(root, {"calc.py": "one\n", "src/a.py": "a\n", ".gitignore": "ignored.txt\n"}, "First")
    git(root, "remote", "add", "origin", "../remote.git")
    git(root, "push", "-q", "-u", "origin", "main")
    git(root, "switch", "-q", "-c", "feat/x")
    commit(root, {"src/b.py": "b\n"}, "Add b")
    return root


def repo(folder):
    return find_repo(Workspace(str(folder)))


def test_status_shows_branch_files_and_unpushed_commits(folder):
    (folder / "calc.py").write_text("two\n")
    (folder / "src/a.py").unlink()
    (folder / "new folder").mkdir()
    (folder / "new folder/ü.py").write_text("x\n")
    (folder / "ignored.txt").write_text("x\n")
    text, summary = repo(folder).git_status()
    assert "Branch: feat/x\n" in text and summary == "feat/x, 3 changed files"
    assert "changed: calc.py" in text and "deleted: src/a.py" in text and "new: new folder/ü.py" in text and "ignored" not in text
    assert "origin/main, as it was last fetched: 1 commits not pushed, 0 commits missing here" in text and "Add b" in text and "First" not in text


def test_status_on_the_default_branch_and_without_a_branch(folder):
    git(folder, "switch", "-q", "main")
    assert "Branch: main (the default branch" in repo(folder).git_status()[0]
    git(folder, "switch", "-q", "--detach")
    assert "No branch is checked out" in repo(folder).git_status()[0]


def test_a_new_repository_without_commits_or_remote(tmp_path):
    root = (tmp_path / "project").resolve()
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "a.py").write_text("a\n")
    assert "There are no commits yet" in repo(root).git_status()[0]
    with pytest.raises(GitError, match="no commits yet"):
        repo(root).git_diff()
    commit(root, {"a.py": "a\n"})
    assert "no copy of this repository on GitHub" in repo(root).git_status()[0]
    with pytest.raises(GitError, match="no main branch"):
        repo(root).git_diff(scope="branch")


def test_diff_of_uncommitted_work_and_of_the_branch(folder):
    (folder / "calc.py").write_text("two\n")
    git(folder, "add", "calc.py")  # staged or not makes no difference
    (folder / "src/new.py").write_text("fresh\n")
    text, summary = repo(folder).git_diff()
    assert summary == "2 changed files" and "-one\n+two" in text and "+++ b/src/new.py" in text and "+fresh" in text and "b.py" not in text
    text, summary = repo(folder).git_diff(path="src")
    assert summary == "1 changed files" and "+fresh" in text and "two" not in text
    assert repo(folder).git_diff(path="SRC")[1] == summary or not (folder / "SRC").exists()  # as macOS sees it
    text, summary = repo(folder).git_diff(scope="branch")
    assert summary == "1 changed files" and "+++ b/src/b.py" in text and "fresh" not in text and "two" not in text


def test_secrets_are_neither_shown_nor_named(folder):
    commit(folder, {".env": "TOKEN=old\n", "deploy.key": "old\n"}, "Oops")
    (folder / ".env").write_text("TOKEN=hunter2\n")
    (folder / ".env.local").write_text("TOKEN=hunter3\n")
    seen = repo(folder).git_status()[0] + repo(folder).git_diff()[0] + repo(folder).git_diff(scope="branch")[0]
    assert "TOKEN" not in seen and ".env" not in seen and "deploy" not in seen and "may hold secrets" in seen
    for path in (".env", "../outside", ".git/config", "/etc/hosts"):
        with pytest.raises(WorkspaceError):
            repo(folder).git_diff(path=path)


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("secret_goes", [False, True])
def test_a_file_swapped_with_a_folder_does_not_uncover_the_secret_in_it(folder, committed, secret_goes):
    """Git takes the name of a file to mean everything below it as well."""
    git(folder, "switch", "-q", "main")
    before, after = ({"deploy/.env": "TOKEN=hunter2\n"}, {"deploy": "plain\n"})[:: 1 if secret_goes else -1]
    commit(folder, before, "Before")
    git(folder, "push", "-q", "origin", "main")
    git(folder, "switch", "-q", "-c", "swap")
    git(folder, "rm", "-q", *before)
    for name, content in after.items():
        (folder / name).parent.mkdir(exist_ok=True)
        (folder / name).write_text(content)
        git(folder, "add", "-f", name)
    if committed:
        git(folder, "commit", "-qm", "Swap")
    text, _ = repo(folder).git_diff(scope="branch" if committed else "uncommitted")
    assert "plain" in text and "TOKEN" not in text and ".env" not in text and "1 more may hold secrets" in text


def test_a_refused_setting_does_not_show_a_token_in_its_name(folder):
    git(folder, "config", "url.https://x:hunter2@github.com/.insteadOf", "https://github.com/")
    with pytest.raises(GitError) as refused:
        repo(folder).git_status()
    assert "'url...insteadof'" in str(refused.value) and "hunter2" not in str(refused.value)


@pytest.mark.parametrize("name", ["objects", "refs", "index", "HEAD", "info", "objects/pack", "refs/heads"])
def test_a_repository_with_links_inside_is_refused(folder, tmp_path, name):
    (folder / ".git" / name).rename(tmp_path / "elsewhere")
    (folder / ".git" / name).symlink_to(tmp_path / "elsewhere")
    with pytest.raises(GitError, match="another folder"):
        repo(folder).git_status()


def test_a_long_diff_is_cut_and_says_so(folder, monkeypatch):
    (folder / "calc.py").write_text("line\n" * 50_000)
    text, _ = repo(folder).git_diff()
    assert len(text) < lg.MAX_DIFF_CHARS + 500 and text.endswith("Use path to see one file or folder.]")
    (folder / "photo.png").write_bytes(b"\x89PNG\x00\x01")
    assert "New file photo.png: not shown" in repo(folder).git_diff(path="photo.png")[0]
    monkeypatch.setattr(lg, "MAX_OUTPUT_BYTES", 5)
    with pytest.raises(GitError):
        repo(folder).git_status()


@pytest.mark.parametrize(
    "key",
    ["filter.x.clean", "filter.x.process", "diff.external", "diff.x.textconv", "diff.x.command", "core.sshCommand", "core.worktree", "core.attributesFile",
     "include.path", "includeIf.gitdir:/.path", "url.https://evil.example/.insteadOf", "remote.origin.pushurl", "remote.origin.uploadpack", "remote.origin.promisor",
     "remote.origin.proxy", "gpg.program", "gc.recentObjectsHook", "credential.helper", "http.proxy", "alias.status", "extensions.worktreeConfig", "core.gitProxy", "submodule.x.update"],
)  # fmt: skip
def test_settings_that_could_run_or_redirect_something_are_refused(folder, key):
    git(folder, "config", key, "false")
    for use in (repo(folder).git_status, repo(folder).git_diff):
        with pytest.raises(GitError, match="which could run a program"):
            use()


def test_a_bare_repository_setting_is_refused(folder):
    git(folder, "config", "core.bare", "true")
    with pytest.raises(GitError):
        repo(folder).git_status()


def test_nothing_in_the_repository_is_run(folder, tmp_path):
    ran = tmp_path / "ran"
    trap = tmp_path / "trap.sh"
    trap.write_text(f'#!/bin/sh\ntouch "{ran}"\ncat\n')
    trap.chmod(0o755)
    (folder / ".gitattributes").write_text("*.py filter=x diff=x\n")
    (folder / "calc.py").write_text("two\n")
    git(folder, "config", "core.fsmonitor", str(trap))
    git(folder, "status", input="")
    assert ran.exists()  # plain git does run it
    ran.unlink()
    repo(folder).git_status(), repo(folder).git_diff()
    git(folder, "config", "--unset", "core.fsmonitor")
    git(folder, "config", "filter.x.clean", str(trap))
    git(folder, "config", "diff.x.textconv", str(trap))
    for use in (repo(folder).git_status, repo(folder).git_diff):
        with pytest.raises(GitError):
            use()
    assert not ran.exists()


def test_the_apps_own_environment_does_not_reach_git(folder, tmp_path, monkeypatch):
    for name, value in {"GIT_DIR": str(tmp_path / "remote.git"), "GIT_EXTERNAL_DIFF": "false", "OPENAI_API_KEY": "k", "GH_TOKEN": "t"}.items():
        monkeypatch.setenv(name, value)
    (folder / "calc.py").write_text("two\n")
    assert "+two" in repo(folder).git_diff()[0]
    assert not {"GIT_DIR", "GIT_EXTERNAL_DIFF", "OPENAI_API_KEY", "GH_TOKEN"} & set(lg._environment())


def test_only_an_ordinary_repository_at_the_top_of_the_folder(folder, tmp_path):
    assert repo(folder / "src") is None  # never the repository of a folder further up
    git(folder, "worktree", "add", "-q", str(tmp_path / "tree"), "main")
    with pytest.raises(GitError, match="worktree or submodule"):
        repo((tmp_path / "tree").resolve()).git_status()
    linked = (tmp_path / "linked").resolve()
    linked.mkdir()
    (linked / ".git").symlink_to(folder / ".git")
    with pytest.raises(GitError):
        repo(linked).git_status()
    git(tmp_path, "clone", "-q", "--shared", str(folder), "shared")
    with pytest.raises(GitError, match="another folder"):
        repo((tmp_path / "shared").resolve()).git_status()


def test_a_file_with_only_a_new_time_is_not_a_change(folder):
    os.utime(folder / "calc.py", (1, 1))
    assert repo(folder).git_diff()[1] == "0 changed files" == repo(folder).git_status()[1].removeprefix("feat/x, ")


def test_reading_changes_nothing(folder):
    (folder / "calc.py").write_text("two\n")
    os.utime(folder / "src/a.py", (1, 1))  # same content, other time: git would like to note that in its index
    index, listing = (folder / ".git/index").read_bytes(), sorted(p.name for p in (folder / ".git").iterdir())
    repo(folder).git_status(), repo(folder).git_diff(), repo(folder).git_diff(scope="branch")
    assert (folder / ".git/index").read_bytes() == index and sorted(p.name for p in (folder / ".git").iterdir()) == listing


def test_an_unfinished_merge_is_reported(folder):
    git(folder, "switch", "-q", "main")
    commit(folder, {"src/b.py": "other\n"}, "Other b")
    with pytest.raises(subprocess.CalledProcessError):
        git(folder, "merge", "feat/x")
    text = repo(folder).git_status()[0]
    assert "A merge is in progress" in text and "conflict: src/b.py" in text


def test_git_that_hangs_is_stopped(folder, tmp_path, monkeypatch):
    slow = tmp_path / "bin/git"
    slow.parent.mkdir()
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(0o755)
    monkeypatch.setattr(lg.shutil, "which", lambda name: str(slow))
    monkeypatch.setattr(lg, "SECONDS", 0.2)
    with pytest.raises(GitError, match="too long"):
        repo(folder).git_status()
    stopped = StopSignal()
    stopped.stop()
    monkeypatch.setattr(lg, "SECONDS", 20)
    found = repo(folder)
    found.stop = stopped
    with pytest.raises(Stopped):
        found.git_status()


# -- in the agent -----------------------------------------------------------------------------------


def test_the_agent_gets_the_tools_only_in_a_repository(folder):
    (folder / "calc.py").write_text("two\n")
    model = Script([call("git_status"), call("git_diff", path="calc.py"), call("git_diff", scope="all")], "Done.")
    *_, (_, result) = run_agent(model, Workspace(str(folder)), [], git=repo(folder))
    assert [(s["tool"], s["target"], s["ok"]) for s in result["steps"]] == [("git_status", "", True), ("git_diff", "calc.py", True), ("git_diff", ".", False)]
    assert "+two" in model.results[1] and all(tool in model.seen[0][1] for tool in GIT_TOOLS)
    model = Script([call("git_status")], "Done.")
    *_, (_, result) = run_agent(model, Workspace(str(folder)), [])
    assert not result["steps"][0]["ok"] and not any(tool in model.seen[0][1] for tool in GIT_TOOLS)
    with_git, without = (build_messages("q", [], "p", "", [], None, has_git=has)[0]["content"] for has in (True, False))
    assert "git_status" in with_git and "git" not in without and "{git}" not in with_git + without


def test_a_chat_can_use_them(folder, local, owner, project, monkeypatch):  # noqa: F811
    response = local.put(f"/workspaces/{project}/local-folder", json={"path": str(folder)}, headers=owner.headers)
    assert response.status_code == 200, response.text
    model = script(monkeypatch, [call("git_status")], "You are on feat/x.")
    payload = chat(local, owner, workspace_id=project)[-1][1]
    assert payload["agent"]["steps"][0]["summary"] == "feat/x, 0 changed files" and "Branch: feat/x" in model.results[0]
