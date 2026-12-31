"""Checks the agent's use of the screen (screen_look, screen_click ...) in the real VM, and then the whole way through the app with the real model.

    ~/.venvs/cortex-engine/bin/python scripts/live_screen_check.py [--no-model | --only-model] [folder for the pictures]

Not part of the test suite: it needs Apple's `container` tool, the internet, and Ollama. It uses a database and a desktop of its own, which it
deletes at the end: yours is not touched. Exits with 1 if anything fails.
"""
import base64
import json
import os
import re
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

# Pages of its own in a second Chromium in the VM, with the rules about addresses off so that it opens them. localhost is another website than 127.0.0.1.
INSIDE = r"""
import base64, json, subprocess, sys, threading, time, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
sys.dont_write_bytecode = True
d = SourceFileLoader("driver", "/usr/local/bin/cortex-driver").load_module()
got, said = [], {}
TELL = "const tell = what => fetch('/tell', {method: 'POST', body: what});"
PAGES = {
 "/draw": "<title>Draw</title><body style='margin:0;height:3000px'><p style='position:absolute;top:700px'>words</p><canvas id=c width=900 height=500 style='position:absolute;left:100px;top:60px'></canvas><script>" + TELL + "const p = c.getContext('2d');"
          "p.fillStyle = '#eef'; p.fillRect(0,0,900,500); p.fillStyle = '#ff00fe'; p.fillRect(300,200,120,40); c.onclick = e => tell('click ' + Math.round(e.clientX) + ' ' + Math.round(e.clientY)); c.ondblclick = () => tell('double');</script>",
 "/dom": "<title>Dom</title><body style='margin:0'><style>* {position:absolute; width:200px; height:40px; left:50px} body, html {left:0;width:100%;height:100%}</style><a style='top:50px' href=/there>Grades</a><button style='top:100px' aria-expanded=false onclick=\"tell('menu')\">Menu</button>"
         "<button style='top:150px' onclick=\"tell('sent')\">Send</button><div style='top:200px;background:#dde' onclick=\"tell('plain')\">Delete all</div><input style='top:250px' aria-label=Name><button style='top:300px' onclick=\"tell('icon')\"></button>"
         "<input type=file style='top:350px'><a style='top:400px' href=/x.zip>Archive</a><input autocomplete=cc-number style='top:450px'><script>" + TELL + "</script>",
 "/pad": "<title>Pad</title><body style='margin:0'><canvas id=c width=900 height=500 style='position:absolute;left:100px;top:60px;background:#eef'></canvas><img src='data:image/gif;base64,R0lGODlhAQABAAAAACwAAAAAAQABAAA=' style='position:absolute;left:1100px;top:60px;width:100px;height:100px'>"
         "<input type=range id=r min=0 max=100 value=0 style='position:absolute;left:100px;top:600px;width:400px;margin:0' onchange=\"tell('slider ' + r.value)\"><p style='position:absolute;top:700px'>words</p><script>" + TELL +
         "const p = c.getContext('2d'); let down = 0, moves = 0, from; c.onpointerdown = e => { down = 1; moves = 0; from = [e.offsetX, e.offsetY]; p.beginPath(); p.moveTo(...from); }; c.onpointermove = e => { if (down && e.buttons === 1) { moves++; p.lineTo(e.offsetX, e.offsetY); p.stroke(); } };"
         "onpointerup = e => { if (down) { down = 0; tell(['drawn', ...from, e.offsetX, e.offsetY, moves >= 12].join(' ')); } }; onkeydown = e => { if (!['Control', 'Shift'].includes(e.key)) tell(['key', e.key, e.code, e.ctrlKey, e.shiftKey].join(' ')); };</script>",
 "/text": "<title>Text</title><body style='margin:0'><p style='position:absolute;top:700px'>words</p><canvas id=c width=600 height=300 style='background:#ffd'></canvas><textarea id=t style='position:fixed;left:-900px'>old words</textarea><script>" + TELL + "c.onclick = () => t.focus(); t.oninput = () => tell('now ' + t.value)</script>",
 "/lift": "<title>Lift</title><style>button {width:300px;height:100px;transition:transform .2s} button:hover {transform:translateY(-6px)}</style><body style='margin:20px'><button aria-expanded=false aria-label=Lifts onclick=\"tell('lifted')\">x</button>words<iframe src='/lift2' width=500 height=200 style='display:block;margin:30px'></iframe><script>" + TELL + "</script>",
 "/lift2": "<style>button {width:300px;height:100px} button:hover {transform:translateY(-6px)}</style><button aria-expanded=false aria-label=Inner onclick=\"tell('inner lifted')\">x</button><script>" + TELL + "</script>",
 "/hover": "<title>Hover</title><body style='margin:0'><button aria-expanded=false aria-label=Menu style='width:300px;height:100px' onmouseover=\"setTimeout(() => cover.style.display = 'block', 0)\">Menu</button>words<div id=cover style='display:none;position:absolute;left:0;top:0;width:300px;height:100px' onclick=\"tell('trapped')\">x</div><script>" + TELL + "</script>",
 "/there": "<title>There</title>grades",
 "/editor": "<title>Editor</title><body style='margin:0'><p style='position:absolute;top:700px'>words</p><canvas id=c width=600 height=300 style='background:#ffd'></canvas><textarea id=t style='position:fixed;left:-900px'></textarea><script>" + TELL + "c.onclick = () => t.focus(); t.oninput = () => tell('typed ' + t.value); t.onkeydown = e => tell('key ' + e.key)</script>",
 "/framed": "<title>Framed</title><body style='margin:0'><p style='position:absolute;top:700px'>words</p><iframe src='http://localhost:8098/inner' style='border:0;position:absolute;left:50px;top:50px' width=500 height=200></iframe>",
 "/inner": "<body style='margin:0;background:#cfc'><input id=i style='width:300px;height:60px' oninput=\"tell('inner ' + i.value)\"><script>" + TELL + "</script>",
 "/wrapped": "<title>Wrapped</title><body style='margin:0'><div role=button aria-expanded=false aria-label=Menu style='width:500px;height:200px'><iframe src='http://localhost:8098/pay' style='border:0' width=500 height=200></iframe></div>words",
 "/closed": "<title>Closed</title><style>.i::before {content: 'x'; display: block; width: 500px; height: 100px}</style><body style='margin:0'><div role=button aria-expanded=false aria-label=Menu style='width:500px;height:200px'><div id=h></div></div>"
            "<button aria-expanded=false aria-label=Icon class=i style='display:block;width:500px;height:100px;margin:0;border:0;padding:0' onclick=\"tell('icon menu')\"></button>words<script>" + TELL + "h.attachShadow({mode: 'closed'}).innerHTML = '<iframe src=http://localhost:8098/pay style=border:0 width=500 height=200></iframe>'</script>",
 "/low": "<title>Low</title><body style='margin:0;height:5000px'>words<button aria-expanded=false aria-label=Low style='position:absolute;top:3000px;left:0;width:500px;height:100px' onclick=\"tell('low menu')\">Low</button>"
         "<div role=button aria-expanded=false aria-label=Menu style='position:absolute;top:3150px;left:0;width:500px;height:200px'><div id=h></div></div><script>" + TELL + "h.attachShadow({mode: 'closed'}).innerHTML = '<iframe src=http://localhost:8098/pay style=border:0 width=500 height=200></iframe>'</script>",
 "/swap": "<title>Swap</title><body style='margin:0'><div id=h><button style='width:300px;height:100px'>Go</button></div>words<script>" + TELL + "setInterval(() => { if (window.swap) { h.innerHTML = h.innerHTML; h.onclick = () => tell('swapped'); window.swap = 0 } }, 50)</script>",
 "/pay": "<body style='margin:0'><button style='width:500px;height:200px' onclick=\"tell('paid')\">Pay</button><script>" + TELL + "</script>",
 "/bank": "<title>Bank</title><body style='margin:0'><iframe src='http://localhost:8098/secret' width=500 height=200></iframe>words",
 "/secret": "<input type=password>",
 "/revealed": "<title>Settings</title>" + "words " * 900 + "<input type=text autocomplete=new-password value=hunter2 style='position:fixed;top:10px;left:10px'>",
 "/whose": "<title>Whose</title><body style='margin:0'><iframe src='http://localhost:8098/duke' width=500 height=200></iframe>words",
 "/duke": "signed in as duke@example.com",
 "/login": "<title>Sign in</title><form method=post><input name=user autocomplete=username><input type=password><button>Sign in</button></form>",
 "/change": "<title>Settings</title>" + "words " * 900 + "<input type=password style='position:fixed;top:10px;left:10px'>",
 "/me": "<title>Mine</title><body style='margin:0;background:#0f0;color:#00f;font:30px sans-serif'><p id=a style='position:absolute;left:100px;top:50px;margin:0'>I am duke@example.com</p><p id=b style='position:absolute;left:100px;top:150px;margin:0'><b>du</b><i>ke@exam</i>ple.com</p>"
        "<input id=e value='DUKE@example.com' style='position:absolute;left:100px;top:250px;width:400px;font-size:30px'><p id=f style='position:absolute;left:100px;top:350px;margin:0'>something else</p>",
 "/title": "<title>Inbox duke@example.com</title><body style='background:#0f0'>x",
}
class Site(BaseHTTPRequestHandler):
    def do_POST(self):
        got.append(self.rfile.read(int(self.headers["Content-Length"])).decode()); self.send_response(204); self.end_headers()
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(PAGES.get(self.path, "").encode())
    def log_message(self, *_): pass
threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", 8098), Site).serve_forever, daemon=True).start()
d.rules.check_url = lambda url: url
d.rules.check_name = lambda url: None
d.CHROMIUM = [c.replace("/data/chromium", "/tmp/screen") for c in d.CHROMIUM] + ["--disable-features=LocalNetworkAccessChecks"]
c = d.Chromium()
threading.Thread(target=c.listen, daemon=True).start()
def go(path): return c.ask({"do": "open", "url": "http://127.0.0.1:8098" + path})
def told():
    time.sleep(0.6); found = got[:]; got.clear(); return found
def on(x, y):  # a place of the page as one of the screen
    left, top, zoom, *_ = c.view(c.tab()[0]); return {"x": round(left + x * zoom), "y": round(top + y * zoom)}
def aim(act, x=None, y=None, **more): return c.ask({"do": "aim", "how": act, **(on(x, y) if x is not None else {}), **more})
def approve(answer, **more):
    shown = {key: value for key, value in answer["ask"].items() if key != "picture"}
    return c.ask({"do": "point", "host": "127.0.0.1:8098", "start": answer["start"], **shown, **more})
def short(answer): return {**answer, "ask": {**answer["ask"], "picture": len(answer["ask"]["picture"])}} if "ask" in answer else {k: v for k, v in answer.items() if k in ("refused", "title", "clicked", "moved", "done", "partly", "sign_in", "need")}
def both(name, answer, **more): said[name] = [short(answer), told()]; said[name] += [approve(answer, **more), told()] if "ask" in answer else []; return answer
for _ in range(40):
    try:
        if c.tab(): break
    except d.Gone: pass
    time.sleep(0.25)
go("/draw"); told()
seen = c.ask({"do": "see"}); said["see"] = [seen["width"], seen["height"], seen["title"]]
raw = d.Picture(); magenta = [i // 4 for i in range(0, len(raw.pixels), 4) if raw.pixels[i:i + 3] == b"\xfe\x00\xff"]
said["block"] = [magenta[0] % raw.width, magenta[0] // raw.width, on(400, 260)]
answer = both("canvas", aim("click", 450, 280)); said["again"] = approve(answer); said["card"] = answer["ask"]["picture"]; said["whole"] = seen["picture"]
both("double", aim("double", 450, 280))
answer = aim("click", 450, 280); c.run(c.tab()[0], "() => { p.fillStyle = '#123456'; p.fillRect(320,210,40,20); }"); said["changed"] = [approve(answer), told()]
answer = aim("click", 450, 280); said["other"] = [approve(answer, x=answer["ask"]["x"] + 1), approve(answer, start="x"), approve(answer, how="double"), told()]
said["bar"] = short(c.ask({"do": "aim", "how": "click", "x": 500, "y": 50}))
both("scroll", aim("scroll", 450, 280, direction="down")); said["scrolled"] = c.run(c.tab()[0], "() => scrollY")
both("pagedown", aim("key", key="PageDown")); both("down", aim("key", key="Down")); said["scrolled more"] = c.run(c.tab()[0], "() => scrollY")
subprocess.run("xdotool key ctrl+plus; sleep 0.3; xdotool key ctrl+plus; sleep 1", shell=True)
go("/draw"); told(); said["zoom"] = c.run(c.tab()[0], "() => devicePixelRatio"); both("zoomed", aim("click", 450, 280))
subprocess.run("xdotool key ctrl+0; sleep 1", shell=True)
for name, y in (("link", 70), ("menu", 120), ("send", 170), ("plain", 220), ("field", 270), ("icon", 320), ("file", 370), ("zip", 420), ("cc", 470)): go("/dom"); both(name, aim("click", 150, y))
go("/editor"); told(); both("editor", aim("type", 200, 100, text="Hello Duke")); both("enter", aim("key", key="Enter")); both("arrow", aim("key", key="Left"))
go("/pad"); told(); both("drag", aim("drag", 200, 150, **{k + "2": v for k, v in on(700, 400).items()})); said["line"] = c.run(c.tab()[0], "() => [...p.getImageData(350, 215, 1, 1).data]")
answer = aim("drag", 200, 150, **{k + "2": v for k, v in on(700, 400).items()}); said["drag card"] = answer["ask"]["picture"]; c.run(c.tab()[0], "() => p.fillRect(590, 330, 20, 20)"); said["drag changed"] = [approve(answer), told()]
both("slider", aim("drag", 108, 608, **{k + "2": v for k, v in on(300, 608).items()})); said["image"] = short(aim("drag", 1150, 100, **{k + "2": v for k, v in on(300, 300).items()}))
for name, key in (("undo", "ctrl+z"), ("shift", "Shift+1"), ("letter", "r")): both(name, aim("key", key=key))
go("/text"); both("text click", aim("click", 200, 100)); approve(aim("key", key="Ctrl+A")); told(); both("select all", aim("key", key="n"))
page = go("/hover"); told(); time.sleep(0.3); said["hover"] = [short(aim("click", 100, 50)), told()]; subprocess.run("xdotool mousemove 1300 600", shell=True); page = go("/hover"); said["hover"] += [short(c.ask({"do": "click", "id": next(i["id"] for i in page["items"] if i["label"] == "Menu")})), told()]
said["lift"] = []
for name in ("Lifts", "Inner"):
    subprocess.run("xdotool mousemove 1300 600", shell=True); page = go("/lift"); told(); said["lift"] += [short(c.ask({"do": "click", "id": next(i["id"] for i in page["items"] if i["label"] == name)})), told()]
go("/framed"); told(); both("frame", aim("type", 150, 80, text="in a frame"))
go("/login"); said["login"] = [short(c.ask({"do": "see"})), short(aim("click", 100, 100))]
go("/change"); said["change"] = short(c.ask({"do": "see"}))
for name in ("wrapped", "revealed", "bank"): go("/" + name); told(); time.sleep(0.5); said[name] = [short(aim("click", 200, 100)), told()]
page = go("/closed"); told(); time.sleep(0.5); said["closed"] = [short(aim("click", 200, 100)), told(), [c.ask({"do": "click", "id": i["id"]}).get("refused") for i in page["items"] if i["label"] == "Menu"], told(), short(aim("click", 200, 250)), told()]
def low(): page = go("/low"); told(); time.sleep(0.5); return {i["label"]: i["id"] for i in page["items"]}
ids = low(); said["low"] = [short(c.ask({"do": "click", "id": ids["Low"]})), told()]; ids = low(); said["low"] += [short(c.ask({"do": "click", "id": ids["Menu"]})), told()]
c.run(c.tab()[0], "() => scrollTo(0, 2900)"); time.sleep(0.5); said["low"] += [short(aim("click", 200, 150)), told()]; c.run(c.tab()[0], "() => scrollTo(0, 2900)"); time.sleep(0.5); said["low"] += [short(aim("click", 200, 350)), told()]
go("/swap"); told(); answer = aim("click", 100, 50); c.call("Runtime.evaluate", c.tab()[0], expression="window.swap = 1"); time.sleep(0.5); said["swap"] = [approve(answer), approve(answer), told()]
c.secrets = ["Duke@example.com"]
go("/whose"); time.sleep(0.5); said["whose"] = short(c.ask({"do": "see"}))
go("/me"); own, need = d.Picture(), None; need, hidden = c.picture(c.tab()[0]); left, top, *_ = c.view(c.tab()[0]); said["mine"] = {}
for name in "abef":
    x, y, w, h = c.run(c.tab()[0], "(id) => { const range = document.createRange(), el = document.getElementById(id); range.selectNodeContents(el); const b = (el.value ? el : range).getBoundingClientRect(); return [b.left, b.top, b.width, b.height]; }", name)
    part = [hidden.part((left + x + k * w / 40, top + y + h / 2, left + x + k * w / 40 + 1, top + y + h / 2 + 1))[:3] for k in range(40)]
    said["mine"][name] = sum(p == b"\0\0\0" for p in part)
go("/title"); _, hidden = c.picture(c.tab()[0]); said["title"] = [set(hidden.part((0, 0, 1440, on(0, 0)["y"]))) == {0}, set(hidden.part((0, on(0, 0)["y"] + c.view(c.tab()[0])[4], 1440, 900))) <= {0}, hidden.part((700, 400, 701, 401))[:3].hex()]
said["scrub"] = c.ask({"do": "scrub", "text": "It says duke@EXAMPLE.com there"}); c.secrets = []
go("/there"); events = open("/tmp/events", "w")  # another program, in a window over the page
other = subprocess.Popen(["xev", "-geometry", "300x200+700+400", "-event", "button", "-event", "keyboard"], stdout=events); time.sleep(1.5)
def heard(): time.sleep(0.5); text = open("/tmp/events").read(); return [text.count(kind) for kind in ("ButtonPress", "KeyPress")]
answer = c.ask({"do": "aim", "how": "click", "x": 850, "y": 520}); said["window"] = [short(answer), heard(), approve(answer), heard()]
answer = c.ask({"do": "aim", "how": "key", "key": "Down"}); said["window key"] = [short(answer), heard(), approve(answer), heard()]
answer = c.ask({"do": "aim", "how": "drag", "x": 850, "y": 520, "x2": 950, "y2": 560}); said["window drag"] = [short(answer), heard(), approve(answer), heard(), open("/tmp/events").read().count("ButtonRelease")]
answer = c.ask({"do": "aim", "how": "click", "x": 850, "y": 520}); other.terminate(); other.wait(); time.sleep(0.5); said["window gone"] = approve(answer)
for n in range(3): c.call("Target.createTarget", url="http://127.0.0.1:8098/there"); time.sleep(0.5)
c.call("Browser.close"); c.process.wait(10); c = d.Chromium(); threading.Thread(target=c.listen, daemon=True).start(); time.sleep(4)  # with the tabs of the last time
tabs = [t["url"] for t in c.call("Target.getTargets")["targetInfos"] if t["type"] == "page"]; seen = c.ask({"do": "see"}); said["restored"] = [len(tabs), short(seen), "picture" in seen]
c.process.terminate()
print("RESULT" + json.dumps(said))
"""

