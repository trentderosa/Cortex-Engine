"""Plain text from .pptx files (slide titles, body text, tables, speaker notes). Standard library only.

A .pptx is a zip of XML from an untrusted upload, so sizes are capped on the bytes actually
decompressed and DTDs are refused. Errors never contain document text.
"""
from __future__ import annotations

import io
import posixpath
import zipfile
import xml.etree.ElementTree as ET

MAX_SLIDES = 500
MAX_PART_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 40 * 1024 * 1024

_PRESENTATION = "ppt/presentation.xml"
_SKIPPED_PLACEHOLDERS = {"sldNum", "ftr", "dt", "hdr"}


class PptxError(ValueError):
    """The file is not a readable, safe .pptx."""


def _local(name: str) -> str:
    # Compare local names so both the transitional and strict OOXML namespaces work.
    return name.rsplit("}", 1)[-1]


class _Package:
    def __init__(self, payload: bytes) -> None:
        self._zip = zipfile.ZipFile(io.BytesIO(payload))
        self._names = set(self._zip.namelist())
        self._remaining = MAX_TOTAL_BYTES

    def has(self, part: str) -> bool:
        return part in self._names

    def xml(self, part: str) -> ET.Element:
        limit = min(MAX_PART_BYTES, self._remaining)
        with self._zip.open(part) as handle:
            data = handle.read(limit + 1)
        if len(data) > limit:
            raise PptxError("The presentation is too large to process safely.")
        self._remaining -= len(data)
        # UTF-16 would hide a DTD from this byte check; OOXML parts are UTF-8 in practice.
        if b"<!DOCTYPE" in data or b"<!ENTITY" in data or b"\x00" in data:
            raise PptxError("The presentation contains unsupported XML.")
        return ET.fromstring(data)

    def relationships(self, part: str) -> dict[str, tuple[str, str]]:
        """{relationship id: (kind, resolved part name)} for one part."""
        folder, name = posixpath.split(part)
        rels = f"{folder}/_rels/{name}.rels"
        if not self.has(rels):
            return {}
        found = {}
        for rel in self.xml(rels):
            target = rel.get("Target", "")
            if rel.get("TargetMode") == "External" or not target:
                continue
            path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(f"{folder}/{target}")
            found[rel.get("Id", "")] = (rel.get("Type", "").rsplit("/", 1)[-1], path)
        return found


def _paragraphs(element: ET.Element) -> list[str]:
    """One string per non-empty paragraph, in document order."""
    lines = []
    for paragraph in element.iter():
        if _local(paragraph.tag) != "p":
            continue
        # Text sits in runs (a:r/a:t) and fields (a:fld/a:t), not directly in the paragraph.
        pieces = []
        for node in paragraph.iter():
            kind = _local(node.tag)
            if kind == "p" and node is not paragraph:
                # Never valid, and re-reading each level would let a tiny file burn minutes of CPU.
                raise PptxError("The presentation contains unsupported XML.")
            if kind == "t":
                pieces.append(node.text or "")
            elif kind == "br":
                pieces.append(" ")
        # One line per paragraph: a blank line marks the start of the next slide.
        text = " ".join("".join(pieces).splitlines()).strip()
        if text:
            lines.append(text)
    return lines


def _placeholder(shape: ET.Element) -> str | None:
    for node in shape.iter():
        if _local(node.tag) == "ph":
            return node.get("type", "obj")
    return None


def _collect(element: ET.Element, titles: list[str], body: list[str]) -> None:
    for child in element:
        kind = _local(child.tag)
        if kind == "Fallback":  # duplicates the mc:Choice content
            continue
        if kind == "sp":
            placeholder = _placeholder(child)
            if placeholder in _SKIPPED_PLACEHOLDERS:
                continue
            (titles if placeholder in {"title", "ctrTitle"} else body).extend(_paragraphs(child))
        elif kind == "tbl":
            for row in child:
                if _local(row.tag) == "tr":
                    cells = [" ".join(_paragraphs(cell)) for cell in row if _local(cell.tag) == "tc"]
                    if any(cells):
                        body.append(" | ".join(cells))
        else:  # groups, graphic frames, mc:AlternateContent, ...
            _collect(child, titles, body)


def _shapes(element: ET.Element) -> list[ET.Element]:
    """Outermost shapes only, visiting each element once."""
    found, pending = [], [element]
    while pending:
        node = pending.pop()
        if _local(node.tag) == "sp":
            found.append(node)
        else:
            pending.extend(reversed(node))
    return found


def _notes(package: _Package, slide_part: str) -> str:
    for kind, target in package.relationships(slide_part).values():
        if kind == "notesSlide" and package.has(target):
            lines = []
            for shape in _shapes(package.xml(target)):
                if _placeholder(shape) == "body":
                    lines.extend(_paragraphs(shape))
            return " ".join(lines)
    return ""


def _extract(payload: bytes) -> str:
    package = _Package(payload)
    relationships = package.relationships(_PRESENTATION)
    slide_ids = []
    for node in package.xml(_PRESENTATION).iter():
        if _local(node.tag) == "sldId":
            # The namespaced r:id, not the plain numeric id.
            slide_ids.extend(v for k, v in node.attrib.items() if k.startswith("{") and _local(k) == "id")
    if len(slide_ids) > MAX_SLIDES:
        raise PptxError("The presentation has too many slides to process safely.")

    sections = []
    for number, slide_id in enumerate(slide_ids, start=1):
        part = relationships.get(slide_id, ("", ""))[1]
        if not package.has(part):
            continue
        titles: list[str] = []
        body: list[str] = []
        _collect(package.xml(part), titles, body)
        notes = _notes(package, part)
        if not (titles or body or notes):
            continue
        heading = f"Slide {number}: {' '.join(titles)}" if titles else f"Slide {number}"
        sections.append("\n".join([heading, *body, *([f"Notes: {notes}"] if notes else [])]))
    return "\n\n".join(sections)


def extract_pptx_text(payload: bytes) -> str:
    """Slide text in presentation order, or "" if the deck has none. Raises PptxError."""
    try:
        return _extract(payload)
    except PptxError:
        raise
    except Exception:
        # Bad zip, malformed XML, unknown encoding, encryption, absurd nesting, ...
        raise PptxError("The presentation could not be read.") from None
