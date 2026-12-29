"""Stands in for Apple's `container` tool for the desktop. Its folder keeps `calls`, a file for everything that exists, and `behaviour.json`."""
import json
import os
import sys
import time
from pathlib import Path

here, args = Path(sys.argv[0]).parent, sys.argv[1:]
with open(here / "calls", "a", encoding="utf-8") as log:
    log.write(json.dumps({"args": args, "env": sorted(os.environ)}) + "\n")
does = json.loads((here / "behaviour.json").read_text()) if (here / "behaviour.json").exists() else {}
command = " ".join(args[:2]) if args[0] in ("volume", "image", "system", "builder") else args[0]


def thing(kind, name):
    return here / f"{kind}-{name.replace('/', '_').replace(':', '_')}"


if does.get("off") and command == "system start":
    (here / "behaviour.json").write_text("{}")
elif does.get("off"):
    sys.exit("Error: XPC connection error: Connection invalid")
if command in does.get("slow", []):
    time.sleep(20)
if command in does.get("fails", []):
    sys.exit(f"{command} failed")
if command == "inspect":
    found = thing("container", args[1])
    if not found.exists():
        sys.exit("Error: container not found")
    print(json.dumps([{"status": {"state": "running"}}]) if does.get("answers", True) else "?")
elif command == "run" and "--detach" in args:
    thing("container", args[args.index("--name") + 1]).touch()
elif command in ("stop", "delete"):
    thing("container", args[-1]).unlink(missing_ok=True)
elif command == "volume create":
    thing("volume", args[-1]).touch()
elif command == "volume delete":
    thing("volume", args[-1]).unlink()
elif command == "build":
    thing("image", args[args.index("--tag") + 1]).touch()
elif command == "image list":
    print("\n".join(["python:3.12-slim", *does.get("images", [])]))
elif command == "volume list":
    print("\n".join(p.name.removeprefix("volume-") for p in here.glob("volume-*")))
elif command == "image inspect":
    sys.exit(0 if thing("image", args[-1]).exists() else 1)
elif command == "exec" and args[-1] == "cortex-paste":
    (here / "pasted").write_bytes(sys.stdin.buffer.read())
elif command == "exec" and args[-2:] == ["cortex-driver", "ask"]:
    request = sys.stdin.read()
    with open(here / "asked", "a", encoding="utf-8") as log:
        log.write(request)
    time.sleep(does.get("page_takes", 0) if json.loads(request)["do"] != "stop" else 0)
    print(json.dumps(does.get("pages", {}).get(json.loads(request)["do"], {"problem": "closed"})))
elif command == "exec" and args[-1] == "cortex-view":
    os.write(1, b"RFB 003.008\n")
    while data := os.read(0, 65536):
        os.write(1, b"got " + data)
