"""Dictate: turns speech into text on this computer, with Whisper on the CPU (Ollama keeps the GPU). Local Cortex only.

Audio and text stay in memory: nothing is written to disk or logged. The model is a folder on this computer that
scripts/setup_dictation.py fills once. Nothing in here can download anything, and there is no other service to fall back to.
"""
from __future__ import annotations

import io
import logging
import os
import sys
import threading
from pathlib import Path

from .config import BASE_DIR

MODEL_NAME = "small.en"
MODEL_DIR = Path(os.path.expanduser("~")) / ".cortex-engine" / "speech" / f"faster-whisper-{MODEL_NAME}"
MODEL_FILES = ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt")  # without tokenizer.json the library would ask the internet for one
MAX_SECONDS = 5 * 60
MAX_BYTES = 25 * 1024 * 1024
SAMPLE_RATE = 16_000
# By content type. The format is given to the decoder and never guessed: formats like playlists can open other files and addresses.
FORMATS = {"audio/webm": "matroska", "video/webm": "matroska", "audio/mp4": "mp4", "video/mp4": "mp4", "audio/x-m4a": "mp4", "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav"}
# Words that would otherwise come out as "pie test" and "rough".
HINTS = "pytest, Ruff, GitHub, pull request, README, Python, Cortex"


logger = logging.getLogger(__name__)


class SpeechError(Exception):
    """The message is for the user."""


class NotSetUp(SpeechError):
    def __init__(self) -> None:
        super().__init__(f'Dictate is not set up on this computer yet. Run this once in Terminal, then try again: "{sys.executable}" "{BASE_DIR / "scripts" / "setup_dictation.py"}"')


class BadAudio(SpeechError):
    pass


class TooLong(SpeechError):
    def __init__(self) -> None:
        super().__init__(f"That recording is too long. Dictate takes up to {MAX_SECONDS // 60} minutes at a time.")


def decode(audio: bytes, content_type: str):
    """The recording as 16 kHz mono samples."""
    import av
    import numpy as np

    pieces, length = [], 0
    try:
        with av.open(io.BytesIO(audio), format=FORMATS[content_type]) as container:
            if not container.streams.audio:
                raise BadAudio("There is no sound in that recording. Please try again.")
            resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
            for frame in container.decode(audio=0):
                for part in resampler.resample(frame):
                    pieces.append(part.to_ndarray().reshape(-1))
                    length += len(pieces[-1])
                    if length > (MAX_SECONDS + 10) * SAMPLE_RATE:  # a small file can hold hours; the page stops a moment after the limit
                        raise TooLong()
    except (av.error.FFmpegError, ValueError):
        raise BadAudio("The recording could not be read. Please try again.") from None
    if not pieces:
        raise BadAudio("There is no sound in that recording. Please try again.")
    return np.concatenate(pieces).astype(np.float32) / 32768


class Dictation:
    def __init__(self, model_dir: Path = MODEL_DIR) -> None:
        self.model_dir = Path(model_dir)
        self._lock = threading.Lock()  # one recording at a time
        self._model = None

    def problem(self) -> str | None:
        """Why it can't be used, before the user has said anything."""
        try:
            self._check()
        except SpeechError as exc:
            return str(exc)
        return None

    def _check(self) -> None:
        if not all((self.model_dir / name).is_file() for name in MODEL_FILES):
            raise NotSetUp()
        try:
            import av  # noqa: F401
            import faster_whisper  # noqa: F401
        except ImportError:
            raise NotSetUp() from None

    def _load(self):
        if self._model is None:
            os.environ["HF_HUB_OFFLINE"] = "1"  # nothing below asks it for anything; if a new version did, it would fail and not download
            self._check()
            from faster_whisper import WhisperModel

            logging.getLogger("faster_whisper").setLevel(logging.WARNING)
            try:
                self._model = WhisperModel(str(self.model_dir), device="cpu", compute_type="int8", cpu_threads=4, local_files_only=True)
            except (RuntimeError, ValueError, OSError):
                raise SpeechError("The speech model could not be loaded. Run scripts/setup_dictation.py again.") from None
        return self._model

    def warm_up(self) -> None:
        """While the user is speaking, so that the text comes sooner."""
        with self._lock:
            try:
                self._load()
            except SpeechError:
                pass  # transcribe() reports it

    def transcribe(self, audio: bytes, content_type: str) -> str:
        with self._lock:
            model = self._load()
            samples = decode(audio, content_type)
            try:
                segments, _ = model.transcribe(samples, language="en", vad_filter=True, condition_on_previous_text=False, hotwords=HINTS)
                return " ".join(" ".join(segment.text for segment in segments).split())
            except Exception as exc:  # whatever the libraries raise. Never its message, which could have the text
                logger.error("dictation_failed error_type=%s", type(exc).__name__)
                raise SpeechError("The recording could not be turned into text. Please try again.") from None
