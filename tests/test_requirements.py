"""Everything the app imports must be in requirements.txt, the only file Render and Docker install.

The test environment also has requirements-dev.txt, so a missing runtime package does not show up as an
ImportError here. That is how `httpx` once passed every test and then stopped the deploy at startup.
"""
import ast
import re
import sys
from importlib.metadata import packages_distributions

from gpt_project.core.config import BASE_DIR

# Imported inside try/except with a working fallback, so not required.
OPTIONAL = {"ddgs"}
# Needed at startup by FastAPI for Form/File routes, but never imported by our code.
IMPLICIT = {"python-multipart"}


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
    return names - set(sys.stdlib_module_names) - {"gpt_project"}


def _undeclared(modules: set[str], declared: set[str]) -> set[str]:
    distributions = packages_distributions()
    return {
        module
        for module in modules - OPTIONAL
        if not declared & {_normalize(name) for name in distributions.get(module, [module])}
    }


def test_every_runtime_import_is_in_requirements_txt():
    files = [*(BASE_DIR / "gpt_project").rglob("*.py"), *BASE_DIR.glob("run_*.py"), BASE_DIR / "openai_assistant.py"]
    modules = set().union(*(_imported_modules(path.read_text(encoding="utf-8")) for path in files))
    assert {"fastapi", "httpx", "openai", "docx"} <= modules  # the scan really found our imports
    declared = _declared((BASE_DIR / "requirements.txt").read_text(encoding="utf-8"))
    assert not _undeclared(modules, declared), "add these to requirements.txt"
    assert IMPLICIT <= declared


def test_the_check_notices_a_missing_package():
    modules = _imported_modules("import os, httpx\ndef f():\n    from docx import Document\n")
    assert modules == {"httpx", "docx"}
    assert _undeclared(modules, _declared("# httpx\nPython_Docx>=1.1  # Word files\n-r other.txt\n")) == {"httpx"}
