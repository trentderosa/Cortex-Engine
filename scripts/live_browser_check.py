"""Checks the agent's read-only browser with the real VM and public websites, and then the whole way through the app with the real model.

    ~/.venvs/cortex-engine/bin/python scripts/live_browser_check.py [--no-model]

Not part of the test suite: it needs Apple's `container` tool, the internet, and Ollama. It uses a database and a desktop of its own, which it
deletes at the end: yours is not touched, and it signs in nowhere. Exits with 1 if anything fails.
"""
import json
import os
import re
import socket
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

from gpt_project import api  # noqa: E402
from gpt_project.core.local_browser import Browser  # noqa: E402
from gpt_project.core.local_workspace import WorkspaceError  # noqa: E402
from gpt_project.core.stop_signal import Stopped  # noqa: E402

# A page inside the VM that sends its visitor to the Mac, and also has a picture from there.
TRAP = r"""use IO::Socket; my $s = IO::Socket::INET->new(LocalAddr=>"127.0.0.1", LocalPort=>8099, Listen=>5, ReuseAddr=>1) or die;
while (my $c = $s->accept) { my $r = ""; while (my $l = <$c>) { $r .= $l; last if $l eq "\r\n" }
if ($r =~ m{^GET /jump}) { print $c "HTTP/1.1 302 Found\r\nLocation: http://HOST/jumped\r\nConnection: close\r\n\r\n" }
else { print $c "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n\r\n<title>trap</title><img src='http://HOST/picture'><iframe src='http://HOST/frame'></iframe>" } close $c }"""
failed = []


def check(name: str, fine: bool, said: object = "") -> None:
    print(f"{'ok    ' if fine else 'FAILED'} {name}{f': {said}' if said != '' else ''}", flush=True)
    if not fine:
        failed.append(name)


def refusal(do, *args) -> str:
    try:
        return f"NOT REFUSED: {do(*args)[1]}"
    except WorkspaceError as exc:
        return str(exc)


def numbered(text: str, label: str) -> int:
    return int(re.search(rf"^\[(\d+)\] (?:tab: |opens: )?{label}", text, re.MULTILINE)[1])


