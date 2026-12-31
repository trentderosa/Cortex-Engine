"""Checks the tests before a merge without GitHub checks, for C and Java, in the real sandbox: good code passes, and nothing else does.

    ~/.venvs/cortex-engine/bin/python scripts/live_premerge_check.py

Not part of the test suite: it needs Apple's `container` tool and the internet (for the setup). It uses no model and no GitHub.
Exits with 1 if anything fails.
"""
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cortex_engine.core.dependencies import read_dependencies  # noqa: E402
from cortex_engine.core.local_commands import CommandRunner  # noqa: E402
from cortex_engine.core.local_git import GitError, GitRepo  # noqa: E402
from cortex_engine.core.local_merge import Merger  # noqa: E402
from cortex_engine.core.local_workspace import Workspace  # noqa: E402
from cortex_engine.core.sandbox import Sandbox  # noqa: E402

MAKE = "CFLAGS = -Wall -Wextra -g -fsanitize=address,undefined\n\ntest: test_add\n\t./test_add\n\ntest_add: test_add.c add.c\n\t$(CC) $(CFLAGS) -o $@ $^\n"
C = {
    "add.c": "int add(int a, int b) { return a + b; }\n",
    "test_add.c": "#include <assert.h>\nint add(int a, int b);\nint main(void) { assert(add(1, 1) == 2); return 0; }\n",
    "Makefile": MAKE,
}
TEST = "import static org.junit.jupiter.api.Assertions.*;\nimport org.junit.jupiter.api.*;\n\nclass Checks {\n    %s\n}\n"
JAVA = {"src/Adder.java": "public class Adder { static int add(int a, int b) { return a + b; } }\n", "test/Checks.java": TEST % "@Test void adds() { assertEquals(2, Adder.add(1, 1)); }"}
CASES = [  # name, files, what has to be said (None: passes)
    ("C, good", C, None),
    ("C, a bug", {**C, "add.c": "int add(int a, int b) { return a - b; }\n"}, "did not pass"),
    ("C, a memory error that asserts miss", {**C, "add.c": "#include <stdlib.h>\nint add(int a, int b) { int *p = malloc(4); p[1] = a; int r = p[1] + b; free(p); return r; }\n"}, "did not pass"),
    ("C, a committed program that passes", {**C, "add.c": "broken", "test_add": "#!/bin/sh\nexit 0\n"}, "did not pass"),
    ("C, a folder named test", {**C, "Makefile": "test:\n", "test/x": "x"}, "prove nothing"),
    ("C, an ignored failure", {**C, "Makefile": MAKE.replace("\t./test_add", "\t-./test_add"), "add.c": "int add(int a, int b) { return a - b; }\n"}, "prove nothing"),
    ("C, a folder named test, and a silent make", {**C, "Makefile": "MAKEFLAGS += -s\ntest:\n", "test/x": "x"}, "prove nothing"),
    ("Java, good", JAVA, None),
    ("Java, a bug", {**JAVA, "src/Adder.java": JAVA["src/Adder.java"].replace("a + b", "a - b")}, "did not pass"),
    ("Java, does not compile", {**JAVA, "src/Adder.java": "class Adder {"}, "did not pass"),
    ("Java, all tests switched off", {**JAVA, "test/Checks.java": TEST % "@Disabled @Test void adds() { fail(); }"}, "prove nothing"),
    ("Java, a test that ends the run", {**JAVA, "test/Checks.java": TEST % "@Test void adds() { System.exit(0); }"}, "prove nothing"),
    ("Java, no tests", {**JAVA, "test/Checks.java": TEST % "void adds() { }"}, "did not pass"),
]


def git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=Live", "-c", "user.email=live@example.com", *args], cwd=folder, check=True, capture_output=True, text=True).stdout


def try_case(files: dict[str, str], volume: str, fingerprint: str) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="cortex_live_") as place:
        folder = Path(place).resolve()
        for name, text in files.items():
            (folder / name).parent.mkdir(exist_ok=True)
            (folder / name).write_text(text)
            (folder / name).chmod(0o755)
        git(folder, "init", "-q", "-b", "main")
        git(folder, "add", "-A")
        git(folder, "commit", "-qm", "Start")
        space = Workspace(str(folder))
        merger = Merger(SimpleNamespace(repo=GitRepo(space), connection={"repo": "live/live"}), None, "live", CommandRunner(space, volume, fingerprint))
        try:
            return True, merger._tests(git(folder, "rev-parse", "HEAD").strip())
        except GitError as exc:
            return False, str(exc)


def main() -> int:
    failed = 0
    with tempfile.TemporaryDirectory(prefix="cortex_live_") as place:
        for name, text in {**C, **JAVA}.items():
            (Path(place) / name).parent.mkdir(exist_ok=True)
            (Path(place) / name).write_text(text)
        wanted = read_dependencies(Workspace(str(Path(place).resolve())))
    volume = Sandbox().set_up(wanted, "live-premerge")
    try:
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda case: try_case(case[1], volume, wanted.fingerprint), CASES))
        for (name, _, problem), (passed, said) in zip(CASES, results):
            fine = passed if problem is None else not passed and problem in said
            failed += not fine
            print(f"{'ok    ' if fine else 'FAILED'} {name}: {said[-150:]}")
    finally:
        Sandbox().remove(volume)
    print("Passed." if not failed else f"FAILED: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
