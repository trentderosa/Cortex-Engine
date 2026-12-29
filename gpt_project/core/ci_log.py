"""Makes the log of a failed check on GitHub fit for the local model: short, around the error, and without secrets.

The text comes from whatever ran in the check, so anyone who can change that can write in it. Nothing here trusts it.
"""
import re

MAX_LINE_CHARS = 500
HEAD_CHARS = 200
_MARK = "\x1e"  # around the header. _plain() leaves no such character in a line, so a log can't contain it

_TIME = re.compile(r"\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]{0,2000}(?:\x07|\x1b\\)|[ -/]{1,3}[0-~]|[@-Z\\^_])")
_INVISIBLE = re.compile(r"[\x00\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")  # could hide text from the user, or a token from redact()
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_ERROR = re.compile(r"Traceback \(most recent|^E +\S|\b\w*(?:Error|Exception)\b|\b(?:error|fatal|panic)\b ?[:\[(]|\bFAIL(?:ED|URE)?\b|[✕✖✗]|npm ERR!|^Error: ")

# Longer than what _SECRETS in local_github.py needs to notice one, because here nothing of it may be left. Every length has a limit, so that a
# strange log can't make this slow.
_KEY_START = re.compile(r"-----BEGIN (?:[A-Z0-9]+ ){0,5}PRIVATE KEY(?:-----)?")
_KEY_END = re.compile(r"-----END (?:[A-Z0-9]+ ){0,5}PRIVATE KEY(?:-----)?")
_KEY_REST = re.compile(r"(?:\s*(?:Proc-Type|DEK-Info):[^\n]{0,200})*(?:(?:\s|\\n)*[A-Za-z0-9+/=]{20,})*")  # of a key without an end
MAX_KEY_CHARS = 20_000
_TOKENS = re.compile(
    r"(?:gh[pousr]_|github_pat_|[srp]k_live_|[srp]k_test_|whsec_|glpat-|sb_secret_|xox[abeoprs]-)[A-Za-z0-9_-]{16,}"
    r"|(?:npm_|hf_)[A-Za-z0-9]{30,}|AIza[A-Za-z0-9_-]{30,}|(?:AKIA|ASIA)[A-Z0-9]{16}"
    r"|sk-(?:proj|ant|svcacct|admin)-[A-Za-z0-9_-]{16,}|(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2})|(?<=\\n))(?:sk-|pypi-)[A-Za-z0-9_-]{20,}"
    r"|(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{8,4000}\.[A-Za-z0-9_-]{8,8000}(?:\.[A-Za-z0-9_-]{0,2000})?"
)
_LOGIN = re.compile(r"(://)[^/\s@]{1,500}@")
_HEADER = re.compile(r"\b(bearer|basic) +[A-Za-z0-9+/=._~-]{12,}", re.IGNORECASE)
# password=..., "api_key": "...", --token ...: rather too much than too little, because the model can read the code itself.
_NAME = r"(?:token|secret|passw(?:or)?d|passphrase|api[_-]?key|access[_-]?key|private[_-]?key|credentials?)[A-Za-z0-9_-]{0,30}"
_NAMED = re.compile(
    rf"({_NAME}[\"']?(?: {{0,40}}(?:==?|:|=>) {{0,40}}| {{1,40}}(?=[\"']))[\"']?|--(?:[A-Za-z0-9]{{1,20}}-){{0,3}}{_NAME} {{1,40}})[^\s\"',;]{{8,}}", re.IGNORECASE
)


def _without_keys(text: str) -> str:
    kept, position, end = [], 0, None
    while start := _KEY_START.search(text, position):
        kept += [text[position : start.start()], "[redacted]"]
        if end is None or end.start() < start.end():
            end = _KEY_END.search(text, start.end()) or re.search(r"\Z", text)
        whole = end[0] and end.end() - start.end() <= MAX_KEY_CHARS
        # Without an end, only what looks like a key goes: it can be a text in a test, and the real error can follow.
        position = end.end() if whole else _KEY_REST.match(text, start.end()).end()
    return "".join([*kept, text[position:]])


def redact(text: str) -> str:
    text = _TOKENS.sub("[redacted]", _without_keys(text))
    text = _LOGIN.sub(r"\1[redacted]@", text)
    text = _HEADER.sub(r"\1 [redacted]", text)
    return _NAMED.sub(r"\1[redacted]", text)


def _plain(line: str) -> str:
    line = _INVISIBLE.sub("", _ESCAPE.sub("", line)).rstrip("\r")
    line = line.rpartition("\r")[2]  # a progress line that was written over
    return _CONTROL.sub("?", line.replace("\t", "    ")).rstrip()


