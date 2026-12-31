"""The sandbox for commands: what is copied and installed, how it is started, and its endpoints. The real VM is checked by scripts/live_sandbox_check.py."""
import hashlib
import json
import os
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from cortex_engine import api
from cortex_engine.core import local_workspace as lw
from cortex_engine.core import sandbox as sb
from cortex_engine.core.dependencies import Dependencies, read_dependencies
from cortex_engine.core.local_workspace import Workspace, WorkspaceError
from cortex_engine.core.sandbox import Sandbox, SandboxError
from cortex_engine.core.stop_signal import Stopped, StopSignal
from tests.test_local_agent import User, folder, local, owner, project  # noqa: F401

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Apple's container tool only runs on macOS")


class Tool:
    def __init__(self, folder):  # noqa: F811
        self.folder, self.path = folder, folder / "container"
        folder.mkdir()
        self.path.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("fake_container.py").read_text())
        self.path.chmod(0o755)

    def does(self, **behaviour):
        (self.folder / "behaviour.json").write_text(json.dumps(behaviour))

    def _lines(self, name):
        path = self.folder / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    @property
    def calls(self):
        return [call["args"] for call in self._lines("calls")]

    @property
    def runs(self):
        return [args for args in self.calls if args[0] == "run"]

    @property
    def seen(self):
        return self._lines("seen")


@pytest.fixture
def tool(tmp_path, monkeypatch):
    tool = Tool(tmp_path / "tool")
    monkeypatch.setattr(sb, "find_container_cli", lambda: str(tool.path))
    return tool


def values(args, flag):
    return [args[i + 1] for i, part in enumerate(args) if part == flag]


# -- running ----------------------------------------------------------------------------------------


