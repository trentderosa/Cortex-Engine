"""Sets up Dictate in Local Cortex, once: installs requirements-local.txt and downloads the speech model (about 490 MB, free).

Usage: ~/.venvs/cortex-engine/bin/python scripts/setup_dictation.py
This is the only part of Dictate that uses the internet, and it sends nothing of yours. Afterwards everything runs on this computer.
"""
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cortex_engine.core.speech import MODEL_DIR, MODEL_FILES, MODEL_NAME, Dictation  # noqa: E402

REPO = f"Systran/faster-whisper-{MODEL_NAME}"
REVISION = "d1d751a5f8271d482d14ca55d9e2deeebbae577f"
MODEL_SHA256 = "62b2a45b05ee59acb4a5341b33ee35e041395d378d418a18acfe4c9e768ee37a"


def install() -> None:
    uv = shutil.which("uv") or shutil.which("uv", path=str(Path.home() / ".local/bin"))
    command = [uv, "pip", "install", "--python", sys.executable] if uv else [sys.executable, "-m", "pip", "install"]
    subprocess.run([*command, "-r", str(ROOT / "requirements-local.txt")], check=True)


def checksum(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def download() -> None:
    from huggingface_hub import snapshot_download

    MODEL_DIR.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=MODEL_DIR.parent) as folder:
        new = Path(folder) / "model"
        snapshot_download(REPO, revision=REVISION, local_dir=new, allow_patterns=list(MODEL_FILES), token=False)
        if checksum(new / "model.bin") != MODEL_SHA256:
            raise SystemExit("The downloaded model is not the expected one, so it was thrown away. Please try again.")
        MODEL_DIR.mkdir(exist_ok=True)
        for name in MODEL_FILES:
            (new / name).replace(MODEL_DIR / name)


def main() -> None:
    install()
    ready = all((MODEL_DIR / name).is_file() for name in MODEL_FILES) and checksum(MODEL_DIR / "model.bin") == MODEL_SHA256
    if not ready:
        download()
    problem = Dictation().problem()
    print(problem or f"Dictate is ready. The model is in {MODEL_DIR}")
    sys.exit(1 if problem else 0)


if __name__ == "__main__":
    main()
