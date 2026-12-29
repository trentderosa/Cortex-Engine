"""Finds tests that can't fail. It reads the tests of a pull request as code, so nothing written in them can talk it out of a finding.

Only what is certain blocks: a new or changed test that checks nothing, or that never runs. What needs judgement, such as whether a test
was rightly removed, is only passed on to the reviewer as a fact. Old tests that the pull request leaves as they are don't count.
"""
from __future__ import annotations

import ast
import re
from collections import Counter
from dataclasses import dataclass, field

PYTHON_TEST = re.compile(r"(?:.*/)?(?:test_[^/]+|[^/]+_test)\.py")
_SCRIPT_TEST = re.compile(r"(?:.*/)?(?:[^/]+\.(?:test|spec)\.[cm]?[jt]sx?|__tests__/.+\.[cm]?[jt]sx?)")
# With a title, or without anything: test.skip(browserName === "webkit", "why") has a real condition, and fit(points) may be a function of the project.
_TITLE = r"""\s*\(\s*(?:["'`]|\)|$|[\w.$]+\s*,\s*(?:async\b|function\b|\(|\w+\s*=>))"""  # or a variable, and then the test itself
_BLOCK = r"(?<![\w.$])(?:it|test|describe)(?:\.concurrent)?"
_SCRIPT_SKIP = re.compile(rf"{_BLOCK}\.(?:skip|todo){_TITLE}|{_BLOCK}\.skip(?:\.each\b|\(\s*true\s*[,)])|(?<![\w.$])(?:xit|xtest|xdescribe){_TITLE}")
_SCRIPT_ONLY = re.compile(rf"{_BLOCK}\.only(?:\.each\b|{_TITLE})|(?<![\w.$])(?:fit|fdescribe){_TITLE}")
_SCRIPT_STRING = re.compile(r"""(["'`])((?:\\.|(?!\1)[^\\])*)\1""")
_VALUE = r"(?:true|false|null|undefined|-?\d+(?:\.\d+)?|'[^'\n]*'|\"[^\"\n]*\")"
_SCRIPT_TRIVIAL = re.compile(rf"\bexpect\(\s*({_VALUE})\s*\)\s*\.(?:toBeTruthy\(\)|(?:toBe|toEqual|toStrictEqual)\(\s*\1\s*\))|\bassert(?:\.ok)?\(\s*true\s*[,)]")
_CHECKS = re.compile(r"assert|raises|warns|check|expect|verify|fail|should|match", re.IGNORECASE)  # in the name of what is called
MAX_FACTS = 20


@dataclass
class Found:
    problems: list[dict] = field(default_factory=list)  # like the reviewer's findings
    facts: list[str] = field(default_factory=list)


@dataclass
class _Test:
    node: ast.FunctionDef | ast.AsyncFunctionDef
    off: str | None  # what keeps it from running or from counting

    @property
    def content(self) -> str:
        return ast.dump(ast.Module([*self.node.body, *map(ast.Expr, self.node.decorator_list)], [])) + (self.off or "")


def is_test(path: str) -> bool:
    return bool(PYTHON_TEST.fullmatch(path) or _SCRIPT_TEST.fullmatch(path))


def look(files: dict[str, tuple[str | None, str | None]]) -> Found:
    """files: the tests that the pull request changes, before and after it. None: the file is not there."""
    found = Found()
    before: dict[str, dict[str, _Test]] = {}
    after: dict[str, dict[str, _Test]] = {}
    gone = Counter(line.strip() for path, (old, new) in files.items() if new is None and _SCRIPT_TEST.fullmatch(path) for line in (old or "").split("\n"))
    for path, (old, new) in files.items():
        if _SCRIPT_TEST.fullmatch(path):
            _look_at_script(path, old or "", new or "", gone, found)
            continue
        try:
            before[path] = _tests(old) if old else {}
            after[path] = _tests(new) if new else {}
        except (SyntaxError, ValueError, RecursionError):  # also newer Python than this one
            before.pop(path, None)
            found.facts.append(f"{path} could not be read as Python code here, so look at its tests with special care.")
    moved = Counter(test.content for path, tests in before.items() for name, test in tests.items() if name not in after[path])
    for path, tests in after.items():
        for name, test in tests.items():
            old = before[path].get(name)
            if old and old.content == test.content:
                continue
            if not old and moved[test.content]:  # an old test with another name or in another file
                moved[test.content] -= 1
                continue
            if test.off and not (old and old.off):
                found.problems.append(_problem(path, test.node.lineno, f"The test {name} never counts: {test.off}.", "Let it run, and fix what makes it fail."))
            elif empty := _checks_nothing(test.node):
                found.problems.append(_problem(path, test.node.lineno, f"The test {name} can't fail: {empty}.", "Call the real code and compare its result with the exact expected one."))
            elif swallowed := _swallows(test.node):
                found.problems.append(_problem(path, swallowed, f"The test {name} can't fail: it catches the error of its own check.", "Let a failed check fail the test."))
            elif not _checks(test.node)[0]:
                found.facts.append(f"{path}: {name} has no check of its own, so it only notices a crash.")
            elif old and (less := _count(old.node) - _count(test.node)) > 0:
                found.facts.append(f"{path}: {name} has {less} checks fewer than before.")
    _removed(before, after, found)
    del found.facts[MAX_FACTS:]
    return found


