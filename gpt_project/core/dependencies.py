"""Which packages a project folder asks for, read from its usual files. Only names and versions from the public registries are taken over.

Addresses, local paths and options are left out and listed for the user: they may hold passwords, and they could make the
installer fetch something other than what the user was shown.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from .local_workspace import Workspace, WorkspaceError

PYTHON_FILES = ("requirements.txt", "requirements-dev.txt", "requirements-test.txt", "dev-requirements.txt", "test-requirements.txt")
C_FILES = (".c", ".cc", ".cpp", ".cxx")  # not headers: other projects have those too
JUNIT_VERSION = "6.1.3"  # one file with everything, also for tests in the style of JUnit 4
JUNIT_SHA256 = "e62b96ac475dbcde8599ea905d088f65d90778f86e259b856a49fa5c4ea256ec"
JUNIT_JAR = "/deps/java/junit.jar"
MAX_PACKAGES = 500
MAX_LINE_CHARS = 300  # checked before any pattern: some of them take very long on a long line
MAX_LEFT_OUT = 50  # shown
_REQUIREMENT = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?: *\[[A-Za-z0-9._, -]*\])?(?: *\(?[<>=!~][A-Za-z0-9.,*+!<>=~ ]*\)?)?(?: *;[\w .'\"<>=!~()]+)?"
)
_NPM_NAME = re.compile(r"(?:@[a-z0-9~][\w.~-]*/)?[a-zA-Z0-9~][\w.~-]*")
_NPM_VERSION = re.compile(r"[\w .^~<>=|*+-]*")
_NPM_REGISTRY = "https://registry.npmjs.org/"


@dataclass
class Dependencies:
    python: list[str] = field(default_factory=list)
    node: dict[str, dict[str, str]] = field(default_factory=dict)  # as in package.json
    lock: str | None = None
    c: bool = False
    java: bool = False
    left_out: list[str] = field(default_factory=list)

    @property
    def kinds(self) -> list[str]:
        return [kind for kind in ("python", "node", "c", "java") if getattr(self, kind)]

    @property
    def package_json(self) -> dict:
        return {"name": "sandbox", "version": "1.0.0", "private": True, **self.node}

    @property
    def fingerprint(self) -> str:
        """Identifies exactly what would be installed."""
        # Projects without C and Java keep the fingerprint they had before there were these two.
        more = [*(["c"] if self.c else []), *([f"junit {JUNIT_VERSION}"] if self.java else [])]
        return hashlib.sha256(json.dumps([self.python, self.node, self.lock, *more]).encode()).hexdigest()

    def describe(self) -> dict:
        node = [f"{name} {version}".strip() for group in self.node.values() for name, version in group.items()]
        more = len(self.left_out) - MAX_LEFT_OUT
        left_out = self.left_out[:MAX_LEFT_OUT] + ([f"and {more} more"] if more > 0 else [])
        tools = [*(["C: gcc and make"] if self.c else []), *([f"Java: OpenJDK 21 and JUnit {JUNIT_VERSION}"] if self.java else [])]
        return {"python": self.python, "node": node, "tools": tools, "left_out": left_out, "fingerprint": self.fingerprint}


def read_dependencies(folder: Workspace) -> Dependencies:
    found = Dependencies()
    is_python = any([_read_requirements(folder, found), _read_pyproject(folder, found)])
    is_node = _read_package_json(folder, found)
    endings = folder.endings()
    found.c, found.java = not endings.isdisjoint(C_FILES), ".java" in endings
    if is_python or not is_node:  # a folder without any such file can still hold Python scripts and tests
        for tool in ("pytest", "ruff"):  # to test and to lint. A version that the project asks for counts
            if not any(re.match(rf"{tool}(?![\w.-])", line, re.I) for line in found.python):
                found.python.append(tool)
    found.python = list(dict.fromkeys(found.python))
    if len(found.python) + sum(map(len, found.node.values())) > MAX_PACKAGES:
        raise WorkspaceError(f"This project asks for more than {MAX_PACKAGES} packages, which is too many for the sandbox.")
    return found


def _text(folder: Workspace, path: str, found: Dependencies) -> str | None:
    if not folder.has_file(path):
        return None
    try:
        return folder.read_text(path)
    except WorkspaceError as exc:
        found.left_out.append(str(exc))
        return None


def _add_python(line: str, source: str, found: Dependencies) -> None:
    line = line.replace("\t", " ")
    # Printable: a line break inside an entry would add a requirement that the user was not shown.
    if len(line) <= MAX_LINE_CHARS and line.isprintable() and _REQUIREMENT.fullmatch(line):
        found.python.append(line)
    else:
        found.left_out.append(f"{source}: {_without_secrets(line)}")


def _without_secrets(line: str) -> str:
    """Enough of a line to recognize it. An address may hold a password."""
    if len(line) > MAX_LINE_CHARS:
        return "(a very long line)"
    return re.sub(r"\S*(?://|@)\S*", "(address)", line)[:80]


def _read_requirements(folder: Workspace, found: Dependencies) -> bool:
    waiting = [name for name in PYTHON_FILES if folder.has_file(name)]
    seen: set[str] = set()
    while waiting:
        name = waiting.pop(0)
        if name in seen or len(seen) > 20:
            continue
        seen.add(name)
        text = _text(folder, name, found) or ""
        for line in re.sub(r"\\\r?\n", " ", text.removeprefix("\ufeff")).splitlines():
            line = re.sub(r"\s--hash=\S+", "", re.sub(r"(^|\s)#.*", "", line)).strip()
            include = len(line) <= MAX_LINE_CHARS and re.fullmatch(r"(?:-r|--requirement)[\s=]*(\S+)", line)
            if include and len(waiting) > 20:
                found.left_out.append(f"{name}: too many included files")
                break
            if include:
                parent = name.rpartition("/")[0]
                waiting.append(f"{parent}/{include[1]}" if parent else include[1])
            elif line:
                _add_python(line, name, found)
    return bool(seen)


def _read_pyproject(folder: Workspace, found: Dependencies) -> bool:
    text = _text(folder, "pyproject.toml", found)
    if text is None:
        return False
    import tomllib

    try:
        data = tomllib.loads(text)
        project = data.get("project") or {}
        lines = list(project.get("dependencies") or [])
        for groups in (project.get("optional-dependencies") or {}, data.get("dependency-groups") or {}):
            for name, extra in groups.items():
                if name.lower() in ("dev", "test", "tests", "testing"):
                    lines += [line for line in extra if isinstance(line, str)]
        for line in lines:
            _add_python(str(line).strip(), "pyproject.toml", found)
        if ((data.get("tool") or {}).get("poetry") or {}).get("dependencies"):
            found.left_out.append("pyproject.toml: Poetry's own dependency lists are not read")
    except (tomllib.TOMLDecodeError, AttributeError, TypeError, RecursionError):
        found.left_out.append("pyproject.toml is not valid")
    return True


def _read_package_json(folder: Workspace, found: Dependencies) -> bool:
    text = _text(folder, "package.json", found)
    if text is None:
        return False
    try:
        data = json.loads(text)
        before = len(found.left_out)
        for group in ("dependencies", "devDependencies"):
            taken = {}
            for name, version in (data.get(group) or {}).items():
                fits = max(len(name), len(version)) <= MAX_LINE_CHARS and (name + version).isprintable()
                if fits and _NPM_NAME.fullmatch(name) and _NPM_VERSION.fullmatch(version):
                    taken[name] = version
                else:
                    found.left_out.append(f"package.json: {_without_secrets(name)}")
            found.node[group] = taken
        special = data.keys() & {"overrides", "workspaces", "optionalDependencies", "peerDependencies"}
        exact = len(found.left_out) == before and not special
    except (ValueError, AttributeError, TypeError, RecursionError):
        found.node.clear()
        found.left_out.append("package.json is not valid")
        return True
    lock = _text(folder, "package-lock.json", found)
    if lock and exact and _only_public(lock):
        found.lock = lock
    elif lock:
        found.left_out.append("package-lock.json: not used, so versions may differ from it")
    return True


def _only_public(lock: str) -> bool:
    try:
        data = json.loads(lock)
        packages = data["packages"]
        return data["lockfileVersion"] in (2, 3) and len(packages) > 1 and all(str(p["resolved"]).startswith(_NPM_REGISTRY) and not p.get("link") for path, p in packages.items() if path)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False
