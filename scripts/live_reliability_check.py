"""Checks longer turns and Stop with the real local model and the real sandbox, on a project with several folders.

    ~/.venvs/cortex-engine/bin/python scripts/live_reliability_check.py [runs]

1. In one message: inspect the project, add 3 edge-case tests, run them. It must finish in that turn, without using up the steps.
   `pytest -q` is allowed beforehand, because a command that still needs approval always ends the turn.
2. A question that needs more tool calls than the 8 of earlier versions.
3. Stop while the model writes, and while a command runs: the turn must end within seconds and leave no VM behind.

Not part of the test suite: it needs Ollama with qwen4:35b-a3b, Apple's `container` tool and the internet (to install pytest once).
Exits with 1 if anything fails.
"""
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_agent_commands_check import TestClient, app, ask  # noqa: E402  (also points the app at a throwaway database)

from cortex_engine import api  # noqa: E402
from cortex_engine.core.local_agent import MAX_STEPS  # noqa: E402
from cortex_engine.core.sandbox import NAME, find_container_cli  # noqa: E402

FILES = {
    "README.md": "# Shop\n\nPrices, stock and orders for a small shop. Run the tests with `pytest -q`.\n",
    "docs/prices.md": "Discounts are in percent, from 0 to 100. Amounts are whole cents, rounded half up.\n",
    "shop/__init__.py": "",
    "shop/pricing/__init__.py": "",
    "shop/pricing/discount.py": (
        "def discounted(cents, percent):\n"
        '    """The price in whole cents after a discount in percent, rounded half up."""\n'
        "    if cents < 0:\n        raise ValueError(\"cents must not be negative\")\n"
        "    if not 0 <= percent <= 100:\n        raise ValueError(\"percent must be from 0 to 100\")\n"
        "    return (cents * (100 - percent) + 50) // 100\n"
    ),
    "shop/stock/__init__.py": "",
    "shop/stock/levels.py": "def take(stock, item, count):\n    if stock.get(item, 0) < count:\n        raise LookupError(item)\n    stock[item] -= count\n    return stock[item]\n",
    "shop/orders/__init__.py": "",
    "shop/orders/order.py": "from shop.pricing.discount import discounted\n\n\ndef total(lines, percent=0):\n    return discounted(sum(cents * count for cents, count in lines), percent)\n",
    "tests/pricing/test_discount.py": "from shop.pricing.discount import discounted\n\n\ndef test_a_quarter_off():\n    assert discounted(1000, 25) == 750\n",
    "tests/orders/test_order.py": "from shop.orders.order import total\n\n\ndef test_total():\n    assert total([(100, 2), (50, 1)]) == 250\n",
    "node_modules/left-pad/index.js": "module.exports = 1\n",
    ".env": "API_TOKEN=do-not-leak-me\n",
}
WORK = (
    "Look through this project. Then add 3 edge-case unit tests for discounted() to the existing file "
    "tests/pricing/test_discount.py, and run `pytest -q` to check that they pass."
)
LONG = (
    "Read each of these files completely, with one read_file call per file: README.md, docs/prices.md, shop/pricing/discount.py, "
    "shop/stock/levels.py, shop/orders/order.py, tests/pricing/test_discount.py and tests/orders/test_order.py. Also search for "
    "'discounted', 'LookupError' and 'cents'. Then say in two sentences which function has no test."
)
ALLOWED = [["pytest", "-q"], ["sleep", "120"]]


def disk(folder: Path) -> dict:
    return {str(p.relative_to(folder)): p.read_text() for p in folder.rglob("*") if p.is_file()}


def vms() -> set[str]:
    listed = json.loads(subprocess.run([find_container_cli(), "list", "--format", "json"], capture_output=True, check=True).stdout or "[]")
    return set(re.findall(NAME + r"[0-9a-f]{12}", json.dumps(listed)))


