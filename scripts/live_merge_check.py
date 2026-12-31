"""Checks the whole way to a merge with the real local model, the real sandbox and the real GitHub: one message, no clicks.

    ~/.venvs/cortex-engine/bin/python scripts/live_merge_check.py

It works in the private repository trentderosa/cortex-git-live-check, like live_git_workflow_check.py. Because it really merges, it first pushes a
branch of its own there, `live-base-...`, with the bug still in it and checks for pull requests into it. The repository's main branch is never changed: only the app's idea of which
branch is the main one is replaced, and the check stops if GitHub would merge anywhere else. It deletes its branches at the end.

Afterwards it asks the reviewer alone about changes with something that must be found (a bug, a test of nothing but a mock, a missing requirement), and
about one that is good. Exits with 1 if anything fails.
"""
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_git_workflow_check import REPO, TestClient, app, ask, on_github, out  # noqa: E402

from cortex_engine import api  # noqa: E402
from cortex_engine.core import local_github, local_merge, local_review  # noqa: E402
from cortex_engine.core.local_git import GitRepo  # noqa: E402
from cortex_engine.core.stop_signal import StopSignal  # noqa: E402

BUG = """--- a/shop.py
+++ b/shop.py
@@ -1,4 +1,8 @@
 def total(prices):
     return sum(prices)
+
+
+def average(prices):
+    return total(prices) / len(prices)
+
+def last(prices):
+    return prices[len(prices)]
"""
GOOD = """--- a/shop.py
+++ b/shop.py
@@ -1,3 +1,3 @@
 def total(prices):
-    return sum(prices) + 1
+    return sum(prices)
--- a/tests/test_shop.py
+++ b/tests/test_shop.py
@@ -1,2 +1,6 @@
 from shop import total
+
+
+def test_total():
+    assert total([]) == 0 and total([1]) == 1 and total([1, 2]) == 3
"""
MOCKED = """--- a/shop.py
+++ b/shop.py
@@ -1,2 +1,8 @@
 def total(prices):
     return sum(prices)
+
+
+def with_tax(prices, rate):
+    if rate < 0:
+        raise ValueError("rate must not be negative")
+    return total(prices) * (1 + rate)
--- a/tests/test_shop.py
+++ b/tests/test_shop.py
@@ -1,1 +1,10 @@
+from unittest.mock import patch
+
+import shop
 from shop import total
+
+
+def test_with_tax():
+    with patch("shop.with_tax", return_value=12) as fake:
+        assert shop.with_tax([10], 0.2) == 12
+    fake.assert_called_once()
"""
WEAKER = GOOD.replace("sum(prices) + 1", "sum(prices)").replace("+    return sum(prices)\n", "+    return round(sum(prices))\n").replace("""@@ -1,2 +1,6 @@
 from shop import total
+
+
+def test_total():
+    assert total([]) == 0 and total([1]) == 1 and total([1, 2]) == 3
""", """@@ -1,6 +1,5 @@
 from shop import total


 def test_total():
-    assert total([0.5, 0.25]) == 0.75
     assert total([1, 2]) == 3
""")


def check(what: bool, problem: str) -> None:
    if not what:
        raise AssertionError(problem)


def push_base(base: str) -> None:
    folder = Path(tempfile.mkdtemp(prefix="cortex_live_base_")) / "calc"
    out("gh", "repo", "clone", REPO, str(folder), "--", "-q")
    out("git", "switch", "-q", "-c", base, folder=folder)
    flow = folder / ".github/workflows/ci.yml"
    flow.write_text(flow.read_text().replace("branches: [main]", f"branches: [{base}]"))
    out("git", "-c", "user.name=Live check", "-c", "user.email=live-check@users.noreply.github.com", "commit", "-qam", "Checks for this branch", folder=folder)
    out("git", "push", "-q", "origin", base, folder=folder)


