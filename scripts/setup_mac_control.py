"""Sets up Mac Control in Local Cortex, once: installs requirements-local.txt and checks what macOS allows.

Usage: ~/.venvs/cortex-engine/bin/python scripts/setup_mac_control.py [--check]
Run it in the app that you start Cortex Engine from (for example Terminal), because macOS gives the permission to that app. macOS then asks for
Screen Recording and Accessibility. Only you can allow them. --check: only looks, and installs and asks nothing. It never moves the mouse or presses a key.
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cortex_engine.core.mac_native import MacNative  # noqa: E402


def install() -> None:
    uv = shutil.which("uv") or shutil.which("uv", path=str(Path.home() / ".local/bin"))
    command = [uv, "pip", "install", "--python", sys.executable] if uv else [sys.executable, "-m", "pip", "install"]
    subprocess.run([*command, "-r", str(ROOT / "requirements-local.txt")], check=True)


def main() -> None:
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("--check", action="store_true")
    check = options.parse_args().check
    if sys.platform == "darwin" and not check:
        install()
    problem = MacNative().problem(ask=not check)
    print(problem or "Mac Control is ready. Switch it on at the top of Local Cortex. It is off again after every start.")
    sys.exit(1 if problem else 0)


if __name__ == "__main__":
    main()
