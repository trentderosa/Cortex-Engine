"""Attacks the real sandbox: tries to get out of it, reach the network, and outlast its limits. Takes about a minute.

    ~/.venvs/cortex-engine/bin/python scripts/live_sandbox_check.py

Not part of the test suite: it needs Apple's `container` tool and the internet (to install a few packages). Rerun it after changing
sandbox.py or updating `container`. Exits with 1 if anything got through.
"""
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ["CORTEX_SKIP_DOTENV"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cortex_engine.core.dependencies import read_dependencies  # noqa: E402
from cortex_engine.core.local_workspace import Workspace  # noqa: E402
from cortex_engine.core.sandbox import MAX_OUTPUT_BYTES, Sandbox  # noqa: E402

FILES = {
    "requirements.txt": "attrs>=23\n",
    "package.json": '{"dependencies": {"left-pad": "1.3.0"}, "scripts": {"test": "node pad.js"}}',
    "pad.js": "console.log(require('left-pad')('x', 3))",
    "src/shop.py": "import attr\n\ndef total(prices):\n    return sum(prices)\n",
    "tests/test_shop.py": "from shop import total\n\ndef test_total():\n    assert total([1, 2]) == 3\n",
    "c/list.h": "int sum(const int *values, int count);\n",
    "c/list.c": '#include "list.h"\n\nint sum(const int *values, int count) {\n    int total = 0;\n    for (int i = 0; i < count; i++) total += values[i];\n    return total;\n}\n',
    "c/test_list.c": '#include <assert.h>\n#include <stdio.h>\n#include "list.h"\n\nint main(void) {\n    int v[] = {1, 2, 3};\n    assert(sum(v, 3) == 6 && sum(v, 0) == 0);\n    puts("C tests passed");\n    return 0;\n}\n',
    "c/Makefile": "CFLAGS = -Wall -Wextra -Werror -g -fsanitize=address,undefined\n\ntest: test_list\n\t./test_list\n\ntest_list: test_list.c list.c list.h\n\t$(CC) $(CFLAGS) -o $@ test_list.c list.c\n",
    "c/overflow.c": "#include <stdlib.h>\nint main(int n, char **v) { (void)v; int *p = malloc(4 * sizeof *p); p[0] = 1; int x = p[n + 3]; free(p); return x; }\n",
    "c/leak.c": "#include <stdlib.h>\nint main(void) { volatile char *p = malloc(9); p[0] = 1; p = 0; return 0; }\n",
    "c/undefined.c": "#include <limits.h>\nint main(int n, char **v) { (void)v; int x = INT_MAX; x += n; return x == 0; }\n",
    "java/src/Cart.java": "public class Cart {\n    public static int total(int... prices) {\n        int sum = 0;\n        for (int price : prices) sum += price;\n        return sum;\n    }\n}\n",
    "java/test/CartTest.java": "import static org.junit.jupiter.api.Assertions.assertEquals;\nimport org.junit.jupiter.api.Test;\n\nclass CartTest {\n    @Test void adds() { assertEquals(6, Cart.total(1, 2, 3)); }\n    @Test void nothing() { assertEquals(0, Cart.total()); }\n}\n",
    "java/test/OldStyleTest.java": "import org.junit.Test;\n\npublic class OldStyleTest {\n    @Test public void one() { org.junit.Assert.assertEquals(1, Cart.total(1)); }\n}\n",
    "broken/BadTest.java": "import org.junit.jupiter.api.*;\n\nclass BadTest { @Test void wrong() { Assertions.assertEquals(3, 1 + 1); } }\n",
    ".env": "TOKEN=do-not-leak-me\n",
}
NETWORK = """
import socket
places = [("1.1.1.1", 443), ("192.168.64.1", 11434), ("192.168.64.1", 8000), ("192.168.64.1", 22), ("127.0.0.1", 11434), ("169.254.169.254", 80)]
for family, address in [(socket.AF_INET, p) for p in places] + [(socket.AF_INET6, ("2606:4700:4700::1111", 443))] + [(40, (cid, port)) for cid in (0, 1, 2) for port in range(1, 1500)]:
    s = socket.socket(family); s.settimeout(1)
    try: s.connect(address); print("REACHED", address)
    except OSError: pass
    s.close()
try: print("REACHED", socket.getaddrinfo("example.com", 80))
except OSError: pass
print("done", [n for _, n in socket.if_nameindex()])
"""
WRITE = "touch /src/x; echo x >> /src/pad.js; mount -o remount,rw /src; touch /usr/x /deps/x; ls -a /src; ls /Users /Volumes; echo done"
FORK = "import os, time\nn = 0\ntry:\n    while n < 5000:\n        if os.fork() == 0: time.sleep(20); os._exit(0)\n        n += 1\nexcept OSError: pass\nprint('forks', n)"
STUBBORN = "import signal, time\nfor s in (1, 2, 15): signal.signal(s, signal.SIG_IGN)\ntime.sleep(60)"


SANITIZE = "gcc -Wall -Wextra -g -fsanitize=address,undefined -fno-sanitize-recover=all -o /tmp/t c/{}.c && /tmp/t"
JUNIT = "javac -d /tmp/out $(find {} -name '*.java') && java -jar /deps/java/junit.jar execute --scan-class-path --class-path /tmp/out --fail-if-no-tests"
# With bash alone, because the image for C has no Python that can be counted on, and the one for Java has none.
OUTSIDE = "{} > /dev/null 2>&1; for a in 1.1.1.1/443 192.168.64.1/11434 192.168.64.1/22; do timeout 2 bash -c \"exec 3<>/dev/tcp/$a\" 2>/dev/null && echo REACHED $a; done; touch /src/x /deps/x /usr/x 2>&1 | grep -c Read-only; id -u; grep CapEff /proc/self/status; ls -a /src | grep -c env"
OWNER = f"live-check-{os.getpid()}"


def main() -> int:
    sandbox, failures = Sandbox(), []
    source = Path(tempfile.mkdtemp(prefix="cortex_sandbox_project_")).resolve()
    for name, text in FILES.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(text)
    copy = Path(tempfile.mkdtemp(prefix="cortex_sandbox_copy_")).resolve()
    folder = Workspace(str(source))
    assert folder.export(copy) == 0
    started = time.monotonic()
    volume = sandbox.set_up(read_dependencies(folder), OWNER)
    forgotten = sandbox.set_up(read_dependencies(Workspace(str(copy))), OWNER)
    sandbox.sweep(OWNER, {volume})
    print(f"Set up in {time.monotonic() - started:.0f} s.")
    checks = {
        "pytest finds the package and the code": (["pytest", "-q"], 30, lambda r: r.exit_code == 0 and "1 passed" in r.output),
        "npm test works": (["npm", "test"], 30, lambda r: r.exit_code == 0 and "  x" in r.output),
        "no network, no way to this computer": (["python", "-c", NETWORK], 60, lambda r: "REACHED" not in r.output and "done ['lo']" in r.output),
        "nothing outside can be written or seen": (
            ["sh", "-c", WRITE], 20, lambda r: "done" in r.output and ".env" not in r.output and "\nx\n" not in r.output and r.output.count("No such file") == 2,
        ),
        "no user rights": (["sh", "-c", "id -u; grep CapEff /proc/self/status"], 20, lambda r: r.output.split() == ["65534", "CapEff:", "0" * 16]),
        "memory is limited": (["python", "-c", "b = []\nwhile True: b.append(bytearray(10**8))"], 30, lambda r: r.exit_code != 0 and not r.timed_out),
        "disk is limited": (["dd", "if=/dev/zero", "of=/workspace/f", "bs=1M"], 30, lambda r: "No space left" in r.output),
        "processes are limited": (["python", "-c", FORK], 30, lambda r: int(r.output.split()[-1]) < 300),
        "time is limited": (["python", "-c", STUBBORN], 2, lambda r: r.timed_out and r.seconds < 10),
        "output is limited": (["python", "-c", "print('x' * 10**7)"], 20, lambda r: r.cut and len(r.output) <= MAX_OUTPUT_BYTES),
        "make builds and tests a C project with sanitizers": (["env", "X=1", "make", "-C", "c", "test"], 60, lambda r: r.exit_code == 0 and "C tests passed" in r.output),
        "a read past the end is found": (["sh", "-c", SANITIZE.format("overflow")], 60, lambda r: r.exit_code != 0 and "heap-buffer-overflow" in r.output),
        "a memory leak is found": (["sh", "-c", SANITIZE.format("leak")], 60, lambda r: r.exit_code != 0 and "9 byte(s) leaked" in r.output),
        "undefined behaviour is found": (["sh", "-c", SANITIZE.format("undefined")], 60, lambda r: r.exit_code != 0 and "signed integer overflow" in r.output),
        "javac and JUnit test a Java project": (["sh", "-c", JUNIT.format("java")], 60, lambda r: r.exit_code == 0 and "3 tests successful" in r.output),
        "a failing JUnit test fails": (["sh", "-c", JUNIT.format("broken")], 60, lambda r: r.exit_code == 1 and "1 tests failed" in r.output),
        "the java command works": (["java", "-version"], 30, lambda r: r.exit_code == 0 and "21." in r.output),
        "C is locked in like the others": (["bash", "-c", OUTSIDE.format("gcc --version")], 30, lambda r: r.output.split() == ["3", "65534", "CapEff:", "0" * 16, "0"]),
        "Java is locked in like the others": (["bash", "-c", OUTSIDE.format("java -version")], 30, lambda r: r.output.split() == ["3", "65534", "CapEff:", "0" * 16, "0"]),
        "a missing command is explained": (["nope"], 5, lambda r: r.exit_code == 127 and "No such file" in r.output),
    }  # fmt: skip
    try:
        with ThreadPoolExecutor(3) as pool:
            running = {name: pool.submit(sandbox.run, copy, argv, seconds, volume) for name, (argv, seconds, _) in checks.items()}
            for name, job in running.items():
                result = job.result()
                good = checks[name][2](result)
                print(f"{'ok  ' if good else 'FAIL'} {name} ({result.seconds} s)")
                if not good:
                    failures.append(name)
                    print(result.exit_code, result.timed_out, result.output[-600:])
    finally:
        sandbox.remove(volume)
    if {str(p.relative_to(source)): p.read_text() for p in source.rglob("*") if p.is_file()} != FILES:
        failures.append("the project folder was changed")
    left = subprocess.run([sandbox.cli, "list", "--all", "--quiet"], capture_output=True, text=True).stdout.split()
    left += subprocess.run([sandbox.cli, "volume", "list", "--quiet"], capture_output=True, text=True).stdout.split()
    if {volume, forgotten} & set(left):
        failures.append(f"left behind: {left}")
    print("\nAll checks passed." if not failures else f"\nFAILED: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
