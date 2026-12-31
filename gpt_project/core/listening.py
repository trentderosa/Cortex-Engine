"""Live Voice's ears: the microphone of this Mac, for as long as the page's request is open. Local Cortex only.

It runs here and not in the page, because a browser slows down a page behind other windows, and Live Voice has to hear the user while Spotify or Notes is in front.
Sound stays in memory until it is text (core/speech.py), and is never a file or a log line. sounddevice (requirements-local.txt) is only imported when it is used.
"""
from __future__ import annotations

import io
import logging
import math
import queue
import secrets
import sys
import threading
import time
import wave
from array import array
from dataclasses import dataclass, field
from typing import Callable, Generator, Protocol

from .speech import SpeechError

RATE = 16_000
BLOCK = 512  # samples, 32 ms
QUIET, LONGEST, BEFORE = 1.5, 60.0, 0.6  # seconds: of silence that end a message, of the longest one, and kept from before it began
STARTS, INTERRUPTS, LEAST = 0.12, 0.3, 0.25  # seconds of sound that begin a message, that interrupt an answer, and that a message needs
SOFTEST = 0.006  # what is quieter is never speech. 1 is the loudest there is
AFTER_ANSWER = 0.7  # seconds in which the answer can still come out of the loudspeaker
MODES = ("listening", "speaking", "idle")  # speaking: an answer is read aloud, and only a clearly louder voice counts
SILENT_HINT, SILENT_END, GONE = 2.0, 20.0, 3.0  # seconds without any sound at all, and without the microphone
CORNER_SECONDS = 0.1
MICROPHONE_PANE = "System Settings > Privacy & Security > Microphone"
NO_SOUND = f"The microphone gives no sound. If macOS asks, allow it. Otherwise allow the app that you start Cortex Engine from, for example Terminal, in {MICROPHONE_PANE}, and start Cortex Engine again."
CORNER = "The mouse was moved to the top left corner, so Live Voice was switched off."

logger = logging.getLogger(__name__)


class ListenError(Exception):
    """With a message for the user."""


class Microphone(Protocol):
    def close(self) -> None: ...


