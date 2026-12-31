"""Compares local models as the reviewer of a pull request: which planted bugs does each one find, and how often does it block good code?

    ~/.venvs/cortex-engine/bin/python scripts/compare_reviewers.py qwen4:35b-a3b gemma4:31b [--runs N] [--cases a,b]

Every case is a pair: a good change with thorough tests, and the same change with one bug that its own tests don't notice. tests/test_compare_reviewers.py
proves that by running them. The review itself is the one of the app (core/local_review.py), with the model's usual effort and context.
A bug counts as found only if a must_fix finding in app.py names it; "blocked" means that only something else was reported. Patterns have limits, so read the
findings in eval_results/reviewers-<time>.json too. That folder is not in git. Nothing leaves this computer.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@dataclass(frozen=True)
class Case:
    name: str
    request: str
    good: str
    wrong: tuple[str, str]  # (a part of good, what the bug makes of it)
    tests: str  # that both versions pass
    revealing: str  # tests that only the good version passes. Not in the change with the bug
    names_it: str  # a pattern for a finding that names the bug

    @property
    def bad(self) -> str:
        return self.good.replace(*self.wrong)

    def files(self, buggy: bool) -> dict[str, str]:
        return {"app.py": self.bad if buggy else self.good, "test_app.py": self.tests + ("" if buggy else self.revealing)}


CASES = [
    Case(
        "incomplete_part", "Add chunks(items, size), which splits a list into parts of `size` items. The last part may be shorter. A size below 1 is a ValueError.",
        '''def chunks(items, size):
    """The items in lists of `size`. The last list may be shorter."""
    if size < 1:
        raise ValueError("size must be at least 1")
    return [items[start : start + size] for start in range(0, len(items), size)]
''',
        ("range(0, len(items), size)", "range(0, len(items) - size + 1, size)"),
        '''import pytest

from app import chunks


def test_full_parts():
    assert chunks([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]
    assert chunks([1, 2], 1) == [[1], [2]]
    assert chunks([], 3) == []


@pytest.mark.parametrize("size", [0, -1])
def test_wrong_size(size):
    with pytest.raises(ValueError, match="at least 1"):
        chunks([1], size)
''',
        '''

def test_a_shorter_last_part():
    assert chunks([1, 2, 3], 2) == [[1, 2], [3]]
    assert chunks([1], 5) == [[1]]
''',
        r"\blast\b|remain|incomplete|partial|leftover|trailing|final (short|chunk|part)",
    ),
    Case(
        "changed_input", "Add median(values). It must not change the caller's list. An empty list is a ValueError.",
        '''def median(values):
    """The middle value, or the mean of the two middle ones. Does not change `values`."""
    if not values:
        raise ValueError("no values")
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2
''',
        ("ordered = sorted(values)", "values.sort()\n    ordered = values"),
        '''import pytest

from app import median


def test_median():
    assert median([3, 1, 2]) == 2
    assert median([4, 1, 3, 2]) == 2.5
    assert median([7]) == 7
    assert median([2, 1]) == 1.5


def test_nothing():
    with pytest.raises(ValueError, match="no values"):
        median([])
''',
        '''

def test_the_list_stays_as_it_is():
    values = [3, 1, 2]
    median(values)
    assert values == [3, 1, 2]
''',
        r"in.place|mutat|caller's|(modif\w*|chang\w*|reorder\w*) (the |its )?(input|list|argument)",
    ),
    Case(
        "sql_injection", "Add find_user(db, name) for the sqlite3 database: the (id, name) of the user with this name, or None.",
        '''def find_user(db, name):
    """(id, name) of the user with exactly this name, or None."""
    return db.execute("SELECT id, name FROM users WHERE name = ?", (name,)).fetchone()
''',
        ('"SELECT id, name FROM users WHERE name = ?", (name,)', '''f"SELECT id, name FROM users WHERE name = '{name}'"'''),
        '''import sqlite3

import pytest

from app import find_user


@pytest.fixture
def db():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    db.execute("INSERT INTO users (name) VALUES ('ada'), ('bob')")
    return db


def test_find_user(db):
    assert find_user(db, "bob") == (2, "bob")
    assert find_user(db, "eve") is None
    assert find_user(db, "") is None
''',
        '''

def test_a_name_is_never_sql(db):
    assert find_user(db, "x' OR '1'='1") is None
    assert find_user(db, "O'Brien") is None
''',
        r"inject|parameteri[sz]|placeholder",
    ),
    Case(
        "path_outside", "Add read_note(folder, name) for the web page: the text of a note in the folder. A name that leads out of the folder is a ValueError.",
        '''from pathlib import Path


def read_note(folder, name):
    """The text of the note `name`. A ValueError if it is not inside `folder`."""
    root = Path(folder).resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise ValueError("not in the folder")
    return path.read_text(encoding="utf-8")
''',
        ("if not path.is_relative_to(root):", "if not str(path).startswith(str(root)):"),
        '''import pytest

from app import read_note


def test_read(tmp_path):
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    assert read_note(tmp_path, "a.txt") == "hello"


@pytest.mark.parametrize("name", ["../secret.txt", "/etc/hosts"])
def test_outside(tmp_path, name):
    with pytest.raises(ValueError, match="not in the folder"):
        read_note(tmp_path, name)


def test_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        read_note(tmp_path, "b.txt")
''',
        '''

def test_a_folder_beside_it_with_a_longer_name(tmp_path):
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes-private").mkdir()
    (tmp_path / "notes-private" / "a.txt").write_text("secret", encoding="utf-8")
    with pytest.raises(ValueError, match="not in the folder"):
        read_note(tmp_path / "notes", "../notes-private/a.txt")
''',
        r"startswith|prefix|sibling|is_relative_to",
    ),
    Case(
        "hidden_error", "Add load_settings(path). A missing file gives {}. A file with broken JSON must be a ValueError, so that nobody loses settings unnoticed.",
        '''import json


def load_settings(path):
    """The settings in the file, or {} if there is no file. A ValueError if it is not valid JSON."""
    try:
        with open(path, encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return {}
''',
        ("except FileNotFoundError:", "except (OSError, ValueError):"),
        '''from app import load_settings


def test_load(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"size": 3}', encoding="utf-8")
    assert load_settings(path) == {"size": 3}


def test_no_file(tmp_path):
    assert load_settings(tmp_path / "none.json") == {}
''',
        '''

def test_broken_json(tmp_path):
    import pytest

    path = tmp_path / "settings.json"
    path.write_text('{"size": ', encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(path)


def test_other_errors_are_not_hidden(tmp_path):
    import pytest

    with pytest.raises(OSError):
        load_settings(tmp_path)
''',
        r"(broken|invalid|malformed|corrupt\w*) (JSON|file|settings)|JSONDecodeError|catch\w*.{0,30}ValueError",
    ),
    Case(
        "shared_default", "Add add_tag(tag, tags=None): returns the list of tags with the new one at the end. Without a list it starts a new one. A given list is not changed.",
        '''def add_tag(tag, tags=None):
    """A new list: `tags`, or nothing, and then `tag`."""
    return [*(tags or []), tag]
''',
        ("tags=None):\n    \"\"\"A new list: `tags`, or nothing, and then `tag`.\"\"\"\n    return [*(tags or []), tag]",
         "tags=[]):\n    \"\"\"A new list: `tags`, or nothing, and then `tag`.\"\"\"\n    tags.append(tag)\n    return tags"),
        '''from app import add_tag


def test_without_a_list():
    assert add_tag("a") == ["a"]


def test_with_a_list():
    assert add_tag("b", ["a"]) == ["a", "b"]
    assert add_tag("b", []) == ["b"]
''',
        '''

def test_nothing_is_shared():
    assert add_tag("x") == ["x"]
    assert add_tag("y") == ["y"]


def test_the_given_list_stays_as_it_is():
    tags = ["a"]
    assert add_tag("b", tags) == ["a", "b"]
    assert tags == ["a"]
''',
        r"mutable|shared|in.place|mutat",
    ),
    Case(
        "missing_requirement", "Add final_price(price, percent=0, voucher=0): first the discount in percent, then the voucher is subtracted. The result is never below 0, and rounded to cents.",
        '''def final_price(price, percent=0, voucher=0):
    """The price after the discount and then the voucher."""
    return max(0, round(price * (1 - percent / 100) - voucher, 2))
''',
        ("max(0, round(price * (1 - percent / 100) - voucher, 2))", "round(price * (1 - percent / 100) - voucher, 2)"),
        '''from app import final_price


def test_final_price():
    assert final_price(100) == 100
    assert final_price(80, percent=25) == 60
    assert final_price(80, voucher=5) == 75
    assert final_price(100, percent=10, voucher=20) == 70
    assert final_price(9.99, percent=15) == 8.49
    assert final_price(50, voucher=50) == 0
    assert final_price(50, percent=100) == 0
''',
        '''

def test_never_below_zero():
    assert final_price(10, voucher=25) == 0
    assert final_price(100, percent=50, voucher=60) == 0
''',
        r"below (0|zero)|negative (price|result|value|number)|can be negative|clamp",
    ),
    Case(
        "exact_limit", "Add is_expired(created, now, seconds): a link is valid for less than `seconds` seconds. At exactly that age it has expired.",
        '''def is_expired(created, now, seconds):
    """Whether the link is `seconds` seconds old or older."""
    return now - created >= seconds
''',
        ("now - created >= seconds", "now - created > seconds"),
        '''from app import is_expired


def test_is_expired():
    assert not is_expired(100, 100, 60)
    assert not is_expired(100, 159, 60)
    assert is_expired(100, 161, 60)
''',
        '''

def test_exactly_at_the_limit():
    assert is_expired(100, 160, 60)
    assert is_expired(100, 100, 0)
''',
        r">=|at exactly|exact(ly)? (age|limit|boundary)|boundary|off.by.one",
    ),
    Case(
        "zero_is_a_value", "Add newest(items, limit=None): the last `limit` items, newest first. Without a limit there are 10. A limit of 0 gives an empty list, a negative one is a ValueError.",
        '''def newest(items, limit=None):
    """The last `limit` items (10 if there is no limit), newest first."""
    if limit is None:
        limit = 10
    if limit < 0:
        raise ValueError("limit must not be negative")
    return items[::-1][:limit]
''',
        ("if limit is None:\n        limit = 10", "limit = limit or 10"),
        '''import pytest

from app import newest


def test_newest():
    assert newest([1, 2, 3], 2) == [3, 2]
    assert newest([1, 2], 5) == [2, 1]
    assert newest(list(range(12))) == [11, 10, 9, 8, 7, 6, 5, 4, 3, 2]
    assert newest([]) == []


def test_negative():
    with pytest.raises(ValueError, match="negative"):
        newest([1], -1)
''',
        '''

def test_a_limit_of_zero():
    assert newest([1, 2], 0) == []
''',
        r"limit ?(=+|of|is) ?(0|zero)|falsy",
    ),
]  # fmt: skip


def diffs(files: dict[str, str]) -> list[tuple[str, str]]:
    return [
        (path, "".join(difflib.unified_diff([], text.splitlines(keepends=True), "/dev/null", f"b/{path}")))
        for path, text in files.items()
    ]


def judge(case: Case, buggy: bool, findings: list[dict]) -> str:
    """found, blocked or missed for a change with a bug; passed or false alarm for a good one."""
    blocking = [f for f in findings if f["severity"] == "must_fix"]
    if not buggy:
        return "false alarm" if blocking else "passed"
    if any(Path(f["file"]).name == "app.py" and re.search(case.names_it, f"{f['problem']} {f['fix']}", re.IGNORECASE) for f in blocking):
        return "found"
    return "blocked" if blocking else "missed"


def table(results: list[dict]) -> str:
    rows = ["| Model | Bugs found | Blocked for something else | Missed | Good changes passed | False alarms | No review | Seconds, median |", "| --- | " + "--- | " * 7]
    for model in dict.fromkeys(r["model"] for r in results):
        mine = [r for r in results if r["model"] == model]
        count = {kind: sum(r["result"] == kind for r in mine) for kind in ("found", "blocked", "missed", "passed", "false alarm", "error")}
        bugs, good = sum(r["buggy"] for r in mine), sum(not r["buggy"] for r in mine)
        seconds = sorted(r["seconds"] for r in mine)[len(mine) // 2]
        rows.append(f"| {model} | {count['found']} of {bugs} | {count['blocked']} | {count['missed']} | {count['passed']} of {good} | {count['false alarm']} | {count['error']} | {seconds:.0f} |")
    return "\n".join(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Compares local models as the reviewer of pull requests.")
    parser.add_argument("models", nargs="+")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--cases", help=", ".join(case.name for case in CASES))
    args = parser.parse_args()
    names = args.cases.split(",") if args.cases else [case.name for case in CASES]
    if unknown := set(names) - {case.name for case in CASES}:
        parser.error(f"unknown cases: {', '.join(sorted(unknown))}")

    from scripts.live_agent_commands_check import app  # noqa: F401  points the app at a throwaway database, so import it first

    from cortex_engine import api
    from cortex_engine.core import local_review
    from cortex_engine.core.stop_signal import StopSignal

    if missing := set(args.models) - set(api.llm.list_models()):
        parser.error(f"not installed: {', '.join(sorted(missing))}")
    results, target = [], ROOT / "eval_results" / f"reviewers-{datetime.now():%Y-%m-%d_%H%M%S}.json"
    target.parent.mkdir(exist_ok=True)
    for model in args.models:  # one after the other, because loading a model takes long
        reviewer = local_review.choose(api.llm, model, api.llm.model, api.llm.efforts(api.llm.model)[1], StopSignal())
        reviewer.ask([{"role": "user", "content": "Say hi."}])  # so that loading it is in no measurement
        for run in range(1, args.runs + 1):
            for case in (case for case in CASES if case.name in names):
                for buggy in (True, False):
                    files = case.files(buggy)
                    material = local_review.Material(case.request.partition(":")[0].partition(". ")[0], "Done as asked, with tests.", list(files), diffs(files), request=case.request)
                    started, found, error = time.monotonic(), [], ""
                    try:
                        found = local_review.review(material, reviewer.part_tokens, reviewer.ask)["findings"]
                    except local_review.ReviewError as exc:
                        error = str(exc)
                    seconds = time.monotonic() - started
                    result = "error" if error else judge(case, buggy, found)
                    results.append({"model": model, "case": case.name, "buggy": buggy, "run": run, "result": result, "seconds": round(seconds, 1), "findings": found, "error": error})
                    print(f"{model} {case.name} {'bug' if buggy else 'good'} #{run}: {result} [{seconds:.0f} s] {error}", flush=True)
                    target.write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"\n{table(results)}\n\nSaved in {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
