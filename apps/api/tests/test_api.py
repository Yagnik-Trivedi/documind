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


def test_ingestion_progress_and_non_ready_excluded_from_search(client):
    from app.main import app

    pdf = _make_pdf()
    up = client.post("/documents", files={"file": ("progress.pdf", pdf, "application/pdf")}).json()
    doc = client.get(f"/documents/{up['id']}").json()
    assert doc["status"] == "ready"
    assert doc["stage"] == "ready"
    assert doc["progress_total"] >= 2
    assert doc["progress_done"] == doc["progress_total"]
    assert doc["attempt"] == 1

    # Simulate an in-flight document that has chunks saved before becoming ready.
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        fake_id = conn.execute(
            "INSERT INTO documents (workspace_id, title, filename, mime_type, sha256, storage_path, status) "
            "VALUES ('public', 'Inflight Doc', 'inflight.txt', 'text/plain', 'deadbeef', '/tmp/none.txt', 'embedding') "
            "RETURNING id"
        ).fetchone()[0]
        vec = app.state.embedder.embed(["ZEBRA-NONREADY-999"])[0].tolist()
        conn.execute(
            "INSERT INTO chunks (workspace_id, document_id, ordinal, section_path, page_start, page_end, content, token_count, embedding) "
            "VALUES ('public', %s, 0, '', 1, 1, 'ZEBRA-NONREADY-999 secret', 4, %s)",
            (fake_id, vec),
        )
    try:
        res = client.post("/chat/sync", json={"message": "ZEBRA-NONREADY-999", "mode": "lexical"}).json()
        assert all(c["document_id"] != str(fake_id) for c in res["citations"])
    finally:
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute("DELETE FROM documents WHERE id = %s", (fake_id,))


def test_restart_recovery_duplicate_claims_retries_and_missing_file(client, tmp_path, monkeypatch):
    import asyncio

    from app.config import get_settings
    from app.ingest import PermanentIngestError, claim_job, enqueue_document, process_document, run_job
    from app.main import app
    from app.rag.embed import FakeEmbedder

    settings = get_settings()
    monkeypatch.setattr(settings, "ingest_retry_base_s", 0.01)

    # 1. Duplicate worker claims are prevented; expired lease is recovered on restart.
    f1 = tmp_path / "recover.txt"
    f1.write_text("# Recovery\n\nDurable jobs survive a restart.\n", encoding="utf-8")
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        doc1 = conn.execute(
            "INSERT INTO documents (workspace_id, title, filename, mime_type, sha256, storage_path, status) "
            "VALUES ('public', 'Recover Doc', 'recover.txt', 'text/plain', 'sha-recover-1', %s, 'parsing') "
            "RETURNING id",
            (str(f1),),
        ).fetchone()[0]
    doc1_id = str(doc1)

    async def test_claims():
        await enqueue_document(app.state.pool, doc1_id, max_attempts=3)
        c1, c2 = await asyncio.gather(
            claim_job(app.state.pool, "worker-a", 60, doc_id=doc1_id),
            claim_job(app.state.pool, "worker-b", 60, doc_id=doc1_id),
        )
        assert (c1 is None) != (c2 is None)
        # Simulate crash: backdate lease_expires_at so a restarted worker reclaims it.
        async with app.state.pool.connection() as conn:
            await conn.execute(
                "UPDATE ingestion_jobs SET lease_expires_at = now() - interval '5 seconds' WHERE document_id = %s",
                (doc1_id,),
            )
        reclaimed = await claim_job(app.state.pool, "worker-restarted", 60, doc_id=doc1_id)
        assert reclaimed is not None and reclaimed["attempt"] == 2
        await run_job(app.state.pool, settings, app.state.embedder, reclaimed)

    client.portal.call(test_claims)
    got1 = client.get(f"/documents/{doc1_id}").json()
    assert got1["status"] == "ready" and got1["chunk_count"] >= 1

    # 2. Transient failure is retried and then succeeds.
    f2 = tmp_path / "retry.txt"
    f2.write_text("# Retry\n\nTransient embedder error.\n", encoding="utf-8")
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        doc2 = conn.execute(
            "INSERT INTO documents (workspace_id, title, filename, mime_type, sha256, storage_path, status) "
            "VALUES ('public', 'Retry Doc', 'retry.txt', 'text/plain', 'sha-retry-2', %s, 'queued') "
            "RETURNING id",
            (str(f2),),
        ).fetchone()[0]
    doc2_id = str(doc2)

    class FlakyEmbedder(FakeEmbedder):
        def __init__(self, s):
            super().__init__(s)
            self.calls = 0

        def embed(self, texts):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("temporary 503")
            return super().embed(texts)

    flaky = FlakyEmbedder(settings)

    async def test_retry():
        await enqueue_document(app.state.pool, doc2_id, max_attempts=3)
        with pytest.raises(RuntimeError):
            await process_document(app.state.pool, settings, flaky, doc2_id, worker_id="w1")
        await asyncio.sleep(0.05)
        await process_document(app.state.pool, settings, flaky, doc2_id, worker_id="w2")

    client.portal.call(test_retry)
    got2 = client.get(f"/documents/{doc2_id}").json()
    assert got2["status"] == "ready" and got2["attempt"] == 2

    # 3. Missing file fails permanently with a clear error and does not retry.
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        doc3 = conn.execute(
            "INSERT INTO documents (workspace_id, title, filename, mime_type, sha256, storage_path, status) "
            "VALUES ('public', 'Gone Doc', 'gone.pdf', 'application/pdf', 'sha-gone-3', %s, 'queued') "
            "RETURNING id",
            (str(tmp_path / "does-not-exist.pdf"),),
        ).fetchone()[0]
    doc3_id = str(doc3)

    async def test_missing():
        await enqueue_document(app.state.pool, doc3_id, max_attempts=3)
        with pytest.raises(PermanentIngestError):
            await process_document(app.state.pool, settings, app.state.embedder, doc3_id, worker_id="w3")
        assert await claim_job(app.state.pool, "w4", 60, doc_id=doc3_id) is None

    client.portal.call(test_missing)
    got3 = client.get(f"/documents/{doc3_id}").json()
    assert got3["status"] == "failed"
    assert "missing on disk" in got3["error"].lower()
    assert got3["attempt"] == 1

    for did in (doc1_id, doc2_id, doc3_id):
        client.delete(f"/documents/{did}")
