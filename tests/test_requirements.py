"""Everything the app imports must be declared in requirements.in and pinned in requirements.txt.

requirements.txt is the only file Render and Docker install. The test environment also has requirements-dev.txt,
so a missing runtime package does not show up as an ImportError here. That is how `httpx` once passed every test
and then stopped the deploy at startup.
"""
import ast
import re
import sys
from importlib.metadata import PackageNotFoundError, packages_distributions, version

from packaging.requirements import Requirement

from cortex_engine.core.config import BASE_DIR

# Imported inside try/except with a working fallback, so not required.
OPTIONAL = {"ddgs"}
# Never imported by our code, but needed: by FastAPI at startup for Form/File routes, and by uvicorn for the screen of the desktop.
# requirements-local.txt: imported only when they are used, and never installed on Render. By the one file that may import them.
LOCAL_BY_FILE = {"speech.py": {"faster_whisper", "av", "numpy"}, "mac_native.py": {"Quartz", "ApplicationServices", "AppKit"}, "mac_cursor.py": {"AppKit", "Foundation", "objc"}, "listening.py": {"sounddevice"}, "mcp_client.py": {"mcp", "httpx2"}}
LOCAL = set().union(*LOCAL_BY_FILE.values())
IMPLICIT = {"python-multipart", "websockets"}


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared(text: str) -> set[str]:
    lines = (line.split("#")[0].strip() for line in text.splitlines())
    return {_normalize(re.match(r"[A-Za-z0-9._-]+", line).group()) for line in lines if line and not line.startswith("-")}


def _imported_modules(source: str) -> set[str]:
    """Top-level third-party modules, including imports inside functions."""
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names.add(node.module.split(".")[0])
    return names - set(sys.stdlib_module_names) - {"cortex_engine"}


def _undeclared(modules: set[str], declared: set[str]) -> set[str]:
    distributions = packages_distributions()
    return {
        module
        for module in modules - OPTIONAL
        if not declared & {_normalize(name) for name in distributions.get(module, [module])}
    }


def _read(name: str) -> str:
    return (BASE_DIR / name).read_text(encoding="utf-8")


def test_every_runtime_import_is_declared():
    files = [*(BASE_DIR / "cortex_engine").rglob("*.py"), *BASE_DIR.glob("run_*.py")]
    modules = set().union(*(_imported_modules(path.read_text(encoding="utf-8")) for path in files))
    assert {"fastapi", "httpx", "openai", "docx"} <= modules  # the scan really found our imports
    declared = _declared(_read("requirements.in"))
    assert not _undeclared(modules - LOCAL, declared), "add these to requirements.in and regenerate requirements.txt"
    for path in files:
        assert LOCAL & _imported_modules(path.read_text(encoding="utf-8")) == LOCAL_BY_FILE.get(path.name, set()), path
    assert IMPLICIT <= declared


def _requirements(name: str) -> list[Requirement]:
    return [Requirement(line) for line in _read(name).splitlines() if line and not line.startswith("#")]


def test_every_package_render_installs_has_an_exact_version():
    pins = {}
    for item in _requirements("requirements.txt"):
        (spec,) = item.specifier  # exactly one, e.g. ==1.2.3
        assert spec.operator == "==" and "*" not in spec.version, item
        pins[_normalize(item.name)] = spec.version
    stale = [str(item) for item in _requirements("requirements.in") if pins.get(_normalize(item.name), "0") not in item.specifier]
    assert stale == [], "regenerate requirements.txt"


def test_the_tests_run_on_the_pinned_versions():
    """Passing tests only say something about the deploy if they ran on the versions Render installs."""
    wrong = {}
    for item in _requirements("requirements.txt"):
        if item.marker and not item.marker.evaluate():
            continue
        try:
            installed = version(item.name)
        except PackageNotFoundError:
            installed = None
        if installed is None or installed not in item.specifier:
            wrong[item.name] = installed
    assert wrong == {}, "run: uv pip install -r requirements-dev.txt"


def test_dictate_needs_no_other_version_of_what_render_installs():
    local, shared = ({_normalize(item.name): str(item.specifier) for item in _requirements(name) if not item.marker or item.marker.evaluate()} for name in ("requirements-local.txt", "requirements.txt"))
    for name in ("faster-whisper", "mcp", "google-api-python-client", "google-auth-oauthlib", "google-auth-httplib2"):
        assert name in local and name not in shared
    assert [name for name in local.keys() & shared.keys() if local[name] != shared[name]] == []


def test_render_and_docker_use_the_same_python():
    assert f"FROM python:{_read('.python-version').strip()}-" in _read("Dockerfile")


def test_the_check_notices_a_missing_package():
    modules = _imported_modules("import os, httpx\ndef f():\n    from docx import Document\n")
    assert modules == {"httpx", "docx"}
    assert _undeclared(modules, _declared("# httpx\nPython_Docx>=1.1  # Word files\n-r other.txt\n")) == {"httpx"}


def test_the_client_that_sends_mail_is_tested_in_the_version_that_is_used():
    pin = re.compile(r"^httplib2==(\S+)", re.MULTILINE)
    assert pin.search(_read("requirements-dev.txt"))[1] == pin.search(_read("requirements-local.txt"))[1]