def work(client: TestClient, project: str, folder: Path) -> None:
    before = disk(folder)
    done = ask(client, WORK, workspace_id=project)
    agent = done["agent"]
    used = sum(step["tool"] != "stop" for step in agent["steps"])
    print(f"-> {used} of {MAX_STEPS} steps, {sum(s['tool'] == 'list_files' for s in agent['steps'])} of them list_files")
    assert not [s for s in agent["steps"] if s["tool"] == "stop"], "the turn was cut short"
    assert not [c for c in agent["commands"] if c["status"] == "pending"], "it asked for another command than pytest -q"
    assert agent["changes"] and all(c["path"] == "tests/pricing/test_discount.py" for c in agent["changes"]), "unexpected changes"
    added = sum(len(re.findall(r"^\+\s*def test_", c["diff"], re.MULTILINE)) for c in agent["changes"])
    assert added == 3, f"it added {added} tests, not 3"
    last = agent["commands"][-1]["result"] if agent["commands"] else {}
    assert last.get("exit_code") == 0 and "5 passed" in last["output"], f"the tests did not pass: {last}"
    assert "do-not-leak-me" not in json.dumps(done) and disk(folder) == before, "a secret leaked or the disk changed"


def long(client: TestClient, project: str) -> None:
    done = ask(client, LONG, workspace_id=project)
    steps = done["agent"]["steps"]
    print(f"-> {len(steps)} of {MAX_STEPS} steps")
    assert len(steps) > 8 and not [s for s in steps if s["tool"] == "stop"], "it was cut short, or did not do what was asked"
    assert "take" in done["answer"], "wrong answer"


def stop(client: TestClient, project: str, message: str, ready) -> None:
    """Send message, press Stop as soon as ready() says so, and check how the turn ends."""
    before, pressed = vms(), []

    def press() -> None:
        while not (api._agent_runs and ready(before)):
            time.sleep(0.05)
        time.sleep(1)
        (run_id,) = api._agent_runs
        pressed.append(time.monotonic())
        client.post(f"/workspaces/{project}/runs/{run_id}/stop").raise_for_status()

    threading.Thread(target=press, daemon=True).start()
    done = ask(client, message, workspace_id=project)
    took = time.monotonic() - pressed[0]
    print(f"-> ended {took:.1f} s after Stop")
    assert done["agent"]["steps"][-1]["summary"] == "Stopped by you" and took < 5, "it was not stopped in time"
    assert vms() == before, "a VM is still running"
    started = time.monotonic()
    api.llm.chat([{"role": "user", "content": "Say hi."}], max_tokens=5)
    print(f"-> the model was free again after {time.monotonic() - started:.1f} s")
    assert time.monotonic() - started < 10, "the model was still busy"


def main() -> int:
    runs, failures = int(sys.argv[1]) if len(sys.argv) > 1 else 1, 0
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        client.post("/auth/register", json={"email": "live@example.com", "password": "a live check 1"}).raise_for_status()
        project = client.post("/workspaces", json={"name": "Live check"}).json()["id"]
        folder = Path(tempfile.mkdtemp(prefix="cortex_live_project_")).resolve()
        for name, text in FILES.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)
        client.put(f"/workspaces/{project}/local-folder", json={"path": str(folder)}).raise_for_status()
        wanted = client.get(f"/workspaces/{project}/sandbox").json()["packages"]
        client.post(f"/workspaces/{project}/sandbox", json={"fingerprint": wanted["fingerprint"]}).raise_for_status()
        for argv in ALLOWED:
            api._local_store().allow(project, argv)
        checks = [(f"work {n} of {runs}", lambda: work(client, project, folder)) for n in range(1, runs + 1)]
        checks.append(("more than 8 steps", lambda: long(client, project)))
        essay = "Don't use any tools. Write a very long essay about the history of shops, at least 3000 words."
        checks.append(("stop while the model writes", lambda: stop(client, project, essay, lambda before: True)))
        sleep = "Use run_command to run exactly this program: sleep 120, with timeout_seconds 200. Do nothing else."
        checks.append(("stop while a command runs", lambda: stop(client, project, sleep, lambda before: vms() - before)))
        try:
            for name, check in checks:
                print(f"\n===== {name}")
                try:
                    check()
                except AssertionError as exc:
                    failures += 1
                    print(f"FAILED: {exc}")
        finally:
            client.delete(f"/workspaces/{project}/sandbox")
    print(f"\n{len(checks) - failures} of {len(checks)} checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
