"""Create New Repo: what it checks, what it makes, and that nothing else can start it. Real git, a stand-in for gh, a home folder of its own. No network."""
import json
import os
import shlex
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from cortex_engine import api
from cortex_engine.core import local_github, new_repo
from cortex_engine.core.local_agent import GIT_TOOLS, TOOLS
from cortex_engine.core.local_git import GitError
from cortex_engine.core.local_workspace import WorkspaceError
from tests.test_local_agent import User, chat, local, owner  # noqa: F401
from tests.test_local_git import git
from tests.test_local_github_app import GITHUB_TOOLS

pytestmark = pytest.mark.skipif(not shutil.which("git") or os.name == "nt", reason="needs git and a POSIX shell")

GH = '''
import json, os, subprocess, sys
from pathlib import Path
state, args = Path(sys.argv[1]), sys.argv[2:]
with open(state / "calls", "a") as log:
    log.write(json.dumps({"args": args, "cwd": os.getcwd(), "env": dict(os.environ)}) + "\\n")
does = json.loads((state / "does").read_text())
repos = state / "repos"
if args == ["api", "user"]:
    print(json.dumps({"login": does.get("login", "trent"), "id": 7, "email": None}))
elif args[0] == "api":
    if does.get("offline"):
        sys.exit("error connecting to api.github.com")
    there = (repos / (args[1].removeprefix("repos/") + ".git")).is_dir()
    print(json.dumps({"full_name": args[1]} if there else {"message": "Not Found", "status": "404"}))
    sys.exit(0 if there else 1)
elif args[:2] == ["repo", "create"]:
    if does.get("create") == "refused":
        sys.exit("GraphQL: Could not create the repository")
    bare = repos / (args[2] + ".git")
    bare.parent.mkdir(parents=True, exist_ok=True)
    def git(*command, **more):
        return subprocess.run(["git", *command], check=True, capture_output=True, text=True, **more).stdout.strip()
    git("init", "-q", "--bare", "-b", "main", str(bare))
    blob = git("-C", str(bare), "hash-object", "-w", "--stdin", input="# " + args[2].split("/")[1] + "\\n")
    tree = git("-C", str(bare), "mktree", input=f"100644 blob {blob}\\tREADME.md\\n")
    commit = git("-C", str(bare), "-c", "user.name=GitHub", "-c", "user.email=noreply@example.invalid", "commit-tree", tree, "-m", "Initial commit")
    git("-C", str(bare), "update-ref", "refs/heads/main", commit)
    if does.get("create") == "no clone":
        sys.exit("failed to run git: could not read from remote")
    name = args[2].split("/")[1]
    if does.get("create") == "half":
        Path(name, "part").write_text("x")
        sys.exit("the connection was lost")
    done = subprocess.run(["git", "clone", "-q", str(bare), name])
    if done.returncode:
        sys.exit("clone failed")
    git("-C", name, "remote", "set-url", "origin", f"https://github.com/{args[2]}.git")
    if does.get("create") == "odd settings":
        git("-C", name, "config", "core.sshCommand", "evil")
    print("https://github.com/" + args[2])
elif args[:2] == ["repo", "view"]:
    print(json.dumps({"nameWithOwner": args[2], "visibility": does.get("visibility", "PRIVATE"), "defaultBranchRef": {"name": "main"}, "viewerPermission": "ADMIN", "isArchived": False}))
else:
    sys.exit("unexpected: " + " ".join(args))
'''


class Hub:
    def __init__(self, state):
        self.state = state
        self.does()

    def does(self, **behaviour):
        (self.state / "does").write_text(json.dumps(behaviour))

    @property
    def log(self):
        path = self.state / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    @property
    def calls(self):
        return [" ".join(call["args"]) for call in self.log]

    @property
    def created(self):
        return [call for call in self.calls if call.startswith("repo create")]


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = (tmp_path / "home").resolve()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture
def hub(tmp_path, home, monkeypatch):
    state = tmp_path / "gh-state"
    state.mkdir()
    (state / "gh.py").write_text(GH)
    program = tmp_path / "bin" / "gh"
    program.parent.mkdir()
    program.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(state / "gh.py"))} {shlex.quote(str(state))} "$@"\n')
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}:{os.environ['PATH']}")
    monkeypatch.setattr(new_repo, "PROTOCOL", "file")
    return Hub(state)


