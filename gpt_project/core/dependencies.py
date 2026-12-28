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
MAX_PACKAGES = 500
_REQUIREMENT = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?\s*(\[[A-Za-z0-9._, -]*\])?\s*(\(?[<>=!~][A-Za-z0-9.,*+!<>=~ ]*\)?)?\s*(;[\w\s.'\"<>=!~()]+)?"
)
_NPM_NAME = re.compile(r"(?:@[a-z0-9~][\w.~-]*/)?[a-zA-Z0-9~][\w.~-]*")
_NPM_VERSION = re.compile(r"[\w\s.^~<>=|*+-]*")
_NPM_REGISTRY = "https://registry.npmjs.org/"


@dataclass
class Dependencies:
    python: list[str] = field(default_factory=list)
    node: dict[str, dict[str, str]] = field(default_factory=dict)  # as in package.json
    lock: str | None = None
    left_out: list[str] = field(default_factory=list)

    @property
    def kinds(self) -> list[str]:
        return [kind for kind in ("python", "node") if getattr(self, kind)]

    @property
    def package_json(self) -> dict:
        return {"name": "sandbox", "version": "1.0.0", "private": True, **self.node}

    @property
    def fingerprint(self) -> str:
        """Identifies exactly what would be installed."""
        return hashlib.sha256(json.dumps([self.python, self.node, self.lock]).encode()).hexdigest()

    def describe(self) -> dict:
        node = [f"{name} {version}".strip() for group in self.node.values() for name, version in group.items()]
        return {"python": self.python, "node": node, "left_out": self.left_out, "fingerprint": self.fingerprint}


def read_dependencies(folder: Workspace) -> Dependencies:
    found = Dependencies()
    is_python = any([_read_requirements(folder, found), _read_pyproject(folder, found)])
    is_node = _read_package_json(folder, found)
    if is_python or not is_node:  # a folder without any such file can still hold Python scripts and tests
        if not any(re.match(r"pytest(?![\w.-])", line, re.I) for line in found.python):
            found.python.append("pytest")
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
    if _REQUIREMENT.fullmatch(line):
        found.python.append(line)
    else:
        found.left_out.append(f"{source}: {_without_secrets(line)}")


def _without_secrets(line: str) -> str:
    """Enough of a line to recognize it. An address may hold a password."""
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
            include = re.fullmatch(r"(?:-r|--requirement)[\s=]*(\S+)", line)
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
    except (tomllib.TOMLDecodeError, AttributeError, TypeError):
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
                if _NPM_NAME.fullmatch(name) and _NPM_VERSION.fullmatch(version):
                    taken[name] = version
                else:
                    found.left_out.append(f"package.json: {_without_secrets(name)}")
            found.node[group] = taken
        special = data.keys() & {"overrides", "workspaces", "optionalDependencies", "peerDependencies"}
        exact = len(found.left_out) == before and not special
    except (ValueError, AttributeError, TypeError):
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
        packages = json.loads(lock)["packages"]
        return all(str(p["resolved"]).startswith(_NPM_REGISTRY) and not p.get("link") for path, p in packages.items() if path)
    except (ValueError, KeyError, TypeError, AttributeError):
        return False
