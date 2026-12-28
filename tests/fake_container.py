"""Stands in for Apple's `container` tool. Next to it: `calls` gets every call, `behaviour.json` says what a run does."""
import json
import os
import signal
import sys
import time
from pathlib import Path

here, args = Path(sys.argv[0]).parent, sys.argv[1:]
with open(here / "calls", "a", encoding="utf-8") as log:
    log.write(json.dumps({"args": args, "env": sorted(os.environ)}) + "\n")
does = json.loads((here / "behaviour.json").read_text()) if (here / "behaviour.json").exists() else {}
command = " ".join(args[:2])
if command in does.get("fails", []):
    sys.exit(f"{command} failed")
if args[0] == "run":
    name = args[args.index("--name") + 1]
    time.sleep(does.get("late", 0))  # until then it can't be killed
    (here / name).write_text(str(os.getpid()))
    mounts = [dict(p.split("=", 1) for p in m.split(",") if "=" in p) for m in args if m.startswith("type=bind")]
    seen = {str(p.relative_to(m["source"])): p.read_text() for m in mounts for p in Path(m["source"]).rglob("*") if p.is_file()}
    with open(here / "seen", "a", encoding="utf-8") as log:
        log.write(json.dumps(seen) + "\n")
    if does.get("broken"):
        sys.exit("Error: no space left")
    what = {} if args[-1] == "--version" else does
    print("starting...\n" + args[args.index("-c") + 2], flush=True)
    sys.stdout.write(what.get("output", "hello\n") * what.get("times", 1))
    sys.stdout.flush()
    time.sleep(what.get("sleep", 0))
    sys.exit(what.get("code", 0))
if command == "volume list":
    print(json.dumps(does.get("volumes", [])))
if args[0] == "kill":
    os.kill(int((here / args[1]).read_text()), signal.SIGKILL)