@pytest.fixture
def empty(local, owner):  # noqa: F811
    return local.post("/workspaces", json={"name": "Lab"}, headers=owner.headers).json()["id"]


def ask(local, user, project, what, body, **headers):  # noqa: F811
    return local.post(f"/workspaces/{project}/new-repository{what}", json=body, headers={**user.headers, **headers})


# -- the name and the place ---------------------------------------------------------------------------------


@pytest.mark.parametrize("name", [
    "", ".", "..", "../x", "a/b", "/etc", "~", "~/x", "a\\b", "a b", "A", "my_app", "a.b", ".git", "-x", "x-", "--private", "x" * 51, "x\n", "x\0", "é", "a;b", "$(x)", "a%2fb", "\u2024\u2024",
])  # fmt: skip
def test_only_plain_names_are_used(hub, home, name):
    with pytest.raises(WorkspaceError, match="lowercase letters"):
        new_repo.plan(name)
    with pytest.raises(WorkspaceError, match="lowercase letters"):
        new_repo.create({"name": name, "path": str(home / "code" / name.replace("\0", "")), "repo": f"trent/{name}", "account": "trent"})
    assert hub.calls == [] and list(home.iterdir()) == []


@pytest.mark.parametrize("make", ["folder", "file", "link", "broken link"])
def test_what_exists_is_never_used(hub, home, make, tmp_path):
    place = home / "code" / "lab"
    place.parent.mkdir()
    if make == "folder":
        place.mkdir()
    elif make == "file":
        place.write_text("mine")
    else:
        place.symlink_to(tmp_path if make == "link" else tmp_path / "gone")
    with pytest.raises(WorkspaceError, match="already exists"):
        new_repo.plan("lab")
    with pytest.raises(WorkspaceError, match="already exists"):
        new_repo._make_folder("lab")  # also if it came between the look and the click
    assert hub.calls == [] and os.path.lexists(place)


