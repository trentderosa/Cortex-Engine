"""Which parts of the user's files go in the prompt, and which passage each citation in the answer points to.

Files that fit are given whole. From longer ones the model gets the passages most relevant to the question, and
every cut is announced: without that, a model that did not see a page answers that the file "doesn't mention" it.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .config import AttachmentLimits
from .documents import Chunk, rank, tokenize

# Kept in the database per file: roughly 400 pages of prose.
MAX_STORED_CHARS = 1_000_000
# Files uploaded before total_chars existed were silently cut to exactly this length.
LEGACY_STORED_CHARS = 6000

MAX_ATTACHED_FILES = 20  # newest files of this chat that are searched
MAX_LIBRARY_FILES = 50  # newest project files and personal notes that are searched
MAX_LIBRARY_CHARS = 4_000_000  # and their total size, so one question can't take many seconds
LIBRARY_BUDGET_CHARS = 10_000  # room for project files and notes when files are attached too
MAX_NAMES_LISTED = 20
PERSONAL_NOTE = "Personal note"

_KINDS = {"page": "p. {}", "slide": "Slide {}", "part": "part {}"}
_PLURALS = {"page": "pages", "slide": "slides", "part": "parts"}

_RULES = (
    "The user's files are below (use them if relevant). Each passage starts with its source tag in [square brackets], "
    "such as [Report.pdf, p. 6].\n"
    "CITATIONS: when a statement in your answer comes from a passage, put that passage's tag right after the statement, copied "
    "exactly, including the brackets. Only use tags that appear below, and never invent a page, slide or part number. "
    "Don't cite anything for general knowledge.\n"
    "Long files are shown only in part, and a notice marks each one. If the passages shown answer the question, just answer it. "
    "Never say that such a file lacks, omits or does not mention something, and never answer \"no\" when asked "
    "whether it does. If the answer is not in the passages you were shown, start by saying you can't tell, because you "
    "were only shown part of that file."
)
_SOURCES_ONLY_RULES = (
    "The uploaded sources are below. Each passage starts with its source tag in [square brackets], such as [Report.pdf, p. 6].\n"
    "CITATIONS: put a passage's tag right after each statement that comes from it, copied exactly, including the brackets. Only use "
    "tags that appear below, and never invent a page, slide or part number.\n"
    "Long files are shown only in part, and a notice marks each one. Never say that such a file lacks or does not mention something: "
    "say that it isn't in the passages you were shown."
)
_REMINDER = (
    "[Reminder: at least one file above is shown only in part. If the question is about something you did not see in it, the answer "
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
    return math.ceil(sum(map(_token_cost, text)))


def split_for_storage(text: str) -> tuple[str, int]:
    """(text to store, length of the full text)."""
    return text[:MAX_STORED_CHARS], len(text)


@dataclass
class Document:
    source: str  # "upload" (a chat attachment) or "knowledge" (a project file or personal note)
    file_id: int
    filename: str
    heading: str  # what the file is to the user, e.g. "Attached file"
    stored_chars: int
    total_chars: int | None
    chunks: list[Chunk]
    label: str = ""  # the name used in citations, unique within one prompt


@dataclass(frozen=True)
class Passage:
    document: Document
    chunk: Chunk
    text: str


@dataclass
class DocumentContext:
    text: str = ""
    passages: list[Passage] = field(default_factory=list)  # exactly what the model was shown


def location(chunk: Chunk) -> str:
    return _KINDS[chunk.kind].format(chunk.number)


def _tag(document: Document, chunk: Chunk) -> str:
    return f"[{document.label}, {location(chunk)}]"


def _number_ranges(numbers: Iterable[int]) -> str:
    runs: list[list[int]] = []
    for number in sorted(set(numbers)):
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def _notice(document: Document, shown: list[Chunk]) -> str:
    notices = []
    if len(shown) < len(document.chunks):
        kind = shown[0].kind
        omitted = sum(c.end - c.start for c in document.chunks) - sum(c.end - c.start for c in shown)
        notices.append(
            f"[ONLY PART SHOWN: these are passages of {document.label} picked for this question, from {_PLURALS[kind]} "
            f"{_number_ranges(c.number for c in shown)} of {document.chunks[-1].number}. {omitted:,} characters were left out.]"
        )
    if document.total_chars is None and document.stored_chars == LEGACY_STORED_CHARS:
        notices.append(
            f"[TRUNCATED: {document.label} was cut when it was uploaded, and how much is missing is unknown. "
            "Uploading it again gives access to more.]"
        )
    elif (document.total_chars or 0) > document.stored_chars:
        notices.append(
            f"[TRUNCATED: the last {document.total_chars - document.stored_chars:,} of {document.total_chars:,} characters of "
            f"{document.label} were too long to keep and can't be searched.]"
        )
    return "\n".join(notices)


def _render(document: Document, shown: list[Chunk], text: str) -> str:
    """The shown passages in reading order, one tag per page or slide."""
    notice = _notice(document, shown)
    lines = [f"=== {document.heading}: {document.label} ==="]
    if notice:
        lines.append(notice)
    previous: Chunk | None = None
    for chunk in shown:
        gap = chunk.ordinal != (previous.ordinal + 1 if previous else 0)
        if gap:
            lines.append("[...]")
        if previous is None or (chunk.kind, chunk.number) != (previous.kind, previous.number):
            lines.append(_tag(document, chunk))
        lines.append(text[chunk.start : chunk.end])
        previous = chunk
    if previous is not document.chunks[-1]:
        lines.append("[...]")
    lines.append(f"=== End of {document.label} ===")
    return "\n".join(lines)


def _same_name(name: str) -> str:
    """Names compare loosely, because models change punctuation and case when they copy a tag."""
    return re.sub(r"[\W_]+", " ", name).strip().lower()


def _assign_labels(documents: list[Document]) -> None:
    """Labels stay distinct even when compared loosely, so a citation can only mean one file."""
    taken: set[str] = set()
    for document in documents:
        base = label = re.sub(r"[\[\]\n]", "_", document.filename)
        stem, dot, extension = base.rpartition(".")
        copy = 1
        while _same_name(label) in taken:
            copy += 1
            label = f"{stem} ({copy}).{extension}" if dot else f"{base} ({copy})"
        taken.add(_same_name(label))
        document.label = label


_LOCATION_REQUEST = re.compile(r"\b(page|slide|part|p\.|pp\.)s?\s*(\d{1,5})(?:\s*(?:-|–|to|through)\s*(\d{1,5}))?", re.IGNORECASE)
_END_REQUEST = re.compile(r"\b(?:last|final)\s+(?:few\s+)?(?:page|slide|part|section|paragraph|chapter|one)s?\b|\b(?:at|near) the (?:very )?end\b", re.IGNORECASE)


def _asked_for(question: str, document: Document) -> list[Chunk]:
    """Passages named by position, such as "page 57" or "the last slide", which share no words with the question."""
    numbers: set[tuple[str, int]] = set()
    for word, first, last in _LOCATION_REQUEST.findall(question):
        kind = "page" if word.lower().startswith("p") and word.lower() != "part" else word.lower()
        stop = int(last or first)
        numbers.update((kind, n) for n in range(int(first), min(stop, int(first) + 9) + 1))
    if _END_REQUEST.search(question):
        numbers.add((document.chunks[-1].kind, document.chunks[-1].number))
    return [chunk for chunk in document.chunks if (chunk.kind, chunk.number) in numbers]


def _spread(count: int) -> list[int]:
    """Every index once, coarse to fine: first, last, middle, quarters, ... A sample of the whole file at any length."""
    order: dict[int, None] = {}
    parts = 1
    while len(order) < count:
        for i in range(parts + 1):
            order.setdefault(round(i * (count - 1) / parts))
        parts *= 2
    return list(order)


class _Budget:
    """Characters and tokens left. Token costs are upper bounds, so a prompt can't overflow the model's window."""

    def __init__(self, chars: float, tokens: float) -> None:
        self.chars, self.tokens = chars, tokens

    def take(self, chars: int, tokens: float) -> bool:
        if chars > self.chars or tokens > self.tokens:
            return False
        self.chars -= chars
        self.tokens -= tokens
        return True


def _header_cost(document: Document) -> float:
    # The label appears in the start line, end line and up to two notices.
    return 4 * estimate_tokens(document.label) + estimate_tokens(document.heading) + 260


class _Selection:
    def __init__(self, question: str, previous_question: str, cited: set[tuple[str, int, int]], per_file: int, load: Callable[[Document], str]):
        self.question, self.cited, self.per_file, self._load = question, cited, per_file, load
        self.query = {word: 0.3 for word in tokenize(previous_question)}  # "and what does it cost?" needs the topic
        self.query.update(dict.fromkeys(tokenize(question), 1.0))
        self._texts: dict[int, str] = {}
        self.chosen: dict[int, set[int]] = {}  # id(document) -> ordinals

    def text(self, document: Document) -> str:
        if id(document) not in self._texts:
            self._texts[id(document)] = self._load(document)
        return self._texts[id(document)]

    def _cost(self, document: Document, chunk: Chunk) -> float:
        return estimate_tokens(self.text(document)[chunk.start : chunk.end]) + estimate_tokens(_tag(document, chunk)) + 20

    def add(self, documents: list[Document], budget: _Budget, only_matches: bool) -> None:
        long = self._add_whole_files(documents, budget)
        if long:
            self._add_passages(long, budget, only_matches)

    def _add_whole_files(self, documents: list[Document], budget: _Budget) -> list[Document]:
        """Small files first, each within a fair share, so one long file can't push out the others."""
        waiting = sorted(documents, key=lambda d: d.stored_chars)
        while waiting:
            document = waiting[0]
            chars = sum(c.end - c.start for c in document.chunks)
            if chars > min(self.per_file, budget.chars / len(waiting)):
                break
            tokens = _header_cost(document) + sum(self._cost(document, c) for c in document.chunks)
            if tokens > budget.tokens / len(waiting):
                break
            budget.take(chars, tokens)
            self.chosen[id(document)] = {c.ordinal for c in document.chunks}
            waiting.pop(0)
        return waiting

    def _add_passages(self, documents: list[Document], budget: _Budget, only_matches: bool) -> None:
        room = {id(d): self.per_file for d in documents}

        def take(document: Document, chunk: Chunk) -> None:
            ordinals = self.chosen.get(id(document), set())
            size = chunk.end - chunk.start
            if chunk.ordinal in ordinals or size > room[id(document)]:
                return
            tokens = self._cost(document, chunk) + (0 if ordinals else _header_cost(document))
            if budget.take(size, tokens):
                room[id(document)] -= size
                self.chosen.setdefault(id(document), ordinals).add(chunk.ordinal)

        pool = [(document, chunk) for document in documents for chunk in document.chunks]
        scores = rank(self.query, [chunk.terms for _, chunk in pool])
        best = max(scores, default=0.0)
        named = {id(d) for d in documents if set(tokenize(d.filename.rpartition(".")[0])) & {w for w, n in self.query.items() if n == 1.0}}
        ranked = []
        for (document, chunk), score in zip(pool, scores):
            if (document.source, document.file_id, chunk.ordinal) in self.cited:
                score += best / 2 or 1.0  # a follow-up is often about what the last answer cited
            if id(document) in named and score:
                score *= 1.3
            if score:
                ranked.append((score, document, chunk))
        ranked.sort(key=lambda item: -item[0])

        for document in documents:
            for chunk in _asked_for(self.question, document):
                take(document, chunk)
        for score, document, chunk in ranked[:3]:
            take(document, chunk)
        for document in documents:
            if not only_matches or id(document) in named:
                take(document, document.chunks[0])  # usually says what the file is
        for position, (_, document, chunk) in enumerate(ranked):
            take(document, chunk)
            if position < 5:  # the answer may run on past the edge of a strong match
                for neighbor in (chunk.ordinal + 1, chunk.ordinal - 1):
                    if 0 <= neighbor < len(document.chunks):
                        take(document, document.chunks[neighbor])
        if not only_matches:
            # Few or no words in common, e.g. "summarize this": sample the whole file evenly.
            orders = [(document, _spread(len(document.chunks))) for document in documents]
            for step in range(max(len(order) for _, order in orders)):
                for document, order in orders:
                    if step < len(order):
                        take(document, document.chunks[order[step]])


