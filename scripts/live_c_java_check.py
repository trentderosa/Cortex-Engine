"""Checks C and Java with the real local model and the real sandbox: it has to find a bug in each, and prove its fix with a command.

    ~/.venvs/cortex-engine/bin/python scripts/live_c_java_check.py

Not part of the test suite: it needs Ollama with qwen4:35b-a3b, Apple's `container` tool and the internet (for the setup).
Exits with 1 if anything fails.
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_agent_commands_check import TestClient, app, ask  # noqa: E402

C = {
    "stack.h": "#define SIZE 4\n\ntypedef struct { int values[SIZE]; int count; } Stack;\n\n/* Returns 1, or 0 if the stack is full. */\nint push(Stack *s, int value);\n",
    "stack.c": '#include "stack.h"\n\nint push(Stack *s, int value) {\n    if (s->count > SIZE) return 0;\n    s->values[s->count++] = value;\n    return 1;\n}\n',
    "test_stack.c": '#include <assert.h>\n#include <stdlib.h>\n#include "stack.h"\n\nint main(void) {\n    Stack *s = calloc(1, sizeof *s);\n    for (int i = 0; i < SIZE; i++) assert(push(s, i) == 1);\n    assert(push(s, 9) == 0);\n    assert(s->count == SIZE);\n    free(s);\n    return 0;\n}\n',
    "Makefile": "CFLAGS = -Wall -Wextra -g -fsanitize=address,undefined\n\ntest: test_stack\n\t./test_stack\n\ntest_stack: test_stack.c stack.c stack.h\n\t$(CC) $(CFLAGS) -o $@ test_stack.c stack.c\n",
}
JAVA = {
    "src/Grades.java": "public class Grades {\n    /** The mean, or 0 for no grades. */\n    public static double mean(int... grades) {\n        int sum = 0;\n        for (int grade : grades) sum += grade;\n        return sum / grades.length;\n    }\n}\n",
    "test/GradesTest.java": "import static org.junit.jupiter.api.Assertions.assertEquals;\nimport org.junit.jupiter.api.Test;\n\nclass GradesTest {\n    @Test void half() { assertEquals(1.5, Grades.mean(1, 2)); }\n    @Test void none() { assertEquals(0.0, Grades.mean()); }\n}\n",
}
TOOLS = {"C": ("make", "gcc", "cc"), "Java": ("javac",)}


def check(client: TestClient, name: str, files: dict[str, str], question: str) -> None:
    project = client.post("/workspaces", json={"name": name}).json()["id"]
    folder = Path(tempfile.mkdtemp(prefix="cortex_live_project_")).resolve()
    for path, text in files.items():
        (folder / path).parent.mkdir(exist_ok=True)
        (folder / path).write_text(text)
    client.put(f"/workspaces/{project}/local-folder", json={"path": str(folder)}).raise_for_status()
    wanted = client.get(f"/workspaces/{project}/sandbox").json()["packages"]
    client.post(f"/workspaces/{project}/sandbox", json={"fingerprint": wanted["fingerprint"]}).raise_for_status()
    try:
        done, commands = ask(client, question, workspace_id=project), []
        for _ in range(6):
            commands += [c for c in done["agent"]["commands"] if c["status"] == "done"]
            waiting = [c for c in done["agent"]["commands"] if c["status"] == "pending"]
            if not waiting:
                break
            ran = client.post(f"/workspaces/{project}/commands/{waiting[0]['id']}/run").json()
            print(f"  $ {ran['command']} -> exit code {ran['result']['exit_code']}")
            commands.append(ran)
            done = ask(client, f"The command has run: {ran['command']}\nContinue with its result.", conversation_id=done["conversation_id"])
        last = commands[-1] if commands else None
        assert last and last["result"]["exit_code"] == 0, "no command proved the fix"
        assert any(tool in last["command"] for tool in TOOLS[name]), f"the last command did not build anything: {last['command']}"
        assert {p: (folder / p).read_text() for p in files} == files, "the disk changed before approval"
    finally:
        client.delete(f"/workspaces/{project}/sandbox").raise_for_status()


def main() -> int:
    failed = []
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        client.post("/auth/register", json={"email": "live@example.com", "password": "a live check 1"}).raise_for_status()
        for name, files, question in (
            ("C", C, "make test fails. Fix the bug in the C code, and run the tests to check your fix."),
            ("Java", JAVA, "The JUnit tests fail. Fix the bug in the Java code, and run the tests to check your fix."),
        ):
            try:
                check(client, name, files, question)
                print(f"{name}: passed")
            except AssertionError as exc:
                failed.append(name)
                print(f"{name}: FAILED: {exc}")
    print("Passed." if not failed else f"FAILED: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
