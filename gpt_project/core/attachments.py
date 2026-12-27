"""How much of each attached file the model is shown, and what it is told about the rest.

Every cut is announced to the model with exact counts. Without that, a model asked about page 9 of a
file cut at page 3 answers that the file "doesn't mention" it.
"""
from __future__ import annotations

from .config import AttachmentLimits

# Kept in the database per file, so raising the shown limit later needs no re-upload.
MAX_STORED_CHARS = 100_000
# Files uploaded before total_chars existed were silently cut to exactly this length.
LEGACY_STORED_CHARS = 6000

MAX_FILES_SHOWN = 8
MAX_NAMES_LISTED = 20

_RULES = (
    "Attached files (use them if relevant). Some may be cut: a notice in [square brackets] marks every cut. "
    "If the part you were shown answers the question, just answer it. "
    "Never say that a cut file lacks, omits or does not mention something, and never answer \"no\" when asked "
    "whether it does. If the answer is not in the part you were shown, start by saying you can't tell, because you "
    "were only shown part of that file and it may be in the omitted part."
)
_REMINDER = (
    "[Reminder: at least one file above was cut. If the question is about something you did not see in it, the answer "
    "is \"I can't tell from the part I was shown\", not \"no\".]"
)


# Kept free for the answer (2,048 tokens) and for prompt parts added later (time, weather, local notes, web results).
RESERVED_TOKENS = 5000


def _token_cost(char: str) -> float:
    """Tokens per character, on the high side. Measured on qwen4: prose 0.27, number tables 1.0, Chinese 0.6, emoji 2.9."""
    if char.isascii():
        if char.islower() or char == " ":
            return 0.3
        return 0.6 if char.isupper() else 1.0
    if ord(char) >= 0x10000:
        return 3.0
    return 1.0 if ord(char) >= 0x2E80 else 0.6


def estimate_tokens(text: str) -> int:
    return round(sum(map(_token_cost, text)))


def _fit(text: str, max_chars: int, max_tokens: float) -> tuple[str, float]:
    """(start of text within both limits, tokens used)."""
    used = 0.0
    for index, char in enumerate(text[:max_chars]):
        cost = _token_cost(char)
        if used + cost > max_tokens:
            return text[:index], used
        used += cost
    return text[:max_chars], used


def split_for_storage(text: str) -> tuple[str, int]:
    """(text to store, length of the full text)."""
    return text[:MAX_STORED_CHARS], len(text)


def describe_cut(name: str, stored: str, shown: int, total_chars: int | None) -> str:
    """The notice for a file whose first `shown` characters are given to the model, or "" if uncut."""
    if total_chars is None:
        if len(stored) == LEGACY_STORED_CHARS:
            return (
                f"[TRUNCATED: {name} was cut when it was uploaded. Only its first {shown:,} characters are shown and the "
                "number omitted is unknown. Uploading it again gives access to more.]"
            )
        total_chars = len(stored)
    omitted = max(total_chars, len(stored)) - shown
    if omitted <= 0:
        return ""
    return (
        f"[TRUNCATED: only the first {shown:,} of {shown + omitted:,} characters of {name} are shown. "
        f"{omitted:,} characters after this point were omitted.]"
    )


def excerpt(name: str, text: str, limit: int, total_chars: int | None) -> str:
    """The start of a text, with a cut notice when it is not the whole thing."""
    shown = text[:limit]
    notice = describe_cut(name, text, len(shown), total_chars)
    return f"{shown} {notice} [What you need may be in the omitted part, so don't say {name} lacks it.]" if notice else shown


def build_attachment_context(
    files: list[dict], limits: AttachmentLimits, skipped: list[str] | None = None, other_tokens: int = 0
) -> str:
    """Prompt block for a conversation's files, newest first.

    skipped: names of attached files not in `files`. other_tokens: size of the rest of the prompt. Ollama silently
    drops the start of a prompt that is too long, which would remove the system prompt and the cut notices themselves,
    so files get only what is left of the context window.
    """
    if not files:
        return ""
    tokens_left = float("inf")
    if limits.context_tokens is not None:
        # With no text shown, what remains is the headings and notices, which take up room too.
        overhead = estimate_tokens(_render(files, limits, skipped or [], 0))
        tokens_left = max(0, limits.context_tokens - RESERVED_TOKENS - other_tokens - overhead)
    return _render(files, limits, skipped or [], tokens_left)


def _render(files: list[dict], limits: AttachmentLimits, skipped: list[str], tokens_left: float) -> str:
    sections = [_RULES]
    chars_left = limits.total
    any_cut = False
    for row in files:
        name, text = row["filename"], row["extracted_text"]
        shown, used = _fit(text, min(limits.per_file, chars_left), tokens_left)
        chars_left -= len(shown)
        tokens_left -= used
        notice = describe_cut(name, text, len(shown), row.get("total_chars"))
        any_cut = any_cut or bool(notice)
        # Stated before the text as well as after it: models can miss a note at the end of a long file.
        sections.append(
            "\n".join(part for part in (f"=== File: {name} ({row['media_type']}) ===", notice, shown, notice, f"=== End of {name} ===") if part)
        )
    if skipped:
        names = ", ".join(skipped[:MAX_NAMES_LISTED]) + (", ..." if len(skipped) > MAX_NAMES_LISTED else "")
        sections.append(f"[NOT SHOWN: {len(skipped)} older attached file(s) were left out entirely: {names}]")
    if any_cut or skipped:
        sections.append(_REMINDER)
    return "\n\n".join(sections) + "\n\n"
