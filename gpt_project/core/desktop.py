"""The Linux desktop of Local Cortex: a small VM with Chromium, which the user watches and controls on the page.

It is apart from the sandboxes for commands (sandbox.py): it has the internet and keeps Chromium's profile, but it sees no folder of this
computer. Its screen can't be reached over any network, not even from this computer: nothing in the VM listens, and no port is published.
The app opens it as a command in the VM (view_command) and passes its input and output on to the page, after it has checked who asks.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from .sandbox import SandboxError, _cli_env, _readable, find_container_cli
from .stop_signal import Stopped, StopSignal

FILES = Path(__file__).resolve().parents[1] / "desktop"
IMAGE_FILES = ("Dockerfile", "browser_rules.py", "cortex-browser", "cortex-driver", "cortex-paste", "cortex-screen", "cortex-start", "cortex-view", "menu.xml", "policies.json", "tint2rc")
BASE_IMAGE = "docker.io/library/debian:trixie-slim"
NAME = "cortex-desktop-"  # every container and volume of ours; nothing else is ever touched
LABEL = "cortex-desktop"  # not the sandboxes' label, so that their clean-up never sees the profile
USER = "1000:1000"
BUILD_SECONDS = 1200
READY_SECONDS = 45
STOP_SECONDS = 20  # cortex-start closes Chromium's windows first, so that it saves its cookies
FIRST_TIME = "Downloading and building the desktop. This takes a few minutes, and only the first time."
UPDATING = "Downloading the newest Chromium and building the desktop again. This takes a few minutes."
STARTING = "Starting the desktop."


class DesktopError(SandboxError):
    """The message is written for the user."""


class DesktopStopped(DesktopError):
    def __init__(self) -> None:
        super().__init__("The desktop is not running.")


def image_name() -> str:
    """Changes with the files it is built from."""
    digest = hashlib.sha256()
    for name in IMAGE_FILES:
        digest.update(f"{name}\0".encode() + (FILES / name).read_bytes() + b"\0")
    return f"cortex-desktop:{digest.hexdigest()[:12]}"


def _time_zone() -> str:
    _, found, zone = os.path.realpath("/etc/localtime").partition("/zoneinfo/")
    return zone if found else "UTC"


class Desktop:
    """The desktop of one user. owner: names the database and the user, so two of them never share a profile."""

    def __init__(self, owner: str):
        self.name = NAME + hashlib.sha256(owner.encode()).hexdigest()[:16]
        self.volume = self.name + "-data"
        self.cli = find_container_cli()
        self._lock = threading.Lock()  # one change at a time
        self._starting: threading.Thread | None = None
        self._cancel = StopSignal()
        self._message = ""
        self._problem = ""

    # -- what the page shows -------------------------------------------------------------------
    def status(self) -> dict:
        """Starts nothing and downloads nothing."""
        starting = self._starting
        if starting and starting.is_alive():
            return {"state": "starting", "message": self._message}
        try:
            if self.cli and self._running():
                return {"state": "running", "message": ""}
        except DesktopError as exc:
            return {"state": "error", "message": str(exc)}
        if self._problem:
            return {"state": "error", "message": self._problem}
        return {"state": "stopped", "message": "" if self.cli else "The desktop needs Apple's container tool, which is not installed on this computer."}

    # -- the user's buttons --------------------------------------------------------------------
    def start(self, update: bool = False) -> None:
        """Returns at once; status() tells how it goes. update: build the image again first, with the newest Chromium."""
        with self._lock:
            if not self.cli:
                raise DesktopError("The desktop needs Apple's container tool, which is not installed on this computer.")
            if self._starting and self._starting.is_alive():
                return
            if update:
                self._stop()
            self._problem, self._message, self._cancel = "", UPDATING if update else STARTING, StopSignal()
            self._starting = threading.Thread(target=self._start, args=(self._cancel, update), name="cortex-desktop", daemon=True)
            self._starting.start()

    def stop(self) -> None:
        with self._lock:
            self._stop()

    def reset(self) -> None:
        """Deletes everything the desktop has kept: logins, cookies, history and downloads."""
        with self._lock:
            self._stop()
            if self.cli:
                self._start_service()
                if self._has_volume():
                    self._must(["volume", "delete", self.volume], "The desktop's data could not be deleted")

    def open_browser(self) -> None:
        with self._lock:
            if not self.cli or not self._running():
                raise DesktopError("The desktop is not running.")
            self._must(["exec", self.name, "cortex-browser"], "Chromium could not be opened", seconds=20)

    def paste(self, text: str) -> None:
        """Types the text where the cursor is. It goes in as input, so that it is in no list of processes."""
        with self._lock:
            if not self.cli or not self._running():
                raise DesktopError("The desktop is not running.")
            if self._call(["exec", "--interactive", self.name, "cortex-paste"], 20, given=text.encode()).returncode:
                raise DesktopError("The text could not be pasted.")

    def ask_browser(self, request: dict, seconds: float, cancel: StopSignal | None = None) -> dict | None:
        """The answer of cortex-driver in the VM. None: the VM has no such program, because it was started by an older version.

        Without the lock, so that the user's Stop never waits for a page.
        """
        if not self.cli or not self._running():
            raise DesktopStopped()
        done = self._call(["exec", "--interactive", self.name, "cortex-driver", "ask"], seconds, cancel, given=json.dumps(request).encode() + b"\n")
        if done.returncode:
            if not self._running():
                raise DesktopStopped()
            return None
        try:
            answer = json.loads(done.stdout)
        except ValueError as exc:
            raise DesktopError("The desktop's browser gave no answer.") from exc
        return answer if isinstance(answer, dict) else {}

    def view_command(self) -> tuple[list[str], dict[str, str]]:
        """(the command whose input and output are the screen, in the protocol of VNC; its environment)"""
        if not self.cli or not self._running():
            raise DesktopError("The desktop is not running.")
        return [self.cli, "exec", "--interactive", self.name, "cortex-view"], _cli_env()

    # -- starting and stopping -----------------------------------------------------------------
    def _start_service(self, cancel: StopSignal | None = None) -> None:
        if self._call(["system", "status"], cancel=cancel).returncode:
            self._must(["system", "start", "--disable-kernel-install"], "Apple's container service could not be started", cancel=cancel)

    def _has_volume(self, cancel: StopSignal | None = None) -> bool:
        """Raises DesktopError if the tool can't tell, so that nobody takes that for a no."""
        return self.volume in self._must(["volume", "list", "--quiet"], "The desktop's storage could not be looked up", cancel=cancel).split()

    def _start(self, cancel: StopSignal, update: bool) -> None:
        ours = False  # one that ran before is not ended because this start failed
        try:
            self._start_service(cancel)
            if self._running():
                return
            image = image_name()
            if update or self._call(["image", "inspect", image], cancel=cancel).returncode:
                self._build(image, cancel, update)
            self._message = STARTING
            self._make_volume(image, cancel)
            self._call(["delete", "--force", self.name], cancel=cancel)  # one that ended without being removed
            ours = True
            self._must(self._run_command(image), "The desktop could not be started", cancel=cancel)
            self._wait_until_ready(cancel)
        except (Stopped, SandboxError) as exc:
            if isinstance(exc, SandboxError):
                self._problem = str(exc)
            if ours:
                self._remove_container()
        except Exception:
            self._problem = "The desktop could not be started."
            if ours:
                self._remove_container()
            raise

    def _run_command(self, image: str) -> list[str]:
        # No folder of this computer, no published port or socket, no SSH agent, and no rights in the VM. The system disk can't be written.
        return [
            "run", "--detach", "--rm", "--name", self.name, "--progress", "none", "--label", f"{LABEL}={self.name}", "--init", "--read-only", "--cap-drop", "ALL", "--user", USER,
            "--cpus", "4", "--memory", "4g", "--shm-size", "1g", "--ulimit", "nproc=4096:4096",
            "--mount", "type=tmpfs,target=/tmp,size=1G,mode=1777",
            "--mount", f"type=volume,source={self.volume},target=/data",
            "--env", "HOME=/data", "--env", "DISPLAY=:0", "--env", "XDG_RUNTIME_DIR=/tmp/run", "--env", "LANG=C.UTF-8", "--env", f"TZ={_time_zone()}",
            image, "cortex-start",
        ]  # fmt: skip

    def _build(self, image: str, cancel: StopSignal, update: bool) -> None:
        if not update:
            self._message = FIRST_TIME
        # First the base image, on its own: the builder can hang when it has to fetch that itself.
        self._must(["image", "pull", "--progress", "none", BASE_IMAGE], "The desktop's base image could not be downloaded", BUILD_SECONDS, cancel)
        build = ["build", "--progress", "plain", *(["--no-cache"] if update else []), "--tag", image, str(FILES)]
        builder_was_on = self._running("buildkit")
        try:
            self._must(build, "The desktop could not be built", BUILD_SECONDS, cancel)
        finally:
            if not builder_was_on:  # it would keep 2 GB of memory
                self._call(["builder", "stop"])
        for old in self._call(["image", "list", "--quiet"], cancel=cancel).stdout.decode(errors="replace").split():  # 3 GB each
            if re.fullmatch(r"cortex-desktop(?::[0-9a-f]{12}|@sha256:[0-9a-f]{64})", old) and old != image:
                self._call(["image", "delete", old], cancel=cancel)  # refused while it is in use, which is fine

    def _make_volume(self, image: str, cancel: StopSignal) -> None:
        if self._has_volume(cancel):
            return
        self._must(["volume", "create", "--label", f"{LABEL}={self.name}", "-s", "20G", self.volume], "The desktop's storage could not be created", cancel=cancel)
        own = [
            "run", "--rm", "--name", f"{self.name}-setup", "--progress", "none", "--network", "none", "--read-only", "--user", "0:0", "--cap-drop", "ALL", "--cap-add", "CAP_CHOWN",
            "--mount", f"type=volume,source={self.volume},target=/data", image, "chown", USER, "/data",
        ]  # fmt: skip
        try:
            self._must(own, "The desktop's storage could not be prepared", cancel=cancel)
        except BaseException:
            self._call(["delete", "--force", f"{self.name}-setup"])
            self._call(["volume", "delete", self.volume])  # it is empty
            raise

    def _wait_until_ready(self, cancel: StopSignal) -> None:
        end = time.monotonic() + READY_SECONDS
        while self._call(["exec", self.name, "test", "-e", "/tmp/ready"], 15, cancel).returncode:
            if time.monotonic() > end or not self._running():
                raise DesktopError("The desktop started, but its screen did not appear. Try again, or reset it.")
            cancel.wait(0.5)

    def _stop(self) -> None:
        self._cancel.stop()
        if self._starting:
            self._starting.join(60)
            if self._starting.is_alive():
                raise DesktopError("The desktop is still busy. Try again in a moment.")
        self._problem = ""
        if self.cli and self._running():
            self._call(["stop", "--time", str(STOP_SECONDS), self.name], STOP_SECONDS + 20)
            self._remove_container()
            if self._running():
                raise DesktopError("The desktop could not be stopped.")

    def _remove_container(self) -> None:
        try:
            self._call(["delete", "--force", self.name], 30)
        except SandboxError:
            pass  # status() still shows it, if it runs

    # -- the container tool --------------------------------------------------------------------
    def _running(self, name: str | None = None) -> bool:
        """Raises DesktopError if the tool does not answer: then nobody knows."""
        done = self._call(["inspect", name or self.name], 15)
        if done.returncode:
            if b"not found" in done.stderr or self._call(["system", "status"], 15).returncode:  # without the service nothing runs
                return False
            raise DesktopError("Apple's container tool does not say whether the desktop is running.")
        try:
            return json.loads(done.stdout)[0]["status"]["state"] == "running"
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise DesktopError("Apple's container tool gave an answer that this version of Cortex Engine doesn't know.") from exc

    def _call(self, args: list[str], seconds: float = 60, cancel: StopSignal | None = None, given: bytes = b"") -> subprocess.CompletedProcess:
        cancel = cancel or StopSignal()
        cancel.check()
        try:
            process = subprocess.Popen([self.cli, *args], stdin=subprocess.PIPE if given else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_cli_env())
        except OSError as exc:
            raise DesktopError("Apple's container tool does not respond.") from exc
        with cancel.on_stop(process.terminate):
            try:
                out, err = process.communicate(given or None, timeout=seconds)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                process.communicate()
                raise DesktopError("Apple's container tool does not respond.") from exc
        cancel.check()
        return subprocess.CompletedProcess(args, process.returncode, out, err)

    def _must(self, args: list[str], problem: str, seconds: float = 60, cancel: StopSignal | None = None) -> str:
        done = self._call(args, seconds, cancel)
        if done.returncode:
            raise DesktopError(f"{problem}. {_readable(done.stderr or done.stdout)[-500:].strip()}")
        return done.stdout.decode(errors="replace")