def test_a_command_runs_with_every_limit(tool, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    tool.does(output="1 failed\n", code=3)
    result = Sandbox().run(tmp_path, ["pytest", "-q", "a b; rm x"], 30, "cortex-sandbox-v")
    assert (result.exit_code, result.timed_out, result.output, result.cut) == (3, False, "1 failed\n", False)
    (args,) = tool.runs
    options = args[: args.index(sb.IMAGES["python"])]
    assert values(options, "--network") == ["none"] and "--no-dns" in options
    assert values(options, "--user") == ["65534:65534"] and values(options, "--cap-drop") == ["ALL"]
    assert {"--rm", "--read-only", "--init"} <= set(options)
    assert values(options, "--memory") == ["4g"] and values(options, "--cpus") == ["4"] and "nproc=256:256" in values(options, "--ulimit")
    binds = [m for m in values(options, "--mount") if not m.startswith("type=tmpfs")]
    assert binds == [f"type=bind,source={tmp_path},target=/src,readonly", "type=volume,source=cortex-sandbox-v,target=/deps,readonly"]
    assert not {"--ssh", "--publish", "-p", "--publish-socket", "--cap-add", "--volume", "-v", "--virtualization"} & set(options)
    assert args[-4:] == ["30", "pytest", "-q", "a b; rm x"]  # separate arguments: no shell reads them
    assert all("=" in value for value in values(options, "--env"))  # a bare name would be taken from this computer
    assert not any("OPENAI_API_KEY" in call["env"] for call in tool._lines("calls"))


@pytest.mark.parametrize("command, kind", [("npm", "node"), ("node", "node"), ("pytest", "python"), ("ls", "python"), ("ruff", "python"),
    ("gcc", "c"), ("cc", "c"), ("g++", "c"), ("make", "c"), ("/usr/bin/make", "c"), ("ar", "c"), ("java", "java"), ("javac", "java"), ("jar", "java"),
])  # fmt: skip
def test_the_image_fits_the_command(tool, tmp_path, command, kind):
    Sandbox().run(tmp_path, [command], 5)
    assert sb.IMAGES[kind] in tool.runs[0]


@pytest.mark.parametrize("argv", [
    ["env", "CI=1", "npm", "test"], ["env", "-u", "X", "-i", "A=b", "node", "a.js"], ["env", "-S", "A=1 node a.js"], ["/usr/bin/env", "npx", "jest"],
    ["bash", "-c", "npm test"], ["sh", "-c", "cd web && CI=1 npm test"], ["bash", "-lc", "set -e; npx tsc --noEmit"], ["bash", "-euo", "pipefail", "-c", "node a.js | tail"],
    ["bash", "-c", "if true; then (npm test); fi"], ["env", "X=1", "bash", "-c", "exec node a.js"], ["timeout", "-k", "5", "30", "npm", "test"], ["bash", "-c", "ls\nnpm test"],
    ["./node_modules/.bin/vitest", "run"], ["/usr/local/bin/node", "-v"], ["jest"], ["bash", "-c", "env A=1 bash -c 'npm test'"],
])  # fmt: skip
def test_a_node_tool_behind_another_command_gets_node(tool, tmp_path, argv):
    Sandbox().run(tmp_path, argv, 5)
    assert sb.IMAGES["node"] in tool.runs[0] and tool.runs[0][-len(argv) :] == argv
    assert values(tool.runs[0], "--network") == ["none"] and "--read-only" in tool.runs[0] and values(tool.runs[0], "--cap-drop") == ["ALL"]


@pytest.mark.parametrize("kind, argv", [
    ("c", ["env", "CC=clang", "make", "test"]), ("c", ["bash", "-c", "make && ./list_test"]), ("c", ["sh", "-c", "cd lab1 && gcc -Wall -Wextra -fsanitize=address,undefined *.c && ./a.out"]),
    ("c", ["timeout", "30", "make"]), ("c", ["env", "X=1", "bash", "-c", "exec make -j4"]), ("c", ["bash", "-c", "if make; then ./t; fi"]), ("c", ["env", "-S", "A=1 gcc a.c"]),
    ("c", ["sh", "-c", "mkdir -p /tmp/o\ncc -o /tmp/o/t t.c"]), ("c", ["bash", "-c", "bash -c 'make test'"]), ("c", ["nice", "-n", "5", "make"]),
    ("java", ["sh", "-c", "javac -d /tmp/out $(find . -name '*.java') && java -cp /tmp/out Main"]), ("java", ["env", "JAVA_OPTS=-Xmx1g", "java", "Main.java"]),
    ("java", ["bash", "-lc", "set -e; javac A.java; java A"]), ("java", ["timeout", "-k", "5", "30", "java", "-jar", "/deps/java/junit.jar", "execute"]), ("java", ["/opt/java/openjdk/bin/javac", "A.java"]),
])  # fmt: skip
def test_c_and_java_tools_behind_another_command_get_their_image(tool, tmp_path, kind, argv):
    """The image is the only difference: every limit stays."""
    Sandbox().run(tmp_path, argv, 5)
    Sandbox().run(tmp_path, ["pytest"], 5)
    ours, usual = ([part for part in run[: run.index("sh")] if not part.startswith(sb.NAME)] for run in tool.runs)
    assert ours == [*usual[:-1], sb.IMAGES[kind]] and usual[-1] == sb.IMAGES["python"] and tool.runs[0][-len(argv) :] == argv
    assert values(ours, "--network") == ["none"] and "--read-only" in ours and values(ours, "--cap-drop") == ["ALL"] and values(ours, "--memory") == ["4g"]


@pytest.mark.parametrize("argv", [
    ["env", "A=node", "pytest"], ["bash", "-c", "pytest -q"], ["bash", "-c", "echo npm test"], ["bash", "-c", "grep node a.txt"], ["bash", "run.sh", "npm"], ["env"], ["bash"],
    ["python", "-c", "npm"], ["bash", "-c", "echo 'npm"], ["bash", "-c"], ["timeout"], ["env", "-S"], ["ls", "node"], ["echo", "make"], ["bash", "-c", "grep -r javac ."], ["env", "CC=gcc", "pytest"], ["cat", "Makefile"], ["bash", "-c", "bash -c \"bash -c 'bash -c \\\"npm\\\"'\""],
])  # fmt: skip
def test_the_word_alone_is_not_enough(tool, tmp_path, argv):
    Sandbox().run(tmp_path, argv, 5)
    assert sb.IMAGES["python"] in tool.runs[0]


def test_nothing_is_downloaded_by_a_run(tool, tmp_path):
    tool.does(fails=["image inspect"])
    with pytest.raises(SandboxError, match="not set up yet"):
        Sandbox().run(tmp_path, ["ls"], 5)
    assert not tool.runs and not [c for c in tool.calls if c[:2] == ["image", "pull"]]


def test_missing_packages_are_noticed_before_running(tool, tmp_path):
    tool.does(fails=["volume inspect"])
    with pytest.raises(SandboxError, match="packages are gone"):
        Sandbox().run(tmp_path, ["ls"], 5, sb.NAME + "x")
    assert not tool.runs


def test_a_command_that_never_ends_is_killed(tool, tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "GRACE_SECONDS", 0)
    tool.does(output="partial\n", sleep=30)
    result = Sandbox().run(tmp_path, ["sleep", "99"], 1)
    assert result.timed_out and result.output == "partial\n" and result.seconds < 10
    name = values(tool.runs[0], "--name")[0]
    assert [c for c in tool.calls if c[0] == "kill"] == [["kill", name]]


def test_a_stopped_command_is_killed(tool, tmp_path):
    tool.does(sleep=30)
    signal = StopSignal()

    def stop_once_it_runs():
        while not tool.seen:
            time.sleep(0.02)
        signal.stop()

    threading.Thread(target=stop_once_it_runs, daemon=True).start()
    started = time.monotonic()
    with pytest.raises(Stopped):
        Sandbox().run(tmp_path, ["pytest"], 60, stop=signal)
    assert time.monotonic() - started < 10
    (run,) = tool.runs
    with pytest.raises(ProcessLookupError):
        os.kill(int((tool.folder / values(run, "--name")[0]).read_text()), 0)


def test_a_vm_that_can_not_be_killed_yet_is_tried_again(tool, tmp_path):
    tool.does(sleep=30, late=1)
    signal = StopSignal()
    threading.Timer(0.3, signal.stop).start()
    with pytest.raises(Stopped):
        Sandbox().run(tmp_path, ["pytest"], 60, stop=signal)
    assert len([c for c in tool.calls if c[0] == "kill"]) >= 2


def test_a_stopped_turn_starts_no_vm(tool, tmp_path):
    signal = StopSignal()
    signal.stop()
    with pytest.raises(Stopped):
        Sandbox().run(tmp_path, ["pytest"], 60, stop=signal)
    assert tool.runs == []


def test_a_command_killed_for_its_memory_did_not_time_out(tool, tmp_path):
    tool.does(code=137)
    assert Sandbox().run(tmp_path, ["x"], 30).timed_out is False


def test_only_the_end_of_long_output_is_kept_and_made_harmless(tool, tmp_path):
    tool.does(output="0123456789abcde\n", times=40_000)
    result = Sandbox().run(tmp_path, ["x"], 30)
    assert result.cut and len(result.output) == sb.MAX_OUTPUT_BYTES and result.output.endswith("abcde\n")
    tool.does(output="\x1b[31mred\x1b[0m \x1b]0;title\x07\x00ok\r\nnext\n")
    assert Sandbox().run(tmp_path, ["x"], 30).output == "red ok\nnext\n"


def test_a_sandbox_that_does_not_start_is_an_error_and_not_a_result(tool, tmp_path):
    tool.does(broken=True)
    with pytest.raises(SandboxError, match="could not start the command.*no space left"):
        Sandbox().run(tmp_path, ["x"], 5)
    tool.does(fails=["system status", "system start"])
    with pytest.raises(SandboxError, match="service could not be started"):
        Sandbox().run(tmp_path, ["x"], 5)


def test_without_the_tool_nothing_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "find_container_cli", lambda: None)
    with pytest.raises(SandboxError, match="not installed"):
        Sandbox().run(tmp_path, ["touch", str(tmp_path / "x")], 5)
    assert not (tmp_path / "x").exists()


