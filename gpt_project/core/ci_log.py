"""Makes the log of a failed check on GitHub fit for the local model: short, around the error, and without secrets.

The text comes from whatever ran in the check, so anyone who can change that can write in it. Nothing here trusts it.
"""
import re

MAX_LINE_CHARS = 500
HEAD_CHARS = 200

_TIME = re.compile(r"\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]{0,2000}(?:\x07|\x1b\\)|[@-Z\\^_])")
_INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")  # could hide text from the user, or a token from redact()
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_ERROR = re.compile(r"Traceback \(most recent|^E +\S|\b\w*(?:Error|Exception)\b|\b(?:error|fatal|panic)\b ?[:\[(]|\bFAIL(?:ED|URE)?\b|[✕✖✗]|npm ERR!|^Error: ")

# Longer than what _SECRETS in local_github.py needs to notice one, because here nothing of it may be left. Every length has a limit, so that a
# strange log can't make this slow.
_TOKENS = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ ){0,5}PRIVATE KEY[\s\S]*?(?:-----END (?:[A-Z0-9]+ ){0,5}PRIVATE KEY-----|\Z)"
    r"|(?:gh[pousr]_|github_pat_|[srp]k_live_|[srp]k_test_|whsec_|glpat-|sb_secret_|xox[abeoprs]-)[A-Za-z0-9_-]{16,}"
    r"|(?:npm_|hf_)[A-Za-z0-9]{30,}|AIza[A-Za-z0-9_-]{30,}|(?:AKIA|ASIA)[A-Z0-9]{16}"
    r"|(?<![A-Za-z0-9])(?:sk-|pypi-)[A-Za-z0-9_-]{20,}"
    r"|(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{8,4000}\.[A-Za-z0-9_-]{8,8000}(?:\.[A-Za-z0-9_-]{0,2000})?"
)
_LOGIN = re.compile(r"(://)[^/\s@]{1,500}@")
_HEADER = re.compile(r"\b(bearer|basic) +[A-Za-z0-9+/=._~-]{12,}", re.IGNORECASE)
# password=..., "api_key": "...", --token ...: rather too much than too little, because the model can read the code itself.
_NAMED = re.compile(
    r"((?:token|secret|passw(?:or)?d|passphrase|api[_-]?key|access[_-]?key|private[_-]?key|credentials?)[A-Za-z0-9_-]{0,30}[\"']?(?: ?(?:==?|:|=>) ?| +(?=[\"']))[\"']?)"
    r"[^\s\"',;]{8,}",
    re.IGNORECASE,
)


def redact(text: str) -> str:
    text = _TOKENS.sub("[redacted]", text)
    text = _LOGIN.sub(r"\1[redacted]@", text)
    text = _HEADER.sub(r"\1 [redacted]", text)
    return _NAMED.sub(r"\1[redacted]", text)


def _plain(line: str) -> str:
    line = _INVISIBLE.sub("", _ESCAPE.sub("", line)).rstrip("\r")
    line = line.rpartition("\r")[2]  # a progress line that was written over
    return _CONTROL.sub("?", line.replace("\t", "    ")).rstrip()


def clean(output: str) -> tuple[list[str], str]:
    """(names of the steps, their log) from `gh run view --log-failed`, whose lines are: job, step, time and text."""
    steps, lines, end = [], [], 0
    for row in output.split("\n"):
        parts = row.split("\t", 2)
        if len(parts) == 3:
            step = redact(_plain(parts[1]))[:100]
            if step not in steps:
                steps.append(step)
        text = _plain(_TIME.sub("", _INVISIBLE.sub("", parts[-1]), count=1))
        if text == "##[endgroup]":
            continue
        lines.append(text.replace("##[error]", "Error: ", 1).removeprefix("##[group]"))
        if "##[error]" in text:
            end = len(lines)
    # GitHub's runner says last why the step failed. If gh can't tell the steps apart, later ones and the clean-up follow.
    return steps, redact("\n".join(lines[: end or None])).strip("\n")


def excerpt(log: str, limit: int) -> str:
    """At most about `limit` characters: what ran, the first error, and the end."""
    lines = [line if len(line) <= MAX_LINE_CHARS else line[:MAX_LINE_CHARS] + " [...]" for line in log.split("\n")]

    def size(start: int, end: int) -> int:
        return sum(len(line) + 1 for line in lines[start:end])

    if size(0, len(lines)) <= limit:
        return "\n".join(lines)
    head = lines[0][:HEAD_CHARS]
    room = limit - len(head) - 100  # for the notes about what is left out

    def back(start: int, first: int, space: int) -> int:
        while start > first and space >= len(lines[start - 1]) + 1:
            start -= 1
            space -= len(lines[start]) + 1
        return start

    tail = back(len(lines), 1, room * 6 // 10)
    error = next((i for i in range(1, tail) if _ERROR.search(lines[i])), None)
    if error is None:  # nothing to show in the middle
        start = end = tail = back(len(lines), 1, room)
    else:
        space = room - size(tail, len(lines))
        start = back(error, 1, space // 3)
        space -= size(start, error)
        end = error
        while end < tail and space >= len(lines[end]) + 1:
            space -= len(lines[end]) + 1
            end += 1
        if end == tail:  # they meet, so there can be more before
            start = back(start, 1, space)

    def left_out(count: int) -> list[str]:
        return [f"[... {count} lines left out ...]"] if count else []

    return "\n".join([head, *left_out(start - 1), *lines[start:end], *left_out(tail - end), *lines[tail:]])
