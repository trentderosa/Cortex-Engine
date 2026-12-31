"""Split uploaded files into passages that know their page, slide or part, and rank them for a question.

Pure functions, standard library only. Passages are offsets into the stored text, so what a citation shows is
exactly what was in the file.
"""
from __future__ import annotations

import math
import re
import unicodedata
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache

MAX_CHUNK_CHARS = 900
MIN_BEFORE_HEADING = 300
UNREADABLE_PAGE = "(no readable text on this page)"

_PDF_MARKER = re.compile(r"(?:\A|\n\n)\[Page (\d+)\](?:\n|\Z)")
_SLIDE_MARKER = re.compile(r"(?:\A|\n\n)(?=Slide (\d+)(?::|\n|\Z))")
_HEADING = re.compile(r"^#{1,6} +\S.*$", re.MULTILINE)

_CJK = "\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff"
_TOKEN = re.compile(rf"\d+(?:\.\d+)+|[{_CJK}]|[^\W_{_CJK}]+")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_STOPWORDS = frozenset(
    "a about all also am an and any are as at be been but by can could d did do does for from had has have he her his how i "
    "if in into is it its just ll m may me my no not of on or our out re s she should so some t than that the their them "
    "then there these they this those to up us ve was we were what when where which who why will with would you your".split()
)


@dataclass(frozen=True)
class Chunk:
    ordinal: int  # position in the file, from 0
    kind: str  # "page", "slide" or "part"
    number: int
    start: int
    end: int
    terms: str  # normalized words, for ranking


@lru_cache(maxsize=65536)
def _stem(word: str) -> str:
    """Enough to match plurals and -ing/-ed forms. The result only has to be consistent, not a real word."""
    if len(word) <= 3 or not word.isalpha() or not word.isascii():
        return word
    if word.endswith("ies") and len(word) > 4:
        word = word[:-3] + "y"
    elif word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    for suffix in ("ing", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[: -len(suffix)]
            break
    if len(word) > 3 and word[-1] == word[-2]:
        word = word[:-1]
    return word[:-1] if len(word) > 3 and word.endswith("e") else word


def tokenize(text: str) -> list[str]:
    if not text.isascii():
        # Compatibility forms (ligatures from PDFs, full-width digits) and accents, so "résumé" matches "resume".
        text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
        text = unicodedata.normalize("NFC", text)
    words = _TOKEN.findall(_THOUSANDS.sub("", text.lower()))
    return [_stem(word) for word in words if word not in _STOPWORDS]


def _sections(filename: str, media_type: str, text: str) -> list[tuple[str, int, int, int]]:
    """(kind, number, start, end) per page or slide, or [] when the file has none."""
    name = filename.lower()
    found: list[tuple[int, int, int]] = []  # (number, where the marker starts, where the content starts)
    if name.endswith(".pdf") or media_type == "application/pdf":
        kind = "page"
        for match in _PDF_MARKER.finditer(text):
            # Pages are written in order without gaps, so anything else is text that looks like a marker.
            if int(match[1]) == len(found) + 1 and (found or match.start() == 0):
                found.append((int(match[1]), match.start(), match.end()))
    elif name.endswith(".pptx") or media_type.endswith("presentationml.presentation"):
        kind = "slide"
        for match in _SLIDE_MARKER.finditer(text):
            # Slides without text are skipped, so numbers can jump but never go back.
            if int(match[1]) > (found[-1][0] if found else 0) and (found or match.start() == 0):
                found.append((int(match[1]), match.start(), match.end()))
    ends = [marker for _, marker, _ in found[1:]] + [len(text)]
    return [(kind, number, start, end) for (number, _, start), end in zip(found, ends)]


def _split(text: str, start: int, end: int, headings: list[int]) -> list[tuple[int, int]]:
    spans = []
    while True:
        while start < end and text[start].isspace():
            start += 1
        if start >= end:
            return spans
        stop = min(start + MAX_CHUNK_CHARS, end)
        cut = stop
        index = bisect_left(headings, start + MIN_BEFORE_HEADING)
        if index < len(headings) and headings[index] < stop:
            cut = headings[index]
        elif stop < end:
            half = (start + stop) // 2
            for marks in (("\n\n",), ("\n",), (". ", "? ", "! "), (" ",)):
                best = max(text.rfind(mark, half, stop) + len(mark) if mark in text[half:stop] else -1 for mark in marks)
                if best > start:
                    cut = best
                    break
        last = cut
        while text[last - 1].isspace():
            last -= 1
        spans.append((start, last))
        start = cut


def chunk_document(filename: str, media_type: str, text: str) -> list[Chunk]:
    """Passages in reading order. Numbers are real pages and slides; other files get numbered parts."""
    sections = _sections(filename, media_type, text)
    headings = [] if sections else [match.start() for match in _HEADING.finditer(text)]
    chunks: list[Chunk] = []
    for kind, number, start, end in sections or [("part", 0, 0, len(text))]:
        for first, last in _split(text, start, end, headings):
            passage = text[first:last]
            terms = [] if passage == UNREADABLE_PAGE else tokenize(passage)
            index = bisect_left(headings, first + 1) - 1
            if index >= 0 and headings[index] < first:
                # A passage further down a section doesn't repeat its heading, so make it findable by it.
                terms = tokenize(text[headings[index] : text.find("\n", headings[index])][:200]) + terms
            chunks.append(Chunk(len(chunks), kind, number or len(chunks) + 1, first, last, " ".join(terms)))
    return chunks


def rank(query: dict[str, float], documents: list[str]) -> list[float]:
    """BM25 score for each space-joined list of terms; 0.0 means no word in common."""
    k1, b = 1.5, 0.75
    counts, lengths = [], []
    for terms in documents:
        words = terms.split()
        lengths.append(len(words))
        counts.append(Counter(word for word in words if word in query))
    average = sum(lengths) / max(len(lengths), 1) or 1.0
    frequency = Counter(word for count in counts for word in count)
    idf = {word: math.log((len(documents) - n + 0.5) / (n + 0.5) + 1.0) for word, n in frequency.items()}
    return [
        sum(query[word] * idf[word] * n * (k1 + 1) / (n + k1 * (1 - b + b * length / average)) for word, n in count.items())
        for count, length in zip(counts, lengths)
    ]
