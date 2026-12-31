"""Splitting files into passages with a location, and ranking them."""
import time
import pytest
from cortex_engine.core.documents import chunk_document, tokenize, rank


# ── chunk_document: PDF ──────────────────────────────────────────────

@pytest.mark.parametrize("filename,media_type", [
    ("doc.pdf", "application/pdf"),
    ("doc.pdf", "text/plain"),          # extension wins
    ("doc", "application/pdf"),         # media_type wins
])
def test_pdf_detected(filename, media_type):
    text = "[Page 1]\nHello world."
    chunks = chunk_document(filename, media_type, text)
    assert all(c.kind == "page" for c in chunks)


def test_pdf_offsets_and_marker_excluded():
    text = "[Page 1]\nFirst page text.\n\n[Page 2]\nSecond page text."
    chunks = chunk_document("f.pdf", "application/pdf", text)
    assert len(chunks) == 2
    assert chunks[0].number == 1
    assert chunks[1].number == 2
    assert "First page text." in text[chunks[0].start:chunks[0].end]
    assert "Second page text." in text[chunks[1].start:chunks[1].end]
    # marker line is NOT part of any passage
    assert "[Page" not in text[chunks[0].start:chunks[0].end]
    assert "[Page" not in text[chunks[1].start:chunks[1].end]


def test_pdf_never_crosses_pages():
    text = "[Page 1]\n" + "A" * 500 + "\n\n[Page 2]\n" + "B" * 500
    chunks = chunk_document("f.pdf", "application/pdf", text)
    for c in chunks:
        passage = text[c.start:c.end]
        assert "[Page" not in passage
        assert set(passage) == {"A" if c.number == 1 else "B"}


def test_pdf_out_of_sequence_marker_ignored():
    text = "[Page 1]\nGood.\n\n[Page 3]\nBad seq.\n\n[Page 2]\nGood again."
    chunks = chunk_document("f.pdf", "application/pdf", text)
    # "[Page 3]" is out of sequence (expected 2), ignored → plain text
    assert [c.number for c in chunks] == [1, 2]
    assert "Bad seq." in text[chunks[0].start:chunks[0].end]


def test_pdf_no_marker_plain_text():
    text = "Just some text without markers."
    chunks = chunk_document("f.pdf", "application/pdf", text)
    assert len(chunks) >= 1
    assert chunks[0].kind == "part"


# ── chunk_document: PPTX ────────────────────────────────────────────

def test_pptx_slide_heading_included():
    text = "Slide 1: Intro\nWelcome everyone."
    chunks = chunk_document("f.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", text)
    assert chunks[0].kind == "slide"
    assert chunks[0].number == 1
    passage = text[chunks[0].start:chunks[0].end]
    assert "Slide 1" in passage  # heading IS part of passage


def test_pptx_empty_slides_skipped():
    text = "Slide 1\nContent one.\n\nSlide 3\nContent three."
    chunks = chunk_document("f.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", text)
    assert [c.number for c in chunks] == [1, 3]


def test_pptx_never_crosses_slides():
    text = "Slide 1\n" + "X" * 400 + "\n\nSlide 2\n" + "Y" * 400
    chunks = chunk_document("f.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", text)
    for c in chunks:
        passage = text[c.start:c.end]
        assert "Slide" not in passage or passage.count("Slide") == 1


# ── chunk_document: plain text / markdown ───────────────────────────

def test_plain_text_kind_part():
    text = "Some plain content here."
    chunks = chunk_document("f.txt", "text/plain", text)
    assert all(c.kind == "part" for c in chunks)
    assert chunks[0].number == 1


def test_markdown_heading_splits_at_300():
    para = "word " * 100  # ~500 chars
    text = para + "\n# New Section\n" + para
    chunks = chunk_document("f.md", "text/markdown", text)
    assert len(chunks) >= 2
    # second chunk starts at the heading
    assert text[chunks[1].start:chunks[1].end].lstrip().startswith("#")


def test_markdown_heading_no_split_under_300():
    text = "# Title\nShort body."
    chunks = chunk_document("f.md", "text/markdown", text)
    # current chunk has <300 chars, heading should NOT force a split
    assert len(chunks) == 1


