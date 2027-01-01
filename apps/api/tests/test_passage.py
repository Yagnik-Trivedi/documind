"""The passage a citation points at, found again in the PDF by the page's own code.

Runs app/page/passage.js and PDF.js in Node, so it is skipped where Node is missing or too old for PDF.js.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pymupdf
import pytest

from app.rag.chunk import chunk_blocks
from app.rag.citations import resolve
from app.rag.parse import parse_file

HERE = Path(__file__).parent
SAMPLES = sorted((HERE.parent / "samples").glob("*.pdf"))
NODE = shutil.which("node")


def _node_major() -> int:
    if not NODE:
        return 0
    return int(
        subprocess.run([NODE, "-p", "process.versions.node"], capture_output=True, text=True).stdout.split(
            "."
        )[0]
    )


pytestmark = pytest.mark.skipif(_node_major() < 22, reason="needs Node 22 or newer")


def _snippets(path: Path) -> list[dict]:
    """A citation for every chunk, made the way the API makes them."""
    chunks = chunk_blocks(parse_file(path)[0])
    context = [
        {
            "id": n,
            "document_id": "d",
            "title": "t",
            "section_path": c.section_path,
            "page_start": c.page_start,
            "content": c.content,
        }
        for n, c in enumerate(chunks)
    ]
    return resolve("".join(f"[{n}]" for n in range(1, len(context) + 1)), context)[0]


def _marked(path: Path, page: int, passage: str) -> str:
    asked = json.dumps({"file": str(path), "page": page, "passage": passage})
    done = subprocess.run(
        [NODE, HERE / "passage.mjs"],
        input=asked,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return "".join(json.loads(done.stdout))


def _same(text: str) -> str:
    return re.sub(r"[\s-]", "", text)


def _pdf(path: Path, *pages: list[str]) -> Path:
    with pymupdf.open() as doc:
        for blocks in pages:
            page = doc.new_page()
            for n, text in enumerate(blocks):
                page.insert_text((72, 72 + n * 90), text, fontsize=10)
        doc.save(path)
    return path


@pytest.mark.parametrize("path", SAMPLES, ids=lambda p: p.stem)
def test_every_passage_of_the_samples_is_found(path):
    for c in _snippets(path):
        found = _same(_marked(path, c["page"], c["snippet"]))
        assert found and _same(c["snippet"]).startswith(found), c


def test_joined_lines_and_hyphens(tmp_path):
    path = _pdf(
        tmp_path / "a.pdf",
        ["Before this.", "The well-known scholar-\nship is paid to every stu-\ndent in July.", "After this."],
    )
    passage = "The well-known scholarship is paid to every student in July."
    assert passage in _snippets(path)[0]["snippet"]
    assert _same(_marked(path, 1, passage)) == _same(passage)


def test_only_the_passage_is_marked_inside_a_line(tmp_path):
    path = _pdf(tmp_path / "a.pdf", ["Apply early. The last day is 31 October. Bring your card."])
    assert _marked(path, 1, "The last day is 31 October.") == "The last day is 31 October."


def test_part_on_the_next_page(tmp_path):
    first, second = (
        "This first part of the rule is at the end of the page.",
        "This second part of it is on the next page.",
    )
    path = _pdf(tmp_path / "a.pdf", [first], [second])
    (c,) = _snippets(path)
    assert c["page"] == 1 and second in c["snippet"]
    assert _marked(path, 1, c["snippet"]) == first


@pytest.mark.parametrize(
    "passage",
    [
        "These words are nowhere on this page.",
        "The fee is 100 rupees.",  # twice on the page: which one is meant?
        "Nothing like this is here at all.\n\nBring",  # too short to be sure
        "",
    ],
)
def test_no_mark_when_unsure(tmp_path, passage):
    path = _pdf(tmp_path / "a.pdf", ["The fee is 100 rupees.", "Bring your card.", "The fee is 100 rupees."])
    assert _marked(path, 1, passage) == ""