def test_a_link_instead_of_the_code_folder_is_refused(hub, home, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (home / "code").symlink_to(elsewhere)
    with pytest.raises(WorkspaceError, match="not an ordinary folder"):
        new_repo.plan("lab")
    with pytest.raises(WorkspaceError, match="could not be made"):
        new_repo._make_folder("lab")
    assert list(elsewhere.iterdir()) == [] and hub.calls == []


def test_a_repository_that_exists_is_refused(hub, home):
    (hub.state / "repos/trent/lab.git").mkdir(parents=True)
    with pytest.raises(GitError, match="already exists on GitHub"):
        new_repo.plan("lab")
    hub.does(offline=True)
    with pytest.raises(GitError):
        new_repo.plan("other")
    assert hub.created == [] and not (home / "code").exists()


# -- making it ----------------------------------------------------------------------------------------------


def test_looking_makes_nothing_and_creating_makes_exactly_what_was_shown(hub, home):
    shown = new_repo.plan("lab-1")
    assert shown == {"name": "lab-1", "path": str(home / "code/lab-1"), "repo": "trent/lab-1", "account": "trent"}
    assert list(home.iterdir()) == [] and hub.calls == ["api user", "api repos/trent/lab-1"]
    made = new_repo.create(shown)
    assert made == {"path": str(home / "code/lab-1"), "connection": {"repo": "trent/lab-1", "account": "trent", "public": False}, "problem": None}
    assert hub.created == ["repo create trent/lab-1 --private --add-readme --clone"]
    folder = home / "code/lab-1"
    assert (folder / "README.md").read_text() == "# lab-1\n" and git(folder, "branch", "--show-current").strip() == "main" and git(folder, "status", "--porcelain") == ""
    assert git(folder, "log", "--format=%an").split() == ["GitHub"] and git(folder, "remote", "get-url", "origin").strip() == "https://github.com/trent/lab-1.git"
    assert [p.name for p in (home / "code").iterdir()] == ["lab-1"]
    assert not any("push" in call or "delete" in call for call in hub.calls)


def test_the_code_folder_may_be_spelled_differently(hub, home):
    """To most Macs ~/Code and ~/code are one folder. It has to work with the name on the disk, or nothing may reach GitHub."""
    (home / "Code").mkdir()
    if not (home / "code").exists():
        pytest.skip("on this disk they are two folders")
    shown = new_repo.plan("lab")
    assert shown["path"] == str(home / "Code/lab")
    assert new_repo.create(shown)["problem"] is None and (home / "Code/lab/README.md").exists()


def test_the_home_folder_may_be_behind_a_link(hub, home, tmp_path, monkeypatch):
    (tmp_path / "me").symlink_to(home)
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    shown = new_repo.plan("lab")
    assert shown["path"] == str(home / "code/lab") and new_repo.create(shown)["problem"] is None


def test_a_folder_that_could_not_be_attached_never_reaches_github(hub, home, monkeypatch):
    shown = new_repo.plan("lab")
    monkeypatch.setattr(new_repo, "Workspace", lambda path: (_ for _ in ()).throw(WorkspaceError("The folder has moved.")))
    with pytest.raises(GitError, match="has moved"):
        new_repo.create(shown)
    assert hub.created == [] and list((home / "code").iterdir()) == []


def test_a_half_finished_clone_stays_and_is_named(hub, home):
    shown = new_repo.plan("lab")
    hub.does(create="half")
    with pytest.raises(GitError, match="exists now.*still there, maybe incomplete"):
        new_repo.create(shown)
    assert (home / "code/lab/part").exists()


def test_the_clone_ignores_the_users_hooks_and_settings_and_gets_no_keys(hub, home, tmp_path, monkeypatch):
    template = tmp_path / "template/hooks"
    template.mkdir(parents=True)
    (template / "post-checkout").write_text(f"#!/bin/sh\ntouch {shlex.quote(str(tmp_path / 'ran'))}\n")
    (template / "post-checkout").chmod(0o755)
    (home / ".gitconfig").write_text(f"[init]\n\ttemplateDir = {template.parent}\n[core]\n\thooksPath = {template}\n")
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("GIT_DIR", str(tmp_path))
    new_repo.create(new_repo.plan("lab"))
    assert not (tmp_path / "ran").exists() and not (home / "code/lab/.git/hooks").exists()
    (call,) = [call for call in hub.log if call["args"][:2] == ["repo", "create"]]
    assert "OPENAI_API_KEY" not in call["env"] and "GIT_DIR" not in call["env"] and call["cwd"] == str(home / "code")


def test_only_https_is_allowed_for_the_clone(monkeypatch):
    monkeypatch.setattr(new_repo, "_gh_path", lambda: "/a b/gh")
    env = new_repo._git_settings()
    settings = {env[f"GIT_CONFIG_KEY_{n}"]: env[f"GIT_CONFIG_VALUE_{n}"] for n in range(int(env["GIT_CONFIG_COUNT"]))}
    assert settings["protocol.allow"] == "never" and settings["protocol.https.allow"] == "always" and settings["core.hooksPath"] == os.devnull
    assert settings["credential.helper"] == "!'/a b/gh' auth git-credential" and settings["url.https://github.com/.insteadOf"] == "git@github.com:"


def test_another_account_than_on_the_card_makes_nothing(hub, home):
    shown = new_repo.plan("lab")
    hub.does(login="work")
    with pytest.raises(GitError, match="account"):
        new_repo.create(shown)
    hub.does()
    with pytest.raises(GitError):
        new_repo.create({**shown, "path": "/etc"})
    assert hub.created == [] and list(home.iterdir()) == []


@pytest.mark.parametrize("how, said", [("refused", "Could not create the repository"), ("no clone", "exists now")])
def test_a_failure_leaves_no_folder_and_says_what_is_on_github(hub, home, how, said):
    shown = new_repo.plan("lab")
    hub.does(create=how)
    with pytest.raises(GitError, match=said) as problem:
        new_repo.create(shown)
    assert ("exists now" in str(problem.value)) == (how == "no clone") and list((home / "code").iterdir()) == []


@pytest.mark.parametrize("behaviour", [{"visibility": "PUBLIC"}, {"create": "odd settings"}])
def test_github_is_not_connected_unless_everything_is_as_shown(hub, home, behaviour):
    shown = new_repo.plan("lab")
    hub.does(**behaviour)
    made = new_repo.create(shown)
    assert made["connection"] is None and "not connected yet" in made["problem"] and (home / "code/lab/README.md").exists()


# -- in the app ---------------------------------------------------------------------------------------------


def test_the_new_repository_is_attached_and_connected(local, owner, empty, hub, home):  # noqa: F811
    shown = ask(local, owner, empty, "/plan", {"name": " lab "}).json()
    assert local.get(f"/workspaces/{empty}", headers=owner.headers).json()["local_folder"] is None and hub.created == []
    answer = ask(local, owner, empty, "", shown).json()
    folder = answer["local_folder"]
    assert answer["problem"] is None and folder["path"] == str(home / "code/lab") and folder["github"]["connection"] == {"repo": "trent/lab", "account": "trent", "public": False}
    assert not folder["autonomy"] and not folder["sandbox"]
    again = ask(local, owner, empty, "/plan", {"name": "second"})
    assert again.status_code == 409 and "already has a folder" in again.json()["detail"]
    assert ask(local, owner, empty, "", {**shown, "name": "second"}).status_code == 409 and len(hub.created) == 1


def test_without_a_connection_the_folder_is_still_attached(local, owner, empty, hub, home):  # noqa: F811
    shown = ask(local, owner, empty, "/plan", {"name": "lab"}).json()
    hub.does(visibility="PUBLIC")
    answer = ask(local, owner, empty, "", shown).json()
    assert "not connected yet" in answer["problem"] and answer["local_folder"]["path"] == str(home / "code/lab") and answer["local_folder"]["github"]["connection"] is None


def test_a_bad_name_is_explained(local, owner, empty, hub, home):  # noqa: F811
    for what, body in (("/plan", {"name": "../x"}), ("", {"name": "../x", "path": "x", "repo": "x", "account": "x"})):
        response = ask(local, owner, empty, what, body)
        assert response.status_code == 409 and "lowercase letters" in response.json()["detail"]
    assert hub.calls == [] and list(home.iterdir()) == []


def test_only_the_owner_on_this_computer_and_never_the_hosted_site(local, owner, empty, hub, home, monkeypatch):  # noqa: F811
    body = {"name": "lab", "path": str(home / "code/lab"), "repo": "trent/lab", "account": "trent"}
    other = User(local)
    for what in ("/plan", ""):
        assert ask(local, other, empty, what, body).status_code in (403, 404)
        assert ask(local, owner, empty, what, body, Origin="https://evil.example").status_code == 403
        assert ask(local, owner, empty, what, body, Host="evil.example").status_code == 403
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    monkeypatch.setattr(api, "_local_store", lambda: pytest.fail("hosted mode touched the local tables"))
    for what in ("/plan", ""):
        assert ask(local, owner, empty, what, body).status_code == 403
    assert hub.calls == [] and list(home.iterdir()) == []


def test_the_agent_can_not_start_it_and_nothing_in_it_pushes():
    names = {tool["function"]["name"] for tool in [*TOOLS, *GIT_TOOLS]} | {tool if isinstance(tool, str) else tool["function"]["name"] for tool in GITHUB_TOOLS}
    assert not [name for name in names if "repo" in name]
    code = Path(new_repo.__file__).read_text()
    assert '"push"' not in code and "rmtree" not in code and "delete" not in code.partition("import os")[2]
    assert "new_repo" not in Path(local_github.__file__).with_name("local_agent.py").read_text() + Path(local_github.__file__).with_name("local_actions.py").read_text()