def test_no_text_lost():
    text = "\n\n".join(f"Paragraph {n}. " + "Some words here! " * (n % 40) for n in range(300))
    chunks = chunk_document("f.txt", "text/plain", text)
    assert all(0 < c.end - c.start <= 900 for c in chunks)
    assert "".join("".join(text[c.start:c.end].split()) for c in chunks) == "".join(text.split())


def test_ordinals_sequential():
    text = "A" * 2000
    chunks = chunk_document("f.txt", "text/plain", text)
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))


# ── chunk_document: performance ─────────────────────────────────────

def test_million_chars_under_3s():
    text = "a" * 1_000_000  # no spaces → hard cut path
    t0 = time.time()
    chunks = chunk_document("big.txt", "text/plain", text)
    elapsed = time.time() - t0
    assert elapsed < 3.0
    assert len(chunks) > 1


def test_million_chars_with_spaces_under_3s():
    text = ("word " * 200_000)  # 1M chars with spaces
    t0 = time.time()
    chunks = chunk_document("big.txt", "text/plain", text)
    elapsed = time.time() - t0
    assert elapsed < 3.0


# ── chunk_document: unicode / CJK ───────────────────────────────────

def test_unicode_cjk_chunked():
    text = "中文文本内容测试。" * 100
    chunks = chunk_document("cjk.txt", "text/plain", text)
    assert len(chunks) >= 1
    reconstructed = "".join(text[c.start:c.end] for c in chunks)
    assert "中文" in reconstructed


# ── tokenize ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,expected_in", [
    ("Running", "run"),
    ("walked", "walk"),
    ("cats", "cat"),
    ("4821", "4821"),
    ("3.5", "3.5"),
    ("FACT-12", "12"),
    ("1,234,567", "1234567"),
    ("r\u00e9sum\u00e9", "resum"),
    ("\ufb01nal", "final"),
])
def test_tokenize_stemming_and_identifiers(text, expected_in):
    tokens = tokenize(text)
    assert expected_in in tokens


def test_tokenize_stopwords_removed():
    tokens = tokenize("the cat is in the house")
    assert "the" not in tokens
    assert "is" not in tokens
    assert "in" not in tokens


def test_tokenize_cjk_each_char_own_token():
    tokens = tokenize("中文测试")
    assert "中" in tokens
    assert "文" in tokens
    assert "测" in tokens
    assert "试" in tokens


def test_tokenize_lowercase():
    tokens = tokenize("Hello WORLD")
    assert "hello" in tokens
    assert "world" in tokens


# ── rank (BM25) ──────────────────────────────────────────────────────

def test_rank_zero_when_no_match():
    scores = rank({"xyz": 1.0}, ["abc def", "ghi jkl"])
    assert scores == [0.0, 0.0]


def test_rank_finds_late_chunk_among_500():
    # 499 chunks with common words, 1 late chunk with unique term
    chunks_terms = ["common words here"] * 499 + ["unique needle term"]
    scores = rank({"needle": 1.0}, chunks_terms)
    assert scores[499] > 0.0
    assert scores[498] == 0.0


def test_rank_returns_correct_length():
    scores = rank({"a": 1.0}, ["a b c", "d e f", "a f"])
    assert len(scores) == 3


def test_rank_higher_score_for_more_relevant():
    scores = rank({"python": 1.0}, ["python python python", "other text"])
    assert scores[0] > scores[1]


@pytest.mark.parametrize("a, b", [
    ("costs", "cost"), ("planning", "planned"), ("companies", "company"), ("houses", "house"), ("pricing", "price"),
    ("FACT-12", "fact 12"),
])
def test_forms_of_a_word_match(a, b):
    assert tokenize(a) == tokenize(b)


def test_marker_glued_to_text_is_not_a_page():
    text = "[Page 1]\nSee\n[Page 2]\nfor more."
    assert [c.number for c in chunk_document("f.pdf", "application/pdf", text)] == [1]


def test_heading_makes_later_passages_of_its_section_findable():
    text = "# Refund policy\n" + "Plain sentence here. " * 100
    chunks = chunk_document("f.md", "text/markdown", text)
    assert len(chunks) > 1 and all("refund" in c.terms.split() for c in chunks)
