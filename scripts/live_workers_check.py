"""Checks the workers with the real local model, the real sandbox and the real GitHub: one message in Auto mode, no clicks.

    ~/.venvs/cortex-engine/bin/python scripts/live_workers_check.py [--short]

1. A question stays in one conversation. 2. Stop ends the worker that is active, and nobody comes after it. 3. A feature with several requirements goes
through Planner, Coder, Tester and Reviewer up to the merge, and this script then tries the merged code itself. --short leaves out the third.
It merges into a branch of its own in trentderosa/cortex-git-live-check, see live_merge_check.py. While it runs it asks Ollama which models are
loaded. Exits with 1 if anything fails.
"""
import json
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from live_merge_check import REPO, TestClient, app, check, on_github, out, own_base  # noqa: E402

from cortex_engine import api  # noqa: E402

TRY = """
import calc
assert calc.add(2, 3) == 5 and calc.subtract(2, 3) == -1 and calc.multiply(2, 3) == 6 and calc.divide(6, 3) == 2
try:
    calc.divide(1, 0)
except ValueError:
    print("works")
"""


def ask(client: TestClient, message: str, stop_at: str = "", **where) -> tuple[dict, list[str]]:
    """(the end of the answer, the workers as they were shown while it ran). stop_at: click Stop as soon as this worker is at work."""
    started, stages, done, run_id, at = time.time(), [], {}, "", time.time()
    print(f"\n> {message}")
    with client.stream("POST", "/chat/stream", json={"message": message, **where}) as response:
        response.raise_for_status()
        kind = ""
        for line in response.iter_lines():
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
                if kind == "meta":
                    run_id = data["run_id"]
                elif kind == "step":
                    print(f"  {time.time() - at:4.0f}s {'ok  ' if data['ok'] else 'FAIL'} {data['tool']} {data['target']} - {data['summary']}", flush=True)
                    at = time.time()
                    if data["tool"] == "worker":
                        stages.append(data["target"])
                        if data["target"] == stop_at:
                            threading.Timer(3, lambda: api._agent_runs[run_id][1].stop()).start()  # the test client can't send a second request meanwhile
                elif kind in ("done", "error"):
                    done = data
                    check(kind == "done", f"the turn failed: {data}")
    print(f"{done['answer']}\n[{time.time() - started:.0f}s]")
    return done, stages


def watch(most: list[int], over: threading.Event) -> None:
    while not over.wait(2):
        try:
            most.append(len(httpx.get("http://127.0.0.1:11434/api/ps", timeout=5).json()["models"]))
        except httpx.HTTPError:
            pass


def work(client: TestClient, base: str, short: bool) -> None:
    folder = Path(tempfile.mkdtemp(prefix="cortex_live_workers_")).resolve() / "calc"
    out("gh", "repo", "clone", REPO, str(folder), "--", "-q", "--branch", base)
    project = client.post("/workspaces", json={"name": "Live check"}).json()["id"]
    try:
        client.put(f"/workspaces/{project}/local-folder", json={"path": str(folder)}).raise_for_status()
        client.post(f"/workspaces/{project}/github", json={"repo": REPO}).raise_for_status()
        wanted = client.get(f"/workspaces/{project}/sandbox").json()["packages"]
        client.post(f"/workspaces/{project}/sandbox", json={"fingerprint": wanted["fingerprint"]}).raise_for_status()
        client.put(f"/workspaces/{project}/autonomy", json={"on": True}).raise_for_status()
        client.put(f"/workspaces/{project}/execution", json={"mode": "auto"}).raise_for_status()

        _, stages = ask(client, "What does calc.py do?", workspace_id=project)
        check(stages == [], "a question went to the workers")
        name = f"fix/add-{uuid.uuid4().hex[:6]}"
        task = (
            f"add() in calc.py is wrong. Fix it and add subtract, multiply and divide. Dividing by zero is a ValueError. Add tests for all four and a short section about them to README.md. Do it on a new branch called {name}, and ship it."
        )
        done, stages = ask(client, task, stop_at="Planner", workspace_id=project)
        check(stages == ["Pre-Audit", "Planner"] and done["agent"]["steps"][-1]["summary"] == "Stopped by you", f"Stop did not end it: {stages}")
        check(name not in on_github() and out("git", "status", "--porcelain", folder=folder) == "", "something was changed after Stop")
        if short:
            return
        done, stages = ask(client, task, workspace_id=project)
        order = [stage for stage in ("Pre-Audit", "Planner", "Coder", "Tester", "Reviewer") if stage in stages]
        check(stages[:5] == order and len(order) == 5, f"wrong order: {stages}")
        check(any(s["tool"] == "gh_merge_pr" and s["ok"] for s in done["agent"]["steps"]), "it did not merge")
        check(out("git", "branch", "--show-current", folder=folder) == base and out("git", "status", "--porcelain", folder=folder) == "", "the folder is not clean and back")
        check(name not in on_github() and out("git", "rev-parse", "HEAD", folder=folder) == on_github()[base], "the branch is still there, or the merge is not in the folder")
        check(out(sys.executable, "-c", TRY, folder=folder) == "works", "the feature does not work")
        check("subtract" in (folder / "README.md").read_text() and any("divide" in p.read_text() for p in folder.rglob("test_*.py")), "README or tests are missing")
    finally:
        client.delete(f"/workspaces/{project}/sandbox")


def main() -> int:
    problems: list[str] = []
    loaded, over = [0], threading.Event()
    threading.Thread(target=watch, args=(loaded, over), daemon=True).start()
    with own_base(problems) as base, TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        client.post("/auth/register", json={"email": "live@example.com", "password": "a live check 1"}).raise_for_status()
        try:
            work(client, base, "--short" in sys.argv)
        except AssertionError as exc:
            problems.append(str(exc))
    over.set()
    print(f"\nModels loaded at the same time, at most: {max(loaded)}")
    print("FAILED: " + "; ".join(problems) if problems else "Passed.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
