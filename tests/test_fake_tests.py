"""Tests that can't fail are found in a pull request, and good ones are left alone (core/fake_tests.py)."""
import textwrap

import pytest

from cortex_engine.core.fake_tests import is_test, look

GOOD = "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n    assert add(0, 0) == 0\n"


def found(new, old=None, path="tests/test_calc.py"):
    return look({path: (old, textwrap.dedent(new) if new is not None else None)})


@pytest.mark.parametrize("path, wanted", [
    ("tests/test_a.py", True), ("test_a.py", True), ("a_test.py", True), ("src/a.test.ts", True), ("a.spec.jsx", True), ("src/__tests__/a.js", True),
    ("contest.py", False), ("src/testing.py", False), ("test_data.json", False), ("latest.js", False),
])  # fmt: skip
def test_which_files_are_tests(path, wanted):
    assert is_test(path) is wanted


@pytest.mark.parametrize("body", [
    "assert True", "assert 1 == 1", "assert (add(1, 1) == 3, 'wrong')", "add(1, 2)\n    assert True", "x = add(1, 2)\n    assert x == x", "assert 'a' in 'abc'", "pass", "...", '"""Later."""',
    "assert True or add(1, 1) == 3", "assert not False",
    "try:\n        assert add(1, 1) == 3\n    except AssertionError:\n        pass", "try:\n        assert add(1, 1) == 3\n    except Exception as e:\n        print(e)",
])  # fmt: skip
def test_a_test_that_cannot_fail_is_a_problem(body):
    (problem,) = found(f"from calc import add\n\ndef test_add():\n    {body}\n").problems
    assert problem["severity"] == "must_fix" and problem["file"] == "tests/test_calc.py" and problem["line"] in (3, 4) and "test_add can't fail" in problem["problem"]


@pytest.mark.parametrize("code", [
    "@pytest.mark.skip\ndef test_a():\n    assert f() == 1", "@pytest.mark.skip(reason='later')\ndef test_a():\n    assert f() == 1", "@pytest.mark.skipif(True, reason='x')\ndef test_a():\n    assert f() == 1",
    "@pytest.mark.xfail\ndef test_a():\n    assert f() == 1", "def test_a():\n    pytest.skip('later')\n    assert f() == 1", "def test_a():\n    return\n    assert f() == 1",
    "pytestmark = pytest.mark.skip\ndef test_a():\n    assert f() == 1", "@unittest.skip('x')\nclass TestA:\n    def test_a(self):\n        assert f() == 1",
])  # fmt: skip
def test_a_test_that_never_counts_is_a_problem(code):
    (problem,) = found("import pytest, unittest\n" + code).problems
    assert "never counts" in problem["problem"] and "test_a" in problem["problem"]


@pytest.mark.parametrize("code", [
    GOOD,
    "def test_a():\n    with pytest.raises(ValueError):\n        f(-1)", "def test_a():\n    with pytest.raises(ValueError):\n        f(-1)\n        assert False, 'no error'",
    "@pytest.mark.skipif(sys.platform == 'win32', reason='x')\ndef test_a():\n    assert f() == 1", "@pytest.mark.xfail(sys.version_info < (3, 9), reason='x')\ndef test_a():\n    assert f() == 1",
    "class TestA(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(f(), 1)", "async def test_a():\n    assert await f() == 1", "def test_a(checked_page):\n    pass",
    "def test_a():\n    assert f() == f()", "def test_a():\n    if sys.platform == 'win32':\n        pytest.skip('x')\n    assert f() == 1", "def helper():\n    assert True",
    "def test_a():\n    try:\n        f()\n    except ValueError:\n        pass\n    assert g() == 1", "def test_a():\n    try:\n        assert f() == 1\n    except AssertionError:\n        show()\n        raise",
    "class TestA(unittest.TestCase):\n    def test_a(self):\n        with self.assertLogs('app', 'WARNING'):\n            f()", "class TestA(unittest.TestCase):\n    def test_a(self):\n        with self.assertNoLogs('app'):\n            f()",
    "def test_a():\n    import calc",
])  # fmt: skip
def test_real_tests_are_left_alone(code):
    assert found(code).problems == []


def test_only_what_the_pull_request_changes_counts():
    old = GOOD + "\ndef test_old():\n    assert True\n"
    assert found(old + "\ndef test_more():\n    assert add(2, 2) == 4\n", old) == found(old, old)
    assert found(old, old).problems == found(old, old).facts == []
    (problem,) = found(old.replace("    assert add(1, 2) == 3\n    assert add(0, 0) == 0\n", "    assert True\n"), old).problems
    assert "test_add" in problem["problem"]


