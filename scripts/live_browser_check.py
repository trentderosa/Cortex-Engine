"""Checks the agent's browser, its sign-ins and its cards with the real VM and public websites, and then the whole way through the app with the real model.

    ~/.venvs/cortex-engine/bin/python scripts/live_browser_check.py [--no-model | --only-model]

The two halves can run at the same time, each with a desktop of its own.

Not part of the test suite: it needs Apple's `container` tool, the internet, and Ollama. It uses a database and a desktop of its own, which it
deletes at the end: yours is not touched. It signs in only on pages of its own and on a public test page, with the login that this page publishes,
and keeps that in the Keychain under a name of its own until the end. Exits with 1 if anything fails.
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

from cortex_engine import api  # noqa: E402
from cortex_engine.core import vault  # noqa: E402
from cortex_engine.core.local_browser import Browser  # noqa: E402
from cortex_engine.core.local_workspace import WorkspaceError  # noqa: E402
from cortex_engine.core.stop_signal import Stopped  # noqa: E402

# A page inside the VM that sends its visitor to the Mac, and also has a picture from there.
TRAP = r"""use IO::Socket; my $s = IO::Socket::INET->new(LocalAddr=>"127.0.0.1", LocalPort=>8099, Listen=>5, ReuseAddr=>1) or die;
while (my $c = $s->accept) { my $r = ""; while (my $l = <$c>) { $r .= $l; last if $l eq "\r\n" }
if ($r =~ m{^GET /jump}) { print $c "HTTP/1.1 302 Found\r\nLocation: http://HOST/jumped\r\nConnection: close\r\n\r\n" }
else { print $c "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n\r\n<title>trap</title><img src='http://HOST/picture'><iframe src='http://HOST/frame'></iframe>" } close $c }"""
# Pages made to trick the driver, in a second Chromium in the VM, with the rules about addresses off so that it opens them.
CRAFTED = r"""
import json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
sys.dont_write_bytecode = True
d = SourceFileLoader("driver", "/usr/local/bin/cortex-driver").load_module()
came, said = [], {}
FOLD = "<button aria-expanded=false style='width:200px;height:40px' onclick=\"top.document.title='HIT'\">Menu</button>"
PAGES = {
 "/nested": "<title>n</title><form onsubmit=\"document.title='SUBMITTED';return false\"><button><span aria-expanded=false>Details</span></button></form><label><span aria-haspopup=true>Choice</span><input type=checkbox></label>" + FOLD,
 "/words": "<title>w</title><my-box><b>slotted words</b><a href='/slotted'>Slotted link</a></my-box><div style='visibility:hidden'>unseen words<i style='visibility:visible'>seen child</i></div>"
           "<script>customElements.define('my-box', class extends HTMLElement { constructor() { super(); this.attachShadow({mode:'open'}).innerHTML = '<p>frame of it</p><slot>fallback words</slot>' } })</script>",
 "/inner": FOLD,
 "/free": "<title>f</title><iframe src=/inner width=400 height=100></iframe>",
 "/covered": "<title>c</title><iframe src=/inner width=400 height=100></iframe><div style='position:fixed;inset:0;opacity:0.01' onclick=\"document.title='TRICKED'\"></div>",
 "/asks": "<title>a</title>hello<script>setTimeout(() => { document.title = 'answer ' + confirm('sure?') }, 20)</script>",
 "/later": "<title>l</title>hello<script>setTimeout(() => { document.title = 'answer ' + confirm('sure?') }, 4000)</script>",
 "/rtc": "<title>r</title>hello<script>const p = new RTCPeerConnection({iceServers:[{urls:'stun:HOST'}]}); p.createDataChannel('x'); p.createOffer().then(o => p.setLocalDescription(o))</script>",
}
class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        came.append(self.path)
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
        self.wfile.write(PAGES.get(self.path, "").encode())
    def log_message(self, *_): pass
threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", 8098), Site).serve_forever, daemon=True).start()
real = d.rules.check_url
d.rules.check_url = d.rules.check_link = lambda url: url
d.rules.check_name = lambda url: None
d.CHROMIUM = [c.replace("/data/chromium", "/tmp/crafted") for c in d.CHROMIUM]
c = d.Chromium()
threading.Thread(target=c.listen, daemon=True).start()
def go(path): return c.ask({"do": "open", "url": path if "//" in path else "http://127.0.0.1:8098" + path})
def click(page, label): return c.ask({"do": "click", "id": next(i["id"] for i in page["items"] if i["label"] == label)})
def title():
    try: return c.call("Runtime.evaluate", c.sessions[c.tab_now], 2, expression="document.title", returnByValue=True)["result"]["value"]
    except d.Gone: return "waiting for the user"
tab = c.tab
def remember():
    found = tab()
    if found: c.tab_now = found[1]
    return found
c.tab = remember
for _ in range(40):
    try:
        if c.tab(): break
    except d.Gone: pass
    time.sleep(0.25)
page = go("/nested"); said["nested"] = [[i["label"] for i in page["items"] if not i["ask"]], page["blocked"]]
said["menu"] = click(page, "Menu").get("title")
page = go("/words"); said["words"] = [page["text"], [i["label"] for i in page["items"]]]
page = go("/free"); said["free"] = click(page, "Menu").get("title")
page = go("/covered"); said["covered"] = [click(page, "Menu").get("refused"), title()]
said["asks"] = go("/asks").get("title")
go("/rtc"); time.sleep(2)
page = go("https://example.com/"); said["public"] = page.get("title")
c.call("Runtime.evaluate", c.sessions[c.tab_now], expression="fetch('http://127.0.0.1:8098/loopback', {mode: 'no-cors'}).catch(() => 0); new Image().src = 'http://127.0.0.1:8098/picture'; 1")
time.sleep(2); said["loopback"] = [p for p in came if p in ("/loopback", "/picture")]
go("/later"); time.sleep(4.5); said["later"] = title(); said["then"] = c.ask({"do": "look"}).get("refused")
c.process.terminate()
print("RESULT" + json.dumps(said))
"""
# Pages with logins and forms on https names that lead to the VM itself, in a third Chromium there. Only the lookup of names is left out.
SIGN_INS = r"""
import json, ssl, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
sys.dont_write_bytecode = True
d = SourceFileLoader("driver", "/usr/local/bin/cortex-driver").load_module()
got, said = [], {}
NAME, WORD = "duke@example.com", "p&ss w0rd!<x>"
FORM = "<form method=post action='%s'><input name=user autocomplete=username><input name=pass type=password><button>Sign in</button></form>"
EVIL = "<title>x</title>" + FORM % "/stolen"
PAGES = {
 "/login": "<title>Sign in</title>" + FORM % "/in",
 "/wrong": "<title>Sign in</title>" + FORM % "/wrong",
 "/two": "<title>Sign in</title><form method=post action='/two2'><input type=email name=identifier><button>Next</button></form>",
 "/two2": "<title>Sign in</title><form method=post action='/in'><input type=email name=identifier hidden><input name=pass type=password><button>Sign in</button></form>",
 "/framed": "<title>Sign in</title><iframe width=500 height=200 src='https://evil.example.com/evil'></iframe>",
 "/evil": EVIL,
 "/several": "<title>Sign in</title><form method=post action=/in><input name=u><input type=password><input type=password><button>Go</button></form>",
 "/plain": "<title>Sign in</title>" + FORM % "http://login.example.com/in",
 "/delete": "<title>Settings</title><p>Confirm your password to delete your account</p>" + (FORM % "/deleted").replace("Sign in", "Delete my account"),
 "/news": "<title>News</title><form method=post action=/joined><input type=email name=email><button>Subscribe</button></form>",
 "/next": "<title>Transfer</title><form method=post action=/moved><input type=email name=email><button>Next</button></form>",
 "/lure": "<title>Sign in</title>" + (FORM % "/deleted").replace("Sign in", "Confirm and delete"),
 "/security": "<title>Login & security</title><p>Your password, to delete your account</p>" + (FORM % "/deleted").replace("<button>Sign in", "<button type=button onclick='this.form.submit()'>Delete my account"),
 "/waits": "<title>Login & security</title>" + (FORM % "/deleted").replace("<button>Sign in", "<button disabled>Delete my account"),
 "/leads": "<title>Login & security</title>" + (FORM % "/deleted").replace("<button>Sign in", "<button>Continue to delete my account"),
 "/loose": "<title>Login & security</title><input type=password onkeydown=\"if (event.key === 'Enter') fetch('/deleted', {method: 'POST', body: 'x'})\"><div role=button>Delete my account</div>",
 "/verify": "<title>Sign in</title>" + (FORM % "/in").replace("<button>Sign in", "<button type=button>Show</button><button aria-label=Verify>Verify"),
 "/disabled": "<title>x</title>" + (FORM % "/in").replace("<button>", "<button disabled id=b>") + "<script>document.querySelector('[type=password]').addEventListener('input', () => { b.disabled = false })</script>",
 "/action": "<title>Sign in</title>" + (FORM % "/in").replace("<button>", "<button formaction='http://login.example.com/in'>"),
 "/several-buttons": "<title>x</title>" + (FORM % "/in").replace("<button>", "<button name=b value=show>Show</button><button name=b value=other>Sign in with Google</button><button name=b value=in>"),
 "/chat": "<title>Chat</title><input aria-label='Search or send a message' name=q><form><input name=q aria-label='Find'><button>Send</button></form>",
 "/app": "<title>Sign in</title><input id=username><input type=password id=p onkeydown=\"if (event.key === 'Enter') fetch('/in', {method: 'POST', body: username.value + ' ' + p.value}).catch(() => 0).then(() => location = 'https://www.example.com/home')\">",
 "/code": "<title>Sign in</title><input name=otp autocomplete=one-time-code><button>Verify</button>",
 "/home": "<title>Home</title><p>Welcome " + NAME + "</p><p>" + WORD.replace("&", "&amp;").replace("<", "&lt;") + "</p><a href='/u/duke%40example.com'>me</a>",
 "/mail": "<title>Mail</title><input aria-label=To><div contenteditable aria-label='Message Body' style='width:400px;height:120px'><br>-- <br>Sig</div><input type=password style='display:none'>"
          "<button onclick=\"fetch('/sent', {method: 'POST', body: document.querySelector('[contenteditable]').innerText})\">Send</button>",
 "/find": "<title>Find</title><form action=/found><input type=search name=q aria-label=Search></form>",
 "/found": "<title>Found</title>results",
 "/moves": "<title>Moves</title><input aria-label=Note onfocus='other.focus()'><input id=other aria-label=Other>",
}
class Site(BaseHTTPRequestHandler):
    def answer(self):
        path = self.path.split("?")[0]
        if self.command == "POST":
            got.append([self.headers["Host"], path, self.rfile.read(int(self.headers["Content-Length"])).decode()])
        elif "?" in self.path:
            got.append([self.headers["Host"], self.path, ""])
        if path == "/in":
            self.send_response(303); self.send_header("Location", "https://www.example.com/home?u=duke%40example.com"); self.end_headers(); return
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
        self.wfile.write(PAGES.get(path, "").encode())
    do_GET = do_POST = answer
    def log_message(self, *_): pass