def _removed(before: dict[str, dict[str, _Test]], after: dict[str, dict[str, _Test]], found: Found) -> None:
    names = {name for tests in after.values() for name in tests}
    contents = {ast.dump(ast.Module(test.node.body, [])) for tests in after.values() for test in tests.values()}
    for path, tests in before.items():
        gone = [name for name, test in tests.items() if name not in after[path] and name not in names and ast.dump(ast.Module(test.node.body, [])) not in contents]
        if gone:
            found.facts.append(f"{path}: {len(gone)} tests were removed: {', '.join(gone)[:300]}.")


def _problem(path: str, line: int, problem: str, fix: str) -> dict:
    return {"severity": "must_fix", "file": path, "line": line, "problem": problem, "fix": fix}


# -- Python ---------------------------------------------------------------------------------------------
def _tests(code: str) -> dict[str, _Test]:
    tree = ast.parse(code)
    found: dict[str, _Test] = {}

    def walk(body: list[ast.stmt], prefix: str, off: str | None) -> None:
        for statement in body:
            if isinstance(statement, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in statement.targets):
                marks = statement.value.elts if isinstance(statement.value, (ast.List, ast.Tuple)) else [statement.value]
                off = off or next(filter(None, map(_off, marks)), None)
            elif isinstance(statement, ast.Expr) and _name(statement.value) in ("pytest.skip", "skip"):
                off = off or "the whole file is skipped"
        for statement in body:
            if isinstance(statement, ast.ClassDef):
                walk(statement.body, f"{prefix}{statement.name}.", off or next(filter(None, map(_off, statement.decorator_list)), None))
            elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) and statement.name.startswith("test"):
                own = next(filter(None, map(_off, statement.decorator_list)), None) or _skips_at_once(statement)
                found[f"{prefix}{statement.name}"] = _Test(statement, off or own)

    walk(tree.body, "", None)
    return found


def _name(node: ast.AST) -> str:
    """a.b.c for a.b.c or a.b.c(...)"""
    node = node.func if isinstance(node, ast.Call) else node
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id if isinstance(node, ast.Name) else "", *reversed(parts)]).strip(".")


def _off(mark: ast.AST) -> str | None:
    """Why a mark or decorator always switches a test off. One with a real condition, such as the platform, is fine."""
    name = _name(mark).rpartition(".")[2]
    arguments = [*mark.args, *(k.value for k in mark.keywords if k.arg == "condition")] if isinstance(mark, ast.Call) else []
    if name == "skip":
        return "it is skipped"
    if name in ("skipif", "skipIf") and arguments and _is_true(arguments[0]):
        return "it is always skipped"
    if name == "expectedFailure" or (name == "xfail" and (not arguments or _is_true(arguments[0]))):
        return "it is marked as expected to fail"
    return None


def _skips_at_once(test: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    for statement in test.body:
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            continue  # its description
        if isinstance(statement, ast.Return):
            return "it returns before it does anything"
        call = statement.value if isinstance(statement, ast.Expr) else statement.exc if isinstance(statement, ast.Raise) else None
        return "it skips itself" if call is not None and _name(call) in ("pytest.skip", "skip", "self.skipTest", "unittest.SkipTest", "SkipTest", "pytest.xfail") else None
    return None


def _is_fixed(node: ast.AST) -> bool:
    """Made of written values only, so it is the same whatever the code does."""
    return not any(isinstance(part, (ast.Name, ast.Call, ast.Attribute, ast.Await, ast.Yield, ast.YieldFrom)) for part in ast.walk(node))


def _is_true(node: ast.AST) -> bool:
    """Whether this holds whatever the code does."""
    if isinstance(node, ast.Tuple):
        return bool(node.elts)  # assert (x == 1, "message")
    if isinstance(node, ast.BoolOp):
        return (any if isinstance(node.op, ast.Or) else all)(map(_is_true, node.values))
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.Is, ast.GtE, ast.LtE)):
        same = ast.dump(node.left) == ast.dump(node.comparators[0])
        if same and not any(isinstance(part, (ast.Call, ast.Await)) for part in ast.walk(node)):  # f() == f() may be meant
            return True
    if isinstance(node, ast.Constant):
        return bool(node.value)
    return _is_fixed(node)  # a comparison of written values: true, or the test would fail at once