@dataclass
class Heard:
    """What the user has said, not yet as text. itself: it can also be the answer from the loudspeaker."""

    itself: bool
    parts: list[bytes]
    seconds: float
    voiced: float
    last: list[float] = field(default_factory=list)

    def wav(self) -> bytes:
        file = io.BytesIO()
        with wave.open(file, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(RATE)
            out.writeframes(b"".join(self.parts))
        return file.getvalue()


def loudness(block: bytes) -> float:
    samples = array("h", block)
    return math.sqrt(sum(x * x for x in samples) / len(samples)) / 32768 if samples else 0.0


class Ear:
    """Finds what the user says in the sound. It counts seconds of sound and has no clock, so it does not matter when a block arrives."""

    def __init__(self) -> None:
        self.mode = "listening"
        self.level = 0.0
        self._floor = 0.004  # how loud the room is
        self._echo, self._knows_echo = 0.0, False  # how loud an answer comes back from the loudspeaker
        self._spoke = 0.0
        self._since_answer = math.inf
        self._begin()

    def _begin(self) -> None:
        self._heard: Heard | None = None
        self._before: list[bytes] = []
        self._loud = 0.0

    def set(self, mode: str) -> None:
        if mode == self.mode == "listening":  # after an interruption it listens already, and has the first words
            return
        if self.mode == "speaking" and mode != "speaking":
            self._since_answer, self._knows_echo = 0.0, True
        if mode == "speaking":
            self._spoke = 0.0
        self.mode = mode
        self._begin()

    def hear(self, block: bytes) -> Heard | str | None:
        """What the user has said, if that is over now. "interrupted": the user speaks over the answer, and what they say comes later."""
        seconds = len(block) / 2 / RATE
        self._since_answer += seconds
        if self.mode == "idle":
            self.level = 0.0
            return None
        self.level = level = loudness(block)
        return self._go_on(block, level, seconds) if self._heard else self._wait(block, level, seconds)

    def _go_on(self, block: bytes, level: float, seconds: float) -> Heard | None:
        heard = self._heard
        heard.parts.append(block)
        heard.seconds += seconds
        loud = max(SOFTEST, self._floor * 2)
        if level > loud:
            heard.voiced += seconds
        heard.last = [*heard.last, level][-int(QUIET / seconds) :]
        most, least = max(heard.last), min(heard.last)
        # Silence, or a sound that stays the same: nobody speaks like that, but a fan does.
        over = len(heard.last) >= int(QUIET / seconds) and (most <= loud or most < least * 1.5)
        if not over and heard.seconds < LONGEST:
            return None
        self._floor = min(0.05, least)
        self._begin()
        if heard.voiced < LEAST:  # a door, a cough
            return None
        self.mode = "idle"  # until it is text and the page has decided what comes next
        return heard

    def _wait(self, block: bytes, level: float, seconds: float) -> str | None:
        speaking = self.mode == "speaking"
        self._before = [*self._before, block][-(int(BEFORE / seconds) + 1) :]
        # The microphone hears the answer too, so the user has to be clearly louder.
        needed = max(0.03, self._echo * 1.8) if speaking else max(SOFTEST, self._floor * 3)
        if speaking:
            self._spoke += seconds
        if level > needed and not (speaking and self._spoke < (0.5 if self._knows_echo else 1.5)):
            self._loud += seconds
        elif speaking:
            self._loud = max(0.0, self._loud - seconds)
            self._echo = max(self._echo * 0.5 ** (seconds / 1.5), level)  # forgotten slowly: one cough must not make it deaf for the user
        else:
            self._loud = 0.0
            self._floor += (level - self._floor) * (0.3 if level < self._floor else 0.02)
        if self._loud < (INTERRUPTS if speaking else STARTS):
            return None
        heard = Heard(speaking or self._since_answer < AFTER_ANSWER, self._before, len(self._before) * seconds, self._loud)
        if speaking:
            self.set("listening")
        self._begin()
        self._heard = heard
        return "interrupted" if speaking else None


def open_microphone(take: Callable[[bytes], None]) -> Microphone:
    """The Mac's own input, as chosen in System Settings. take gets each block, on a thread of the sound system."""
    try:
        import sounddevice as sd

        sd._terminate()  # it only looks once which microphones there are, and headphones come and go
        sd._initialize()
        stream = sd.RawInputStream(samplerate=RATE, blocksize=BLOCK, channels=1, dtype="int16", callback=lambda data, frames, when, status: take(bytes(data)))
        try:
            stream.start()
        except Exception:
            stream.close()
            raise
        return stream
    except Exception as exc:  # whatever the library raises
        logger.warning("microphone_failed error_type=%s", type(exc).__name__)
        raise ListenError(f"The microphone could not be opened. Check that one is connected, and that it is allowed in {MICROPHONE_PANE}.") from None


class Session:
    """One page that listens. The microphone is only on while this has not ended."""

    def __init__(self) -> None:
        self.key = secrets.token_hex(8)
        self.over = threading.Event()
        self.why, self.by_user = "", False
        self.blocks: queue.Queue[bytes] = queue.Queue()
        self.mode, self.number = "", 0  # what the page wants next
        self.lock = threading.Lock()
        self._microphone: Microphone | None = None

    def open(self, how: Callable[[Callable[[bytes], None]], Microphone]) -> None:
        with self.lock:
            if not self.over.is_set():
                self._microphone = how(self.blocks.put)

    def end(self, why: str = "", by_user: bool = False) -> None:
        """At once: when this returns, the microphone is off."""
        with self.lock:
            if not self.over.is_set():
                self.why, self.by_user = why, by_user
                self.over.set()
            microphone, self._microphone = self._microphone, None
            if microphone:
                microphone.close()


class Listener:
    """transcribe: a WAV into text. hush: ends what is read aloud. in_corner: whether the mouse is where it stops everything."""

    def __init__(self, transcribe: Callable[[bytes, str], str], hush: Callable[[], None], in_corner: Callable[[], bool], microphone: Callable[[Callable[[bytes], None]], Microphone] = open_microphone) -> None:
        self._transcribe, self._hush, self._in_corner, self._open = transcribe, hush, in_corner, microphone
        self._lock = threading.Lock()
        self._session: Session | None = None

    def problem(self) -> str | None:
        """Why it can't listen here, before the microphone is on."""
        if self._open is not open_microphone:
            return None
        if sys.platform != "darwin":
            return "Live Voice needs macOS."
        try:
            import sounddevice  # noqa: F401
        except (ImportError, OSError):
            from .speech import NotSetUp

            return str(NotSetUp()).replace("Dictate", "Live Voice", 1)
        return None

    def set_mode(self, key: str, mode: str, number: int) -> bool:
        """What the page does now. Its requests can overtake each other, so only the latest number counts. False: this page doesn't listen any more."""
        session = self._session
        if not session or session.key != key or session.over.is_set():
            return False
        with session.lock:
            if number > session.number:
                session.mode, session.number = mode, number
        return True

    def stop(self, key: str) -> None:
        session = self._session
        if session and session.key == key:
            session.end()

    def end(self) -> None:
        """Whoever listens: the user has signed out."""
        if session := self._session:
            session.end()

    def listen(self, session: Session) -> Generator[dict, None, None]:
        """The microphone is on from the first event until this ends or is closed. Gives what the page has to know."""
        try:
            with self._lock:  # only one microphone at a time
                if self._session:
                    self._session.end("Live Voice was switched on in another window, so it is off here.")
                self._session = session
                try:
                    session.open(self._open)
                except ListenError as exc:
                    session.end(str(exc))
            if not session.over.is_set():
                threading.Thread(target=self._watch, args=(session,), daemon=True).start()
                yield {"ready": True, "key": session.key}
                yield from self._hear(session)
            yield {"ended": session.why, "by_user": session.by_user}
        finally:
            session.end()

    def _watch(self, session: Session) -> None:
        while not session.over.wait(CORNER_SECONDS):
            try:
                corner = self._in_corner()
            except Exception:  # never listening without this way to stop it
                return session.end("The mouse could not be watched for the top left corner any more, so Live Voice was switched off.")
            if corner:
                session.end(CORNER, by_user=True)
                return self._hush()

    def _hear(self, session: Session) -> Generator[dict, None, None]:
        ear, done = Ear(), 0
        told = last = time.monotonic()
        silent: float | None = 0.0  # None as soon as there was any sound
        while not session.over.is_set():
            try:
                block = session.blocks.get(timeout=0.25)
                last = time.monotonic()
            except queue.Empty:
                block = b""
                if time.monotonic() - last > GONE:
                    return session.end("The microphone was disconnected. Live Voice is off.")
            if session.number != done:
                with session.lock:
                    done = session.number
                    ear.set(session.mode)
            if block and silent is not None:
                before, silent = silent, None if any(block) else silent + len(block) / 2 / RATE
                if silent is not None and silent >= SILENT_HINT > before:
                    yield {"hint": NO_SOUND}
                if silent is not None and silent >= SILENT_END:
                    return session.end(NO_SOUND)
            found = ear.hear(block) if block else None
            if found == "interrupted":
                self._hush()
                yield {"interrupted": True}
            elif isinstance(found, Heard):
                yield {"transcribing": True}
                try:
                    text = self._transcribe(found.wav(), "audio/wav")
                except SpeechError as exc:
                    return session.end(str(exc))
                while not session.blocks.empty():  # what came meanwhile
                    session.blocks.get_nowait()
                last = time.monotonic()
                if not session.over.is_set() and session.number == done:  # else the user did something else
                    yield {"text": text.strip(), "itself": found.itself}
            elif time.monotonic() - told >= 0.15:  # also tells soon when the page is gone
                told = time.monotonic()
                yield {"level": round(ear.level, 4)}