def test_a_real_test_that_is_switched_off_is_a_problem():
    (problem,) = found("import pytest\n" + GOOD.replace("def test", "@pytest.mark.skip\ndef test"), GOOD).problems
    assert "it is skipped" in problem["problem"]


def test_removed_and_weaker_tests_are_facts_for_the_reviewer():
    assert found("from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n", GOOD).facts == ["tests/test_calc.py: test_add has 1 checks fewer than before."]
    assert found(None, GOOD).facts == ["tests/test_calc.py: 1 tests were removed: test_add."]
    assert found("from calc import add\n", GOOD).facts == ["tests/test_calc.py: 1 tests were removed: test_add."]
    assert found("def test_a():\n    f()\n").facts == ["tests/test_calc.py: test_a has no check of its own, so it only notices a crash."]
    assert found(GOOD.replace("test_add", "test_sum"), GOOD).facts == [], "a new name is no removal"
    assert look({"tests/test_calc.py": (GOOD, None), "tests/unit/test_calc.py": (None, GOOD)}).facts == [], "and neither is a new place"


def test_an_old_test_in_a_new_place_is_not_new():
    skipped = "import pytest\n\n@pytest.mark.skip\ndef test_old():\n    assert f() == 1\n"
    assert look({"tests/test_old.py": (skipped, None), "tests/test_new.py": (None, skipped)}).problems == []
    assert found(skipped.replace("test_old", "test_renamed"), skipped).problems == []
    (problem,) = look({"tests/test_old.py": (skipped, skipped), "tests/test_new.py": (None, skipped)}).problems
    assert problem["file"] == "tests/test_new.py", "a copy is new"
    twice = skipped + skipped.partition("\n\n")[2].replace("test_old", "test_more")
    assert len(look({"tests/test_old.py": (skipped, None), "tests/test_new.py": (None, twice)}).problems) == 1, "one old test excuses one"
    script = "it.skip('adds', () => {\n"
    assert look({"src/a.test.ts": (script, None), "src/b.test.ts": (None, script)}).problems == []
    assert len(look({"src/a.test.ts": (script, None), "src/b.test.ts": (None, script * 3)}).problems) == 2
    assert len(look({"src/a.test.ts": (script, script), "src/b.test.ts": (None, script)}).problems) == 1


@pytest.mark.parametrize("line", [
    'test.skip(browserName === "webkit", "no clipboard");', "test.skip(({ browserName }) => browserName === 'webkit', 'x');", "fit(points);", "expect(fit(points)).toBe(3);",
    'expect(lint("it.skip(1)")).toEqual(["skip"]);', "expect(lint('it.only(\\'a\\')')).toBe(1);", 'expect(lint("expect(true).toBe(true)")).toBe(1);', "expect(add(1, 1)).toBe(2);",
])  # fmt: skip
def test_real_javascript_is_left_alone(line):
    assert found(line + "\n", "", "src/add.test.ts").problems == []


def test_code_that_cannot_be_read_is_a_fact_and_no_crash():
    result = look({"tests/test_calc.py": (GOOD, "def test_a(:\n"), "tests/test_b.py": (None, "def test_b():\n    assert True\n"), "tests/test_c.py": ("(" * 5000, GOOD)})
    assert "could not be read" in result.facts[0] and any("test_b" in p["problem"] for p in result.problems)


@pytest.mark.parametrize("line, said", [
    ("it.skip('adds', () => {})", "skipped"), ("xit('adds', () => {})", "skipped"), ("test.todo('adds')", "skipped"), ("test.skip();", "skipped"), ("test.skip(true, 'later');", "skipped"), ("it.skip(", "skipped"), ("describe.skip(Foo.name, () => {", "skipped"), ("it.skip.each([1])('x', f)", "skipped"), ("test.concurrent.skip('x', f)", "skipped"),
    ("it.only(title, async () => {", "only"), ("it.only.each([1])('x', f)", "only"), ("fit('adds', () => {})", "only"), ("describe.only('x', () => {", "only"),
    ("expect(true).toBe(true);", "always true"), ("expect(true).toBeTruthy();", "always true"), ("expect(1).toEqual(1);", "always true"), ("assert(true);", "always true"),
])  # fmt: skip
def test_javascript(line, said):
    good = "it('adds', () => {\n  expect(add(1, 2)).toBe(3);\n});\n"
    (problem,) = found(good + line + "\n", good, "src/add.test.ts").problems
    assert said in problem["problem"] and problem["line"] == 4
    assert found(good + line + "\n", good + line + "\n", "src/add.test.ts").problems == []
    assert found("", good, "src/add.test.ts").facts == ["src/add.test.ts has 1 tests fewer than before."]
    assert found(good + "// " + line + "\nsubmit.skip(1)\n", good, "src/add.test.ts").problems == []