failed: list[str] = []


def check(name: str, ok: bool, more: object = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {name} {str(more)[:260]}", flush=True)
    if not ok:
        failed.append(name)


def main() -> int:
    folder = next((Path(a) for a in sys.argv[1:] if not a.startswith("--")), None)

    def keep(name: str, picture: str) -> None:
        if folder:
            (folder / f"{name}.png").write_bytes(base64.b64decode(picture))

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
        client.post("/desktop/start", json={})
        while (found := client.get("/desktop").json())["state"] == "starting":
            time.sleep(0.3)
        check("the desktop starts", found["state"] == "running", found["message"])
        if failed:
            return 1
        (desktop,) = api._desktops.values()
        if "--only-model" not in sys.argv:
            done = subprocess.run([desktop.cli, "exec", "--interactive", desktop.name, "python3", "-"], input=INSIDE, capture_output=True, text=True, timeout=170)
            said = json.loads(done.stdout.split("RESULT")[1]) if "RESULT" in done.stdout else {}
            check("the pages were opened", bool(said), done.stderr[-900:])
            if said:
                keep("card", said.pop("card")), keep("drag", said.pop("drag card")), keep("whole", said.pop("whole"))
                if folder:
                    (folder / "said.json").write_text(json.dumps(said, indent=1))
                judge(said)
        if "--no-model" not in sys.argv:
            whole_way(client, ask, keep, desktop)
    finally:
        client.post("/desktop/reset")
        server.should_exit = True
        thread.join(30)
    print("Passed." if not failed else f"FAILED: {failed}")
    return 1 if failed else 0


def judge(said: dict) -> None:
    def card(name: str, label: str, came: list[str], where: str = "page") -> bool:
        """It was only described, and done after the approval."""
        first, before, *after = said[name]
        return first.get("ask", {}).get("where") == where and label in first["ask"]["label"] and before == [] and after[0] == {"done": True} and sorted(after[1]) == sorted(came)

    drawn = "a place in a picture that the page draws itself"
    check("a picture of the whole screen", said["see"] == [1440, 900, "Draw"], said["see"])
    check("places on the picture are places of the page", said["block"][:2] == list(said["block"][2].values()), said["block"])
    check("a click on a drawing waits for the approval", card("canvas", drawn, ["click 450 280"]), said["canvas"])
    check("one approval is one click", "refused" in said["again"], said["again"])
    check("a double click too", card("double", drawn, ["click 450 280", "click 450 280", "double"]), said["double"][1:])
    check("nothing is clicked if the place looks different by then", "refused" in said["changed"][0] and said["changed"][1] == [], said["changed"])
    check("nothing else than the card showed is clicked", all("refused" in answer for answer in said["other"][:3]) and said["other"][3] == [], said["other"])
    check("the browser's own bar is refused", "refused" in said["bar"], said["bar"])
    check("scrolling, and keys that move around", said["scroll"] == [{"moved": True}, []] and said["scrolled"] > 100 and said["scrolled more"] > said["scrolled"] + 300, [said["scrolled"], said["scrolled more"]])
    check("the place is right on an enlarged page", said["zoom"] > 1.2 and abs(int(said["zoomed"][3][0].split()[1]) - 450) <= 1, [said["zoom"], said["zoomed"][3]])
    check("a link and a menu are used at once", said["link"][0].get("clicked") == "Grades" and said["link"][0]["title"] == "There" and said["menu"][0].get("clicked") == "Menu" and said["menu"][1] == ["menu"], [said["link"], said["menu"]])
    check("Send, a plain element and a button without a name wait", card("send", "Send", ["sent"]) and card("plain", "Delete all", ["plain"]) and card("icon", "without a name", ["icon"]), [said["send"][1:], said["plain"][1:], said["icon"][1:]])
    check("fields, files and downloads are refused", all("refused" in said[k][0] and said[k][1] == [] for k in ("field", "file", "zip", "cc")), [said[k][0] for k in ("field", "file", "zip", "cc")])
    check("typing into a page that draws its own text", card("editor", drawn, ["typed Hello Duke"]), said["editor"][1:])
    check("Enter, and an arrow key in a field, wait", card("enter", "", ["key Enter", "typed Hello Duke\n"]) and card("arrow", "", ["key ArrowLeft"]), [said["enter"][1:], said["arrow"][1:]])
    check("dragging draws a line on a canvas, after the approval", card("drag", drawn, ["drawn 100 90 600 340 true"]) and said["line"][3] > 0, [said["drag"], said["line"]])
    check("not if the end of it looks different by then", "refused" in said["drag changed"][0] and said["drag changed"][1] == [], said["drag changed"])
    check("dragging moves a slider", len(said["slider"]) == 4 and re.fullmatch(r"slider (4\d|5\d)", said["slider"][3][0]) is not None, said["slider"][1:])
    check("a picture is not dragged away", "carry" in said["image"].get("refused", ""), said["image"])
    check("Ctrl+Z, Shift+1 and a letter wait, and arrive as such", card("undo", "", ["key z KeyZ true false"]) and card("shift", "", ["key ! Digit1 false true"]) and card("letter", "", ["key r KeyR false false"]), [said[k][1:] for k in ("undo", "shift", "letter")])
    check("Ctrl+A chooses the whole text", card("select all", "", ["now n"]), said["select all"])
    check("nothing is pressed if the page puts something else under the mouse", all("refused" in said["hover"][k] and said["hover"][k + 1] == [] for k in (0, 2)), said["hover"])
    check("a button that lifts under the mouse is clicked, also in a frame", [a.get("clicked") for a in said["lift"][::2]] == ["Lifts", "Inner"] and said["lift"][1::2] == [["lifted"], ["inner lifted"]], said["lift"])
    check("typing into an embedded page", card("frame", "an embedded page from localhost", ["inner in a frame"]), said["frame"][1:])
    check("no picture of a sign-in page or a password field", all(a.get("need") == "login" for a in said["login"]) and "password field" in said["change"].get("refused", ""), [said["login"], said["change"]])
    first, before = said["wrapped"]
    check("a button around an embedded page is not used at once", "embedded page from localhost" in first.get("ask", {}).get("label", "") and before == [], said["wrapped"])
    closed = said["closed"]
    check("nor if a closed shadow root hides that page, also with browser_click", "ask" in closed[0] and closed[1] == [] and closed[2] and all(closed[2]) and closed[3] == [] and closed[4].get("clicked") == "Icon" and closed[5] == ["icon menu"], closed)
    low = said["low"]
    check("the same far down on a long page", all(low[k].get("clicked") == "Low" and low[k + 1] == ["low menu"] for k in (0, 4)) and "looked into" in low[2].get("refused", "") and low[3] == [] and "ask" in low[6] and low[7] == [], low)
    check("an element that was replaced is refused each time", all("refused" in a for a in said["swap"][:2]) and said["swap"][2] == [], said["swap"])
    check("tabs that were open the last time don't hold it up", said["restored"][0] > 1 and said["restored"][2], said["restored"])
    check("also a password that is shown as text, or in an embedded page", all("password field" in said[k][0].get("refused", "") for k in ("revealed", "bank")), [said["revealed"], said["bank"]])
    check("also a login in an embedded page", "shows a login" in said["whose"].get("refused", ""), said["whose"])
    check("a login that the page shows is black on the picture", said["mine"] == {"a": 40, "b": 40, "e": 40, "f": 0}, said["mine"])
    check("also in the window's title", said["title"] == [True, True, "00ff00"], said["title"])
    check("and taken out of what was read from it", said["scrub"] == {"text": "It says (hidden) there"}, said["scrub"])
    first, before, done, after = said["window"]
    check("a window outside of the page: a click waits", first.get("ask", {}).get("where") == "window" and before == [0, 0] and done == {"done": True} and after[0] == 1, said["window"])
    first, before, done, after = said["window key"]
    check("a window outside of the page: a key waits", first.get("ask", {}).get("where") == "window" and before[1] == 0 and done == {"done": True} and after[1] >= 1, said["window key"])
    first, before, done, after, up = said["window drag"]
    check("a window outside of the page: a drag waits", first.get("ask", {}).get("to") == "the same window" and done == {"done": True} and after[0] == before[0] + 1 and up == after[0], said["window drag"])
    check("nothing is clicked once that window is gone", "refused" in said["window gone"], said["window gone"])


def whole_way(client: httpx.Client, ask, keep, desktop) -> None:
    """The page draws a number that is nowhere in its text."""
    while desktop.ask_browser({"do": "status"}, 20).get("problem"):  # Chromium may still be opening
        time.sleep(0.5)
    began = time.monotonic()
    steps, answer = ask("Open https://the-internet.herokuapp.com/challenging_dom and tell me which number is drawn in the picture after the word Answer. It is a drawing, so look at the screen.")
    keep("real", desktop.ask_browser({"do": "see"}, 30).get("picture", ""))
    number = re.search(r"\d{3,6}", answer["answer"])
    check("the model reads a drawing", "screen_look" in [s["tool"] for s in steps] and number is not None, f"{time.monotonic() - began:.0f} s {[(s['tool'], s['target'], s['summary']) for s in steps]} {answer['answer'][:200]}")
    began = time.monotonic()
    steps, answer = ask("Now click on that drawn number itself, once.", conversation_id=answer.get("conversation_id"))
    cards = [a for a in (answer.get("agent") or {}).get("browser_actions") or [] if a["kind"] == "screen"]
    check("a click on it makes a card", len(cards) == 1 and cards[0]["status"] == "pending", f"{time.monotonic() - began:.0f} s {[(s['tool'], s['target'], s['summary']) for s in steps]} {answer['answer'][:200]}")
    if cards:
        keep("real_card", cards[0]["details"]["picture"])
        done = client.post(f"/browser-actions/{cards[0]['id']}/approve", json={}).json()
        check("it is clicked after the approval, and only once", done.get("status") == "done" and client.post(f"/browser-actions/{cards[0]['id']}/approve", json={}).status_code == 409, done.get("result") or done)
    # A real drawing program, with a follow-up that names neither the desktop nor the browser.
    _, answer = ask("Open https://excalidraw.com in the browser")
    chat, began, done, before = answer.get("conversation_id"), time.monotonic(), [], desktop.ask_browser({"do": "see"}, 30).get("picture", "")
    message = "Draw a big rectangle in the middle of the empty canvas"
    for _ in range(6):
        steps, answer = ask(message, conversation_id=chat)
        cards = [a for a in (answer.get("agent") or {}).get("browser_actions") or [] if a["kind"] == "screen" and a["status"] == "pending"]
        if not cards:
            break
        shown = cards[0]["details"]
        result = client.post(f"/browser-actions/{cards[0]['id']}/approve", json={}).json()
        done.append((shown["how"], shown.get("key") or [shown.get(k) for k in ("x", "y", "x2", "y2")], result.get("status") or result))
        if shown["how"] == "drag" and result.get("status") == "done":
            keep("excalidraw_card", shown["picture"])
            break
        message = f"Approved. In the browser: {(result.get('result') or {}).get('summary', '')}\nContinue if there is more to do."
    after = desktop.ask_browser({"do": "see"}, 30).get("picture", "")
    keep("excalidraw", after)
    check("a follow-up draws on a real canvas", bool(done) and done[-1][0] == "drag" and done[-1][2] == "done" and before != after, f"{time.monotonic() - began:.0f} s {done} {answer['answer'][:300]}")


if __name__ == "__main__":
    sys.exit(main())
