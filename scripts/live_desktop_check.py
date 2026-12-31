"""Checks the Linux desktop with the real VM: it starts, shows Chromium, takes keys, keeps cookies over a restart, reaches no file of this computer, and stops.

    ~/.venvs/cortex-engine/bin/python scripts/live_desktop_check.py

Not part of the test suite: it needs Apple's `container` tool and the internet (the first time, to build the image). It uses a database and a
desktop of its own, which it deletes at the end: yours is not touched. No model is needed. Exits with 1 if anything fails.
"""
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ.update(CORTEX_SKIP_DOTENV="1", LOCAL_ONLY="true", LLM_PROVIDER="ollama", LIVE_UPDATE_ENABLED="false", RUN_UPDATER_IN_API="false", WEB_SEARCH_PROVIDER="disabled")
os.environ["DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="cortex_live_")) / "live.db")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from websockets.exceptions import WebSocketException  # noqa: E402
from websockets.sync.client import connect  # noqa: E402

from cortex_engine import api  # noqa: E402

# A page inside the VM, only for the VM itself: it sets one cookie that lasts and one that would end with the browser, and logs what it gets back.
SITE = r"""use IO::Socket; my $s = IO::Socket::INET->new(LocalAddr=>"127.0.0.1", LocalPort=>8099, Listen=>5, ReuseAddr=>1) or die;
while (my $c = $s->accept) { my $r = ""; while (my $l = <$c>) { $r .= $l; last if $l eq "\r\n" } my ($p) = $r =~ m{^GET (\S+)}; my ($k) = $r =~ /^Cookie: (.*?)\r/m;
open my $f, ">>", "/tmp/site.log"; print $f "$p [$k]\n"; close $f;
print $c "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\nSet-Cookie: keep=yes; Max-Age=99999; Path=/\r\nSet-Cookie: login=yes; Path=/\r\n\r\n<body style='background:#ff0000'>"; close $c }"""
failed = []


def check(name: str, fine: bool, said: object = "") -> None:
    print(f"{'ok    ' if fine else 'FAILED'} {name}{f': {said}' if said != '' else ''}", flush=True)
    if not fine:
        failed.append(name)


class Screen:
    """Just enough of the VNC protocol to see the picture and to type."""

    def __init__(self, address: str, headers: dict):
        self.socket = connect(address.replace("http", "ws") + "/desktop/screen", additional_headers={"Origin": address, **headers}, proxy=None, max_size=None)
        self.left = b""
        assert self.read(12) == b"RFB 003.008\n"
        self.socket.send(b"RFB 003.008\n")
        self.read(self.read(1)[0])
        self.socket.send(b"\1")
        assert self.read(4) == bytes(4)
        self.socket.send(b"\1")
        self.width, self.height, *_, length = struct.unpack(">HH16sI", self.read(24))
        self.read(length)
        self.socket.send(struct.pack(">BxHi", 2, 1, 0))

    def read(self, count: int) -> bytes:
        while len(self.left) < count:
            self.left += self.socket.recv(timeout=20)
        data, self.left = self.left[:count], self.left[count:]
        return data

    def picture(self) -> bytes:
        self.socket.send(struct.pack(">BBHHHH", 3, 0, 0, 0, self.width, self.height))
        rows = bytearray(self.width * self.height * 4)
        while self.read(1) != b"\0":  # a bell or the clipboard
            pass
        for _ in range(struct.unpack(">xH", self.read(3))[0]):
            x, y, width, height, _ = struct.unpack(">HHHHi", self.read(12))
            data = self.read(width * height * 4)
            for row in range(height):
                at = ((y + row) * self.width + x) * 4
                rows[at : at + width * 4] = data[row * width * 4 : (row + 1) * width * 4]
        return bytes(rows)

    def key(self, sym: int, down: bool | None = None) -> None:
        for pressed in (True, False) if down is None else (down,):
            self.socket.send(struct.pack(">BBxxI", 4, pressed, sym))
            time.sleep(0.02)

    def control(self, letter: str) -> None:
        self.key(0xFFE3, True)
        self.key(ord(letter))
        self.key(0xFFE3, False)

    def type(self, text: str) -> None:
        for char in text:
            self.key(ord(char))
        self.key(0xFF0D)


def main() -> int:
    server = uvicorn.Server(uvicorn.Config(api.app, host="127.0.0.1", port=0, log_config=None))
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    address = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    client = httpx.Client(base_url=address, timeout=120, trust_env=False)
    client.headers["Authorization"] = f"Bearer {client.post('/auth/register', json={'email': 'live@example.com', 'password': 'a live check 1'}).json()['token']}"
    login = {"Authorization": client.headers["Authorization"]}

    def start() -> dict:
        found = client.post("/desktop/start", json={}).json()
        while found["state"] == "starting":
            time.sleep(0.3)
            found = client.get("/desktop").json()
        return found

    try:
        began = time.monotonic()
        found = start()
        check("it starts", found["state"] == "running", f"{time.monotonic() - began:.0f} s {found['message']}")
        if failed:
            return 1
        (desktop,) = api._desktops.values()

        def inside(script: str) -> str:
            return subprocess.run([desktop.cli, "exec", desktop.name, "sh", "-c", script], capture_output=True, text=True, timeout=30).stdout

        def visit(path: str) -> str:
            """Types the address into Chromium through the screen, and returns the cookies that arrived."""
            subprocess.run([desktop.cli, "exec", "--detach", desktop.name, "perl", "-e", SITE], capture_output=True, timeout=30)
            for _ in range(5):  # Chromium may still be opening
                screen.control("l")
                screen.type(f"127.0.0.1:8099/{path}")
                time.sleep(2)
                if lines := [line for line in inside("cat /tmp/site.log").splitlines() if line.startswith(f"/{path} ")]:
                    return lines[0]
            return "nothing arrived"

        inspected = subprocess.run([desktop.cli, "inspect", desktop.name], capture_output=True, text=True).stdout
        check("no folder of this Mac in the VM", not [line for line in inspected.splitlines() if str(Path.home()) in line and f"/{desktop.volume}/" not in line] and "virtiofs" not in inside("cat /proc/mounts") and "Users" not in inside("ls /"))
        settings = json.loads(inspected)[0]["configuration"]
        check("no published port or socket", settings["publishedPorts"] == [] and settings["publishedSockets"] == [])
        check("nothing in the VM listens", not inside("awk '$4==\"0A\"' /proc/net/tcp /proc/net/tcp6").strip())
        check("it is an ordinary user without rights", inside("id -u; grep CapEff /proc/self/status").split() == ["1000", "CapEff:", "0000000000000000"])
        check("its system disk can't be written", "no" in inside("touch /usr/x 2>/dev/null || echo no"))
        check("Chromium has its own sandbox", "--no-sandbox" not in inside("cat /proc/[0-9]*/cmdline | tr '\\0' ' '") and "chromium" in inside("ps ax -o comm"))
        for name, headers in (("without a session", {}), ("with a wrong session", {"Authorization": "Bearer x"})):
            try:
                Screen(address, headers)
                check(f"the screen is refused {name}", False)
            except WebSocketException as exc:
                check(f"the screen is refused {name}", True, str(exc)[:60])

        screen = Screen(address, login)
        picture = screen.picture()
        check("the screen has a picture", (screen.width, screen.height) == (1440, 900) and len(set(picture[i : i + 4] for i in range(0, len(picture), 4000))) > 3)
        first = visit("first")
        check("typing on the screen opens a page", first == "/first []", first)
        place, colour = (300 * 1440 + 300) * 4, b""  # not in the middle, where the mouse pointer is
        for _ in range(10):
            picture = screen.picture()
            colour = picture[place : place + 3]  # blue, green, red
            if colour == b"\x00\x00\xff":
                break
            time.sleep(0.5)
        check("the page is on the screen", colour == b"\x00\x00\xff", colour.hex())
        check("cookies come back", "keep=yes" in (second := visit("second")) and "login=yes" in second, second)

        screen.control("l")
        client.post("/desktop/paste", json={"text": "127.0.0.1:8099/pasted-caf\u00e9-\U0001f511"}).raise_for_status()
        time.sleep(0.5)
        screen.key(0xFF0D)
        time.sleep(2)
        check("the clipboard can be pasted into the desktop", "/pasted-caf%C3%A9-%F0%9F%94%91 " in inside("cat /tmp/site.log"))
        time.sleep(5)
        check("the pasted text is not left on its clipboard", not inside("timeout 2 xclip -selection clipboard -out"))

        other = Screen(address, login)
        other.picture()
        time.sleep(1)
        check("one viewer at a time", inside("pgrep -x -c x11vnc").strip() == "1")
        other.socket.close()
        time.sleep(3)
        check("nothing is left of a viewer that has gone", inside("pgrep -x -c x11vnc").strip() == "0")

        began = time.monotonic()
        check("it stops", client.post("/desktop/stop").json()["state"] == "stopped", f"{time.monotonic() - began:.0f} s")
        check("nothing of it runs any more", desktop.name not in subprocess.run([desktop.cli, "list", "--all", "--quiet"], capture_output=True, text=True).stdout)
        began = time.monotonic()
        check("it starts again", start()["state"] == "running", f"{time.monotonic() - began:.0f} s")
        screen = Screen(address, login)
        third = visit("third")
        check("logins are kept over a restart, also short ones", "keep=yes" in third and "login=yes" in third, third)
        check("reset", client.post("/desktop/reset").json()["state"] == "stopped")
        check("its data is gone", desktop.volume not in subprocess.run([desktop.cli, "volume", "list", "--quiet"], capture_output=True, text=True).stdout)
    finally:
        client.post("/desktop/reset")
        server.should_exit = True
        thread.join(30)
    print("Passed." if not failed else f"FAILED: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