# -- the copy ---------------------------------------------------------------------------------------


def test_the_copy_has_no_secrets_links_or_generated_folders(tmp_path):
    root = (tmp_path / "p").resolve()
    for name in ("src/a.py", ".env", "src/.env.local", "id_rsa", ".git/config", "node_modules/x/i.js", ".venv/bin/python", "run.sh"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(name)
    (root / "run.sh").chmod(0o700)
    (tmp_path / "outside").write_text("x")
    (root / "link").symlink_to(tmp_path / "outside")
    os.mkfifo(root / "pipe")
    copy = tmp_path / "copy"
    copy.mkdir()
    assert Workspace(str(root)).export(copy) == 0
    assert {str(p.relative_to(copy)) for p in copy.rglob("*") if p.is_file()} == {"src/a.py", "run.sh"}
    assert os.access(copy / "run.sh", os.X_OK) and not os.access(copy / "src/a.py", os.X_OK)


@pytest.mark.parametrize("limit, value", [("MAX_COPY_FILES", 2), ("MAX_COPY_BYTES", 2)])
def test_a_folder_that_is_too_large_is_refused_and_not_copied_in_part(tmp_path, monkeypatch, limit, value):
    root = (tmp_path / "p").resolve()
    root.mkdir()
    for name in "abc":
        (root / name).write_text("x")
    (tmp_path / "copy").mkdir()
    if limit == "MAX_COPY_FILES":
        (tmp_path / "folders").mkdir()
        for name in "abc":
            (tmp_path / "folders" / name).mkdir()
    monkeypatch.setattr(lw, limit, value)
    with pytest.raises(WorkspaceError, match="too large to copy"):
        Workspace(str(root)).export(tmp_path / "copy")
    if limit == "MAX_COPY_FILES":
        (tmp_path / "copy2").mkdir()
        with pytest.raises(WorkspaceError, match="too large to copy"):
            Workspace(str((tmp_path / "folders").resolve())).export(tmp_path / "copy2")


# -- packages ---------------------------------------------------------------------------------------


def packages(tmp_path, files):
    root = (tmp_path / "p").resolve()
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    root.mkdir(exist_ok=True)
    return read_dependencies(Workspace(str(root)))


def test_python_packages_come_from_the_usual_files(tmp_path):
    found = packages(
        tmp_path,
        {
            "requirements.txt": "flask==3.0 # web\n-r more/base.txt\nattrs>=23,<25 ; python_version >= '3.8'\nuvicorn[standard]~=0.30\nb==1 \\\n    --hash=sha256:abc\n",
            "more/base.txt": "six\n-r deeper.txt\n",
            "more/deeper.txt": "seven\n-r base.txt\n",
            "pyproject.toml": '[project]\ndependencies = ["flask==3.0", "rich"]\n[project.optional-dependencies]\ntest = ["pytest-cov"]\ndocs = ["sphinx"]\n',
        },
    )
    assert found.left_out == []
    for line in ("six", "seven", "flask==3.0", "attrs>=23,<25 ; python_version >= '3.8'", "uvicorn[standard]~=0.30", "b==1", "rich", "pytest-cov", "pytest", "ruff"):
        assert found.python.count(line) == 1
    assert "sphinx" not in found.python and found.kinds == ["python"]


def test_addresses_options_and_paths_are_left_out_without_their_secrets(tmp_path):
    lines = ["--index-url https://user:hunter2@host/", "git+https://hunter2@host/x", "x @ https://hunter2@host/x.whl", "-e .", "./local.whl", "--pre", "../up", "a;b|c&d", "$(id)"]
    npm = {"ok": "^1.2.3", "git": "git+https://hunter2@h/x", "f": "file:../x", "--flag": "1"}
    found = packages(tmp_path, {"requirements.txt": "\n".join(lines), "package.json": json.dumps({"dependencies": npm})})
    assert found.python == ["pytest", "ruff"] and found.node == {"dependencies": {"ok": "^1.2.3"}, "devDependencies": {}}
    assert len(found.left_out) == len(lines) + 3 and "hunter2" not in json.dumps(found.describe())


def test_requirements_outside_the_folder_are_not_read(tmp_path):
    (tmp_path / "secret.txt").write_text("private-name\n")
    assert packages(tmp_path, {"requirements.txt": "-r ../secret.txt\n"}).python == ["pytest", "ruff"]


def test_the_npm_lock_is_only_used_when_it_is_public_and_complete(tmp_path):
    manifest = json.dumps({"dependencies": {"a": "1.0.0"}})
    lock = {"lockfileVersion": 3, "packages": {"": {}, "node_modules/a": {"resolved": "https://registry.npmjs.org/a/-/a-1.0.0.tgz"}}}
    names = {"package.json": manifest, "package-lock.json": json.dumps(lock)}
    assert packages(tmp_path, names).lock == json.dumps(lock)
    elsewhere = {"": {}, "node_modules/a": {"resolved": "https://elsewhere.example/a.tgz"}}
    for changed in ({"packages": elsewhere}, {"packages": {}}, {"packages": {"": {}}}, {"lockfileVersion": 1}):
        found = packages(tmp_path, {**names, "package-lock.json": json.dumps({**lock, **changed})})
        assert found.lock is None and "package-lock.json: not used" in found.left_out[0]


@pytest.mark.parametrize("line", ["a" + " " * 200_000 + "@", "x" * 900_000, "-r" + "=" * 900_000 + " x", "a" + " " * 290 + "@", "[" * 900_000])
def test_hostile_package_files_do_not_hold_up_the_server(tmp_path, line):
    started = time.monotonic()
    files = {"requirements.txt": line, "pyproject.toml": f"[project]\ndependencies = [{json.dumps(line)}]", "package.json": json.dumps({"dependencies": {line: line}})}
    found = packages(tmp_path, files)
    assert found.python == ["pytest", "ruff"] and len(json.dumps(found.describe())) < 2000
    assert packages(tmp_path, {**files, "package.json": line, "pyproject.toml": "a = " + line}).python == ["pytest", "ruff"]
    assert time.monotonic() - started < 5


def test_an_entry_can_not_smuggle_in_another_line(tmp_path):
    entries = ["six; python_version>'1'\nextrapkg\n.", "a\rb", "a >=1\n", "ok\t>= 1"]
    npm = {"a": "1\n2", "b": "1 || 2"}
    found = packages(tmp_path, {"pyproject.toml": f"[project]\ndependencies = {json.dumps(entries)}", "package.json": json.dumps({"dependencies": npm})})
    assert found.python == ["a >=1", "ok >= 1", "pytest", "ruff"]  # spaces around an entry mean nothing
    assert found.node["dependencies"] == {"b": "1 || 2"} and len(found.left_out) == 3


def test_endless_includes_are_cut_short(tmp_path):
    lines = "".join(f"-r f{n}.txt\n" for n in range(60_000))
    found = packages(tmp_path, {"requirements.txt": lines, **{f"f{n}.txt": lines for n in range(20)}})
    assert found.python == ["pytest", "ruff"] and "too many included files" in found.left_out[0]


def test_a_long_list_of_left_out_lines_is_cut(tmp_path):
    left_out = packages(tmp_path, {"requirements.txt": "--x\n" * 80}).describe()["left_out"]
    assert len(left_out) == 51 and left_out[-1] == "and 30 more"


def test_broken_or_missing_files_still_give_a_usable_sandbox(tmp_path):
    assert packages(tmp_path, {}).python == ["pytest", "ruff"]
    found = packages(tmp_path, {"package.json": "[1]", "pyproject.toml": "= nope"})
    assert found.python == ["pytest", "ruff"] and len(found.left_out) == 2


def test_setup_installs_without_running_package_code_and_sees_only_the_list(tool):
    volume = Sandbox().set_up(Dependencies(python=["six"], node={"dependencies": {"a": "1"}}, lock="{}"), "me")
    python, node, *checks = tool.runs
    assert "--only-binary=:all:" in python[python.index("-c") + 1] and "npm ci --ignore-scripts" in node[node.index("-c") + 1]
    assert tool.seen[0] == {"requirements.txt": "six\n"} and set(tool.seen[1]) == {"package.json", "package-lock.json"}
    assert len(checks) == 2 and all(values(c, "--network") == ["none"] for c in checks)
    assert volume.startswith(sb.NAME) and not [c for c in tool.calls if c[:2] == ["volume", "delete"]]


def test_c_and_java_files_ask_for_their_tools(tmp_path):
    plain = packages(tmp_path / "a", {"app.py": "x"})
    assert plain.kinds == ["python"] and plain.describe()["tools"] == []
    # As it was before there were C and Java, or every sandbox would count as outdated.
    assert plain.fingerprint == hashlib.sha256(json.dumps([["pytest", "ruff"], {}, None]).encode()).hexdigest()
    c = packages(tmp_path / "b", {"lab/list.c": "int x;", "Makefile": "all:\n"})
    assert c.kinds == ["python", "c"] and c.describe()["tools"] == ["C: gcc and make"]
    java = packages(tmp_path / "c", {"src/shop/Cart.java": "class Cart {}"})
    assert java.kinds == ["python", "java"] and "JUnit" in java.describe()["tools"][0]
    both = packages(tmp_path / "d", {"a.C": "", "B.JAVA": ""})
    assert both.kinds == ["python", "c", "java"] and len({d.fingerprint for d in (plain, c, java, both)}) == 4
    assert packages(tmp_path / "e", {"Makefile": "all:\n", "node_modules/x/a.c": "", "ios/x.h": ""}).kinds == ["python"]


def test_the_setup_for_c_and_java_gets_only_the_images_and_one_known_file(tool):
    tool.does(fails=["image inspect"])
    with pytest.raises(SandboxError, match="no C tools yet"):  # because this stand-in never has an image
        Sandbox().set_up(Dependencies(c=True, java=True), "me")
    assert [c[-1] for c in tool.calls if c[:2] == ["image", "pull"]] == [sb.IMAGES["c"], sb.IMAGES["java"]]
    (install,) = tool.runs
    script = install[install.index("-c") + 1]
    assert "https://repo1.maven.org/maven2/org/junit/" in script and "&& sha256sum --check /manifest/junit.sha256" in script and "--proto =https" in script
    assert tool.seen == [{"junit.sha256": f"{sb.JUNIT_SHA256}  {sb.JUNIT_JAR}\n"}], "nothing of the project"


def test_each_language_has_to_work_after_the_setup(tool):
    Sandbox().set_up(Dependencies(python=["six"], c=True, java=True), "me")
    checks = [run[-len(command) :] for run, command in zip(tool.runs[2:], [["python", "--version"], ["gcc", "--version"], ["java", "-jar", sb.JUNIT_JAR, "--version"]])]
    assert checks == [["python", "--version"], ["gcc", "--version"], ["java", "-jar", sb.JUNIT_JAR, "--version"]] and len(tool.runs) == 5


@pytest.mark.parametrize("argv, said", [(["make"], "no C tools yet.*Update sandbox"), (["javac", "A.java"], "no Java tools yet.*Update sandbox"), (["pytest"], "not set up yet")])
def test_missing_tools_are_never_downloaded_by_a_command(tool, tmp_path, argv, said):
    tool.does(fails=["image inspect"])
    with pytest.raises(SandboxError, match=said):
        Sandbox().run(tmp_path, argv, 5)
    assert tool.runs == [] and not [c for c in tool.calls if c[:2] == ["image", "pull"]]


def test_a_failed_setup_explains_and_leaves_no_volume(tool):
    tool.does(output="ERROR: No matching distribution found for nope\n", code=1)
    with pytest.raises(SandboxError, match="No matching distribution"):
        Sandbox().set_up(Dependencies(python=["nope"]), "me")
    (created,) = [c[-1] for c in tool.calls if c[:2] == ["volume", "create"]]
    assert tool.calls[-1] == ["volume", "delete", created]


def test_only_our_own_volumes_are_ever_removed(tool):
    Sandbox().remove("someone-elses")
    assert tool.calls == []


def test_a_volume_that_can_not_be_removed_is_reported(tool):
    tool.does(fails=["volume delete"])
    with pytest.raises(SandboxError, match="could not be removed"):
        Sandbox().remove(sb.NAME + "x")


def test_a_sweep_removes_only_this_databases_forgotten_volumes(tool):
    def volume(name, owner):
        return {"id": name, "configuration": {"name": name, "labels": {sb.OWNER_LABEL: owner} if owner else {}}}

    listed = [volume(sb.NAME + "used", "me"), volume(sb.NAME + "forgotten", "me"), volume(sb.NAME + "theirs", "other"), volume("data", None), volume("mine", "me")]
    tool.does(volumes=listed)
    Sandbox().sweep("me", {sb.NAME + "used"})
    assert [c[-1] for c in tool.calls if c[:2] == ["volume", "delete"]] == [sb.NAME + "forgotten"]
    tool.does(volumes="nonsense")
    Sandbox().sweep("me", set())


# -- the endpoints ----------------------------------------------------------------------------------


@pytest.fixture
def url(project):  # noqa: F811
    return f"/workspaces/{project}/sandbox"


def set_up(client, user, url):
    fingerprint = client.get(url, headers=user.headers).json()["packages"]["fingerprint"]
    return client.post(url, json={"fingerprint": fingerprint}, headers=user.headers)


def test_the_list_is_shown_first_and_exactly_that_is_installed(tool, local, owner, project, folder, url):  # noqa: F811
    (folder / "requirements.txt").write_text("six\n")
    shown = local.get(url, headers=owner.headers).json()
    assert shown["ready"] == "no" and shown["available"] and shown["packages"]["python"] == ["six", "pytest", "ruff"]
    assert tool.calls == []  # looking starts nothing
    (folder / "requirements.txt").write_text("other\n")
    response = local.post(url, json={"fingerprint": shown["packages"]["fingerprint"]}, headers=owner.headers)
    assert response.status_code == 409 and "changed since they were shown" in response.json()["detail"] and tool.calls == []
    assert set_up(local, owner, url).json()["local_folder"]["sandbox"] is True
    assert local.get(url, headers=owner.headers).json()["ready"] == "yes"
    (folder / "requirements.txt").write_text("third\n")
    assert local.get(url, headers=owner.headers).json()["ready"] == "outdated"


def test_old_volumes_are_removed(tool, local, owner, project, folder, url, tmp_path):  # noqa: F811
    def volume():
        found = api._local_store().get_sandbox(project)
        return found and found["volume"]

    def removed():
        return [c[-1] for c in tool.calls if c[:2] == ["volume", "delete"]]

    set_up(local, owner, url)
    first = volume()
    set_up(local, owner, url)
    second = volume()
    assert first != second and removed() == [first]
    attach = f"/workspaces/{project}/local-folder"
    local.put(attach, json={"path": str(folder)}, headers=owner.headers)
    assert volume() == second  # the same folder again
    (tmp_path / "other").mkdir()
    local.put(attach, json={"path": str(tmp_path / "other")}, headers=owner.headers)
    assert volume() is None and removed() == [first, second]
    set_up(local, owner, url)
    third = volume()
    assert local.delete(url, headers=owner.headers).json()["local_folder"]["sandbox"] is False and removed()[-1] == third
    set_up(local, owner, url)
    fourth = volume()
    local.delete(attach, headers=owner.headers)
    assert volume() is None and removed()[-1] == fourth
    assert local.get(url, headers=owner.headers).status_code == 409


def test_a_failed_setup_keeps_the_old_sandbox(tool, local, owner, project, url):  # noqa: F811
    set_up(local, owner, url)
    before = api._local_store().get_sandbox(project)
    tool.does(output="no such package\n", code=1)
    response = set_up(local, owner, url)
    assert response.status_code == 502 and "no such package" in response.json()["detail"]
    assert api._local_store().get_sandbox(project) == before
    owner_id, known = api._local_store().owner()
    assert api._local_store().owner() == (owner_id, known) and before["volume"] in known
    assert api._installing.acquire(blocking=False)
    try:
        assert "already being set up" in set_up(local, owner, url).json()["detail"]
    finally:
        api._installing.release()


def test_only_the_owner_on_the_apps_own_page_can_use_it(tool, local, owner, project, url):  # noqa: F811
    other = User(local)
    for method in ("GET", "POST", "DELETE"):
        body = {"json": {"fingerprint": "x"}} if method == "POST" else {}
        assert local.request(method, url, headers=other.headers, **body).status_code in (403, 404)
        assert local.request(method, url, headers={**owner.headers, "Origin": "https://evil.example"}, **body).status_code == 403
    assert tool.calls == []


def test_hosted_mode_never_starts_anything(tool, local, owner, url, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    for method in ("GET", "POST", "DELETE"):
        assert local.request(method, url, json={"fingerprint": "x"}, headers=owner.headers).status_code == 403
    assert tool.calls == []