def _checks(test: ast.AST) -> tuple[list[ast.AST], list[ast.AST]]:
    """(the checks in a test, those of them that always hold)"""
    checks, empty = [], []
    for node in ast.walk(test):
        if isinstance(node, ast.Assert):
            checks.append(node)
            if _is_true(node.test):
                empty.append(node)
        elif isinstance(node, ast.Call) and _CHECKS.search(_name(node) or (node.func.attr if isinstance(node.func, ast.Attribute) else "")):
            checks.append(node)
            name = _name(node)
            about_values = not re.match(r"self\.assert(?:No)?(?:Logs|Warns|Raises)", name)  # these get names and wait for what the code does
            if name.startswith("self.assert") and about_values and node.args and all(map(_is_fixed, node.args[:2])):
                empty.append(node)
        elif isinstance(node, ast.Raise):
            checks.append(node)
    return checks, empty


def _count(test: ast.AST) -> int:
    checks, empty = _checks(test)
    return len(checks) - len(empty)


def _checks_nothing(test: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    checks, empty = _checks(ast.Module(test.body, []))
    if checks:
        return "what it checks is always true" if len(checks) == len(empty) else None
    does = any(isinstance(node, (ast.Import, ast.ImportFrom, ast.Call, ast.Await, ast.With, ast.AsyncWith, ast.Subscript, ast.BinOp, ast.Attribute)) for statement in test.body for node in ast.walk(statement))
    prepared = [a.arg for a in test.args.args if a.arg not in ("self", "cls")]  # a fixture may do the work
    return None if does or prepared else "it does nothing"


def _swallows(test: ast.AST) -> int | None:
    """The line of a try that hides failed checks, if all checks of the test are in such places."""
    hidden, line = set(), None
    for node in ast.walk(test):
        if isinstance(node, ast.Try) and any(map(_hides, node.handlers)):
            line = line or node.lineno
            hidden |= {id(check) for statement in node.body for check in _checks(statement)[0]}
    checks = _checks(test)[0]
    return line if checks and all(id(check) in hidden for check in checks) else None


def _hides(handler: ast.ExceptHandler) -> bool:
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    catches = any(kind is None or _name(kind) in ("Exception", "BaseException", "AssertionError") for kind in kinds)
    return catches and all(isinstance(s, (ast.Pass, ast.Return, ast.Continue)) or (isinstance(s, ast.Expr) and (isinstance(s.value, ast.Constant) or _name(s.value) == "print")) for s in handler.body)


# -- JavaScript and TypeScript --------------------------------------------------------------------------
def _look_at_script(path: str, old: str, new: str, gone: Counter[str], found: Found) -> None:
    """gone: the lines of tests that were deleted, because they may only have moved here."""
    before = {line.strip() for line in old.split("\n")}
    for number, line in enumerate(new.split("\n"), start=1):
        line = line.strip()
        if line in before or line.startswith(("//", "*", "/*")):
            continue
        if gone[line]:  # each one excuses one
            gone[line] -= 1
            continue
        code = _SCRIPT_STRING.sub(lambda text: text[1] + " " * len(text[2]) + text[1], line)  # what is written in a string does nothing
        if _SCRIPT_SKIP.search(code):
            found.problems.append(_problem(path, number, "This test is skipped, so it never runs.", "Let it run, and fix what makes it fail."))
        elif _SCRIPT_ONLY.search(code):
            found.problems.append(_problem(path, number, "'only' switches off all other tests of this file.", "Remove 'only'."))
        elif any(code[match.start()] == line[match.start()] for match in _SCRIPT_TRIVIAL.finditer(line)):
            found.problems.append(_problem(path, number, "This check is always true, so it can't fail.", "Call the real code and compare its result with the exact expected one."))
    tests = re.compile(r"(?<![\w.$])(?:it|test)(?:\.each\([^\n]*\))?\s*\(")
    if (less := len(tests.findall(old)) - len(tests.findall(new))) > 0:
        found.facts.append(f"{path} has {less} tests fewer than before.")
