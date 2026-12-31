"""Live Voice on the real Mac: macOS speaks (quietly to a file and once aloud), it can be stopped, and Whisper understands what was spoken.

Usage: ~/.venvs/cortex-engine/bin/python scripts/live_voice_check.py [--mic]
--mic: also listens with the real microphone for up to 20 seconds. Say one sentence, best with another app in front. It prints that sentence and nothing else that it hears.
"""
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cortex_engine.core.listening import Listener, Session  # noqa: E402
from cortex_engine.core.speech import Dictation  # noqa: E402
from cortex_engine.core.voice import SAY, Speaker, plain  # noqa: E402

failed = []


def check(name: str, ok: object, more: object = "") -> None:
    print("ok  " if ok else "FAIL", name, more, flush=True)
    if not ok:
        failed.append(name)


speaker = Speaker()
if problem := speaker.problem():
    sys.exit(problem)
began = time.monotonic()
check("a short answer is spoken to its end", speaker.speak("Live Voice works.", 1), f"{time.monotonic() - began:.1f} s")

done: list[tuple[bool, float]] = []
thread = threading.Thread(target=lambda: done.append((speaker.speak("This is a much longer answer that nobody will hear to its end. " * 5, 2), time.monotonic())))
thread.start()
time.sleep(0.8)
process, stopped = speaker._process, time.monotonic()
speaker.stop(2)
thread.join(5)
check("it can be stopped at once", done and done[0][0] is False and process.poll() is not None and done[0][1] - stopped < 0.5, f"{(done[0][1] - stopped) * 1000:.0f} ms")
check("a stop that arrives first counts", speaker.speak("You must not hear this.", 2) is False)

if "--mic" in sys.argv:
    ears, session, levels, said = Listener(Dictation().transcribe, speaker.stop, lambda: False), Session(), [], None
    print("Speak now: one sentence.", flush=True)
    threading.Timer(20, session.end).start()
    for event in ears.listen(session):
        levels.append(event.get("level", 0))
        if text := event.get("text"):
            said = text
            session.end()
        elif "hint" in event or event.get("ended"):
            print(event)
    check("the microphone hears a sentence", said, f"{said!r}, loudest {max(levels):.3f}")

dictation = Dictation()
if problem := dictation.problem():
    print("NOT CHECKED, speech to text:", problem)
else:
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder, "x.wav")
        subprocess.run([SAY, "-f", "-", "-o", str(file), "--data-format=LEI16@16000"], input=plain("Please open Spotify and press play.").encode(), check=True)
        began = time.monotonic()
        text = dictation.transcribe(file.read_bytes(), "audio/wav")
    check("Whisper understands a WAV like the page's", "spotify" in text.lower() and "play" in text.lower(), f"{text!r}, {time.monotonic() - began:.1f} s")
print("\nPassed." if not failed else f"\nFailed: {failed}")
sys.exit(bool(failed))
