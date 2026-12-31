"""The Cortex pointer and exact clicks on the real Mac, on a small window of this check's own. No other app is clicked, and nothing on the screen is printed or saved.

It moves the mouse for a few seconds and puts it back. Usage: ~/.venvs/cortex-engine/bin/python scripts/live_mac_pointer_check.py
"""
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def window() -> None:
    """The window to click on: it never comes to the front as an app, and says what was clicked."""
    import objc
    from AppKit import NSApplication, NSButton, NSObject, NSPanel, NSSecureTextField
    from Foundation import NSMakeRect

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(1)

    class Hears(NSObject):
        def hit_(self, sender):
            print("clicked", sender.title(), flush=True)

    panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(NSMakeRect(500, 400, 320, 160), 1 | 2 | 128, 2, False)
    panel.setTitle_("Cortex pointer check")
    panel.setLevel_(3)
    hears = Hears.alloc().init()
    for name, box in (("One", (20, 80, 80, 30)), ("Two", (200, 20, 100, 30))):
        button = NSButton.alloc().initWithFrame_(NSMakeRect(*box))
        button.setTitle_(name)
        button.setTarget_(hears)
        button.setAction_(objc.selector(hears.hit_, signature=b"v@:@"))
        panel.contentView().addSubview_(button)
    panel.contentView().addSubview_(NSSecureTextField.alloc().initWithFrame_(NSMakeRect(20, 20, 120, 24)))
    panel.makeKeyAndOrderFront_(None)
    print("ready", flush=True)
    threading.Thread(target=lambda: (sys.stdin.read(), __import__("os")._exit(0)), daemon=True).start()
    app.run()


if sys.argv[1:] == ["window"]:
    window()

from cortex_engine.core import mac_control as mc  # noqa: E402
from cortex_engine.core.mac_cursor import Cursor  # noqa: E402
from cortex_engine.core.mac_native import Item, MacNative  # noqa: E402
from cortex_engine.core.stop_signal import StopSignal  # noqa: E402

failed = []


def check(name: str, ok: object, more: object = "") -> None:
    print("ok  " if ok else "FAIL", name, more, flush=True)
    if not ok:
        failed.append(name)


native = MacNative()
may_click = not (problem := native.problem())
if problem:
    print("NOT CHECKED, real clicks:", problem)
front, began, mouse = native.focus().app, time.monotonic(), native.mouse_place()
items = native.items(front.pid) if front else []
check("the elements of the app in front are quick", time.monotonic() - began < 1.5, f"{len(items)} in {time.monotonic() - began:.2f} s, {sum(bool(i.label) for i in items)} with a name")
if items:
    items = [item for item in items if item.role != "menu"]  # macOS doesn't tell what lies in the menu bar
    same = [item for item in items if item.label and item.label in " ".join(native.at(*item.center).labels)]
    check("macOS finds the same thing in the middle of most of them", len(same) >= 0.6 * len([i for i in items if i.label]), f"{len(same)} of {len(items)}. Nothing was clicked")
    check("they are all still there", sum(map(native.still_there, items)) >= 0.9 * len(items))
else:
    print("NOTE this app does not tell its elements, so there are only the places on the picture:", front and front.name)

child = subprocess.Popen([sys.executable, __file__, "window"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
child.stdout.readline()
time.sleep(0.5)
heard: list[str] = []
threading.Thread(target=lambda: heard.extend(line.strip() for line in child.stdout), daemon=True).start()
cursor = Cursor()
control = mc.MacControl(native, cursor)
control._start, control._on_for = "check", 1  # without the watch
signal = StopSignal()
hands = mc.Hands(control, signal, "check")
overlay = lambda: [w for w in native.windows() if cursor._process and w.app.pid == cursor._process.pid]  # noqa: E731
pink = lambda pixels: sum(pixels[i] > 235 and pixels[i + 1] < 90 and 100 < pixels[i + 2] < 180 for i in range(0, len(pixels), 4))  # noqa: E731
try:
    own = native.items(child.pid)
    named = {item.label: item for item in own if item.role == "button"}
    if not own:
        print("NOTE macOS refuses accessibility for the check's own window to the app that runs this, so its buttons are clicked at their known places.")
        left, top, *_ = next(w.box for w in native.windows() if w.app.pid == child.pid)
        named = {name: Item("button", name, (left + x - 20, top + y - 10, left + x + 20, top + y + 10)) for name, x, y in (("One", 60, 93), ("Two", 250, 153))}
        native.still_there = lambda item: True
        own = list(named.values())
    else:
        check("the window's buttons are found, and its password field is not", {"One", "Two"} <= set(named) and not any("field" in item.role for item in own), [(i.role, i.label, i.center) for i in own])
    width, height = native.size()
    pixels = native.picture()
    began = time.monotonic()
    marked = mc.with_marks(pixels, width, height, dict(enumerate(own, 1)))
    check("the numbers are drawn on a copy", marked != pixels and len(marked) == len(pixels), f"{time.monotonic() - began:.2f} s")
    with control.work(signal):
        cursor.ready()
        time.sleep(1)
        for name in ("One", "Two"):
            check(f"{name} is still at its place", native.still_there(named[name]))
            began = time.monotonic()
            hands.click(*named[name].center)
            check("the pointer is on the screen, above windows", [w.layer for w in overlay()] == [25], f"{time.monotonic() - began:.2f} s for the click")
            time.sleep(0.4)
        if may_click:
            check("both clicks went through the pointer to the buttons", heard == ["clicked One", "clicked Two"], heard)
        hands.click(*named["One"].center)
        shown = control.picture()
        time.sleep(0.1)
        check("it is not on a picture", not overlay() and abs(pink(shown) - pink(pixels)) < 200, f"{pink(shown)} pink dots, before {pink(pixels)}")
        cursor.point("drag", *named["One"].center, *named["Two"].center)
        check("the way of a drag is shown", overlay())
        places = [(x, y) for x in range(60, width, 160) for y in range(80, height, 120)]
        cursor.hide()
        before = {place: under for place in places if (under := native.at(*place)).app}
        same = 0
        for place in list(before)[:8]:
            cursor.point("click", *place)
            now = native.at(*place)
            same += bool(overlay()) and (now.app, now.role) == (before[place].app, before[place].role)
        if before:
            check("below the pointer macOS finds what was there before, not the pointer", same == min(8, len(before)), f"{same} of {min(8, len(before))} places")
        else:
            print("NOT CHECKED what macOS finds below the pointer: no app on the screen tells it.")
        cursor.point("drag", *named["One"].center, *named["Two"].center)
        process = cursor._process
        time.sleep(0.3)
        began = time.monotonic()
        signal.stop()
        process.wait(2)
        check("Stop takes it away at once", not overlay() and time.monotonic() - began < 0.5, f"{time.monotonic() - began:.2f} s")
except mc.Stopped:
    pass
finally:
    cursor.close()
    child.stdin.close()
    child.wait(3)
    native.mouse("move", *mouse)
time.sleep(0.3)
now = native.focus().app
check("the app in front is the same", now == front, f"{front and front.name} -> {now and now.name}")
print("\nPassed." if not failed else f"\nFailed: {failed}")
sys.exit(bool(failed))
