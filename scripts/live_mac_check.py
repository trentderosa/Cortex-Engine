"""A safe look at Mac Control on the real Mac. It never moves the mouse, presses a key, or saves or prints what is on the screen.

Usage: ~/.venvs/cortex-engine/bin/python scripts/live_mac_check.py
"""
import base64
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gpt_project.core.mac_control import MacControl, MacTurn, never, no_picture, png, risks, target  # noqa: E402
from gpt_project.core.mac_native import API_DISABLED, MacNative  # noqa: E402

failed = []


def check(name: str, ok: object, more: object = "") -> None:
    print("ok  " if ok else "FAIL", name, more)
    if not ok:
        failed.append(name)


class LooksOnly(MacNative):
    def _no(self, *args, **kwargs):
        raise AssertionError("this check never uses the mouse or the keyboard")

    mouse = wheel = key = text = bring_to_front = _no


native = LooksOnly()
problem = native.problem()
print("Permission:", problem or "Screen Recording and Accessibility are allowed.")
width, height = native.size()
check("the size of the main display in points", width > 300 and height > 300, f"{width} x {height}")
x, y = native.mouse_place()
check("the place of the mouse", True, "in the corner" if x <= 5 and y <= 5 else "not in the corner")
check("secure input can be asked", native.secure_input() in (True, False), native.secure_input())
check("windows are listed", native.windows())

# A made-up picture with twice as many pixels as points, as a Retina display makes it: a mark must come out at its place in points.
scale, mark = 2, (width // 3, height // 2)
pixels = bytearray(b"\xff\xff\xff\x00" * (scale * width * scale * height))
for row in range(scale * mark[1] - 10, scale * mark[1] + 10):
    at = 4 * (row * scale * width + scale * mark[0] - 10)
    pixels[at : at + 80] = b"\x00\x00\xff\x00" * 20
small = native._in_points(base64.b64decode(png(bytes(pixels), scale * width, (0, 0, scale * width, scale * height))))
blue = [(i % width, i // width) for i in range(width * height) if small[4 * i] < 100 and small[4 * i + 2] > 150]
middle = tuple(round(sum(place[k] for place in blue) / max(1, len(blue))) for k in (0, 1))
check("a Retina picture has the display's points", len(small) == 4 * width * height and max(abs(middle[0] - mark[0]), abs(middle[1] - mark[1])) <= 1, f"{middle} for {mark}")

control = MacControl(native)
control._start, control._on_for = "check", 1  # without the watch and without asking for a permission
if x <= 5 and y <= 5:
    print("The mouse is in the corner, so mac_frontmost_app was left out.")
else:
    text, name = MacTurn(control).mac_frontmost_app()
    check("mac_frontmost_app", name != "unknown" and "UNTRUSTED" in text, name)
if not problem:
    import ApplicationServices as ax

    apps = {window.app.pid: window.app for window in native.windows() if window.layer == 0}
    refuse = [app.name for pid, app in apps.items() if ax.AXUIElementCopyAttributeValue(ax.AXUIElementCreateApplication(pid), "AXRole", None)[0] == API_DISABLED]
    check("accessibility works for an app that is open", len(refuse) < len(apps), f"{len(apps) - len(refuse)} of {len(apps)}")
    if refuse:
        print("NOTE these refuse it, so clicks, Enter and Space in them need a card:", ", ".join(refuse), "| Try again after a restart of them and of the app that runs this.")
    if native.at(x, y).app is None:
        print("NOTE macOS does not tell what lies under the mouse now, so a click there would ask first.")
    began = time.monotonic()
    found = target(native, {"how": "click", "x": round(x), "y": round(y)})
    check("a look before each action is quick", time.monotonic() - began < 0.5, f"{time.monotonic() - began:.2f} s")
    own = never({"how": "key", "key": "Enter"}, target(native, {"how": "key", "key": "Enter"})) is not None
    print("     in front is Cortex Engine's own window:", own, "| a click under the mouse would", "ask first" if risks({"how": "click", "x": 0, "y": 0}, found) else "happen at once")
    if why := no_picture(native):
        print("No picture now:", why)
    else:
        before = set(Path(tempfile.gettempdir()).glob("cortex-*"))
        check("a picture has the display's points", len(native.picture()) == 4 * width * height)
        check("the picture's file is gone", set(Path(tempfile.gettempdir()).glob("cortex-*")) <= before)
print("\nPassed." if not failed else f"\nFailed: {failed}")
sys.exit(bool(failed))
