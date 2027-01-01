"""End-to-end API test against a real Postgres + pgvector, with fake embeddings and a fake LLM.

Runs only when TEST_DATABASE_URL is set, e.g.
  TEST_DATABASE_URL=postgresql://documind:documind@localhost:5432/documind_test uv run pytest
WARNING: the test database's public schema is wiped.
"""

import json
import os

import psycopg
import pymupdf
import pytest

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")


def _make_pdf() -> bytes:
    doc = pymupdf.open()
    p1 = doc.new_page()
    p1.insert_text((72, 72), "Scholarship Scheme Guidelines", fontsize=20)
    p1.insert_text((72, 110), "Eligibility", fontsize=15)
    p1.insert_text(
        (72, 140), "Students whose family income is below Rs 2.5 lakh per year are eligible.", fontsize=10
    )
    p2 = doc.new_page()
    p2.insert_text((72, 72), "How to apply", fontsize=15)
    p2.insert_text(
        (72, 100),
        "Apply online on the portal with reference code SCH-2026-114 before 31 October.",
        fontsize=10,
    )
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    os.environ.update(
        DATABASE_URL=TEST_DB,
        EMBED_PROVIDER="fake",
        LLM_PROVIDER="fake",
        EMBED_DIM="256",
        STORAGE_DIR=str(tmp_path_factory.mktemp("uploads")),
        TS_CONFIG="english",
    )
    from app.config import get_settings

    get_settings.cache_clear()
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


def test_rejects_non_pdf_bytes(client):
    r = client.post("/documents", files={"file": ("fake.pdf", b"not a pdf", "application/pdf")})
    assert r.status_code == 415


def test_upload_ingest_and_dedupe(client):
    pdf = _make_pdf()
    r = client.post(
        "/documents",
        files={"file": ("guidelines.pdf", pdf, "application/pdf")},
        data={"title": "Scholarship Guidelines 2026"},
    )
    assert r.status_code == 201, r.text
    doc_id = r.json()["id"]
    doc = client.get(f"/documents/{doc_id}").json()  # TestClient runs background tasks before returning
    assert doc["status"] == "ready", doc
    assert doc["page_count"] == 2 and doc["chunk_count"] >= 2

    again = client.post("/documents", files={"file": ("copy.pdf", pdf, "application/pdf")})
    assert again.json()["duplicate"] is True


def test_chat_sync_cites_the_right_page(client):
    r = client.post("/chat/sync", json={"message": "how do I apply online and what is the reference code?"})
    body = r.json()
    assert r.status_code == 200, body
    assert body["citations"], body
    assert body["citations"][0]["page"] == 2
    assert "<think>" not in body["answer"] and "SCH-2026-114" in body["answer"]
    assert body["phantom_citations"] == []


def test_lexical_mode_finds_exact_code(client):
    r = client.post("/chat/sync", json={"message": "SCH-2026-114", "mode": "lexical"}).json()
    assert r["citations"] and r["citations"][0]["page"] == 2


def test_chat_stream_sse_and_followup(client):
    with client.stream("POST", "/chat", json={"message": "who is eligible for the scholarship income"}) as r:
        raw = "".join(r.iter_text())
    events = [blk for blk in raw.split("\n\n") if blk.strip()]
    names = [e.split("\n")[0].removeprefix("event: ") for e in events]
    assert names[0] == "meta" and names[-2:] == ["citations", "done"] and "token" in names
    done = json.loads(events[-1].split("data: ", 1)[1])

    follow = client.post(
        "/chat/sync", json={"message": "and how do I apply?", "conversation_id": done["conversation_id"]}
    ).json()
    assert follow["rewritten_query"] is not None
    conv = client.get(f"/conversations/{done['conversation_id']}").json()
    assert [m["role"] for m in conv["messages"]] == ["user", "assistant"] * 2
    sources = conv["messages"][3]["citations"]
    assert sources[0]["marker"] == 1 and sources[0]["page"] == follow["citations"][0]["page"]
    assert conv["messages"][0]["citations"] == []
    assert client.get("/conversations").json()[0]["id"] == done["conversation_id"]


def test_feedback(client):
    r = client.post("/chat/sync", json={"message": "eligibility income limit"}).json()
    assert client.post(f"/messages/{r['message_id']}/feedback", json={"value": 1}).status_code == 204


def test_scanned_pages_are_named(client):
    doc = pymupdf.open("pdf", _make_pdf())
    picture = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 20, 20), False)
    picture.clear_with(200)
    doc.new_page().insert_image(pymupdf.Rect(0, 0, 200, 200), pixmap=picture)
    doc.new_page()  # empty: nothing to read, so nothing is missing
    up = client.post("/documents", files={"file": ("part-scan.pdf", doc.tobytes(), "application/pdf")}).json()
    try:
        got = client.get(f"/documents/{up['id']}").json()
        assert got["status"] == "ready" and got["page_count"] == 4
        assert got["unread_pages"] == [3]
    finally:
        client.delete(f"/documents/{up['id']}")