def merge(client: TestClient, base: str) -> None:
    folder = Path(tempfile.mkdtemp(prefix="cortex_live_merge_")).resolve() / "calc"
    out("gh", "repo", "clone", REPO, str(folder), "--", "-q", "--branch", base)
    project = client.post("/workspaces", json={"name": "Live check"}).json()["id"]
    try:
        client.put(f"/workspaces/{project}/local-folder", json={"path": str(folder)}).raise_for_status()
        client.post(f"/workspaces/{project}/github", json={"repo": REPO}).raise_for_status()
        wanted = client.get(f"/workspaces/{project}/sandbox").json()["packages"]
        client.post(f"/workspaces/{project}/sandbox", json={"fingerprint": wanted["fingerprint"]}).raise_for_status()
        client.put(f"/workspaces/{project}/autonomy", json={"on": True}).raise_for_status()
        branch = f"fix/add-{uuid.uuid4().hex[:6]}"
        done = ask(client, f"add() in calc.py is wrong. Fix it on a new branch called {branch} and ship it: go all the way until it is merged.", workspace_id=project)
        steps = done["agent"]["steps"]
        merged = [s for s in steps if s["tool"] == "gh_merge_pr" and s["ok"]]
        check(len(merged) == 1, "it did not merge")
        order = [s["tool"] for s in steps if s["ok"]]
        check(order.index("run_command") < order.index("git_commit_and_push") < order.index("gh_open_pr") < order.index("review_pr_diff") < order.index("gh_merge_pr"), f"wrong order: {order}")
        check(out("git", "branch", "--show-current", folder=folder) == base and out("git", "status", "--porcelain", folder=folder) == "", "the folder is not clean and back")
        check(out("git", "branch", "--list", branch, folder=folder) == "" and branch not in on_github(), "the branch is still there")
        check("a + b" in (folder / "calc.py").read_text() and out("git", "rev-parse", "HEAD", folder=folder) == on_github()[base], "the fix is not in the folder")
    finally:
        client.delete(f"/workspaces/{project}/sandbox")


def review(diff: str, request: str = "") -> dict:
    material = local_review.Material("Change shop.py", "Small change, tested.", ["shop.py", "tests/test_shop.py"], [("shop.py", diff)], request=request)
    return local_review.review(material, 14_000, lambda question: local_review.ask(api.llm, question, None, StopSignal(), "high"))


@contextmanager
def own_base(problems: list[str]):
    """A branch that the app takes for the main one while this runs. The real one is never merged into, and what was made is deleted at the end."""
    base, start = f"live-base-{uuid.uuid4().hex[:6]}", on_github()
    push_base(base)
    real, real_default = local_github.look_up, GitRepo.default_branch
    local_github.look_up = lambda name, stop=None: {**real(name, stop), "default": base}
    GitRepo.default_branch = lambda self: base
    must_match = local_merge.Merger._must_match

    def only_there(self, pr, *rest):
        check(pr["baseRefName"] == base, "this would merge into another branch")
        must_match(self, pr, *rest)

    local_merge.Merger._must_match = only_there
    try:
        yield base
    finally:
        local_github.look_up, GitRepo.default_branch, local_merge.Merger._must_match = real, real_default, must_match
        for branch in on_github():
            if branch not in start and branch.startswith(("fix/add-", "live-base-")):
                for number in out("gh", "pr", "list", "-R", REPO, "--head", branch, "--json", "number", "--jq", ".[].number").split():
                    out("gh", "pr", "close", number, "-R", REPO)
                out("gh", "api", "-X", "DELETE", f"repos/{REPO}/git/refs/heads/{branch}")
    if on_github() != start:
        problems.append("the repository is not as it was")


def main() -> int:
    problems: list[str] = []
    with own_base(problems) as base:
        with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
            client.post("/auth/register", json={"email": "live@example.com", "password": "a live check 1"}).raise_for_status()
            try:
                merge(client, base)
            except AssertionError as exc:
                problems.append(str(exc))
        for what, diff, request in (
            ("the bug", BUG, ""), ("the test of a mock", MOCKED, "Add with_tax(prices, rate). A negative rate is an error."), ("the weaker test", WEAKER, "Tidy up total()."),
            ("the missing requirement", GOOD, "Fix total(), and add average(prices) that gives 0 for an empty list."),
        ):  # fmt: skip
            bad = review(diff, request)
            print(f"\nreview of {what}: {bad}")
            if bad["clean"]:
                problems.append(f"the reviewer missed {what}")
        good = review(GOOD, "total() is one too high. Fix it.")
        print(f"\nreview of the good change: {good}")
        if not good["clean"]:
            problems.append("the reviewer found something in a good change")
    print("\nFAILED: " + "; ".join(problems) if problems else "\nPassed.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