def _not_shown(names: list[str], what: str) -> str:
    listed = ", ".join(names[:MAX_NAMES_LISTED]) + (", ..." if len(names) > MAX_NAMES_LISTED else "")
    return f"[NOT SHOWN: {len(names)} {what}: {listed}]"


def build_document_context(
    attached: list[Document],
    library: list[Document],
    question: str,
    limits: AttachmentLimits,
    load: Callable[[Document], str],
    previous_question: str = "",
    cited: set[tuple[str, int, int]] = frozenset(),
    older_files: list[str] = (),
    other_tokens: int = 0,
    sources_only: bool = False,
) -> DocumentContext:
    """The prompt block for the user's files.

    attached: files of this chat, newest first. library: project files and personal notes. load: a document's text.
    cited: (source, file_id, ordinal) of passages the previous answer cited. older_files: attached files not searched.
    other_tokens: size of the rest of the prompt. Ollama silently drops the start of a prompt that is too long, which
    would remove the system prompt and the notices themselves, so files get only what is left of the context window.
    sources_only: the files are all the model may use. The rules say so, and when no long library file matches ("summarize the
    project"), a sample of them is shown and not nothing.
    """
    documents = [d for d in [*attached, *library] if d.chunks]
    if not documents and not older_files:
        return DocumentContext()
    # Oldest first, so a file keeps its label when another with the same name is added later.
    _assign_labels([d for group in (attached, library) for d in reversed(group) if d.chunks])
    rules = _SOURCES_ONLY_RULES if sources_only else _RULES
    tokens = math.inf
    if limits.context_tokens is not None:
        names = sorted((d.label for d in documents), key=len)[-MAX_NAMES_LISTED:] + list(older_files)[:MAX_NAMES_LISTED]
        fixed = estimate_tokens(rules + _REMINDER) + estimate_tokens(", ".join(names)) + 250
        tokens = max(0, limits.context_tokens - RESERVED_TOKENS - other_tokens - fixed)

    selection = _Selection(question, previous_question, cited, limits.per_file, load)
    attached = [d for d in attached if d.chunks]
    library = [d for d in library if d.chunks]
    # The library goes first but is capped, so notes and project files stay available next to large attachments.
    library_budget = _Budget(min(LIBRARY_BUDGET_CHARS, limits.total / 4) if attached else limits.per_file, tokens / 3 if attached else tokens)
    before = library_budget.tokens
    if library:
        selection.add(library, library_budget, only_matches=True)
        chosen = [len(selection.chosen.get(id(d), ())) for d in library]
        if sources_only and not attached and all(n in (0, len(d.chunks)) for n, d in zip(chosen, library)):
            selection.add([d for n, d in zip(chosen, library) if not n], library_budget, only_matches=False)
    if attached:
        selection.add(attached, _Budget(limits.total, tokens - (before - library_budget.tokens) if math.isfinite(tokens) else tokens), only_matches=False)

    sections, passages, unmatched, partial = [rules], [], [], False
    unread: list[str] = []
    hidden_notes = 0
    for document in documents:
        ordinals = selection.chosen.get(id(document))
        if not ordinals:
            if document.source == "knowledge" and document.heading == PERSONAL_NOTE:
                hidden_notes += 1  # not named: other members of a shared project chat could be told the name
            else:
                (unread if any(document is d for d in attached) else unmatched).append(document.label)
            continue
        text = selection.text(document)
        shown = [c for c in document.chunks if c.ordinal in ordinals]
        partial = partial or bool(_notice(document, shown))
        sections.append(_render(document, shown, text))
        passages.extend(Passage(document, c, text[c.start : c.end]) for c in shown)
    if unread or older_files:
        sections.append(_not_shown([*unread, *older_files], "attached file(s) were left out entirely"))
    if unmatched:
        sections.append(_not_shown(unmatched, "project file(s) had no passage that matches this question"))
    if hidden_notes:
        sections.append(f"[NOT SHOWN: {hidden_notes} personal note(s) had no passage that matches this question.]")
    if partial or unread or older_files:
        sections.append(_REMINDER)
    return DocumentContext("\n\n".join(sections) + "\n\n", passages)


