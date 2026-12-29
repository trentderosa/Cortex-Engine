"""Stands in for GitHub's gh, for one pull request whose branch and merge are real, in a bare repository. In the folder `state`: `calls` gets
every call, the other files say what GitHub answers."""
import json
import os
import subprocess
import sys
from pathlib import Path

state, repo, args = Path(sys.argv[1]), sys.argv[2], sys.argv[3:]
with open(state / "calls", "a", encoding="utf-8") as log:
    log.write(" ".join(args) + "\n")


def read(name, default=None):
    path = state / name
    return json.loads(path.read_text()) if path.exists() else default


def git(*command):
    env = {**os.environ, **{f"GIT_{who}_{what}": "gh@example.invalid" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}
    return subprocess.run(["git", *command], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout.strip()


def pull_request():
    pr = read("pr")
    if pr and pr["state"] == "OPEN" and not pr.get("headRefOid"):
        pr = {**pr, "headRefOid": git("rev-parse", f"refs/heads/{pr['headRefName']}")}
    return pr


does, command, pr = read("does", {}), " ".join(args[:2]), pull_request()
if command in does.get("fails", []):
    sys.exit(f"{command} failed")
if command == "api user":
    print((state / "account").read_text())
elif command == "repo view":
    print(json.dumps({**read("repo"), "squashMergeAllowed": True, "mergeCommitAllowed": True, "rebaseMergeAllowed": True, **does.get("allows", {})}))
elif command == "pr list":
    print(json.dumps(([pr] if pr and pr["state"] == "OPEN" or pr and not any("--state=open" in a for a in args) else []) + read("others", [])))
elif command == "pr view" and args[2].isdigit() and int(args[2]) != (pr or {}).get("number"):
    found = [other for other in read("others", []) if other["number"] == int(args[2])]
    print(json.dumps(found[0])) if found else sys.exit("GraphQL: Could not resolve to a PullRequest")
elif command == "pr close":
    (state / "pr").write_text(json.dumps({**pr, "state": "CLOSED"}))
elif command == "api --method=DELETE":
    git("update-ref", "-d", "refs/heads/" + args[2].partition("/git/refs/heads/")[2])
elif command.startswith("api repos/") and "/pulls/" in args[1]:
    print(json.dumps(read("files", [])))
elif command == "pr view":
    states = does.get("states", [])  # one for each time it is asked
    if states:
        pr["mergeStateStatus"] = states.pop(0)
        (state / "does").write_text(json.dumps(does))
    print(json.dumps(pr))
elif command == "pr create":
    head = next(a for a in args if a.startswith("--head=")).partition("=")[2]
    title = next(a for a in args if a.startswith("--title=")).partition("=")[2]
    made = {"number": 12, "title": title, "body": sys.stdin.read(), "url": "https://github.com/trent/shop/pull/12", "state": "OPEN", "isDraft": False,
            "headRefName": head, "baseRefName": "main", "headRepositoryOwner": {"login": "trent"}, "mergeStateStatus": "CLEAN", "reviewDecision": "", "mergeCommit": None}  # fmt: skip
    (state / "pr").write_text(json.dumps(made))
    print(made["url"])
elif command == "pr checks":
    rounds = read("checks", [])
    checks = rounds.pop(0) if len(rounds) > 1 else rounds[0] if rounds else []
    (state / "checks").write_text(json.dumps(rounds))
    if not checks:
        sys.exit("no checks reported on the branch")
    print(json.dumps(checks))
elif command.startswith("api repos/") and "/actions/runs?head_sha=" in args[1]:
    print(json.dumps({"workflow_runs": read("runs", [])}))
elif command.startswith("api repos/"):
    print(json.dumps({"workflows": read("workflows", [])}))
elif command == "pr merge":
    head = next(a for a in args if a.startswith("--match-head-commit=")).partition("=")[2]
    if head != pr["headRefOid"]:
        sys.exit("Head branch was modified. Review and try the merge again.")
    if does.get("queue"):
        sys.exit(0)
    tree = git("merge-tree", "--write-tree", "refs/heads/main", head).splitlines()[0]
    made = git("commit-tree", tree, "-p", "refs/heads/main", "-m", pr["title"])
    git("update-ref", "refs/heads/main", made)
    if not does.get("keeps_branch"):
        git("update-ref", "-d", f"refs/heads/{pr['headRefName']}")
    (state / "pr").write_text(json.dumps({**pr, "state": "MERGED", "headRefOid": head, "mergeStateStatus": "UNKNOWN", "mergeCommit": {"oid": made}}))
    if does.get("fails_after_merge"):
        sys.exit("failed to delete the branch")
else:
    sys.exit(f"unexpected: {' '.join(args)}")