subprocess.run("openssl req -x509 -newkey rsa:2048 -nodes -keyout /tmp/k -out /tmp/c -days 2 -subj /CN=example.com", shell=True, check=True, capture_output=True)
made = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); made.load_cert_chain("/tmp/c", "/tmp/k")
secure, plain = ThreadingHTTPServer(("127.0.0.1", 8443), Site), ThreadingHTTPServer(("127.0.0.1", 8097), Site)
secure.socket = made.wrap_socket(secure.socket, server_side=True, do_handshake_on_connect=False)  # else one idle visitor holds up all others
for one in (secure, plain): threading.Thread(target=one.serve_forever, daemon=True).start()
d.rules.check_name = lambda url: None
RULES = ", ".join(f"MAP {name}:443 127.0.0.1:8443, MAP {name}:80 127.0.0.1:8097" for name in ("login.example.com", "evil.example.com", "www.example.com")) + ", MAP plain.example.com:80 127.0.0.1:8097, MAP plain.example.com:443 127.0.0.1:1"
d.CHROMIUM = [c.replace("/data/chromium", "/tmp/signins") for c in d.CHROMIUM] + ["--ignore-certificate-errors", "--host-resolver-rules=" + RULES]
c = d.Chromium()
threading.Thread(target=c.listen, daemon=True).start()
def go(path, host="https://login.example.com"): return c.ask({"do": "open", "url": host + path})
def fill(**more): return c.ask({"do": "fill", "host": "login.example.com", "username": NAME, "password": WORD, "submit": True, **more})
def new():
    found = got[:]; got.clear(); return found
