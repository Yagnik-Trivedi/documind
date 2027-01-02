"""Turn files into a flat list of blocks (headings + paragraphs) that remember their page number.

Page numbers are what make citations clickable, so every block keeps one.
"""

import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pymupdf  # PyMuPDF
from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph

BOLD_FLAG = 16  # PyMuPDF span flag for bold text


@dataclass
class Block:
    text: str
    page: int | None  # 1-based; None when the format has no fixed pages (Word)
    kind: str = "para"  # "heading" | "para"
    level: int = 0  # heading level (1 = biggest)


SUPPORTED = {
    ".pdf": "application/pdf",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

# A .docx is a zip. Check these before python-docx opens it, so a small file
# cannot unpack into something huge (zip bomb) inside the parser.
MAX_DOCX_ENTRIES = 1000
MAX_DOCX_UNPACKED_BYTES = 50 * 1024 * 1024


def parse_file(path: str | Path) -> tuple[list[Block], int | None]:
    path = Path(path)
    ext = path.suffix.lower()
    if ext == ".pdf":
        return parse_pdf(path)
    if ext == ".docx":
        return parse_docx(path), None  # Word has no fixed pages; citations name the section
    if ext in (".md", ".txt"):
        return parse_markdown(path.read_text(encoding="utf-8", errors="replace")), 1
    raise ValueError(f"unsupported file type: {ext}")


def _clean(text: str) -> str:
    text = text.replace("­", "")  # soft hyphens
    text = re.sub(r"([a-z])-\s+([a-z])", r"\1\2", text)  # re-join words hyphenated across lines
    return re.sub(r"\s+", " ", text).strip()


def _body_size(size_chars: dict[float, int]) -> float:
    """Body text size = the font size most characters are set in (character-weighted median)."""
    if not size_chars:
        return 10.0
    total, acc = sum(size_chars.values()), 0
    for size in sorted(size_chars):
        acc += size_chars[size]
        if acc * 2 >= total:
            return size
    return 10.0


def parse_pdf(path: Path) -> tuple[list[Block], int]:
    doc = pymupdf.open(path)
    raw: list[tuple[str, int, float, bool]] = []
    size_chars: dict[float, int] = {}  # font size -> number of characters set in it
    for page_no, page in enumerate(doc, start=1):
        for b in page.get_text("dict")["blocks"]:
            if b.get("type") != 0:  # 0 = text block; skip images
                continue
            lines, sizes, all_bold = [], [], True
            for line in b["lines"]:
                t = "".join(s["text"] for s in line["spans"]).strip()
                if t:
                    lines.append(t)
                for s in line["spans"]:
                    if s["text"].strip():
                        sizes.append(s["size"])
                        size_chars[round(s["size"], 1)] = size_chars.get(round(s["size"], 1), 0) + len(
                            s["text"]
                        )
                        all_bold = all_bold and bool(s["flags"] & BOLD_FLAG)
            text = _clean(" ".join(lines))
            if not text:
                continue
            raw.append((text, page_no, max(sizes), all_bold))
    page_count = doc.page_count
    doc.close()

    body = _body_size(size_chars)
    blocks: list[Block] = []
    for text, page_no, size, bold in raw:
        looks_short = len(text) <= 120 and not text.endswith((".", ":", ";", ","))
        bigger = size >= body * 1.15
        if looks_short and (bigger or (bold and size >= body * 0.98)):
            level = 1 if size >= body * 1.5 else 2 if bigger else 3
            blocks.append(Block(text, page_no, "heading", level))
        else:
            blocks.append(Block(text, page_no))
    return blocks, page_count


def _check_docx_archive(path: Path) -> None:
    """Reject broken or zip-bomb .docx files before python-docx opens them."""
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_DOCX_ENTRIES:
                raise ValueError(
                    f"Word file has too many parts ({len(entries)}); the limit is {MAX_DOCX_ENTRIES}."
                )
            unpacked = sum(entry.file_size for entry in entries)
            if unpacked > MAX_DOCX_UNPACKED_BYTES:
                raise ValueError(
                    "Word file unpacks to "
                    f"{unpacked // (1024 * 1024)} MB; the limit is "
                    f"{MAX_DOCX_UNPACKED_BYTES // (1024 * 1024)} MB."
                )
            if "word/document.xml" not in archive.namelist():
                raise ValueError("File does not look like a Word (.docx) document.")
    except zipfile.BadZipFile:
        raise ValueError("File does not look like a Word (.docx) document.") from None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _element_text(element) -> str:
    """Run text in order, incl. tracked insertions/content controls; skip deletions/field codes."""
    parts = []
    for node in element.iter():
        name = _local(node.tag)
        if name in ("del", "moveFrom"):
            # iter() still descends; mark subtree by checking ancestors below via delText skip
            continue
        if name == "t" and not any(_local(a.tag) in ("del", "moveFrom") for a in node.iterancestors()):
            parts.append(node.text or "")
        elif name in ("tab", "br", "cr"):
            parts.append(" ")
    return _clean("".join(parts))


def _cell_text(cell) -> str:
    parts = []
    def walk(element):
        for child in element:
            name = _local(child.tag)
            if name == "p":
                text = _element_text(child)
                if text:
                    parts.append(text)
            elif name == "tbl":
                for row in Table(child, cell).rows:
                    text = _row_text(row)
                    if text:
                        parts.append(text)
            elif name == "sdt":
                for sub in child:
                    if _local(sub.tag) == "sdtContent":
                        walk(sub)
    walk(cell._tc)
    return " ".join(parts)


def _row_text(row) -> str:
    cells, seen = [], set()
    for cell in row.cells:
        if id(cell._tc) in seen:  # merged cells repeat
            continue
        seen.add(id(cell._tc))
        cells.append(_cell_text(cell))
    return " | ".join(cells).strip(" |")


def parse_docx(path: Path) -> list[Block]:
    """Headings, paragraphs and tables in document order. No page numbers: Word has none."""
    _check_docx_archive(path)
    try:
        document = Document(path)
    except Exception:
        raise ValueError("Could not read this Word file; it may be broken.") from None
    blocks: list[Block] = []

    def add_paragraph(item: Paragraph) -> None:
        text = _element_text(item._p)
        if not text:
            return
        style = item.style.name if item.style is not None else ""
        heading = re.fullmatch(r"Heading ([1-9])", style)
        if heading:
            blocks.append(Block(text, None, "heading", int(heading.group(1))))
        elif style == "Title":
            blocks.append(Block(text, None, "heading", 1))
        else:
            blocks.append(Block(text, None))

    def add_table(item: Table) -> None:
        for row in item.rows:
            text = _row_text(row)
            if text:
                blocks.append(Block(text, None))

    def walk(element) -> None:
        for child in element:
            name = _local(child.tag)
            if name == "p":
                add_paragraph(Paragraph(child, document))
            elif name == "tbl":
                add_table(Table(child, document))
            elif name == "sdt":  # content control wrapping paragraphs/tables
                for sub in child:
                    if _local(sub.tag) == "sdtContent":
                        walk(sub)

    walk(document.element.body)
    return blocks


def unread_pages(path: str | Path) -> list[int]:
    """Pages with a picture but no text, such as scans. Empty pages don't count."""
    if Path(path).suffix.lower() != ".pdf":
        return []
    with pymupdf.open(path) as doc:
        return [n for n, page in enumerate(doc, start=1) if page.get_images() and not page.get_text().strip()]


def parse_markdown(text: str) -> list[Block]:
    blocks: list[Block] = []
    para: list[str] = []

    def flush() -> None:
        if para:
            blocks.append(Block(_clean(" ".join(para)), 1))
            para.clear()

    for line in text.splitlines():
        m = re.match(r"^(#{1,6})\s+(.*)", line)
        if m:
            flush()
            blocks.append(Block(m.group(2).strip(), 1, "heading", len(m.group(1))))
        elif not line.strip():
            flush()
        else:
            para.append(line.strip())
    flush()
    return blocks
