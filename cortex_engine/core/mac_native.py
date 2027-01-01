"""What Mac Control needs from macOS: a picture of the main display, what lies at a place, the mouse and the keyboard. It decides nothing: that is mac_control.py.

The packages (requirements-local.txt) are only imported when Mac Control is used on a Mac. Places are in points, as macOS and the mouse count them. A Retina
display has more pixels than points, so a picture is made as large as the display has points. Then a place on the picture is a place for the mouse.
"""
from __future__ import annotations

import ctypes
import os
import plistlib
import subprocess
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from xml.parsers.expat import ExpatError

SETUP = "~/.venvs/cortex-engine/bin/python scripts/setup_mac_control.py"
SCREEN_PANE, HANDS_PANE = ("System Settings > Privacy & Security > " + name for name in ("Screen & System Audio Recording", "Accessibility"))
API_DISABLED = -25211  # kAXErrorAPIDisabled
SHOTS = "/usr/sbin/screencapture"
OPEN = "/usr/bin/open"
BROWSER = "Google Chrome"
APP_FOLDERS = ("/Applications", "/Applications/Utilities", "/System/Applications", "/System/Applications/Utilities", str(Path.home() / "Applications"))

PLAYERS = {"Spotify": "com.spotify.client", "Music": "com.apple.Music"}  # the players that can be told what to do through their menus
PLAYER_ITEMS = {"next": ("Next", "Next Track", "Next Song"), "previous": ("Previous", "Previous Track", "Previous Song")}

