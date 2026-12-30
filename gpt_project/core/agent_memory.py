"""What the local agent keeps in view during a turn. When the prompt gets too long, it loses first what it needs least: what was read again or
rewritten since, then lists and old outputs, and only then the files it has not touched for the longest time. A note stays in each place that says what
was there and on which lines, so that the model can read just that part again instead of everything.
"""
from __future__ import annotations

import json
import re

from .attachments import estimate_tokens

REMOVED = "[Removed to save space. Call the tool again if you still need this.]"
KNOWN = "You already have exactly this further up in this conversation, and it has not changed. Use it from there and go on with the next step."
ROOM = 0.9  # once something has to go, a bit more goes, so that Ollama doesn't have to read everything again at every step
MAX_OUTLINE = 30
_CUT = "… [shortened to save space]"
_DEFINES = re.compile(
    r"\s*(?:@\w+\s+)*(?:(?:export|default|public|private|protected|static|final|abstract|async|synchronized|sealed|pub|inline|extern)\s+)*"
    r"(?:(?:def|class|function|func|fn|interface|struct|enum|record|trait)\s+\w+|(?:const|let|var)\s+\w+\s*=\s*(?:async\s*)?(?:\(|function))"
    r"|\s*(?:(?:public|private|protected|static|final|abstract|synchronized)\s+)+[\w<>\[\], .?]+\s+\w+\s*\([^;]*$"
    r"|(?!return\b|else\b|typedef\b)[A-Za-z_][\w *]*\s[\w*]+\([^;]*\)\s*\{?\s*$"
)
_READ = re.compile(r"(.+), lines (\d+)-(\d+) of (\d+):\n")


def size(messages: list[dict]) -> int:
    return sum(estimate_tokens(m.get("content") or "") + estimate_tokens(m.get("thinking") or "") + estimate_tokens(json.dumps(m.get("tool_calls") or "")) for m in messages)


def arguments(call: dict) -> dict:
    given = call["function"].get("arguments")
    if isinstance(given, str):
        try:
            given = json.loads(given)
        except ValueError:
            given = None
    return given if isinstance(given, dict) else {}


def shown_lines(text: str) -> tuple[str, int, int, list[str]] | None:
    """(file, first line, last line, the numbered lines) of a result of read_file"""
    at = _READ.match(text)
    return (at[1], int(at[2]), int(at[3]), [row for row in text[at.end() :].split("\n") if row[:1].isdigit()]) if at else None


def already_shown(messages: list[dict], name: str, text: str) -> bool:
    """Whether the model can still see exactly this, also as a part of a longer read of the same file. The newest read of these lines decides."""
    asked = shown_lines(text) if name == "read_file" else None
    for message in reversed(messages):
        if message["role"] != "tool" or message.get("tool_name") != name:
            continue
        if message["content"] == text:
            return True
        there = shown_lines(message["content"]) if asked else None
        if there and there[0] == asked[0] and there[1] <= asked[2] and there[2] >= asked[1]:
            return there[1] <= asked[1] and there[2] >= asked[2] and set(asked[3]) <= set(there[3])
    return False


def _note(text: str) -> str:
    """What stays of a result."""
    there = shown_lines(text)
    if not there:
        return REMOVED
    path, first, last, rows = there
    names = []
    for row in rows:
        number, _, line = row.partition("\t")
        if _DEFINES.match(line[:160]):
            names.append(f"{number}: {' '.join(line.split())[:80]}")
    outline = "\n".join(names[:MAX_OUTLINE])
    return f"[Removed to save space: {path}, lines {first}-{last}. If you need something of it again, read only those lines, with start_line and end_line." + (f" It has on line\n{outline}" if outline else "") + "]"


def fit(messages: list[dict], budget: int) -> None:
    """Makes the prompt fit. Ollama would silently drop its start, with the rules."""
    total = size(messages)
    if total <= budget:
        return
    target = int(budget * ROOM)
    for message in [m for m in messages if m.get("thinking")][:-1]:
        total -= estimate_tokens(message.pop("thinking"))
        if total <= target:
            return

    # Every call with its result, and when its file was last read or written.
    pairs, waiting = [], []
    for message in messages:
        if message.get("tool_calls"):
            waiting = list(message["tool_calls"])
        elif message["role"] == "tool" and waiting:
            call = waiting.pop(0)
            pairs.append((call, message, call["function"]["name"], arguments(call)))
    touched = {given["path"]: at for at, (_, _, _, given) in enumerate(pairs) if isinstance(given.get("path"), str)}
    unseen = len(next((m["tool_calls"] for m in reversed(messages) if m.get("tool_calls")), []))  # the last calls: the model has not read their results yet
    ways: list[tuple[int, int, int, str, dict]] = []  # (how much it is needed, when it was last used, its place, what goes, where)
    outputs = 0
    for at in range(len(pairs) - 1, -1, -1):
        call, result, name, given = pairs[at]
        path, later = given.get("path"), pairs[at + 1 :]
        used = touched.get(path, at) if isinstance(path, str) else at
        rewritten = any(n == "propose_new_file" and g.get("path") == path for _, _, n, g in later)
        there = shown_lines(result["content"]) if name == "read_file" else None
        again = [found for _, r, n, _ in later if n == "read_file" and (found := shown_lines(r["content"]))] if there else []
        need = 1
        if there:
            need = 0 if rewritten or any(a[0] == there[0] and a[1] <= there[1] and a[2] >= there[2] for a in again) else 2
        elif any(n == name and g == given for _, _, n, g in later) or result["content"].startswith("Error:"):
            need = 0
        elif name in ("run_command", "review_pr_diff", "gh_pr_check_logs"):
            outputs += 1
            need = 2 if outputs <= 2 else 1  # what has to be fixed now
        need += 10 * (at >= len(pairs) - unseen)
        if at < len(pairs) - 1:  # never the newest result
            ways.append((need, used, at, "result", result))
        if name == "propose_new_file":  # what it wrote is as good as a read
            ways.append((0 if rewritten else max(need, 2), used, at, "arguments", call))
        elif name == "propose_file_edit":
            ways.append((need, used, at, "arguments", call))
    for _, _, _, what, where in sorted(ways, key=lambda way: way[:3]):
        if total <= target:
            return
        if what == "result":
            if where["content"].startswith("[Removed to save space"):
                continue
            note = _note(where["content"])
            if len(note) < len(where["content"]):
                total += estimate_tokens(note) - estimate_tokens(where["content"])
                where["content"] = note
        else:
            total -= _shorten(where)
    for message in messages:
        for call in message.get("tool_calls") or []:
            if total <= target:
                return
            total -= _shorten(call)
    if size(messages) > budget:  # better without its last thoughts than without its rules
        for message in messages:
            message.pop("thinking", None)


def _shorten(call: dict) -> int:
    """How many tokens that saved."""
    given = call["function"].get("arguments")
    if not isinstance(given, dict):
        return 0
    short = {key: value[:200] + _CUT if isinstance(value, str) and len(value) > 260 else value for key, value in given.items()}
    call["function"]["arguments"] = short
    return estimate_tokens(json.dumps(given)) - estimate_tokens(json.dumps(short))
