"""Mac Control's commands without the model (core/mac_fast.py), on the real Mac, with the time that each of them takes.

Usage: ~/.venvs/cortex-engine/bin/python scripts/live_fast_check.py [--open "Google Chrome" "Spotify"] [--music]
Without options it only looks. --open switches to each of these apps and does nothing in them. --music starts and pauses the open player, and leaves it paused:
music can come out of another device, such as a phone, if Spotify plays there.
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cortex_engine.core import mac_fast  # noqa: E402
from cortex_engine.core.mac_control import MacControl, MacTurn  # noqa: E402
from cortex_engine.core.mac_native import PLAYERS, MacNative  # noqa: E402
from cortex_engine.core.stop_signal import StopSignal  # noqa: E402

asked = argparse.ArgumentParser()
asked.add_argument("--open", nargs="+", default=[])
asked.add_argument("--music", action="store_true")
asked = asked.parse_args()
native, failed = MacNative(), []
if problem := native.problem():
    sys.exit(problem)
began = time.monotonic()
states = {name: native.player_state(name) or "not open" for name in PLAYERS}
print(f"     players: {states}, {time.monotonic() - began:.2f} s")
control = MacControl(native)
if problem := control.switch_on(1, "check"):
    sys.exit(problem)


def say(text: str) -> None:
    hand, signal, began = MacTurn(control, control.start_for(1, "check")), StopSignal(), time.monotonic()
    command = mac_fast.read(text)
    if not command or not mac_fast.fits(hand, command):
        made, good = "left to the model", False
    else:
        with control.work(signal, hands=False):
            result = list(mac_fast.fast_turn(hand, command, signal))[-1][1]
        made, good = result["answer"], result["steps"][0]["ok"]
    print("ok  " if good else "FAIL", f"{text!r}: {made} {time.monotonic() - began:.2f} s", flush=True)
    if not good:
        failed.append(text)


for name in asked.open:
    say(f"Open {name}")
if states["Spotify"] == states["Music"] == "not open":
    print("NOT CHECKED, music: open Spotify or Music first")
elif asked.music:
    for text in ("play", "pause the music", "pause the music"):
        say(text)
elif "playing" not in states.values():
    say("pause the music")  # which does nothing then, and must not start it
control.switch_off()
print("\nPassed." if not failed else f"\nFailed: {failed}")
sys.exit(bool(failed))
