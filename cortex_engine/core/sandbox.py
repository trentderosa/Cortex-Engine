"""Runs commands for the local agent in a small Linux VM of their own, through Apple's `container` tool. Never on this computer itself.

A command gets a read-only copy of the project folder (made by Workspace.export, without sensitive paths such as .env), no network, and limits on
time, memory, CPU, processes and output. What it writes is gone when it ends. Packages are installed beforehand, by a
separate step that may use the internet and sees only the names of the packages (see dependencies.py).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .dependencies import JUNIT_JAR, JUNIT_SHA256, JUNIT_VERSION, Dependencies
from .stop_signal import StopSignal

IMAGES = {
    "python": "docker.io/library/python:3.12-slim",
    "node": "docker.io/library/node:22-slim",
    "c": "docker.io/library/gcc:14",  # with make and the address, leak and undefined behaviour sanitizers
    "java": "docker.io/library/eclipse-temurin:21-jdk",
}
# Which image a command needs. Everything else runs in the one for Python.
COMMANDS = {
    "node": {"node", "npm", "npx", "yarn", "pnpm", "corepack", "tsc", "tsx", "ts-node", "jest", "vitest", "mocha", "eslint", "prettier"},
    "c": {"gcc", "cc", "c99", "c89", "cpp", "g++", "c++", "make", "gmake", "ld", "as", "ar", "nm", "objdump", "readelf", "gcov"},
    "java": {"java", "javac", "jar", "javadoc", "javap", "jdeps", "jshell"},
}
_WORKS = {  # what has to succeed after the setup
    "python": ["python", "--version"], "node": ["node", "--version"], "c": ["gcc", "--version"], "java": ["java", "-jar", JUNIT_JAR, "--version"],
}  # fmt: skip
_TITLES = {"python": "Python", "node": "Node", "c": "C", "java": "Java"}
_SHELLS = {"sh", "bash", "dash"}
_BEFORE_COMMAND = {"env", "exec", "command", "time", "nice", "nohup", "timeout", "if", "then", "else", "elif", "while", "until", "do", "!", "{", "("}
_WITH_VALUE = {"env": {"-u", "--unset", "-C", "--chdir"}, "timeout": {"-k", "--kill-after", "-s", "--signal"}, "nice": {"-n", "--adjustment"}}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
MAX_SECONDS = 300
MAX_OUTPUT_BYTES = 64_000
LIVE_BYTES = 4000  # shown while a command runs
SETUP_SECONDS = 600
GRACE_SECONDS = 20  # for starting and stopping the VM, on top of a command's own time
LIMITS = ("--cpus", "4", "--memory", "4g", "--ulimit", "nproc=256:256", "--ulimit", "nofile=4096:4096")
NAME = "cortex-sandbox-"  # every container and volume of ours; nothing else is ever touched
OWNER_LABEL = "cortex-engine"
_UNSAFE_OUTPUT = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# "$0" is a token, printed once the copy is in place: without it in the output, the command itself never ran.
_RUN = (
    "cp -R /src/. /workspace/ || exit 1; [ ! -d /deps/node/node_modules ] || ln -s /deps/node/node_modules /workspace/node_modules; "
    'echo "$0"; exec timeout -k 2 "$@"'
)
_ENV = {
    "HOME": "/tmp",
    "PATH": "/deps/python/bin:/deps/node/node_modules/.bin:/opt/java/openjdk/bin:/usr/local/bin:/usr/bin:/bin",
    "PYTHONPATH": "/workspace:/workspace/src:/deps/python",
    "PYTHONDONTWRITEBYTECODE": "1",
    "CLASSPATH": f".:{JUNIT_JAR}",  # Java's own default, and JUnit
    "CI": "1",  # so that test runners don't wait for keys
}


class SandboxError(Exception):
    """The sandbox could not be used. The message is written for the user."""


@dataclass(frozen=True)
class Result:
    exit_code: int
    timed_out: bool
    seconds: float
    output: str
    cut: bool  # only the end of the output was kept


def find_container_cli() -> str | None:
    usual = ("/usr/local/bin/container", "/opt/homebrew/bin/container")
    return shutil.which("container") or next((path for path in usual if os.access(path, os.X_OK)), None)


def language(argv: list[str], depth: int = 3) -> str | None:
    """The kind of image that a command needs, also behind env, timeout or sh -c: the first tool that is in COMMANDS decides. None: any.

    It only picks the image: the limits are the same for all of them."""
    words = list(argv)
    while words:
        word = words.pop(0)
        name = word.rpartition("/")[2]
        if _ASSIGNMENT.fullmatch(word):
            continue
        if name in _BEFORE_COMMAND:
            while words and words[0].startswith("-"):
                option = words.pop(0)
                if name == "env" and (option == "--split-string" or option.startswith(("-S", "--split-string="))):
                    text = option[2:] if option.startswith("-S") else option.partition("=")[2]
                    rest = [text] if text else words[:1]
                    return _first_language(" ".join(rest), depth)
                if option in _WITH_VALUE.get(name, ()):
                    words = words[1:]
            if name == "timeout":
                words = words[1:]  # how long
            continue
        if name in _SHELLS:
            while words and words[0].startswith("-"):
                option = words.pop(0)
                if not option.startswith("--") and "c" in option:
                    script = next((w for w in words if not w.startswith("-")), "")
                    return _first_language(script, depth)
                if not option.startswith("--") and option.endswith("o"):
                    words = words[1:]  # as in -euo pipefail
            return None  # a script file
        return "node" if "node_modules/.bin/" in word else next((kind for kind, names in COMMANDS.items() if name in names), None)
    return None


def _first_language(script: str, depth: int) -> str | None:
    return next((kind for part in _simple_commands(script) if (kind := language(part, depth - 1))), None) if depth > 0 else None


def _simple_commands(script: str) -> list[list[str]]:
    """The commands in a line of shell, each as its words."""
    found: list[list[str]] = [[]]
    try:
        for line in script.splitlines():
            reader = shlex.shlex(line, posix=True, punctuation_chars=True)
            reader.whitespace_split = True
            found.append([])
            for word in reader:
                if word and set(word) <= set("();<>|&"):
                    found.append([])
                else:
                    found[-1].append(word)
    except ValueError:  # an open quote
        pass
    return [words for words in found if words]


class Sandbox:
    def __init__(self, cli: str | None = None):
        self.cli = cli or find_container_cli()

    # -- commands ------------------------------------------------------------------------------
    def run(self, source: Path, argv: list[str], seconds: int, volume: str | None = None, stop: StopSignal | None = None, on_output: Callable[[str], None] | None = None) -> Result:
        """Run argv on a copy of source. A command that fails is a Result; SandboxError means that it did not run.

        stop: raises Stopped, with the VM gone, when the user stops the turn. on_output: gets the end of the output while the command runs.
        """
        seconds = max(1, min(int(seconds), MAX_SECONDS))
        kind = language(argv) or "python"
        image = IMAGES[kind]
        self._start_service()
        if not self._has_image(image):  # otherwise it would be downloaded now
            if kind in ("c", "java"):  # a project often gets its first such file only after the setup
                raise SandboxError(
                    f"The sandbox has no {_TITLES[kind]} tools yet. Once the project's folder has a {_TITLES[kind]} file, the user can add them with Update sandbox in the project panel."
                )
            raise SandboxError("The sandbox is not set up yet. Use Set up sandbox in the project panel.")
        if volume and self._call(["volume", "inspect", volume]).returncode:  # a run would silently make an empty one
            raise SandboxError("The sandbox's packages are gone. Use Update sandbox in the project panel.")
        token = uuid.uuid4().hex
        args = [
            "--network", "none", "--no-dns", "--user", "65534:65534", *LIMITS,
            "--mount", f"type=bind,source={source},target=/src,readonly",
            *(["--mount", f"type=volume,source={volume},target=/deps,readonly"] if volume else []),
            "--mount", "type=tmpfs,target=/workspace,size=1G,mode=1777",
            "--mount", "type=tmpfs,target=/tmp,size=512M,mode=1777",
            "--workdir", "/workspace",
            *(part for name, value in _ENV.items() for part in ("--env", f"{name}={value}")),
            image, "sh", "-c", _RUN, token, str(seconds), *argv,
        ]  # fmt: skip
        code, output, cut, took = self._run_container(args, seconds + GRACE_SECONDS, token, stop, on_output)
        timed_out = code is None or (code in (124, 137) and took >= seconds)
        return Result(137 if code is None else code, timed_out, round(took, 1), output, cut)

    # -- packages ------------------------------------------------------------------------------
    def set_up(self, wanted: Dependencies, owner: str) -> str:
        """Download what is needed into a new volume, and return its name. owner: whose volume it is, see sweep()."""
        self._start_service()
        for kind in wanted.kinds:
            if not self._has_image(IMAGES[kind]):
                pull = ["image", "pull", "--progress", "none", IMAGES[kind]]
                self._must(pull, f"The {_TITLES[kind]} image could not be downloaded", SETUP_SECONDS)
        volume = NAME + uuid.uuid4().hex[:12]
        create = ["volume", "create", "--label", f"{OWNER_LABEL}={owner}", "-s", "10G", volume]
        self._must(create, "The sandbox's storage could not be created")
        try:
            for kind in wanted.kinds:
                if kind != "c":  # everything is in its image
                    self._install(kind, wanted, volume)
            with tempfile.TemporaryDirectory(prefix="cortex-check-") as empty:
                for kind in wanted.kinds:
                    if self.run(Path(empty).resolve(), _WORKS[kind], 20, volume).exit_code:
                        raise SandboxError("The sandbox was installed but does not start.")
            return volume
        except BaseException:
            try:
                self.remove(volume)
            except SandboxError:
                pass  # the next sweep() gets it
            raise

    def _install(self, kind: str, wanted: Dependencies, volume: str) -> None:
        # No code from a package runs here: Python packages must be ready-made wheels, npm's install scripts are off, and JUnit is one known file.
        if kind == "python":
            files = {"requirements.txt": "\n".join(wanted.python) + "\n"}
            script = (  # pip unpacks into TMPDIR and empties it itself; on the volume there is room for large packages
                f"mkdir -p /deps/python /deps/tmp && TMPDIR=/deps/tmp timeout -k 5 {SETUP_SECONDS} pip install --no-input --no-cache-dir"
                " --disable-pip-version-check --root-user-action ignore --progress-bar off --only-binary=:all:"
                " --target /deps/python -r /manifest/requirements.txt"
            )
        elif kind == "java":
            files = {"junit.sha256": f"{JUNIT_SHA256}  {JUNIT_JAR}\n"}
            address = "https://repo1.maven.org/maven2/org/junit/platform/junit-platform-console-standalone"
            script = (
                f"mkdir -p {JUNIT_JAR.rpartition('/')[0]} && timeout -k 5 {SETUP_SECONDS} curl --fail --silent --show-error --proto =https"
                f" --output {JUNIT_JAR} {address}/{JUNIT_VERSION}/junit-platform-console-standalone-{JUNIT_VERSION}.jar && sha256sum --check /manifest/junit.sha256"
            )
        else:
            files = {"package.json": json.dumps(wanted.package_json)}
            if wanted.lock:
                files["package-lock.json"] = wanted.lock
            script = (
                f"mkdir -p /deps/node/node_modules && cp /manifest/* /deps/node/ && cd /deps/node && timeout -k 5 {SETUP_SECONDS}"
                f" npm {'ci' if wanted.lock else 'install'} --ignore-scripts --no-audit --no-fund --no-update-notifier"
            )
        token = uuid.uuid4().hex
        with tempfile.TemporaryDirectory(prefix="cortex-setup-") as folder:
            for name, text in files.items():
                Path(folder, name).write_text(text, encoding="utf-8")
            args = [
                "--user", "0:0", *LIMITS,
                "--mount", f"type=bind,source={Path(folder).resolve()},target=/manifest,readonly",
                "--mount", f"type=volume,source={volume},target=/deps",
                "--mount", "type=tmpfs,target=/tmp,size=1G,mode=1777",
                "--env", "HOME=/tmp",
                IMAGES[kind], "sh", "-c", f'echo "$0"; {script}', token,
            ]  # fmt: skip
            code, output, _, _ = self._run_container(args, SETUP_SECONDS + GRACE_SECONDS, token)
        if code != 0:
            raise SandboxError("The packages could not be installed.\n" + "\n".join(output.strip().splitlines()[-12:])[-1500:])

    def remove(self, volume: str) -> None:
        if volume.startswith(NAME):
            self._start_service()
            self._must(["volume", "delete", volume], "The old sandbox could not be removed")

    def sweep(self, owner: str, keep: set[str]) -> None:
        """Remove volumes of this owner that are not in use, for example after a crash. Other Cortex databases have their own."""
        self._start_service()
        try:
            volumes = [v.get("configuration", v) for v in json.loads(self._call(["volume", "list", "--format", "json"]).stdout)]
            left = [v["name"] for v in volumes if (v.get("labels") or {}).get(OWNER_LABEL) == owner and v["name"] not in keep]
        except (ValueError, KeyError, TypeError, AttributeError):
            return
        for volume in left:
            try:
                self.remove(volume)
            except SandboxError:
                pass

    # -- the container tool --------------------------------------------------------------------
    def _run_container(
        self, args: list[str], seconds: float, token: str, stop: StopSignal | None = None, on_output: Callable[[str], None] | None = None
    ) -> tuple[int | None, str, bool, float]:
        """(exit code or None if it had to be killed, output after the token, whether that was cut, seconds since the token)"""
        stop = stop or StopSignal()
        stop.check()
        name = NAME + uuid.uuid4().hex[:12]
        command = [self.cli, "run", "--rm", "--name", name, "--progress", "none", "--read-only", "--cap-drop", "ALL", "--init", *args]
        marker = token.encode() + b"\n"
        head, tail, started, total = bytearray(), bytearray(), 0.0, 0
        killed = threading.Event()
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=_cli_env())

        def kill() -> None:
            killed.set()
            for _ in range(5):  # a VM that is still starting can't be killed yet
                try:
                    self._call(["kill", name], 10)
                except SandboxError:
                    break  # the tool itself hangs; the command's own time limit inside the VM still ends it
                try:
                    process.wait(1)
                    return
                except subprocess.TimeoutExpired:
                    pass
            process.kill()

        timer = threading.Timer(seconds, kill)
        timer.start()
        try:
            with stop.on_stop(kill):
                while chunk := process.stdout.read1(65536):
                    if not started:
                        head += chunk
                        at = head.find(marker)
                        if at < 0:
                            del head[:-MAX_OUTPUT_BYTES]
                            continue
                        started, chunk = time.monotonic(), bytes(head[at + len(marker) :])
                    total += len(chunk)
                    tail += chunk
                    if len(tail) > 4 * MAX_OUTPUT_BYTES:
                        del tail[:-MAX_OUTPUT_BYTES]
                    if on_output and chunk:
                        last = bytes(tail[-LIVE_BYTES:])
                        on_output(_readable(last if len(tail) <= LIVE_BYTES else last.partition(b"\n")[2] or last))  # from the start of a line
                code = process.wait()
        finally:
            timer.cancel()
            if process.poll() is None:  # this thread was interrupted
                kill()
            process.stdout.close()
        stop.check()
        if not started:
            raise SandboxError("The sandbox could not start the command. " + _readable(bytes(head))[-500:].strip())
        output = _readable(bytes(tail[-MAX_OUTPUT_BYTES:]))
        return None if killed.is_set() else code, output, total > MAX_OUTPUT_BYTES, time.monotonic() - started

    def _call(self, args: list[str], seconds: float = 60) -> subprocess.CompletedProcess:
        if not self.cli:
            raise SandboxError("Running commands needs Apple's container tool, which is not installed on this computer.")
        try:
            return subprocess.run([self.cli, *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=seconds, env=_cli_env())
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxError("Apple's container tool does not respond.") from exc

    def _must(self, args: list[str], problem: str, seconds: float = 60) -> None:
        done = self._call(args, seconds)
        if done.returncode:
            raise SandboxError(f"{problem}. {_readable(done.stderr)[-500:].strip()}")

    def _start_service(self) -> None:
        if self._call(["system", "status"]).returncode:
            self._must(["system", "start", "--disable-kernel-install"], "Apple's container service could not be started")

    def _has_image(self, image: str) -> bool:
        return self._call(["image", "inspect", image]).returncode == 0


def _cli_env() -> dict[str, str]:
    """Without this app's own settings and keys."""
    return {name: os.environ[name] for name in ("HOME", "USER", "PATH", "TMPDIR") if name in os.environ}


def _readable(data: bytes) -> str:
    return _UNSAFE_OUTPUT.sub("", data.decode("utf-8", errors="replace").replace("\r\n", "\n")).replace("\r", "\n")
