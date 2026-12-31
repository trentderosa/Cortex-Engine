"""The Cortex pointer: shows on this Mac's screen where Mac Control is about to click or drag, just before it does.

It is a transparent window over everything that lets each click through and never takes the focus. It only draws: it never moves the mouse and decides nothing.
macOS wants windows on a program's main thread, which the server needs itself, so the window is a small process of its own (main() below). It gets one JSON line per
wish and answers with one line. It ends with its input, so also when the app itself ends or crashes. On other systems, and without the packages, nothing happens.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Callable

NAMES = {"click": "Click", "double": "Double-click", "right": "Right-click", "drag": "Drag"}
ANSWER_SECONDS = 1.2  # the first time it has to start. Without an answer the action goes on, only without the pointer
HIDE_SECONDS = 0.5


class NoCursor:
    """The same without a window, for tests and other systems."""

    def ready(self) -> None: ...

    def point(self, how: str, x: int, y: int, x2: int | None = None, y2: int | None = None, wait: Callable[[], None] = lambda: None) -> None: ...

    def hide(self) -> None: ...

    def close(self) -> None: ...


class Cursor(NoCursor):
    """command: what to start. Only tests give another one."""

    def __init__(self, command: list[str] | None = None):
        self._command = command or [sys.executable, "-I", os.path.abspath(__file__)]
        self._works = bool(command) or sys.platform == "darwin"
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._answers: queue.Queue[str] = queue.Queue()

    def ready(self) -> None:
        """Starts it, so that the first click does not have to wait."""
        with self._lock:
            if not self._works or self._process and self._process.poll() is None:
                return
            env = {key: os.environ[key] for key in ("HOME", "USER", "TMPDIR", "LANG") if key in os.environ}  # none of the app's own settings
            try:
                self._process = subprocess.Popen(self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
            except OSError:
                self._works = False
                return
            self._answers = queue.Queue()
            threading.Thread(target=self._read, args=(self._process, self._answers), daemon=True).start()

    @staticmethod
    def _read(process: subprocess.Popen, answers: queue.Queue) -> None:
        with process.stdout:
            for line in process.stdout:
                answers.put(line.strip())
        process.wait()

    def _ask(self, wish: dict, seconds: float, wait: Callable[[], None]) -> bool:
        with self._lock:
            process, answers = self._process, self._answers
            if not process or process.poll() is not None:
                return False
            while not answers.empty():  # late ones of earlier wishes
                answers.get_nowait()
            try:
                process.stdin.write(json.dumps(wish) + "\n")
                process.stdin.flush()
            except (OSError, ValueError):
                return False
        end = time.monotonic() + seconds
        while time.monotonic() < end and process.poll() is None:
            wait()
            try:
                if answers.get(timeout=0.03) == wish["do"]:
                    return True
            except queue.Empty:
                pass
        return False

    def point(self, how: str, x: int, y: int, x2: int | None = None, y2: int | None = None, wait: Callable[[], None] = lambda: None) -> None:
        """Returns when the pointer is there. wait: called again and again meanwhile, and ends it by raising."""
        self.ready()
        self._ask({"do": "point", "how": how, "x": x, "y": y, "x2": x2, "y2": y2}, ANSWER_SECONDS, wait)

    def hide(self) -> None:
        """Before a picture is made. If it does not answer, it is ended instead."""
        if self._process and not self._ask({"do": "hide"}, HIDE_SECONDS, lambda: None):
            self.close()

    def close(self) -> None:
        with self._lock:
            process, self._process = self._process, None
        if process and process.poll() is None:
            process.kill()  # its window is gone with it


# -- the process with the window -----------------------------------------------------------------------------


def path_point(place: tuple[float, float], to: tuple[float, float], part: float) -> tuple[float, float]:
    """Between two places, slowly at both ends. part: 0 to 1"""
    part = min(1.0, max(0.0, part))
    part = part * part * (3 - 2 * part)
    return place[0] + (to[0] - place[0]) * part, place[1] + (to[1] - place[1]) * part


def main() -> None:
    import objc
    from AppKit import NSApplication, NSBezierPath, NSColor, NSFont, NSFontAttributeName, NSForegroundColorAttributeName, NSScreen, NSView, NSWindow
    from Foundation import NSAttributedString, NSDate, NSDefaultRunLoopMode, NSMakeRect, NSPoint

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(2)  # never in the Dock and never in front
    app.finishLaunching()
    frame = NSScreen.screens()[0].frame()  # the main display, which is the only one Mac Control uses
    now: dict = {"at": None, "how": "click", "pulse": 0.0, "path": None}
    pink = NSColor.colorWithSRGBRed_green_blue_alpha_(1.0, 0.18, 0.55, 1.0)

    class Pointer(NSView):
        def isFlipped(self):
            return True  # places are counted from the top, like those of the mouse

        def isAccessibilityElement(self):
            return False

        def drawRect_(self, _):
            if now["at"] is None:
                return
            x, y = now["at"]
            pink.set()
            if now["path"]:
                (x1, y1), (x2, y2) = now["path"]
                line = NSBezierPath.bezierPath()
                line.moveToPoint_(NSPoint(x1, y1))
                line.lineToPoint_(NSPoint(x2, y2))
                line.setLineWidth_(3)
                line.setLineDash_count_phase_([9.0, 6.0], 2, 0)
                line.stroke()
                NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(x2 - 5, y2 - 5, 10, 10)).fill()
            for radius, seen in ((16, 1.0), (16 + 22 * now["pulse"], 1 - now["pulse"])):
                pink.colorWithAlphaComponent_(seen).set()
                ring = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(x - radius, y - radius, 2 * radius, 2 * radius))
                ring.setLineWidth_(3)
                ring.stroke()
            text = NSAttributedString.alloc().initWithString_attributes_(NAMES.get(now["how"], ""), {NSFontAttributeName: NSFont.boldSystemFontOfSize_(12), NSForegroundColorAttributeName: NSColor.whiteColor()})
            size = text.size()
            left = x + 22 if x + 40 + size.width < frame.size.width else x - 34 - size.width
            top = min(max(2.0, y + 14), frame.size.height - size.height - 8)
            pink.set()
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(left, top, size.width + 12, size.height + 4), 6, 6).fill()
            text.drawAtPoint_(NSPoint(left + 6, top + 2))

    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(frame, 0, 2, False)
    window.setOpaque_(False)
    window.setBackgroundColor_(NSColor.clearColor())
    window.setHasShadow_(False)
    window.setIgnoresMouseEvents_(True)
    window.setLevel_(25)  # over ordinary windows and the menu bar
    window.setSharingType_(0)  # not in pictures. Newer versions of macOS don't keep to it, so it is also hidden before each one
    window.setCollectionBehavior_(1 | 16 | 64 | 256)  # on every space, stays put, not in the window list, also over full screen
    view = Pointer.alloc().initWithFrame_(NSMakeRect(0, 0, frame.size.width, frame.size.height))
    window.setContentView_(view)

    wishes: queue.Queue = queue.Queue()

    def read() -> None:
        for line in sys.stdin:
            wishes.put(line)
        os._exit(0)  # the app has ended or doesn't need it any more

    def tick(seconds: float) -> None:
        with objc.autorelease_pool():
            # Waiting for events, which never come, also lets macOS show and hide the window.
            app.nextEventMatchingMask_untilDate_inMode_dequeue_(2**64 - 1, NSDate.dateWithTimeIntervalSinceNow_(seconds), NSDefaultRunLoopMode, True)

    def move(start: tuple[float, float], to: tuple[float, float], seconds: float, pulse: bool = False) -> None:
        began = time.monotonic()
        while wishes.empty():
            part = (time.monotonic() - began) / seconds
            now["at"], now["pulse"] = path_point(start, to, part), min(1.0, max(0.0, part)) if pulse else 0.0
            view.setNeedsDisplay_(True)
            tick(1 / 60)
            if part >= 1:
                return
        now["at"], now["pulse"] = to, 0.0

    def tell(what: str) -> None:
        print(what, flush=True)

    threading.Thread(target=read, daemon=True).start()
    last = (frame.size.width / 2, frame.size.height / 2)
    while True:
        try:
            wish = json.loads(wishes.get_nowait())
        except queue.Empty:
            tick(0.03)
            continue
        if wish["do"] == "hide":
            now["at"] = now["path"] = None
            window.orderOut_(None)
            tick(0.08)  # until the screen has been drawn without it
            tell("hide")
            continue
        place = (float(wish["x"]), float(wish["y"]))
        end = (float(wish["x2"]), float(wish["y2"])) if wish.get("x2") is not None else None
        now.update(how=wish["how"], path=(place, end) if end else None, at=last)
        window.orderFrontRegardless()
        move(last, place, 0.35)
        last = end or place
        tell("point")
        move(place, end or place, 0.6, pulse=True)
        move(last, last, 0.35)
        if wishes.empty():
            now["at"] = now["path"] = None
            window.orderOut_(None)


if __name__ == "__main__":
    main()
