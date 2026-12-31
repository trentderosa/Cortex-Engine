#!/usr/bin/env python3
"""Delegate a focused task to the local Ollama worker team (coder / tester / reviewer).

Claude (Lead/Architect/Reviewer) calls this to get a first draft or first-pass review from a
local model. The script is READ-ONLY: it reads the files / diff you give it, sends them to the
local Ollama server, and prints Markdown. It never writes files, runs git, or starts processes.
Whatever it prints is a proposal for Claude to review and apply.

Privacy: it talks only to the Ollama server on this machine (OLLAMA_BASE below). The URL is not
configurable on purpose, proxy environment variables are ignored, redirects are not followed,
Ollama *cloud* models (which the local daemon would forward to ollama.com) are refused, and
secret-looking files (.env, databases, keys, credentials) are refused, including inside diffs.

Usage (Mac):
    ~/.venvs/cortex-engine/bin/python scripts/local_team.py --role reviewer \
        --task "Find every place this assumes OpenAI cloud" \
        --files cortex_engine/core/llm_wrapper.py

    git diff | ~/.venvs/cortex-engine/bin/python scripts/local_team.py --role reviewer \
        --task "Review this change" --diff
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path, PurePosixPath

import httpx

OLLAMA_BASE = "http://127.0.0.1:11434"
OLLAMA_CHAT_URL = f"{OLLAMA_BASE}/api/chat"
OLLAMA_SHOW_URL = f"{OLLAMA_BASE}/api/show"
DEFAULT_MODEL = "qwen4:35b-a3b"
DEFAULT_TIMEOUT = 300.0
DEFAULT_NUM_CTX = 32768
OUTPUT_HEADROOM_TOKENS = 4096
CHARS_PER_TOKEN = 3  # conservative: line-numbered code tokenizes densely
TEMPERATURE = 0.1
MAX_FILE_BYTES = 200_000

REPO_ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------------------------
# Secret / user-data filter. Never send these to any model, even a local one.
# ---------------------------------------------------------------------------------------------
_ALLOWED_SECRET_LIKE = {".env.example", ".env.sample", ".env.template"}
_BLOCKED_EXACT = {
    "env.local", "env.production", "env.development", "env.test",
    ".netrc", ".npmrc", ".pypirc", ".pgpass", ".git-credentials", ".htpasswd",
    "credentials", "credentials.json", "service-account.json",
}
_BLOCKED_DIRS = {".ssh", ".aws", ".gnupg", ".kube", ".docker", ".azure", "gh"}
_BLOCKED_PATTERNS = [
    re.compile(r"^\.env"),                       # .env, .env.local, .envrc, .env~
    re.compile(r"\.env$"),                       # prod.env
    re.compile(r"\.(db|sqlite3?)([.\-~_].*)?$"),  # x.db, x.db-wal, x.db-journal, x.db.bak, x.sqlite-shm
    re.compile(r"\.(pem|key|p12|pfx|keystore|jks|kdbx|ppk|asc|gpg)$"),
    re.compile(r"^id_(rsa|dsa|ecdsa|ed25519)"),
    re.compile(r"secret"),                       # secrets.toml, client_secret.json
    re.compile(r"credential"),
]


def _name_is_blocked(name: str) -> bool:
    name = name.lower()
    if name in _ALLOWED_SECRET_LIKE:
        return False
    if name in _BLOCKED_EXACT:
        return True
    return any(p.search(name) for p in _BLOCKED_PATTERNS)


def is_blocked_path(path: Path | PurePosixPath | str) -> bool:
    """True if the path (or, for a real file, what it resolves to) looks like a secret."""
    p = Path(path)
    candidates = [p]
    try:
        if p.is_symlink() or p.exists():
            candidates.append(p.resolve())
    except OSError:
        pass
    for cand in candidates:
        if _name_is_blocked(cand.name):
            return True
        parent_dirs = {part.lower() for part in cand.parts[:-1]}
        if parent_dirs & _BLOCKED_DIRS:
            return True
    return False


# ---------------------------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------------------------
PROJECT_CONTEXT = """\
You are a member of the Cortex Engine coding team. Cortex Engine is a local-first,
privacy-first AI project workspace: FastAPI + SQLite backend (cortex_engine/api.py,
cortex_engine/core/*), single-file vanilla-JS frontend (cortex_engine/web/index.html), pytest tests
in tests/ (tests/conftest.py forces a temp DB and disables web search).

Privacy rule (non-negotiable): local-only mode is the default. In local-only mode no prompt,
message, memory, document, file content, or embedding may leave the machine. There must be NO
silent fallback to OpenAI or any hosted API, and NO silent fallback to web search
(Brave/Tavily/DuckDuckGo/Wikipedia). If the local model fails, the user gets a clear error.
External providers are explicit, visible, per-user opt-ins. Logs never contain message bodies,
document contents, memory text, or secrets.

Claude is the Lead and final reviewer. Your output is a proposal that Claude will check before
anything is applied, so be precise, cite file paths and line numbers, and say when you are
unsure instead of guessing. You only see the files and diff given below; say so when a claim
depends on code you cannot see. Answer in GitHub-flavoured Markdown."""

ROLE_PROMPTS = {
    "coder": """\
ROLE: coder.
Propose the smallest change that completes the task, touching ONLY the files provided. If the
task needs another file, say which and why instead of inventing its contents.
Output, in order:
1. **Plan**: 1-4 bullets.
2. **Changes**: one unified diff per file (```diff fenced, paths relative to the repo root,
   correct line numbers from the numbered listing). No unrelated refactors, renames, or
   reformatting.
3. **Tests to add or update**: names and what each asserts.
4. **Risks**: including any way the change could send data off the machine.
Never add a network call, hosted-API fallback, or web-search fallback that runs without an
explicit user opt-in. Never read, print, or hard-code secrets.""",
    "tester": """\
ROLE: tester.
Write concrete, runnable pytest tests for the task and files provided.
Prioritise, in order:
1. Edge cases and failure paths (empty input, malformed data, provider errors, timeouts).
2. Isolation: one user cannot read another user's conversations, memories, files, or
   projects; one project cannot see another project's memory or files.
3. Privacy: prove ZERO external network calls in local-only mode (e.g. monkeypatch httpx /
   requests / the OpenAI client to raise or record, then assert nothing was called), and that a
   local-model failure returns an error rather than falling back to a hosted API or web search.
Use the fixtures in tests/conftest.py (`client`, `make_user`) where they fit. Tests must not
touch the real cortex.db or the network.
Output: one ```python block per test file (with its path), then a short list of what each test
proves and any production behaviour you assumed but could not confirm from the code shown.""",
    "reviewer": """\
ROLE: reviewer.
Review the provided diff and/or files. Report only real problems; do not restate what the code
does.
Look for:
- Bugs and regressions (logic errors, unhandled errors, broken callers, behaviour changes).
- Privacy violations: any path that can send data off the machine without explicit opt-in,
  especially silent fallback to OpenAI/hosted APIs or web search, or logging of message bodies,
  documents, memory text, or secrets.
- Missing tests for the behaviour that changed.
- Auth / user / project isolation gaps.
Output:
1. **Verdict**: APPROVE or REQUEST CHANGES.
2. **Findings**: a numbered list, most severe first. Each: severity (blocker/major/minor),
   `path:line`, the problem, and a concrete fix.
3. **Missing tests**: bullets.
If you find nothing, say so plainly.""",
}


class LocalTeamError(Exception):
    """A problem the user should see as a clear message, not a traceback."""


# ---------------------------------------------------------------------------------------------
# Input gathering
# ---------------------------------------------------------------------------------------------
def _fence(content: str, lang: str = "") -> str:
    """Fence content with more backticks than its longest backtick run."""
    longest = max((len(m) for m in re.findall(r"`+", content)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}{lang}\n{content}\n{ticks}"


def _display_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(REPO_ROOT))
    except (ValueError, OSError):
        return str(path)


def _read_text(path: Path, label: str) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:  # permissions, OneDrive cloud-only placeholder, etc.
        raise LocalTeamError(f"Could not read {label}: {exc.strerror or exc}") from exc


def read_numbered_file(raw_path: str) -> str:
    """Return a file's contents as a fenced block with 1-based line numbers."""
    path = Path(raw_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    if is_blocked_path(path):
        raise LocalTeamError(f"Refusing to send {raw_path}: it looks like a secret or database file.")
    if not path.is_file():
        raise LocalTeamError(f"File not found: {raw_path}")
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise LocalTeamError(
            f"{raw_path} is {size:,} bytes (limit {MAX_FILE_BYTES:,}). Pass a smaller file or excerpt."
        )
    text = _read_text(path, raw_path).replace("\r\n", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    width = len(str(max(len(lines), 1)))
    numbered = "\n".join(f"{i:>{width}} | {line}" for i, line in enumerate(lines, start=1))
    return f"### File: `{_display_path(path)}` ({len(lines)} lines)\n{_fence(numbered)}"


_DIFF_HEADER_RE = re.compile(
    r"^(diff --git |--- |\+\+\+ |rename from |rename to |copy from |copy to |Binary files )(.*)$"
)


def _clean_diff_path(candidate: str) -> str:
    candidate = candidate.strip().strip('"').strip()
    if candidate[:2] in ("a/", "b/"):
        candidate = candidate[2:]
    return candidate


def diff_paths(diff_text: str) -> set[str]:
    """Collect every path-like piece of every diff header line.

    Deliberately over-inclusive: paths may contain spaces or be quoted (with octal escapes) by
    git, so we check the whole remainder, the a/ and b/ halves, and every whitespace-separated
    token. Extra harmless candidates only cost a false refusal, never a leak.
    """
    paths: set[str] = set()
    for line in diff_text.split("\n"):
        m = _DIFF_HEADER_RE.match(line)
        if not m:
            continue
        rest = m.group(2).split("\t", 1)[0]
        candidates = {rest, *rest.split()}
        candidates.update(re.split(r'\s"?b/', rest))  # "a/x y/.env b/x y/.env" halves
        candidates.update(rest.split(" and "))         # "Binary files a/x and b/y differ"
        for cand in candidates:
            cleaned = _clean_diff_path(cand.removesuffix(" differ"))
            if cleaned and cleaned != "/dev/null":
                paths.add(cleaned)
    return paths


def read_diff(source: str | None, stdin=None) -> str:
    """Read a diff from a file path, or from stdin when source is '-'. Refuses secret hunks."""
    if source is None:
        return ""
    if source == "-":
        stream = stdin if stdin is not None else sys.stdin
        if stream.isatty():
            raise LocalTeamError("--diff with no file expects a diff on stdin, e.g. `git diff | ... --diff`.")
        buffer = getattr(stream, "buffer", None)
        raw = buffer.read() if buffer is not None else stream.read()
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    else:
        path = Path(source)
        if is_blocked_path(path):
            raise LocalTeamError(f"Refusing to send {source}: it looks like a secret or database file.")
        if not path.is_file():
            raise LocalTeamError(f"Diff file not found: {source}")
        text = _read_text(path, source)
    text = text.replace("\r\n", "\n").strip("\n")
    if not text:
        raise LocalTeamError("The diff is empty.")
    blocked = sorted(p for p in diff_paths(text) if is_blocked_path(PurePosixPath(p)))
    if blocked:
        raise LocalTeamError(
            "Refusing to send a diff that touches secret or database files: "
            + ", ".join(blocked)
            + ". Exclude them, e.g. `git diff -- . ':(exclude).env'`."
        )
    return text


def build_messages(role: str, task: str, files: list[str] | None, diff_text: str) -> list[dict]:
    if role not in ROLE_PROMPTS:
        raise LocalTeamError(f"Unknown role: {role}")
    if not task.strip():
        raise LocalTeamError("--task must not be empty.")
    parts = [f"## Task\n{task.strip()}"]
    for raw in files or []:
        parts.append(read_numbered_file(raw))
    if diff_text:
        parts.append(f"### Diff\n{_fence(diff_text, 'diff')}")
    return [
        {"role": "system", "content": f"{PROJECT_CONTEXT}\n\n{ROLE_PROMPTS[role]}"},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def estimate_tokens(messages: list[dict]) -> int:
    return sum(len(m["content"]) for m in messages) // CHARS_PER_TOKEN


def check_fits(messages: list[dict], num_ctx: int) -> int:
    """Refuse prompts Ollama would silently truncate (a reviewer could approve unseen code)."""
    estimate = estimate_tokens(messages)
    if estimate + OUTPUT_HEADROOM_TOKENS > num_ctx:
        raise LocalTeamError(
            f"Prompt is ~{estimate:,} tokens; with {OUTPUT_HEADROOM_TOKENS:,} reserved for the answer it "
            f"exceeds --num-ctx {num_ctx:,}. Send fewer/smaller files or raise --num-ctx."
        )
    return estimate


# ---------------------------------------------------------------------------------------------
# Ollama
# ---------------------------------------------------------------------------------------------
def is_cloud_model_name(model: str) -> bool:
    tag = model.rsplit(":", 1)[1].lower() if ":" in model else ""
    return tag == "cloud" or tag.endswith("-cloud") or model.lower().endswith("-cloud")


def _post(client: httpx.Client, url: str, payload: dict, timeout: float) -> httpx.Response:
    try:
        return client.post(url, json=payload)
    except httpx.ConnectError as exc:
        raise LocalTeamError(
            f"Cannot reach Ollama at {OLLAMA_BASE}. Is it running? Start it with `ollama serve`."
        ) from exc
    except httpx.TimeoutException as exc:
        raise LocalTeamError(f"Ollama did not answer within {timeout:.0f}s. Try a larger --timeout.") from exc
    except httpx.HTTPError as exc:  # e.g. Ollama crashed mid-response (out of memory)
        raise LocalTeamError(f"Ollama connection failed: {type(exc).__name__}: {exc}") from exc


def _json_object(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError as exc:
        raise LocalTeamError("Ollama returned a response that is not JSON.") from exc
    if not isinstance(data, dict):
        raise LocalTeamError("Ollama returned unexpected JSON (not an object).")
    return data


def _refuse_if_remote(data: dict, model: str) -> None:
    if data.get("remote_host") or data.get("remote_model"):
        raise LocalTeamError(
            f"Model `{model}` is an Ollama cloud model (runs on {data.get('remote_host') or 'a remote host'}). "
            "Refusing: local-only means prompts never leave this machine."
        )


def call_ollama(
    messages: list[dict],
    model: str,
    timeout: float,
    num_ctx: int,
    think: str,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict, float]:
    if is_cloud_model_name(model):
        raise LocalTeamError(f"Refusing cloud model `{model}`: local-only means prompts never leave this machine.")
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "think": False if think == "off" else think,
        "options": {"temperature": TEMPERATURE, "num_ctx": num_ctx},
    }
    # trust_env=False: ignore HTTP(S)_PROXY etc.; follow_redirects=False: never leave 127.0.0.1.
    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False, transport=transport) as client:
        # 1) Metadata check (no prompt content sent): catches cloud models under a local alias.
        show = _post(client, OLLAMA_SHOW_URL, {"model": model}, timeout)
        if show.status_code == 404:
            raise LocalTeamError(f"Model `{model}` not found locally. Pull it with `ollama pull {model}`.")
        if show.status_code != 200:
            raise LocalTeamError(f"Ollama /api/show returned HTTP {show.status_code}: {show.text[:300]}")
        _refuse_if_remote(_json_object(show), model)

        # 2) The actual request.
        started = time.monotonic()
        response = _post(client, OLLAMA_CHAT_URL, payload, timeout)
        elapsed = time.monotonic() - started

    if response.status_code == 404:
        raise LocalTeamError(f"Model `{model}` not found locally. Pull it with `ollama pull {model}`.")
    if response.status_code != 200:
        raise LocalTeamError(f"Ollama returned HTTP {response.status_code}: {response.text[:300]}")
    data = _json_object(response)
    _refuse_if_remote(data, model)
    message = data.get("message")
    if not isinstance(message, dict) or not (message.get("content") or "").strip():
        raise LocalTeamError("Ollama returned no answer content.")
    return data, elapsed


# ---------------------------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------------------------
def _rate(count, duration_ns) -> str:
    if not count or not duration_ns:
        return "n/a"
    return f"{count / (duration_ns / 1e9):.1f} tok/s"


def format_report(role: str, model: str, data: dict, elapsed: float, show_thinking: bool, num_ctx: int | None = None) -> str:
    message = data.get("message") or {}
    content = (message.get("content") or "").strip() or "_(the model returned no content)_"
    thinking = (message.get("thinking") or "").strip()

    out = [f"# Local team: {role} ({model})", "", content]
    if show_thinking and thinking:
        out += ["", "<details><summary>Model thinking</summary>", "", thinking, "", "</details>"]

    load_s = (data.get("load_duration") or 0) / 1e9
    stats = [
        f"elapsed {elapsed:.1f}s",
        f"prompt {data.get('prompt_eval_count', 'n/a')} tok @ "
        f"{_rate(data.get('prompt_eval_count'), data.get('prompt_eval_duration'))}",
        f"output {data.get('eval_count', 'n/a')} tok @ "
        f"{_rate(data.get('eval_count'), data.get('eval_duration'))}",
        f"model load {load_s:.1f}s",
    ]
    if data.get("done_reason") and data.get("done_reason") != "stop":
        stats.append(f"done_reason={data['done_reason']} (output may be cut off)")
    prompt_count = data.get("prompt_eval_count")
    if num_ctx and isinstance(prompt_count, int) and prompt_count >= num_ctx * 0.95:
        stats.append("WARNING: prompt filled the context window; input may have been truncated")
    out += ["", "---", "_" + " · ".join(stats) + "_"]
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------
def _positive_float(value: str) -> float:
    f = float(value)
    if f <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return f


def _positive_int(value: str) -> int:
    i = int(value)
    if i <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return i


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Delegate a focused, read-only task to the local Ollama team.",
    )
    parser.add_argument("--role", required=True, choices=sorted(ROLE_PROMPTS))
    parser.add_argument("--task", required=True, help="The brief for the worker.")
    parser.add_argument("--files", nargs="+", metavar="PATH", help="Files to include, line-numbered.")
    parser.add_argument(
        "--diff",
        nargs="?",
        const="-",
        metavar="FILE",
        help="Include a git diff: from FILE, or from stdin if no FILE is given.",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--timeout", type=_positive_float, default=DEFAULT_TIMEOUT, help="Seconds (default 300).")
    parser.add_argument("--num-ctx", type=_positive_int, default=DEFAULT_NUM_CTX, help="Context window tokens.")
    parser.add_argument(
        "--think",
        choices=["off", "low", "medium", "high"],
        default="off",
        help="Reasoning level for thinking models (default off: faster, more repeatable).",
    )
    parser.add_argument("--show-thinking", action="store_true", help="Print the model's reasoning too.")
    args = parser.parse_args(argv)
    if args.role == "reviewer" and not args.files and args.diff is None:
        parser.error("--role reviewer needs --files and/or --diff to review.")
    return args


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # Windows cp1252 redirects
        except (ValueError, OSError):
            pass
    args = parse_args(argv)
    try:
        diff_text = read_diff(args.diff)
        messages = build_messages(args.role, args.task, args.files, diff_text)
        check_fits(messages, args.num_ctx)
        data, elapsed = call_ollama(messages, args.model, args.timeout, args.num_ctx, args.think)
    except LocalTeamError as exc:
        print(f"local_team: {exc}", file=sys.stderr)
        return 2
    print(format_report(args.role, args.model, data, elapsed, args.show_thinking, args.num_ctx))
    return 0


if __name__ == "__main__":
    sys.exit(main())