# ---------------------------------------------------------------------------------------------
# Citations
# ---------------------------------------------------------------------------------------------
_WHERE = r"(?<![^\W_])(?:pages?|pp?|slides?|parts?)\b\.?\s*\d+"
CITATION = re.compile(rf"\[[^\[\]\n]{{1,300}}?[,;:]?\s*{_WHERE}[^\[\]\n]{{0,200}}\]", re.IGNORECASE)
_NUMBERS = r"(\d+)(?:\s*[-–—]\s*(\d+))?"
_FIRST_PLACE = re.compile(rf"(pages?|pp?|slides?|parts?)\b\.?\s*{_NUMBERS}", re.IGNORECASE)
# Another number counts only as part of a list ("p. 3, 5 and 7"), not in "p. 3, Section 2.1", "p. 3, 2 May" or "page 6 of 60".
_NEXT_PLACE = re.compile(
    rf"\s*(?:,\s*and\b|[,&]|and\b)\s*(?:(pages?|pp?|slides?|parts?)\b\.?\s*)?{_NUMBERS}(?=\s*(?:[,&]|and\b|\Z))", re.IGNORECASE
)
_KIND_OF = {"p": "page", "s": "slide"}
MAX_CITATIONS = 60


def _locations(text: str) -> list[tuple[str, int]]:
    found, kind = [], ""
    match = _FIRST_PLACE.search(text)
    while match:
        word, first, last = match.groups()
        if word:
            kind = "part" if word.lower().startswith("part") else _KIND_OF[word[0].lower()]
        found.extend((kind, n) for n in range(int(first), min(int(last or first), int(first) + 9) + 1))
        match = _NEXT_PLACE.match(text, match.end())
    return found


