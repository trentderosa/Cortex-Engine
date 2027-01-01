"""Live Voice's own part: macOS reads a short answer aloud with its `say`, on this Mac and without the network."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading

SAY = "/usr/bin/say"
MAX_CHARS = 400
MAX_SECONDS = 60


class VoiceError(Exception):
    """With a message for the user."""


def plain(text: str) -> str:
    """Only words. `say` follows commands in double brackets, which can also change its voice or its speed."""
    text = "".join(c if c.isprintable() else " " for c in text)
    text = " ".join(re.sub(r"\[\[|\]\]", " ", re.sub(r"\[{3,}|\]{3,}", " ", text)).split())
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS].rsplit(" ", 1)[0]


class Speaker:
    """Speaks one text at a time. The page numbers them, so that stopping one works even if that arrives first."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._stopped = 0  # everything up to this number
        self._reading = 0  # texts that speak() is busy with

    def problem(self) -> str | None:
        return None if sys.platform == "darwin" and os.access(SAY, os.X_OK) else "Spoken answers need macOS."

    def speaking(self) -> bool:
        """Whether this Mac reads something aloud now, so that Live Voice hears nothing of it."""
        return self._reading > 0

    def speak(self, text: str, number: int) -> bool:
        """Returns when it is over: True if all of it was spoken."""
        if problem := self.problem():
            raise VoiceError(problem)
        words = plain(text)
        if not any(c.isalnum() for c in words):
            raise VoiceError("There is nothing to say.")
        with self._lock:
            if number <= self._stopped:
                return False
            self._end()
            try:
                # The text goes in as its input: so it is never an option of the program, and other programs can't see it in the list of processes.
                process = self._process = subprocess.Popen(
                    [SAY, "-f", "-"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env={"LANG": "en_US.UTF-8", **{key: os.environ[key] for key in ("HOME", "USER", "TMPDIR") if key in os.environ}},
                )  # fmt: skip
            except OSError:
                raise VoiceError("macOS could not speak the answer.") from None
            self._reading += 1
        try:
            process.communicate(words.encode(), timeout=MAX_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        finally:
            with self._lock:
                self._reading -= 1
        return process.returncode == 0

    def stop(self, number: int = 0) -> None:
        """At once. With a number also that text, if it has not begun."""
        with self._lock:
            self._stopped = max(self._stopped, number)
            self._end()

    def _end(self) -> None:
        if self._process and self._process.poll() is None:
            self._process.kill()
        self._process = None
