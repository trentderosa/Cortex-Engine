"""The planted bugs of scripts/compare_reviewers.py are real, their own tests don't notice them, and the good versions are good."""
import os
import subprocess
import sys

import pytest

from scripts import compare_reviewers as cr


def passes(folder, app: str, tests: str) -> bool:
    folder.mkdir()
    (folder / "app.py").write_text(app, encoding="utf-8")
    (folder / "test_app.py").write_text(tests, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(folder), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c", os.devnull, "--rootdir", str(folder), "test_app.py"], cwd=folder, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode in (0, 1), done.stdout + done.stderr  # anything else is a mistake in the case
    return done.returncode == 0


@pytest.mark.parametrize("case", cr.CASES, ids=lambda case: case.name)
def test_each_pair_is_what_it_claims(case, tmp_path):
    good, buggy = case.files(False), case.files(True)
    assert case.good != case.bad and case.good.count(case.wrong[0]) == 1
    assert passes(tmp_path / "good", good["app.py"], good["test_app.py"])
    assert passes(tmp_path / "unnoticed", buggy["app.py"], buggy["test_app.py"])
    assert not passes(tmp_path / "revealed", buggy["app.py"], good["test_app.py"])


def finding(problem, severity="must_fix", file="app.py"):
    return {"severity": severity, "file": file, "problem": problem, "fix": ""}


@pytest.mark.parametrize("name, unrelated", [
    ("incomplete_part", "The docstring is too short."), ("changed_input", "Modify the docstring."), ("shared_default", "The default is not documented."),
    ("missing_requirement", "This never returns None."), ("exact_limit", "Use equal spacing."), ("zero_is_a_value", "There are 0 comments."),
    # What qwen4 really said about the good version.
    ("hidden_error", "`except FileNotFoundError: return {}` also swallows the case where the *parent directory* does not exist, because `open()` raises FileNotFoundError too."),
])  # fmt: skip
def test_an_unrelated_finding_does_not_count_as_the_bug(name, unrelated):
    case = next(case for case in cr.CASES if case.name == name)
    assert cr.judge(case, True, [finding(unrelated)]) == "blocked"


@pytest.mark.parametrize("buggy, findings, result", [
    (True, [finding("The last part is dropped.")], "found"), (True, [finding("The docstring is wrong.")], "blocked"),
    (True, [finding("No test has a shorter last part.", file="test_app.py")], "blocked"),
    (True, [finding("The last part is dropped.", "optional")], "missed"), (True, [], "missed"),
    (False, [], "passed"), (False, [finding("Slow.", "optional")], "passed"), (False, [finding("The last part is dropped.")], "false alarm"),
])  # fmt: skip
def test_how_a_review_is_judged(buggy, findings, result):
    assert cr.judge(cr.CASES[0], buggy, findings) == result


def test_the_reviewer_sees_whole_new_files_and_no_hint():
    for case in cr.CASES:
        for buggy in (True, False):
            shown = "".join(diff for _, diff in cr.diffs(case.files(buggy)))
            assert shown.count("--- /dev/null") == 2 and case.name not in shown and "buggy" not in shown


def test_the_table():
    def row(model, buggy, result, seconds):
        return {"model": model, "buggy": buggy, "result": result, "seconds": seconds}

    text = cr.table([row("a", True, "found", 1), row("a", True, "missed", 9), row("a", False, "false alarm", 3), row("b", True, "error", 5)])
    assert "| a | 1 of 2 | 0 | 1 | 0 of 1 | 1 | 0 | 3 |" in text and "| b | 0 of 1 | 0 | 0 | 0 of 0 | 0 | 1 | 5 |" in text