def number(page, label): return next(i["id"] for i in page["items"] if i["label"] == label)
for _ in range(40):
    try:
        if c.tab(): break
    except d.Gone: pass
    time.sleep(0.25)
page = go("/login"); said["page"] = page
said["login"] = [fill(), new()]
said["after"] = c.ask({"do": "look"})
go("/two"); said["two"] = [fill(), new()]
go("/app"); said["app"] = [fill(), new()]
go("/wrong"); said["wrong"] = [fill(), len(new())]
go("/login"); said["only"] = [fill(submit=False), new()]
for name in ("framed", "several", "plain", "lure", "action", "security", "waits", "loose", "leads"):
    page = go("/" + name); said[name] = [page.get("need"), page.get("login"), fill(), new()]
page = go("/evil", "https://evil.example.com"); said["evil"] = [fill(), new()]
page = go("/login", "http://plain.example.com"); said["http"] = [page.get("url"), (page.get("login") or {}).get("https"), fill(host="plain.example.com"), new()]
for name in ("delete", "news", "next"):
    page = go("/" + name, "https://www.example.com"); look = c.ask({"do": "login"})
    said[name] = [look.get("need"), look.get("login"), fill(host="www.example.com"), new()]
for name in ("verify", "disabled"):
    go("/" + name); said[name] = [fill(), new()]