def plain(text: str) -> str:
    """Text from GitHub for the model: without tokens, and without characters that hide or reorder something."""
    return redact("\n".join(_plain(line) for line in text.split("\n")))


def clean(output: str) -> tuple[list[str], str, str]:
    """(names of the steps, their log, the header of the one that failed: its command, shell and settings) from `gh run view --log-failed`, whose lines are: job, step, time and text."""
    steps, lines, end, start, headers, step_name, first_lines = [], [], 0, None, [], None, set()
    for row in output.split("\n"):
        parts = row.split("\t", 2)
        if len(parts) == 3:
            step = redact(_plain(parts[1]))[:100]
            if step not in steps and len(steps) < 5:
                steps.append(step)
            if parts[1] != step_name:
                step_name = parts[1]
                first_lines.add(len(lines))
        text = _plain(_TIME.sub("", _INVISIBLE.sub("", parts[-1]), count=1))
        if text == "##[endgroup]":
            if start is not None:
                headers.append((start, len(lines)))
            start = None
            continue
        if text.startswith("##[group]"):
            start = len(lines)
        lines.append(text.replace("##[error]", "Error: ", 1).removeprefix("##[group]"))
        if "##[error]" in text:
            end = len(lines)
    # GitHub's runner says last why the step failed. If gh can't tell the steps apart, later ones and the clean-up follow.
    lines = lines[: end or None]
    # GitHub's runner writes the header before the program can write anything, so nothing else can be at the start of a step.
    # Only when the steps can't be told apart, a program can pretend to be one.
    unknown = "UNKNOWN STEP" in steps
    header = next((h for h in reversed(headers) if h[1] <= len(lines) and (lines[h[0]].startswith("Run ") if unknown else h[0] in first_lines)), None)
    if header:
        lines[header[1]:header[1]] = [_MARK]
        lines[header[0]:header[0]] = [_MARK]
    parts = re.split(rf"(?:^|\n){_MARK}(?=\n|$)", redact("\n".join(lines)))
    # Without both marks, one of them was inside of something that is redacted.
    return steps, "".join(parts).replace(_MARK, "").strip("\n"), parts[1].strip("\n") if len(parts) == 3 else ""


def _short_header(header: str, limit: int) -> list[str]:
    """Its first line and its end, because the settings (env) come after the command, which can be a long script."""
    first, *rest = [line if len(line) <= MAX_LINE_CHARS else line[:MAX_LINE_CHARS] + " [...]" for line in header.split("\n")]
    room, start = limit - len(first) - 50, len(rest)
    while start and room >= len(rest[start - 1]) + 1:
        start -= 1
        room -= len(rest[start]) + 1
    return [first, *([f"[... {start} lines of the command left out ...]"] if start else []), *rest[start:]]


def excerpt(log: str, limit: int, header: str = "") -> str:
    """At most about `limit` characters: what ran and with which settings, the first error, and the end."""
    lines = [line if len(line) <= MAX_LINE_CHARS else line[:MAX_LINE_CHARS] + " [...]" for line in log.split("\n")]

    def size(start: int, end: int) -> int:
        return sum(len(line) + 1 for line in lines[start:end])

    if size(0, len(lines)) <= limit:
        return "\n".join(lines)
    head, first = [lines[0][:HEAD_CHARS]], 1
    if header:
        head, first = _short_header(header, limit // 4), header.count("\n") + 1 if log.startswith(header) else 0
    room = limit - sum(len(line) + 1 for line in head) - 100  # for the notes about what is left out

    def back(start: int, first: int, space: int) -> int:
        while start > first and space >= len(lines[start - 1]) + 1:
            start -= 1
            space -= len(lines[start]) + 1
        return start

    tail = back(len(lines), first, room * 6 // 10)
    error = next((i for i in range(first, tail) if _ERROR.search(lines[i])), None)
    if error is None:  # nothing to show in the middle
        start = end = tail = back(len(lines), first, room)
    else:
        space = room - size(tail, len(lines))
        start = back(error, first, space // 3)
        space -= size(start, error)
        end = error
        while end < tail and space >= len(lines[end]) + 1:
            space -= len(lines[end]) + 1
            end += 1
        if end == tail:  # they meet, so there can be more before
            start = back(start, first, space)

    def left_out(count: int) -> list[str]:
        return [f"[... {count} lines left out ...]"] if count else []

    return "\n".join([*head, *left_out(start - first), *lines[start:end], *left_out(tail - end), *lines[tail:]])