def _best_sentence(statement: dict[str, float], text: str) -> list[int] | None:
    """[start, end] of the sentence or line that shares the most with the statement, to highlight in the passage."""
    spans = [m.span() for m in re.finditer(r"\S.*?(?:[.!?](?=\s)|(?=\n)|\Z)", text)]
    scores = rank(statement, [" ".join(tokenize(text[a:b])) for a, b in spans])
    best = max(scores, default=0.0)
    return list(spans[scores.index(best)]) if best else None


def find_citations(answer: str, passages: list[Passage]) -> list[dict]:
    """The source tags in an answer that point to something the model was really shown, in order of appearance.

    A tag for a page the model did not see is left out, so the UI never presents an invented source as checkable.
    """
    by_place: dict[tuple[str, str, int], list[Passage]] = {}
    for passage in passages:
        key = (_same_name(passage.document.label), passage.chunk.kind, passage.chunk.number)
        by_place.setdefault(key, []).append(passage)

    citations: list[dict] = []
    previous_end, previous_statement = 0, ""
    for group, match in enumerate(CITATION.finditer(answer)):
        # The statement being supported: the text since the last citation or line break.
        statement = answer[max(previous_end, answer.rfind("\n", 0, match.start()) + 1, match.start() - 400) : match.start()]
        if statement.strip(" .,;*"):
            previous_statement = statement
        else:
            statement = previous_statement  # several tags in a row support the same statement
        previous_end = match.end()
        name = ""
        for piece in match[0][1:-1].split(";"):
            split = re.search(rf"[,:]?\s*{_WHERE}", piece, re.IGNORECASE)
            if split is None:
                continue
            # The last place in the piece that looks like a location may be inside the name ("Part 2 notes.pdf, p. 3").
            for candidate in re.finditer(rf"[,:]?\s*{_WHERE}", piece, re.IGNORECASE):
                if any(key[0] == _same_name(piece[: candidate.start()]) for key in by_place):
                    split = candidate
                    break
            name = _same_name(piece[: split.start()]) or name
            for kind, number in _locations(piece[split.start() :]):
                places = by_place.get((name, kind, number))
                if not places or len(citations) >= MAX_CITATIONS:
                    continue
                words = dict.fromkeys(tokenize(statement), 1.0)
                scores = rank(words, [p.chunk.terms for p in places])
                best = places[scores.index(max(scores))]
                citations.append(
                    {
                        "group": group,
                        "text": match[0],
                        "label": f"{best.document.label}, {location(best.chunk)}",
                        "source": best.document.source,
                        "file_id": best.document.file_id,
                        "ordinal": best.chunk.ordinal,
                        "mark": _best_sentence(words, best.text),
                    }
                )
    return citations