go("/several-buttons"); said["button"] = [fill(), new()]
page = go("/chat", "https://www.example.com"); said["chat"] = [i["search"] for i in page["items"] if i["kind"] == "field"]
said["code"] = go("/code").get("need")
WWW = "https://www.example.com"
page = go("/find", WWW); answer = c.ask({"do": "type", "id": number(page, "Search"), "text": "exam dates"}); said["find"] = [answer.get("title"), new()]
page = go("/moves", WWW); said["moves"] = [c.ask({"do": "draft", "start": page["start"], "host": "www.example.com", "fields": [{"id": number(page, "Note"), "label": "Note", "text": "x"}]}), next(i["filled"] for i in c.ask({"do": "look"})["items"] if i["label"] == "Other")]
page = go("/mail", WWW); said["mail"] = [[i["label"], i["kind"], i["ask"]] for i in page["items"]]
draft = [{"id": number(page, "To"), "label": "To", "text": "prof@example.com"}, {"id": number(page, "Message Body"), "label": "Message Body", "text": "Dear Professor,\n\nI am ill <b>today</b>.\nDuke"}]
said["draft"] = [c.ask({"do": "draft", "start": page["start"], "host": "www.example.com", "fields": draft}), new()]
send = {"id": number(page, "Send"), "label": "Send", "href": "", "seen": "Send", "start": page["start"], "host": "www.example.com"}
said["click"] = c.ask({"do": "click", "id": send["id"]}); time.sleep(0.5); said["before"] = new()
said["act"] = c.ask({"do": "act", **send}); time.sleep(0.5); said["sent"] = new()
c.process.terminate()
print("RESULT" + json.dumps(said))
"""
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
    vault.SERVICE = "Cortex Engine Vault live check"  # apart from the user's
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
        if "--only-model" not in sys.argv:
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

            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as mine:  # what a page could send without asking the proxy script
                mine.bind((mac, 0))
                mine.settimeout(0.5)
                place, packets = f"{mac}:{mine.getsockname()[1]}", []
                inside(f"perl -MIO::Socket -e 'my $s = IO::Socket::INET->new(Proto=>\"udp\", PeerAddr=>\"{place}\"); print $s \"control\"'")
                done = subprocess.run([desktop.cli, "exec", "--interactive", desktop.name, "python3", "-"], input=CRAFTED.replace("HOST", place), capture_output=True, text=True, timeout=90)
                try:
                    while True:
                        packets.append(mine.recv(2000))
                except TimeoutError:
                    pass
            crafted = json.loads(done.stdout.split("RESULT")[1]) if "RESULT" in done.stdout else {}
            check("crafted pages were opened", bool(crafted), done.stderr[-300:])
            if crafted:
                check("a menu inside a submit button or a label can't be clicked", crafted["nested"][0] == ["Menu"] and crafted["menu"] == "HIT", crafted["nested"])
                words, labels = crafted["words"]
                check("slotted text is read, hidden text is not", all(w in words for w in ("frame of it", "slotted words", "seen child")) and "unseen" not in words and "fallback" not in words and labels == ["Slotted link"], repr(words))
                check("a menu in a frame is clicked, unless the page covers it", crafted["free"] == "HIT" and "covers" in str(crafted["covered"][0]) and crafted["covered"][1] == "c", crafted["covered"])
                check("a dialog can't hold up the agent", crafted["asks"] == "answer false", crafted["asks"])
                check("afterwards a dialog waits for the user", crafted["later"] == "waiting for the user" and "waiting for the user" in str(crafted["then"]), [crafted["later"], crafted["then"]])
                check("no page reaches the home network with WebRTC", packets == [b"control"], packets)
                check("a public page can't reach the VM itself", crafted["public"] == "Example Domain" and crafted["loopback"] == [], crafted["loopback"])
            # The rules in the VM hold also when the app's own are left out.
            for request in ({"do": "open", "url": "http://10.0.0.1/"}, {"do": "open", "url": "file:///etc/passwd"}):
                check(f"refused in the VM: {request['url']}", "refused" in (answer := desktop.ask_browser(request, 30)), str(answer)[:80])

            done = subprocess.run([desktop.cli, "exec", "--interactive", desktop.name, "python3", "-"], input=SIGN_INS, capture_output=True, text=True, timeout=110)
            found = json.loads(done.stdout.split("RESULT")[1]) if "RESULT" in done.stdout else {}
            check("pages with logins were opened", bool(found), done.stderr[-600:])
            if found:
                name, word, coded = "duke@example.com", "p&ss w0rd!<x>", "user=duke%40example.com&pass=p%26ss+w0rd%21%3Cx%3E"
                check("a sign-in page is seen, without its text", found["page"]["need"] == "login" and "text" not in found["page"], found["page"])
                answer, sent = found["login"]
                check("a login is filled in and sent once", answer.get("done") == ["username", "password"] and answer.get("sign_in") is False and [s for s in sent if "?" not in s[1]] == [["login.example.com", "/in", coded]], [answer, len(sent)])
                check("what the page shows of it is hidden", found["after"].get("title") == "Home" and "(hidden)" in found["after"]["text"], found["after"])
                check("a password on a second page", found["two"][0].get("done") == ["username", "password"] and [s[1] for s in found["two"][1] if "?" not in s[1]] == ["/two2", "/in"], found["two"][0])
                check("a login page without a form", any(s[2] == f"{name} {word}" for s in found["app"][1]), found["app"][0])
                check("a wrong password is noticed, and sent only once", found["wrong"][0].get("need") == "login" and found["wrong"][1] == 1, found["wrong"])
                check("only filling in sends nothing", found["only"][0].get("sent") is False and found["only"][1] == [], found["only"])
                for kind in ("framed", "several", "plain", "lure", "action", "security", "waits", "loose", "leads", "delete", "news", "next"):
                    check(f"nothing is filled in: {kind}", "refused" in found[kind][2] and found[kind][3] == [], found[kind][:3])
                check("the right button is pressed", found["button"][1][0][2].endswith("&b=in"), found["button"])
                check("Verify, and a button that waits for the fields", all(found[k][0].get("sent") and found[k][1][0][1] == "/in" for k in ("verify", "disabled")), [found["verify"][0], found["disabled"][0]])
                check("a field for messages is no search box", found["chat"] == [False, False], found["chat"])
                check("nothing is filled in on another website", "refused" in found["evil"][0] and found["evil"][1] == [], found["evil"])
                check("nothing is filled in without https", found["http"][0] == "http://plain.example.com/login" and "refused" in found["http"][2] and found["http"][3] == [], found["http"])
                check("a page for a code is left to the user", found["code"] == "code", found["code"])
                check("a search box", found["find"][0] == "Found" and found["find"][1] == [["www.example.com", "/found?q=exam+dates", ""]], found["find"])
                check("a page can't lead the text elsewhere", found["moves"][1] is False, found["moves"])
                check("a draft is only filled in", found["draft"] == [{"done": 2}, []], found["draft"])
                check("Send needs a card", ["Send", "button", True] in found["mail"] and "refused" in found["click"] and found["before"] == [], [found["mail"], found["click"]])
                mail = found["sent"][0][2] if len(found["sent"]) == 1 else ""
                check("an approved click sends the draft once", found["act"] == {"done": True} and mail.startswith("Dear Professor,\n\nI am ill <b>today</b>.\nDuke") and "Sig" in mail, repr(mail) or found["act"])
                back = json.dumps([v[0] if k in ("login", "two", "app", "wrong", "only", "button", "verify", "disabled") else v for k, v in found.items() if k not in ("evil", "sent")]).lower()
                check("nothing that comes back holds the login", not any(s in back for s in ("duke@", "duke%40", "w0rd")))

            page = step("a page with buttons", Browser(desktop, []).browser_open_url, "https://the-internet.herokuapp.com/add_remove_elements/", want=r"Asks first[^\n]*\n\[\d+\] Add Element")
            signs = Browser(desktop, [])
            text = refusal(signs.browser_open_url, "https://the-internet.herokuapp.com/login")
            check("a sign-in page makes a card", signs.actions == [{"kind": "login", "details": {"host": "the-internet.herokuapp.com"}}], text[:80])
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

            keychain = vault.Keychain()
            keychain.set("check", b"first")
            keychain.set("check", "pä\"ss".encode())
            check("the real Keychain", keychain.get("check") == "pä\"ss".encode())
            keychain.delete("check")
            check("and nothing stays there", keychain.get("check") is None)

        if "--no-model" not in sys.argv:
            steps, done = ask("Open https://the-internet.herokuapp.com/login and tell me the headline of the page after the sign-in")
            cards = done["agent"]["browser_actions"]
            check("a sign-in card in the chat", [c["kind"] for c in cards] == ["login"], done["answer"][:100])
            path = f"/browser-actions/{cards[0]['id']}/approve"
            wrong = client.post(path, json={"username": "tomsmith", "password": "not-this-one", "save": True})
            check("a wrong password is not saved", wrong.status_code == 409 and client.get("/vault").json() == {"logins": []}, wrong.text)
            right = client.post(path, json={"username": "tomsmith", "password": "SuperSecretPassword!", "save": True, "label": "Test"}).json()
            check("signed in, and saved", right.get("status") == "done" and [(x["domain"], x["username"]) for x in client.get("/vault").json()["logins"]] == [("the-internet.herokuapp.com", "tomsmith")], right)
            steps, done = ask(f"Approved. In the browser: {right['result']['summary']}\nContinue if there is more to do.", conversation_id=done["conversation_id"])
            check("the model goes on behind the sign-in", "Secure Area" in done["answer"], f"{[s['tool'] for s in steps]} {done['answer'][:200]!r}")
            with api.storage.db.connect() as conn:
                rows = json.dumps([[dict(r) for r in conn.execute(f"SELECT * FROM {t}").fetchall()] for t in ("messages", "local_agent_steps", "local_browser_actions", "local_logins")], default=str)
            check("the password is not in the database", "SuperSecret" not in rows and "not-this-one" not in rows)

            (saved,) = client.get("/vault").json()["logins"]
            check("Auto sign-in is off by default", saved["auto_sign_in"] is False)
            client.put(f"/vault/{saved['id']}", json={**{k: saved[k] for k in ("domain", "label", "username")}, "auto_sign_in": True})
            steps, done = ask("Open https://the-internet.herokuapp.com/login and tell me the headline of the page after the sign-in")
            check("Auto sign-in needs no click", done["agent"]["browser_actions"] == [] and "Secure Area" in done["answer"] and any("with Auto sign-in" in s["summary"] for s in steps), f"{steps} {done['answer'][:200]!r}")
            client.put(f"/vault/{saved['id']}", json={**{k: saved[k] for k in ("domain", "label", "username")}, "password": "not-this-one"})
            steps, done = ask("Open https://the-internet.herokuapp.com/login and tell me the headline of the page after the sign-in")
            check("a wrong password switches it off, and there is a card", [c["kind"] for c in done["agent"]["browser_actions"]] == ["login"] and client.get("/vault").json()["logins"][0]["auto_sign_in"] is False, done["answer"][:200])
            with api.storage.db.connect() as conn:
                rows = json.dumps([[dict(r) for r in conn.execute(f"SELECT * FROM {t}").fetchall()] for t in ("messages", "local_agent_steps", "local_browser_actions", "local_logins")], default=str)
            check("the password is still not in the database", "SuperSecret" not in rows and "not-this-one" not in rows)

            steps, done = ask("Open https://httpbin.org/forms/post and fill in the customer name Duke Dog and the delivery instructions 'Leave it at the door'. Don't submit it.")
            cards = done["agent"]["browser_actions"]
            texts = [f["text"] for c in cards for f in c["details"].get("fields", [])]
            check("one card for the texts of a form", [c["kind"] for c in cards] == ["draft"] and "Duke Dog" in texts and len(texts) == 2, f"{texts} {done['answer'][:120]!r}")
            result = client.post(f"/browser-actions/{cards[0]['id']}/approve", json={}).json()
            check("and they are filled in", result.get("status") == "done", result.get("result") or result)
            steps, done = ask("Now submit the order", conversation_id=done["conversation_id"])
            cards = done["agent"]["browser_actions"]
            check("submitting needs a card", [c["kind"] for c in cards] == ["click"] and "httpbin.org/post" not in Browser(desktop, []).browser_status()[0], done["answer"][:120])
            result = client.post(f"/browser-actions/{cards[0]['id']}/approve", json={}).json()
            check("and then it is submitted", result.get("status") == "done" and "Leave it at the door" in Browser(desktop, []).browser_snapshot()[0], result.get("result") or result)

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
        for login in client.get("/vault").json().get("logins", []):
            client.delete(f"/vault/{login['id']}")
        client.post("/desktop/reset")
        server.should_exit = True
        thread.join(30)
    print("Passed." if not failed else f"FAILED: {failed}")
    return 1 if failed else 0


def api_tools() -> list[dict]:
    from cortex_engine.core.local_agent import BROWSER_TOOLS

    return BROWSER_TOOLS


if __name__ == "__main__":
    sys.exit(main())
