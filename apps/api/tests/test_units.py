"""Fast unit tests: no database, no network."""

import itertools

import pytest

from app.rag.chunk import chunk_blocks, est_tokens
from app.rag.citations import cited_markers, resolve
from app.rag.parse import Block, parse_markdown
from app.rag.streaming import ThinkStripper


def test_markdown_headings_and_paragraphs():
    blocks = parse_markdown("# Scheme\n\nIntro text.\n\n## Eligibility\nFarmers with land.\nMore.\n")
    assert [(b.kind, b.level) for b in blocks] == [("heading", 1), ("para", 0), ("heading", 2), ("para", 0)]
    assert blocks[3].text == "Farmers with land. More."


def test_chunks_carry_section_path_and_never_cross_sections():
    blocks = [
        Block("PM-KISAN", 1, "heading", 1),
        Block("Eligibility", 1, "heading", 2),
        Block("All landholding farmer families are eligible.", 1),
        Block("Benefits", 2, "heading", 2),
        Block("Rs 6000 per year in three instalments.", 2),
    ]
    chunks = chunk_blocks(blocks)
    assert [c.section_path for c in chunks] == ["PM-KISAN > Eligibility", "PM-KISAN > Benefits"]
    assert chunks[1].page_start == 2
    assert "landholding" not in chunks[1].content


def test_chunk_size_bounded_and_long_paragraph_split():
    para = " ".join(["word"] * 2000) + "."
    chunks = chunk_blocks([Block("Intro", 1, "heading", 1), Block(para, 3)], target=450, max_tokens=700)
    assert len(chunks) >= 3
    assert all(c.token_count <= 700 * 1.4 for c in chunks)
    assert all(c.page_start == 3 for c in chunks)


def test_no_duplicate_tail_chunk_from_overlap():
    blocks = [Block(f"Paragraph number {i}. " + "text " * 120, 1) for i in range(6)]
    chunks = chunk_blocks(blocks, target=300)
    contents = [c.content for c in chunks]
    assert len(contents) == len(set(contents))
    assert est_tokens(contents[-1]) > 10


def test_citation_markers():
    assert cited_markers("A [2]. B [1][3]. C [1, 4]. D [2].") == [2, 1, 3, 4]


def test_resolve_flags_phantom_citations():
    ctx = [
        {"id": "c1", "document_id": "d", "title": "T", "section_path": "", "page_start": 4, "content": "x"}
    ]
    cites, phantom = resolve("Claim [1]. Invented [7].", ctx)
    assert [c["page"] for c in cites] == [4]
    assert phantom == [7]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("<think>plan</think>Hello [1].", "Hello [1]."),
        ("No reasoning here.", "No reasoning here."),
        ("<think>a</think>\n\nOne. <think>b</think>Two.", "One. Two."),
        ("Use x < y and <b>bold</b>.", "Use x < y and <b>bold</b>."),
    ],
)
def test_think_stripper_every_split(text, expected):
    # Split the stream at every pair of positions: tags broken across chunks must still be removed.
    for i, j in itertools.combinations(range(len(text) + 1), 2):
        s = ThinkStripper()
        out = s.feed(text[:i]) + s.feed(text[i:j]) + s.feed(text[j:]) + s.flush()
        assert out == expected, (i, j, out)


def test_fit_dim_truncates_matryoshka_and_renormalises():
    import numpy as np

    from app.rag.embed import fit_dim

    v = np.arange(1, 3073, dtype=np.float32)
    (out,) = fit_dim([v], 768, "m", truncate=True)
    assert out.shape == (768,) and abs(float(np.linalg.norm(out)) - 1.0) < 1e-5
    with pytest.raises(ValueError):
        fit_dim([v], 768, "m", truncate=False)
    with pytest.raises(ValueError):
        fit_dim([v[:512]], 768, "m", truncate=True)  # never pad smaller vectors


def test_parse_pdf_ocr_only_on_scanned_pages_and_keeps_page_numbers(tmp_path, monkeypatch):
    import pymupdf

    from app.rag.parse import parse_pdf, unread_pages

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Digital page one.")
    pic = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 20, 20), False)
    pic.clear_with(200)
    doc.new_page().insert_image(pymupdf.Rect(0, 0, 200, 200), pixmap=pic)  # page 2: scan
    doc.new_page()  # page 3: empty
    pdf_path = tmp_path / "mixed.pdf"
    doc.save(pdf_path)
    doc.close()

    ocr_calls = []

    def fake_ocr(self, **kwargs):
        ocr_calls.append((self.number + 1, kwargs))
        return "ocr-tp"

    orig_get_text = pymupdf.Page.get_text

    def fake_get_text(self, option="text", *args, **kwargs):
        if kwargs.get("textpage") == "ocr-tp":
            return {
                "blocks": [
                    {
                        "type": 0,
                        "lines": [{"spans": [{"text": "Scanned page two.", "size": 12.0, "flags": 0}]}],
                    }
                ]
            }
        return orig_get_text(self, option, *args, **kwargs)

    monkeypatch.setattr("app.rag.parse._ocr_language", lambda: "eng+hin")
    monkeypatch.setattr(pymupdf.Page, "get_textpage_ocr", fake_ocr)
    monkeypatch.setattr(pymupdf.Page, "get_text", fake_get_text)

    blocks, page_count = parse_pdf(pdf_path)
    assert page_count == 3
    assert [c[0] for c in ocr_calls] == [2]
    assert ocr_calls[0][1]["language"] == "eng+hin"
    assert [(b.page, b.text) for b in blocks] == [(1, "Digital page one."), (2, "Scanned page two.")]
    assert unread_pages(pdf_path, {b.page for b in blocks}) == []


def test_parse_pdf_skips_ocr_gracefully_when_unavailable(tmp_path, monkeypatch):
    import pymupdf

    from app.rag.parse import _ocr_language, parse_pdf, unread_pages

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Digital page one.")
    pic = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 20, 20), False)
    pic.clear_with(200)
    doc.new_page().insert_image(pymupdf.Rect(0, 0, 200, 200), pixmap=pic)
    pdf_path = tmp_path / "scan.pdf"
    doc.save(pdf_path)
    doc.close()

    def missing_tessdata():
        raise RuntimeError("No tessdata specified and Tesseract is not installed")

    monkeypatch.setattr(pymupdf, "get_tessdata", missing_tessdata)
    assert _ocr_language() is None

    blocks, page_count = parse_pdf(pdf_path)
    assert page_count == 2
    assert [(b.page, b.text) for b in blocks] == [(1, "Digital page one.")]
    assert unread_pages(pdf_path, {b.page for b in blocks}) == [2]