def test_file_of_a_document(client):
    pdf = _make_pdf()
    doc = client.post("/documents", files={"file": ("again.pdf", pdf, "application/pdf")}).json()
    r = client.get(f"/documents/{doc['id']}/file")
    assert r.status_code == 200 and r.content.startswith(b"%PDF-")
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].startswith("inline")
    assert client.get("/documents/not-there/file").status_code == 404

    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        conn.execute("UPDATE documents SET workspace_id = 'someone-else' WHERE id = %s", (doc["id"],))
        try:
            assert client.get(f"/documents/{doc['id']}/file").status_code == 404
        finally:
            conn.execute("UPDATE documents SET workspace_id = 'public' WHERE id = %s", (doc["id"],))


def test_the_fast_model_answers_when_the_chat_model_hangs_or_fails(client, monkeypatch):
    import asyncio

    from app.config import get_settings
    from app.main import app
    from app.rag.llm import FakeLLM

    class Busy(FakeLLM):
        async def stream(self, messages, model, usage):
            if model == get_settings().chat_model:
                if self.fails:
                    raise RuntimeError("503")
                await asyncio.sleep(60)
            async for piece in super().stream(messages, model, usage):
                yield piece

    monkeypatch.setattr(get_settings(), "llm_patience_s", 0.1)
    for fails in (False, True):
        busy = Busy()
        busy.fails = fails
        monkeypatch.setattr(app.state, "llm", busy)
        done = client.post("/chat/sync", json={"message": "who is eligible"}).json()
        assert done["model"] == get_settings().fast_model and done["citations"]


def test_public_demo(client, monkeypatch):
    from app.config import get_settings

    doc = client.post("/documents", files={"file": ("demo.pdf", _make_pdf(), "application/pdf")}).json()
    before = client.post("/chat/sync", json={"message": "who is eligible"}).json()
    asked = sum(
        m["role"] == "user"
        for c in client.get("/conversations").json()
        for m in client.get(f"/conversations/{c['id']}").json()["messages"]
    )
    monkeypatch.setattr(get_settings(), "demo_questions_per_day", asked + 1)

    assert client.get("/health").json()["demo"] is True
    assert client.post("/documents", files={"file": ("x.txt", b"hello", "text/plain")}).status_code == 403
    assert client.delete(f"/documents/{doc['id']}").status_code == 403
    assert client.get("/conversations").json() == []
    assert client.get(f"/conversations/{before['conversation_id']}").status_code == 200  # by its own address
    assert client.post("/chat/sync", json={"message": "last one today"}).status_code == 200
    assert client.post("/chat/sync", json={"message": "one too many"}).status_code == 429
    assert client.post("/chat", json={"message": "one too many"}).status_code == 429


def test_samples_folder_is_read_once_and_its_files_come_back(client, tmp_path):
    from app.config import get_settings
    from app.ingest import ingest_folder
    from app.main import SAMPLES, app

    def run():
        client.portal.call(ingest_folder, app.state.pool, get_settings(), app.state.embedder, SAMPLES)
        return {d["filename"]: d for d in client.get("/documents").json() if d["title"].startswith("Sample")}

    docs = run()
    assert len(docs) == len(list(SAMPLES.glob("*.pdf"))) > 0
    assert all(d["status"] == "ready" for d in docs.values())
    with psycopg.connect(TEST_DB, autocommit=True) as conn:  # as after a restart on a host without a disk
        for (path,) in conn.execute(
            "SELECT storage_path FROM documents WHERE title LIKE 'Sample%'"
        ).fetchall():
            os.unlink(path)
    assert {k: d["id"] for k, d in run().items()} == {k: d["id"] for k, d in docs.items()}
    assert all(client.get(f"/documents/{d['id']}/file").status_code == 200 for d in docs.values())
    for d in docs.values():
        client.delete(f"/documents/{d['id']}")


def test_page_is_served(client):
    assert "DocuMind" in client.get("/").text
    assert client.get("/app.js").status_code == 200
    for path in ("viewer.js", "passage.js", "pdfjs/pdf.min.mjs", "pdfjs/pdf.worker.min.mjs"):
        r = client.get(f"/{path}")
        # Browsers refuse a module that is served as another type
        assert r.status_code == 200 and "javascript" in r.headers["content-type"], path
    assert "Apache License" in client.get("/pdfjs/LICENSE").text
