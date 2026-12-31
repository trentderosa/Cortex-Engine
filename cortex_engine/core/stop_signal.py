"""Lets the user stop a running agent turn from another request, also while it waits for the model or for a command."""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Callable, Generator


class Stopped(Exception):
    """The user stopped this turn."""


class StopSignal:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stopped = False
        self._actions: list[Callable[[], None]] = []

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            actions = list(self._actions)
        for action in actions:
            action()

    def is_set(self) -> bool:
        return self._stopped

    def check(self) -> None:
        if self._stopped:
            raise Stopped()

    def wait(self, seconds: float) -> None:
        """Sleep, but not longer than until the user stops the turn."""
        awake = threading.Event()
        with self.on_stop(awake.set):
            awake.wait(seconds)
        self.check()

    @contextmanager
    def on_stop(self, action: Callable[[], None]) -> Generator[None, None, None]:
        """While this block waits for something, action ends the wait. It may run in another thread, and just after the block too."""
        with self._lock:
            late = self._stopped
            if not late:
                self._actions.append(action)
        try:
            if late:
                action()
            yield
        finally:
            if not late:
                with self._lock:
                    self._actions.remove(action)
