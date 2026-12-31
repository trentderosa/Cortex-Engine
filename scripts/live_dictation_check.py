"""Checks Dictate for real on this Mac: the speech model, and the page in Chrome with a spoken file as its microphone.

Usage: ~/.venvs/cortex-engine/bin/python scripts/live_dictation_check.py
Needs scripts/setup_dictation.py and Google Chrome. The sentence is spoken by macOS (`say`). The model also runs once in a process
that macOS allows no network at all, libraries included; in the app, Python's own connections to other computers fail. Uses a database and a browser profile of its own.
"""
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

WORK = tempfile.TemporaryDirectory(prefix="cortex-dictation-", ignore_cleanup_errors=True)
FOLDER = Path(WORK.name)
os.environ.update(CORTEX_SKIP_DOTENV="1", DB_PATH=str(FOLDER / "check.db"), LOCAL_ONLY="true", LLM_PROVIDER="ollama", OLLAMA_BASE_URL="http://127.0.0.1:9", LIVE_UPDATE_ENABLED="false", RUN_UPDATER_IN_API="false")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uvicorn  # noqa: E402
import websockets  # noqa: E402

from cortex_engine import api  # noqa: E402

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SENTENCE = "Rename the function in the calculator module, write a pytest for negative numbers, and open a pull request."
WORDS = ("rename the function", "calculator", "pytest", "negative numbers", "pull request")
outside: list = []
problems: list[str] = []


def check(name: str, passed: bool, shown: object = "") -> None:
    print("ok  " if passed else "FAIL", name, shown, flush=True)
    if not passed:
        problems.append(name)


def only_this_computer() -> None:
    real = socket.socket.connect

    def connect(self, address):
        if self.family != socket.AF_UNIX and address[0] not in ("127.0.0.1", "::1", "localhost"):
            outside.append(address)
            raise OSError("no connections to other computers in this check")
        return real(self, address)

    socket.socket.connect = connect
    socket.getaddrinfo = lambda host, *a, _real=socket.getaddrinfo, **k: _real(host, *a, **k) if host in ("127.0.0.1", "::1", "localhost") else outside.append(host) or (_ for _ in ()).throw(OSError("no lookups in this check"))


def right(text: str) -> bool:
    return all(word in text.lower() for word in WORDS)


async def in_chrome(url: str, spoken: Path) -> None:
    port = socket.create_server(("127.0.0.1", 0))
    number = port.getsockname()[1]
    port.close()
    browser = subprocess.Popen(
        [CHROME, "--headless=new", f"--remote-debugging-port={number}", f"--user-data-dir={FOLDER / 'chrome'}", "--no-first-run", "--disable-background-networking", "--disable-features=AudioServiceSandbox,AudioServiceOutOfProcess", "--use-fake-device-for-media-stream",
         "--use-fake-ui-for-media-stream", f"--use-file-for-fake-audio-capture={spoken}%noloop", "--autoplay-policy=no-user-gesture-required", "--window-size=1200,800", url],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{number}/json") as reply:
                    pages = [p for p in json.load(reply) if p["type"] == "page"]
                if pages:
                    break
            except OSError:
                pass
            await asyncio.sleep(0.1)
        async with websockets.connect(pages[0]["webSocketDebuggerUrl"], max_size=None) as page:
            count = 0

            async def ask(method, **params):
                nonlocal count
                count += 1
                await page.send(json.dumps({"id": count, "method": method, "params": params}))
                while (reply := json.loads(await page.recv())).get("id") != count:
                    pass
                return reply["result"]

            async def run(code):
                return (await ask("Runtime.evaluate", expression=code, awaitPromise=True, returnByValue=True))["result"].get("value")

            async def until(code, seconds=30):
                end = time.monotonic() + seconds
                while not (value := await run(code)) and time.monotonic() < end:
                    await asyncio.sleep(0.1)
                return value

            async def picture(name):
                import base64

                if len(sys.argv) > 1:
                    Path(sys.argv[1], name).write_bytes(base64.b64decode((await ask("Page.captureScreenshot"))["data"]))

            check("the page shows Dictate", await until("dictateBtnEl.offsetWidth > 0"))
            await run("(promptEl.value = 'Hello.', dictateBtnEl.click())")
            check("it records", await until("document.getElementById('dictation').classList.contains('recording')"), await run("document.getElementById('dictationText').textContent"))
            await picture("recording.png")
            await asyncio.sleep(8)
            await run("document.getElementById('dictationStopBtn').click()")
            text = await until("!dictation && promptEl.value !== 'Hello.' && promptEl.value")
            check("the message has what was said", bool(text) and text.startswith("Hello. ") and right(text), repr(text or await run("document.getElementById('dictationText').textContent")))
            await picture("text.png")
            check("nothing was sent to the chat", await run("chatEl.querySelectorAll('.user').length === 0"))
    finally:
        browser.terminate()
        browser.wait(20)


def main() -> None:
    subprocess.run(["say", "-o", str(FOLDER / "a.aiff"), SENTENCE], check=True)
    spoken = FOLDER / "a.wav"
    subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@48000", str(FOLDER / "a.aiff"), str(spoken)], check=True)
    alone = "import sys; from cortex_engine.core.speech import Dictation; print(Dictation().transcribe(open(sys.argv[1], 'rb').read(), 'audio/wav'))"
    done = subprocess.run(["sandbox-exec", "-p", "(version 1)(allow default)(deny network*)", sys.executable, "-c", alone, str(spoken)], capture_output=True, text=True, cwd=Path(__file__).resolve().parent.parent)
    check("the model without any network", right(done.stdout), repr(done.stdout.strip() or done.stderr[-300:]))
    only_this_computer()
    for name in ("first, with loading the model", "second"):
        start = time.monotonic()
        text = api.dictation.transcribe(spoken.read_bytes(), "audio/wav")
        check(f"the model, {name}", right(text), f"{time.monotonic() - start:.1f}s {text!r}")
    server = uvicorn.Server(uvicorn.Config(api.app, port=0, log_config=None, lifespan="off"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    files = set(Path(tempfile.gettempdir()).iterdir())
    asyncio.run(in_chrome(f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/", spoken))
    left = [p.name for p in set(Path(tempfile.gettempdir()).iterdir()) - files if p.suffix in (".webm", ".wav", ".mp4")]
    check("no recording was left behind", not left, left)
    check("the app connected to no other computer", not outside, outside)
    server.should_exit = True


if __name__ == "__main__":
    main()
    WORK.cleanup()
    print("FAILED: " + ", ".join(problems) if problems else "All passed.")
    sys.exit(bool(problems))