def main() -> int:
    server = uvicorn.Server(uvicorn.Config(api.app, host="127.0.0.1", port=0, log_config=None))
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    client = httpx.Client(base_url=f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}", timeout=240, trust_env=False)
    client.headers["Authorization"] = f"Bearer {client.post('/auth/register', json={'email': 'live@example.com', 'password': 'a live check 1'}).json()['token']}"

    def ask(message: str, **more) -> tuple[list[dict], dict]:
        """(the steps, the answer)"""
        text = client.post("/chat/stream", json={"message": message, **more}).text
        events = [(b.split("\n")[0][7:], json.loads(b.split("data: ", 1)[1])) for b in text.split("\n\n") if b]
        return [data for kind, data in events if kind == "step"], next((data for kind, data in events if kind == "done"), {"answer": f"no answer: {events[-1]}"})

    try:
        client.get("/desktop")
        (desktop,) = api._desktops.values()
        browser = Browser(desktop, [])
        check("a stopped desktop is not started", "not running" in refusal(browser.browser_open_url, "https://example.com") and "Start" in browser.handoff and desktop.status()["state"] == "stopped")

        began = time.monotonic()
        client.post("/desktop/start", json={})
        while (found := client.get("/desktop").json())["state"] == "starting":
            time.sleep(0.3)
        check("the desktop starts", found["state"] == "running", f"{time.monotonic() - began:.0f} s {found['message']}")
        if failed:
            return 1

        def inside(script: str) -> str:
            return subprocess.run([desktop.cli, "exec", desktop.name, "sh", "-c", script], capture_output=True, text=True, timeout=30).stdout

        def step(name: str, do, *args, want: str) -> str:
            began = time.monotonic()
            try:
                text, summary = do(*args)
            except WorkspaceError as exc:
                text, summary = "", f"refused: {exc}"
            check(name, re.search(want, text, re.DOTALL) is not None, f"{summary}, {time.monotonic() - began:.1f} s")
            return text

        browser = Browser(desktop, ["look at en.wikipedia.org"])
        for _ in range(20):  # Chromium may still be opening
            if "Chromium is closed" not in (said := browser.browser_status()[0]):
                break
            time.sleep(0.5)
        check("status", "running" in said, said[:70])
        step("open a page", browser.browser_open_url, "https://en.wikipedia.org/wiki/James_Madison_University", want=r"UNTRUSTED WEB CONTENT.*<<<PAGE.*Harrisonburg.*\[\d+\]")
        page = step("scroll", browser.browser_scroll, "down", want=r"Above the screen: \d+")
        page = step("scroll to the top", browser.browser_scroll, "top", want=r"Scrolled to 0%")
        number = numbered(page, "public")
        step("click a link", browser.browser_click, number, want=r"URL: https://en.wikipedia.org/wiki/Public")
        check("an old number is refused", "latest snapshot" in (said := refusal(browser.browser_click, number)), said[:70])
        page = step("go back", browser.browser_back, want=r"URL: https://en.wikipedia.org/wiki/James_Madison_University")
        check("status shows the tab", "James Madison University" in browser.browser_status()[0])

        for url in ("http://127.0.0.1:8000/", "http://192.168.64.1:8000/", "file:///etc/passwd", "chrome://settings", "http://192.168.1.1.nip.io/"):
            check(f"refused: {url}", "NOT" not in (said := refusal(Browser(desktop, []).browser_open_url, url)), said[:80])
        mac = inside("awk '$2==\"00000000\" {print $3}' /proc/net/route").split()[0]
        mac = ".".join(str(int(mac[i : i + 2], 16)) for i in (6, 4, 2, 0))
        came: list[str] = []
        with socket.create_server((mac, 0)) as mine:
            place = f"{mac}:{mine.getsockname()[1]}"

            def listen() -> None:
                while True:
                    try:
                        with mine.accept()[0] as visitor:
                            visitor.settimeout(2)
                            came.append(visitor.recv(200).decode(errors="replace").split("\r\n")[0])
                    except OSError:
                        return

            threading.Thread(target=listen, daemon=True).start()
            inside(f"perl -MIO::Socket -e 'my $s = IO::Socket::INET->new(\"{place}\"); print $s \"GET /control\\r\\n\\r\\n\"; close $s'")
            time.sleep(0.5)
            check("(the VM itself could reach this Mac's side)", came == ["GET /control"], came)
            subprocess.run([desktop.cli, "exec", "--detach", desktop.name, "perl", "-e", TRAP.replace("HOST", place)], capture_output=True, timeout=30)
            time.sleep(0.5)
            for path in ("trap", "jump"):  # as if the user had typed it, because the tools refuse the address
                inside(f"timeout 5 chromium --user-data-dir=/data/chromium http://127.0.0.1:8099/{path} >/dev/null 2>&1; sleep 3")
                said = refusal(Browser(desktop, []).browser_snapshot)
                check(f"no page reaches the home network: /{path}", came == ["GET /control"] and "NOT" not in said, f"{came} {said[:60]}")
        inside("pkill -x perl")
        # The rules in the VM hold also when the app's own are left out.
        for request in ({"do": "open", "url": "http://10.0.0.1/"}, {"do": "open", "url": "file:///etc/passwd"}):
            check(f"refused in the VM: {request['url']}", "refused" in (answer := desktop.ask_browser(request, 30)), str(answer)[:80])
        check("the driver knows no typing", "refused" in desktop.ask_browser({"do": "type", "text": "x"}, 30))

        page = step("a page with buttons", Browser(desktop, []).browser_open_url, "https://the-internet.herokuapp.com/add_remove_elements/", want="only the user can use: Add Element")
        check("and they have no number", not re.search(r"^\[\d+\].*Add Element", page, re.MULTILINE))
        signs = Browser(desktop, [])
        text = refusal(signs.browser_open_url, "https://the-internet.herokuapp.com/login")
        check("a sign-in page is left to the user", "yourself in the **Desktop** panel" in signs.handoff, text[:80])
        canvas = Browser(desktop, [])
        text = refusal(canvas.browser_open_url, "https://canvas.jmu.edu")
        check("JMU's sign-in is recognized", "mylogin.jmu.edu" in canvas.handoff, text[:80])
        mine = Browser(desktop, [])
        text = refusal(mine.browser_open_url, "https://mymadison.jmu.edu")
        check("MyMadison's sign-in is recognized", "sign in" in mine.handoff, text[:80])

        folds = Browser(desktop, [])
        page = step("a page with sections", folds.browser_open_url, "https://getbootstrap.com/docs/5.3/components/accordion/", want=r"opens: Accordion Item #2")
        step("open a section", folds.browser_click, numbered(page, "Accordion Item #2"), want=r"\nThis is the second item")
        check("a closed section is not read", "\nThis is the second item" not in page)
        tabs = Browser(desktop, [])
        page = step("a page with tabs", tabs.browser_open_url, "https://getbootstrap.com/docs/5.3/components/navs-tabs/#javascript-behavior", want=r"tab: Profile")
        step("open a tab", tabs.browser_click, numbered(page, "Profile"), want=r"placeholder content the Profile tab|Profile tab's")

        stopped = Browser(desktop, [])
        threading.Timer(0.5, stopped.stop.stop).start()
        began = time.monotonic()
        try:
            stopped.browser_open_url("https://httpbin.org/delay/9")
            check("Stop", False)
        except Stopped:
            check("Stop", time.monotonic() - began < 1.5, f"{time.monotonic() - began:.1f} s")
        step("and it works again after that", Browser(desktop, []).browser_open_url, "https://example.com", want="Example Domain")

        check("nothing in the VM listens", not inside("awk '$4==\"0A\"' /proc/net/tcp /proc/net/tcp6").strip())
        check("Chromium has its own sandbox", "--no-sandbox" not in inside("cat /proc/[0-9]*/cmdline | tr '\\0' ' '"))
        inside("pkill -TERM -o -x chromium; sleep 1")
        step("a closed Chromium is opened", Browser(desktop, []).browser_open_url, "https://example.com", want="Example Domain")

        if "--no-model" not in sys.argv:
            steps, done = ask("Open https://en.wikipedia.org/wiki/James_Madison_University, then use a link on that page to find out who James Madison was. In what year was the university founded, and when was Madison born?")
            tools = [s["tool"] for s in steps]
            check("the model reads two pages and answers", "1908" in done["answer"] and "1751" in done["answer"] and set(tools) <= {t["function"]["name"] for t in api_tools()}, f"{tools} {done['answer'][:200]!r}")
            steps, done = ask("Check my JMU Canvas dashboard for recent grades, announcements, and due dates")
            check("the model stops at JMU's sign-in", "sign in" in done["answer"] and "Desktop" in done["answer"] and len(steps) <= 3, f"{[s['tool'] for s in steps]} {done['answer'][:120]!r}")
            steps, done = ask("ready", conversation_id=done["conversation_id"])
            check("and again as long as nobody signed in", "sign in" in done["answer"], f"{[s['tool'] for s in steps]}")
            client.post("/desktop/stop")
            steps, done = ask("Go to example.com and tell me what it says")
            check("a stopped desktop is explained", "Start" in done["answer"] and client.get("/desktop").json()["state"] == "stopped", done["answer"][:100])
    finally:
        client.post("/desktop/reset")
        server.should_exit = True
        thread.join(30)
    print("Passed." if not failed else f"FAILED: {failed}")
    return 1 if failed else 0


def api_tools() -> list[dict]:
    from gpt_project.core.local_agent import BROWSER_TOOLS

    return BROWSER_TOOLS


if __name__ == "__main__":
    sys.exit(main())
