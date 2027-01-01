"""Mac Control without the model, for a message that says exactly one simple thing: "pause the music", "next track", "open Google Chrome".

read() decides only from the words of this one message. It knows nothing of the chat, so an earlier task can never come back in, and what it does not understand
completely is left to the model. fast_turn() then uses the same tools of MacTurn that the model has, so all rules and cards of Mac Control stay.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Generator

from .local_agent import Bench, Work, take_step
from .local_workspace import WorkspaceError
from .mac_control import MacTurn, read_app_name
from .mac_native import MacError
from .stop_signal import Stopped, StopSignal

MAX_CHARS = 200
_MUSIC = r"(?:(?:the|my|this|that|some) )?(?:current )?(?:music|songs?|track|playback|tunes?|playlist|album)"
_PLAYER = r"(?:spotify|apple music|(?:the )?music app)"
_IN = rf"(?: (?:on|in) {_PLAYER})?"
_ONE = rf"(?:song|track|one){_IN}"
_MEDIA = {  # each has to be the whole message
    "play_pause": rf"play pause(?: {_MUSIC}{_IN}| {_PLAYER})?|toggle (?:{_MUSIC}{_IN}|{_PLAYER})",
    "pause": rf"pause|(?:pause|stop|stop playing|pause playing) (?:{_MUSIC}{_IN}|{_PLAYER})",
    # Not "play the playlist" or "play that album": which one is meant is a question for the model.
    "play": rf"play|unpause|(?:play|resume|resume playing|unpause|start|start playing|continue|continue playing) (?:(?:the|my|some) )?(?:music|song|playback){_IN}|(?:play|resume|unpause) {_PLAYER}",
    "next": rf"(?:(?:play|go to|skip to) )?(?:the )?next {_ONE}|skip (?:(?:the|this|that) )?(?:current )?{_ONE}",
    "previous": rf"(?:(?:play|go to|go back to|back to) )?(?:the )?previous {_ONE}|(?:go )?back (?:a|one) {_ONE}",
}
_MEDIA = {action: re.compile(said) for action, said in _MEDIA.items()}
_OPEN = re.compile(r"(?:open|open up|launch|start|start up|switch to|switch over to|switch back to|go to|go into|go back to|bring up) (?:the )?(.+?)(?: app)?(?: (?:on|in) (?:my|this|the) mac)?", re.IGNORECASE)
_GLUED = re.compile(r"\b(Open|Launch|Start)(?=[A-Z][a-z])")  # Whisper can write "OpenSpotify"
_BEFORE = re.compile(r"^(?:(?:hey|hi|okay|ok|alright|all right|so|now|well|um|uh|yeah|yes|cortex|please|just|then|and|can you|could you|would you|will you|i want you to|i need you to|i'd like you to|go ahead and)\b[ ,]*)+", re.IGNORECASE)
_AFTER = re.compile(r"(?:[ ,]+(?:please|now|right now|for me|thanks|thank you|cortex|again))+$", re.IGNORECASE)


_NOT = re.compile(r"\b(?:don'?t|not|never|no|nothing|without|stop|wait|instead|cancel)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Command:
    tool: str
    arguments: tuple[tuple[str, str], ...]


def _one(clause: str) -> Command | None:
    """What a part of the message says, if it is one of the simple things and nothing else."""
    clause = _AFTER.sub("", _BEFORE.sub("", clause + " ").strip())
    words = clause.lower().replace("-", " ").replace("/", " ")
    for action, said in _MEDIA.items():
        if said.fullmatch(words):
            player = "Spotify" if "spotify" in words else "Music" if "apple music" in words or "music app" in words else ""
            return Command("mac_media", (("action", action), *((("app", player),) if player else ())))
    if found := _OPEN.fullmatch(clause):
        try:
            return Command("mac_open_app", (("app_name", read_app_name("Music" if found[1].lower() == "apple music" else found[1])),))
        except WorkspaceError:
            return None
    return None


def read(text: str) -> Command | None:
    """The one simple thing that this message asks for, or None. Said more than once, it still counts once."""
    text = " ".join(unicodedata.normalize("NFKC", text).replace("\u2019", "'").split())
    if not text or len(text) > MAX_CHARS:
        return None
    clauses = [part.strip() for part in re.split(r"[,.;:!?]+(?:\s+|$)", _GLUED.sub(r"\1 ", text))]
    clauses = [part for part in clauses if part and _BEFORE.sub("", part + " ").strip()]  # not "Okay," alone
    found = [_one(part) for part in clauses]
    if not found or found[-1] is None:
        return None
    if all(one == found[-1] for one in found):
        return found[-1]
    if _NOT.search(text):
        return None
    # Speech to text can get the first words wrong: "China pause, pause music, pause music". Said twice, clearly, and nothing else that it understands.
    return found[-1] if found[-2:] == [found[-1]] * 2 and all(one in (None, found[-1]) for one in found) and len(found) == 3 else None


def fits(mac: MacTurn, command: Command) -> bool:
    """Whether it can be done without the model here. "Go to GitHub" is a website, and for music somewhere else the model has to look."""
    given = dict(command.arguments)
    try:
        if command.tool == "mac_open_app":
            return mac.native.find_app(given["app_name"]) is not None
        running = mac.native.players()
        return given["app"] in running if "app" in given else bool(running)
    except MacError:
        return False


def fast_turn(mac: MacTurn, command: Command, signal: StopSignal) -> Generator[tuple[str, object], None, None]:
    """The same events as run_agent."""
    mac.stop = signal
    work = Work()
    known = {tool["function"]["name"]: tool["function"]["parameters"] for tool in mac.tools}
    stopped = False
    try:
        text, step = yield from take_step(Bench(None, work, browser=mac, known=known), command.tool, dict(command.arguments), signal)
        signal.check()
        answer = mac.handoff or (mac.said if step["ok"] else text.removeprefix("Error: "))
        if mac.final:
            step["waits"] = True
    except Stopped:
        stopped, answer = True, "Stopped by you before I was done."
        work.steps.append({"tool": "stop", "target": "", "ok": False, "summary": "Stopped by you"})
        yield "step", work.steps[-1]
    yield "done", {
        "answer": answer, "steps": work.steps, "changes": [], "commands": [], "git_actions": [], "stopped": stopped, "carry": None, "finished": False, "failed": False, "stop": "",
        "browser_actions": mac.actions if not stopped else [], "fast": True,
    }  # fmt: skip