_LETTERS = "a0 s1 d2 f3 h4 g5 z6 x7 c8 v9 b11 q12 w13 e14 r15 y16 t17 o31 u32 i34 p35 l37 j38 k40 n45 m46"
_SIGNS = {"1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "[": 33, "'": 39, ";": 41, "\\": 42, ",": 43, "/": 44, ".": 47, "`": 50}
CODES = {  # name: its key on the keyboard
    **{part[0]: int(part[1:]) for part in _LETTERS.split()}, **_SIGNS,
    "Enter": 36, "Tab": 48, "Space": 49, "Backspace": 51, "Escape": 53, "Delete": 117, "Home": 115, "End": 119, "PageUp": 116, "PageDown": 121, "Left": 123, "Right": 124, "Down": 125, "Up": 126,
    "F1": 122, "F2": 120, "F3": 99, "F4": 118, "F5": 96, "F6": 97, "F7": 98, "F8": 100, "F9": 101, "F10": 109, "F11": 103, "F12": 111,
}  # fmt: skip
FLAGS = {"Cmd": 1 << 20, "Ctrl": 1 << 18, "Option": 1 << 19, "Shift": 1 << 17}


class MacError(Exception):
    """The message is for the user."""


@dataclass(frozen=True)
class App:
    pid: int
    name: str
    bundle: str


@dataclass(frozen=True)
class Window:
    app: App
    title: str
    box: tuple[float, float, float, float]  # left, top, right, bottom
    layer: int

    def holds(self, x: float, y: float) -> bool:
        return self.box[0] <= x < self.box[2] and self.box[1] <= y < self.box[3]


@dataclass(frozen=True)
class Element:
    """What accessibility says about a place or about what has the focus."""

    app: App | None = None
    labels: tuple[str, ...] = field(default=())
    secure: bool = False  # a field for a password
    role: str = ""  # of the button, link or menu item there
    window: str = ""  # the title of its window
    unread: bool = False  # only for the focus: macOS did not tell what it is
    default: str = ""  # only for the focus: the button of its window that Enter presses


@dataclass(frozen=True)
class Item:
    """Something in the window in front that can be used, as accessibility describes it."""

    role: str
    label: str
    box: tuple[float, float, float, float]  # left, top, right, bottom. What of it can be seen
    ref: object = field(default=None, compare=False, repr=False)

    @property
    def center(self) -> tuple[int, int]:
        return round((self.box[0] + self.box[2]) / 2), round((self.box[1] + self.box[3]) / 2)


ROLES = {  # what can be used, and what the model reads for it
    "AXButton": "button", "AXLink": "link", "AXTextField": "text field", "AXTextArea": "text field", "AXSearchField": "search field", "AXComboBox": "text field", "AXPopUpButton": "menu button", "AXMenuButton": "menu button",
    "AXMenuItem": "menu item", "AXMenuBarItem": "menu", "AXCheckBox": "checkbox", "AXRadioButton": "option", "AXTab": "tab", "AXSlider": "slider", "AXDisclosureTriangle": "arrow to open", "AXRow": "row", "AXCell": "cell", "AXIncrementor": "stepper",
}  # fmt: skip
_LAST = ("row", "cell", "menu")  # these are often many, so the others go first
_READ = ("AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXPlaceholderValue", "AXPosition", "AXSize", "AXSelected", "AXVisibleRows", "AXChildren")
_TYPED = ("AXTextField", "AXTextArea", "AXSearchField", "AXComboBox")
MAX_NODES = 4000


class MacNative:
    def __init__(self) -> None:
        self._apps: dict[int, App] = {}

    # -- may it work here ----------------------------------------------------------------------
    def problem(self, ask: bool = False) -> str | None:
        """Why Mac Control can't work now, in plain words, or None.

        ask: let macOS show its own question for what is missing. Only for the setup script: those dialogs and System Settings come to the front, over what the user is doing.
        """
        if sys.platform != "darwin":
            return "Mac Control only works when Cortex Engine runs on a Mac."
        try:
            import ApplicationServices as ax
            import Quartz as q
            from AppKit import NSRunningApplication  # noqa: F401
        except ImportError:
            return f"Mac Control is not set up yet. In Terminal, in the folder of Cortex Engine, run: {SETUP}"
        missing = []
        if not q.CGPreflightScreenCaptureAccess() and not (ask and q.CGRequestScreenCaptureAccess()):
            missing.append(f"Screen Recording ({SCREEN_PANE})")
        trusted = ax.AXIsProcessTrusted() or (ask and ax.AXIsProcessTrustedWithOptions({ax.kAXTrustedCheckOptionPrompt: True}))
        may_act = q.CGPreflightPostEventAccess() or (ask and q.CGRequestPostEventAccess())
        if not trusted or not self._answers():
            missing.append(f"Accessibility ({HANDS_PANE})")
        if not missing and not may_act:  # then each click and key would be thrown away without an error
            return (
                f"macOS shows Accessibility as allowed, but throws away every click and key from here. Its entry is probably out of date: open {HANDS_PANE}, select the app that you start Cortex Engine from, for example Terminal, "
                "remove it with the minus button and add it again with the plus button. Then quit that app, start Cortex Engine again, and switch Mac Control on."
            )
        if not missing:
            return None
        return (
            f"macOS has not allowed this yet: {' and '.join(missing)}. Switch it on there for the app that you start Cortex Engine from, for example Terminal, "
            f"then quit that app, start Cortex Engine again, and switch Mac Control on. If it is not in the list there, run this once in Terminal, and macOS asks for it: {SETUP}"
        )

    def _answers(self) -> bool:
        """Whether accessibility really works. macOS can say that this process is trusted and still refuse everything, until the permission is given again or the app is restarted."""
        import ApplicationServices as ax

        pids = list(dict.fromkeys(window.app.pid for window in self.windows() if window.layer == 0))[:30]
        for pid in pids:
            app = ax.AXUIElementCreateApplication(pid)
            ax.AXUIElementSetMessagingTimeout(app, 0.5)
            if ax.AXUIElementCopyAttributeValue(app, "AXRole", None)[0] != API_DISABLED:
                return True
        return not pids

    # -- looking -------------------------------------------------------------------------------
    def size(self) -> tuple[int, int]:
        """The main display, in points."""
        import Quartz as q

        box = q.CGDisplayBounds(q.CGMainDisplayID())
        return int(box.size.width), int(box.size.height)

    def picture(self) -> bytes:
        """The main display as red, green, blue, unused: one of each for every point. The file is gone before anything looks at it."""
        with tempfile.TemporaryDirectory(prefix="cortex-") as folder:  # only this user can open it
            file = Path(folder) / "screen.png"
            try:
                done = subprocess.run([SHOTS, "-x", "-D", "1", "-t", "png", str(file)], capture_output=True, timeout=15)
                data = file.read_bytes() if done.returncode == 0 and file.exists() else b""
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise MacError("The screen could not be read.") from exc
            finally:
                file.unlink(missing_ok=True)
        if not data:
            raise MacError("The screen could not be read.")
        return self._in_points(data)

    def _in_points(self, png: bytes) -> bytes:
        import Quartz as q

        width, height = self.size()
        source = q.CGImageSourceCreateWithData(png, None)
        image = q.CGImageSourceCreateImageAtIndex(source, 0, None) if source else None
        if image is None:
            raise MacError("The screen could not be read.")
        pixels = bytearray(4 * width * height)
        canvas = q.CGBitmapContextCreate(pixels, width, height, 8, 4 * width, q.CGColorSpaceCreateDeviceRGB(), q.kCGImageAlphaNoneSkipLast)
        if canvas is None:
            raise MacError("The screen could not be read.")
        q.CGContextSetInterpolationQuality(canvas, q.kCGInterpolationHigh)
        q.CGContextDrawImage(canvas, q.CGRectMake(0, 0, width, height), image)
        q.CGContextFlush(canvas)
        return bytes(pixels)

    def smaller(self, pixels: bytes, size: tuple[int, int], to: tuple[int, int]) -> bytes:
        """The same picture with fewer pixels, smoothly, so that small text can still be read."""
        import Quartz as q

        space = q.CGColorSpaceCreateDeviceRGB()
        source = q.CGBitmapContextCreate(bytearray(pixels), *size, 8, 4 * size[0], space, q.kCGImageAlphaNoneSkipLast)
        made = bytearray(4 * to[0] * to[1])
        canvas = q.CGBitmapContextCreate(made, *to, 8, 4 * to[0], space, q.kCGImageAlphaNoneSkipLast)
        image = q.CGBitmapContextCreateImage(source) if source else None
        if canvas is None or image is None:
            raise MacError("The screen could not be read.")
        q.CGContextSetInterpolationQuality(canvas, q.kCGInterpolationHigh)
        q.CGContextDrawImage(canvas, q.CGRectMake(0, 0, *to), image)
        q.CGContextFlush(canvas)
        return bytes(made)

    def secure_input(self) -> bool:
        """Whether some app protects what is typed now, which password fields do."""
        return bool(ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon").IsSecureEventInputEnabled())

    def windows(self) -> list[Window]:
        """What is on the screen, from front to back."""
        import Quartz as q

        found = q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements, q.kCGNullWindowID) or []
        made = []
        for one in found:
            box = one.get("kCGWindowBounds") or {}
            left, top, wide, high = (float(box.get(key, 0)) for key in ("X", "Y", "Width", "Height"))
            if float(one.get("kCGWindowAlpha", 1)) > 0:
                pid = int(one.get("kCGWindowOwnerPID", 0))
                made.append(Window(self._app(pid, str(one.get("kCGWindowOwnerName") or "")), str(one.get("kCGWindowName") or ""), (left, top, left + wide, top + high), int(one.get("kCGWindowLayer", 0))))
        return made

    def _app(self, pid: int, name: str = "") -> App:
        from AppKit import NSRunningApplication

        known = self._apps.get(pid)
        if known is None or (name and known.name != name and not known.bundle):
            running = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            known = App(pid, str((running and running.localizedName()) or name), str((running and running.bundleIdentifier()) or ""))
            if len(self._apps) > 500:
                self._apps.clear()
            self._apps[pid] = known
        return known

    def _ask(self, element: object, name: str) -> object:
        import ApplicationServices as ax

        error, value = ax.AXUIElementCopyAttributeValue(element, name, None)
        return None if error else value

    def _everything(self) -> object:
        import ApplicationServices as ax

        whole = ax.AXUIElementCreateSystemWide()
        ax.AXUIElementSetMessagingTimeout(whole, 1.0)
        return whole

    def _describe(self, element: object) -> Element:
        import ApplicationServices as ax

        error, pid = ax.AXUIElementGetPid(element, None)
        app = None if error or not pid else self._app(int(pid))
        labels, secure, now, kind = [], False, element, ""
        for step in range(4):  # what is hit can be the text inside a button
            if now is None:
                break
            role = str(self._ask(now, "AXRole") or "")
            if step and role not in ("AXButton", "AXLink", "AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXCheckBox", "AXRadioButton", "AXCell", "AXGroup"):
                break
            kind = kind or (role if role in ("AXButton", "AXLink", "AXMenuItem", "AXMenuButton", "AXPopUpButton") else "")
            secure = secure or str(self._ask(now, "AXSubrole") or "") == "AXSecureTextField"
            for name in ("AXTitle", "AXDescription", *(("AXValue",) if role == "AXStaticText" and not self._in_field(now) else ())):
                value = self._ask(now, name)
                if isinstance(value, str) and value.strip():
                    labels.append(" ".join(value.split())[:120])
            now = self._ask(now, "AXParent")
        window = self._ask(element, "AXWindow")
        return Element(app, tuple(dict.fromkeys(labels)), secure, kind, self._title(window))

    def _in_field(self, element: object) -> bool:
        """Whether this text is in a field, so that the user has typed it."""
        for _ in range(8):
            if element is None:
                return False
            if str(self._ask(element, "AXRole") or "") in _TYPED:
                return True
            element = self._ask(element, "AXParent")
        return False

    def _title(self, element: object, *names: str) -> str:
        for name in names or ("AXTitle",):
            value = self._ask(element, name) if element is not None else None
            if isinstance(value, str) and value.strip():
                return " ".join(value.split())[:200]
        return ""

    def _default_button(self, app: App | None) -> str:
        import ApplicationServices as ax

        window = self._ask(ax.AXUIElementCreateApplication(app.pid), "AXFocusedWindow") if app else None
        button = self._ask(window, "AXDefaultButton") if window is not None else None
        return self._title(button, "AXTitle", "AXDescription") if button is not None else ""

    def at(self, x: float, y: float) -> Element:
        import ApplicationServices as ax

        error, element = ax.AXUIElementCopyElementAtPosition(self._everything(), float(x), float(y), None)
        return Element() if error or element is None else self._describe(element)

    def focus(self) -> Element:
        """What gets the keys. Its app is known even if the app doesn't say which field it is."""
        import ApplicationServices as ax

        whole = self._everything()
        element = self._ask(whole, "AXFocusedUIElement")
        if element is not None:
            found = self._describe(element)
            # An app that is busy or refuses can name what has the focus and then tell nothing about it.
            return replace(found, unread=not self._ask(element, "AXRole"), default=self._default_button(found.app))
        app = self._ask(whole, "AXFocusedApplication")
        if app is None:
            front = next((window.app for window in self.windows() if window.layer == 0), None)
            return Element(front, unread=True)
        error, pid = ax.AXUIElementGetPid(app, None)
        if error:
            return Element(unread=True)
        known = self._app(int(pid))
        return Element(known, unread=True, window=self._title(self._ask(app, "AXFocusedWindow")), default=self._default_button(known))

    def items(self, pid: int, most: int = 80, seconds: float = 0.8) -> list[Item]:
        """What can be used in the window of this app that has the focus, and in its menus. Empty if the app doesn't tell, which games and drawings don't.

        What the user has typed is never read, and fields for passwords are left out.
        """
        import ApplicationServices as ax

        end = time.monotonic() + seconds
        app = ax.AXUIElementCreateApplication(pid)
        ax.AXUIElementSetMessagingTimeout(app, 0.25)
        width, height = self.size()
        window = next((one for name in ("AXFocusedWindow", "AXMainWindow") if (one := self._ask(app, name)) is not None), None) or next(iter(self._list(self._ask(app, "AXWindows"))), None)
        found: list[dict] = []
        waiting = deque((root, (0.0, 0.0, float(width), float(height)), None) for root in (window, self._ask(app, "AXMenuBar")) if root is not None)
        for _ in range(MAX_NODES):
            if not waiting or time.monotonic() > end:
                break
            element, clip, owner = waiting.popleft()
            error, values = ax.AXUIElementCopyMultipleAttributeValues(element, _READ, 0, None)
            if error or values is None:
                continue
            role, subrole, title, description, hint, place, size, selected, rows, children = values
            role, kind = str(role), ROLES.get(str(subrole)) or ROLES.get(str(role), "")
            if str(subrole) == "AXSecureTextField":
                continue
            box = self._box(place, size)
            if box:
                box = max(box[0], clip[0]), max(box[1], clip[1]), min(box[2], clip[2]), min(box[3], clip[3])
                if (box[2] - box[0] < 4 or box[3] - box[1] < 4) and role not in ("AXApplication", "AXMenuBar", "AXMenuBarItem"):
                    if role in ("AXMenu", "AXScrollArea", "AXRow", "AXCell") or kind:
                        continue  # not to be seen, with all that is in it
                    box = None
            label = next((" ".join(text.split())[:120] for text in (title, description, hint) if isinstance(text, str) and text.strip()), "")
            if not kind and owner is not None and not owner["label"]:  # the text inside a button or a row is its name
                text = self._ask(element, "AXValue") if role == "AXStaticText" else label
                owner["label"] = " ".join(text.split())[:120] if isinstance(text, str) else ""
            if kind and box:
                owner = {"role": kind, "label": label, "box": box, "ref": element}
                found.append(owner)
            if role == "AXMenuBarItem" and selected is not True:
                continue  # its menu is closed
            if role in _TYPED or kind in ("text field", "search field") or role == "AXStaticText":
                continue  # what is in a field is what the user has typed
            inside = rows if self._list(rows) else children
            keep = box if box and role in ("AXScrollArea", "AXMenu", "AXRow", "AXCell") else clip  # not a window: in full screen its toolbar lies outside of it
            waiting.extend((child, keep, owner) for child in self._list(inside))
        found.sort(key=lambda one: one["role"] in _LAST)
        chosen: list[dict] = []
        for one in found:
            if not any(all(abs(a - b) <= 3 for a, b in zip(one["box"], other["box"])) for other in chosen):  # a link that is all of a cell
                chosen.append(one)
            if len(chosen) == most:
                break
        return [Item(**one) for one in sorted(chosen, key=lambda one: (round(one["box"][1] / 12), one["box"][0]))]

    @staticmethod
    def _list(value: object) -> list:
        if value is None or isinstance(value, (str, int, float)):
            return []
        try:
            return list(value)
        except TypeError:
            return []  # accessibility gives an error value for what an element does not have

    @staticmethod
    def _box(place: object, size: object) -> tuple[float, float, float, float] | None:
        import ApplicationServices as ax

        try:
            (ok, at), (fine, wide) = ax.AXValueGetValue(place, ax.kAXValueCGPointType, None), ax.AXValueGetValue(size, ax.kAXValueCGSizeType, None)
        except (TypeError, ValueError):
            return None
        return (float(at.x), float(at.y), float(at.x + wide.width), float(at.y + wide.height)) if ok and fine else None

    def still_there(self, item: Item) -> bool:
        """Whether what the picture showed is still at its place, with the same name."""
        import ApplicationServices as ax

        error, values = ax.AXUIElementCopyMultipleAttributeValues(item.ref, ("AXPosition", "AXSize", "AXTitle", "AXDescription", "AXPlaceholderValue"), 0, None)
        box = None if error or values is None else self._box(values[0], values[1])
        if not box:
            return False
        x, y = item.center
        names = [" ".join(text.split())[:120] for text in values[2:] if isinstance(text, str) and text.strip()]
        # The box of the item is only what could be seen, so it lies within the whole one.
        inside = box[0] - 3 <= item.box[0] and box[1] - 3 <= item.box[1] and item.box[2] <= box[2] + 3 and item.box[3] <= box[3] + 3
        if not (inside and box[0] <= x < box[2] and box[1] <= y < box[3]):
            return False
        return item.label == names[0] if names else not item.label or item.label in self._texts(item.ref)

    def _texts(self, element: object, most: int = 80) -> set[str]:
        """The texts inside a button or a row without a name of its own. A list can show something else in the same row by now."""
        import ApplicationServices as ax

        found, waiting, end = set(), deque([element]), time.monotonic() + 0.4
        for _ in range(most):
            if not waiting or time.monotonic() > end:
                break
            one = waiting.popleft()
            error, values = ax.AXUIElementCopyMultipleAttributeValues(one, ("AXRole", "AXTitle", "AXDescription", "AXPlaceholderValue", "AXChildren"), 0, None)
            if error or values is None or values[0] in _TYPED:  # what the user has typed is never read
                continue
            texts = [self._ask(one, "AXValue")] if values[0] == "AXStaticText" else values[1:4]
            found.update(" ".join(text.split())[:120] for text in texts if isinstance(text, str) and text.strip())
            waiting.extend(self._list(values[4]))
        return found

    def bring_to_front(self, pid: int) -> None:
        import ApplicationServices as ax

        ax.AXUIElementSetAttributeValue(ax.AXUIElementCreateApplication(pid), "AXFrontmost", True)

    # -- opening apps and websites -------------------------------------------------------------
    def find_app(self, name: str) -> tuple[App, str] | None:
        """(the app with its real identifier, its folder) for a name. One in the usual folders goes before one of the same name elsewhere. pid is 0: it may not run yet."""
        from AppKit import NSWorkspace

        wanted = name.removesuffix(".app").casefold() + ".app"
        path = None
        for folder in APP_FOLDERS:
            try:
                path = path or next((one for one in Path(folder).iterdir() if one.name.casefold() == wanted), None)
            except OSError:
                pass  # not every Mac has each of them
        path = path or NSWorkspace.sharedWorkspace().fullPathForApplication_(name)
        if not path:
            return None
        path = Path(str(path)).resolve()
        if path.suffix.lower() != ".app" or not path.is_dir():
            return None
        try:
            bundle = str(plistlib.loads((path / "Contents" / "Info.plist").read_bytes()).get("CFBundleIdentifier") or "")
        except (OSError, ValueError, AttributeError, ExpatError, plistlib.InvalidFileException):
            bundle = ""  # then the user is asked first
        return App(0, path.stem, bundle), str(path)

    def open_app(self, path: str) -> None:
        """path: from find_app, never from the model."""
        self._open(path)

    def open_url(self, url: str) -> None:
        self._open(BROWSER, url)

    def _open(self, app: str, *what: str) -> None:
        try:
            done = subprocess.run([OPEN, "-a", app, *what], capture_output=True, timeout=15, env=self._env(), stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MacError("macOS did not open it.") from exc
        if done.returncode:
            raise MacError(f"macOS could not open it. Is {BROWSER} installed?" if what else "macOS could not open this app.")

    @staticmethod
    def _env() -> dict[str, str]:
        """What is opened gets the environment of the command, so it only gets what every app has, and none of the app's own settings."""
        return {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "PATH", "TMPDIR", "LANG", "SHELL") if key in os.environ}

    # -- music ---------------------------------------------------------------------------------
    # Through the player's own menu, which works while it is behind other windows, and needs no permission beside Accessibility. AppleScript would make
    # macOS ask for each player whether it may be controlled, and wait for the answer.
    def _player_menu(self, name: str) -> dict[str, object]:
        """The items of the menu with Play or Pause, by their names. Empty if the player is not open, or has other names for them."""
        import ApplicationServices as ax
        from AppKit import NSRunningApplication

        for running in NSRunningApplication.runningApplicationsWithBundleIdentifier_(PLAYERS[name]):
            app = ax.AXUIElementCreateApplication(running.processIdentifier())
            ax.AXUIElementSetMessagingTimeout(app, 0.5)
            for top in self._list(self._ask(self._ask(app, "AXMenuBar"), "AXChildren")):
                for menu in self._list(self._ask(top, "AXChildren")):
                    items = {str(self._ask(item, "AXTitle") or ""): item for item in self._list(self._ask(menu, "AXChildren"))}
                    if "Play" in items or "Pause" in items:
                        return items
        return {}

    def players(self) -> list[str]:
        """Those of PLAYERS that are open and can be told what to do."""
        return [name for name in PLAYERS if self._player_menu(name)]

    def player_state(self, name: str) -> str:
        """playing, paused, or "" if it can't be told."""
        items = self._player_menu(name)
        return "playing" if "Pause" in items else "paused" if "Play" in items else ""

    def press_player(self, name: str, action: str) -> None:
        """action: play, pause, next or previous. An item that the menu does not have now, such as Pause while nothing plays, is never replaced by another one."""
        import ApplicationServices as ax

        items = self._player_menu(name)
        item = next((items[title] for title in PLAYER_ITEMS.get(action, (action.capitalize(),)) if title in items), None)
        if item is None or self._ask(item, "AXEnabled") is False or ax.AXUIElementPerformAction(item, "AXPress"):
            raise MacError(f"{name} can't do that now.")

    # -- doing ---------------------------------------------------------------------------------
    def mouse_place(self) -> tuple[float, float]:
        import Quartz as q

        place = q.CGEventGetLocation(q.CGEventCreate(None))
        return float(place.x), float(place.y)

    def mouse(self, what: str, x: float, y: float, count: int = 1, button: str = "left") -> None:
        """what: move, down, drag or up"""
        import Quartz as q

        kinds = {("move", "left"): q.kCGEventMouseMoved, ("down", "left"): q.kCGEventLeftMouseDown, ("drag", "left"): q.kCGEventLeftMouseDragged, ("up", "left"): q.kCGEventLeftMouseUp,
                 ("move", "right"): q.kCGEventMouseMoved, ("down", "right"): q.kCGEventRightMouseDown, ("up", "right"): q.kCGEventRightMouseUp}  # fmt: skip
        event = q.CGEventCreateMouseEvent(None, kinds[what, button], (float(x), float(y)), q.kCGMouseButtonRight if button == "right" else q.kCGMouseButtonLeft)
        q.CGEventSetFlags(event, 0)  # not with a key that the user happens to hold down
        if what != "move":
            q.CGEventSetIntegerValueField(event, q.kCGMouseEventClickState, count)
        q.CGEventPost(q.kCGHIDEventTap, event)

    def wheel(self, lines: int) -> None:
        import Quartz as q

        event = q.CGEventCreateScrollWheelEvent(None, q.kCGScrollEventUnitLine, 1, lines)
        q.CGEventSetFlags(event, 0)
        q.CGEventPost(q.kCGHIDEventTap, event)

    def key(self, name: str, held: tuple[str, ...], down: bool) -> None:
        import Quartz as q

        event = q.CGEventCreateKeyboardEvent(None, CODES[name], down)
        q.CGEventSetFlags(event, sum(FLAGS[one] for one in held))
        q.CGEventPost(q.kCGHIDEventTap, event)

    def text(self, part: str) -> None:
        """A few characters, whatever the keyboard's layout is."""
        import Quartz as q

        for down in (True, False):
            event = q.CGEventCreateKeyboardEvent(None, 0, down)
            q.CGEventSetFlags(event, 0)
            q.CGEventKeyboardSetUnicodeString(event, len(part.encode("utf-16-le")) // 2, part)
            q.CGEventPost(q.kCGHIDEventTap, event)
