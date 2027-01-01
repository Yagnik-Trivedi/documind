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


def _wait_doc(client, doc_id: str, timeout: float = 5.0) -> dict:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        doc = client.get(f"/documents/{doc_id}").json()
        if doc["status"] in ("ready", "failed"):
            return doc
        time.sleep(0.02)
    return client.get(f"/documents/{doc_id}").json()


def test_upload_ingest_and_dedupe(client):
    pdf = _make_pdf()
    r = client.post(
        "/documents",
        files={"file": ("guidelines.pdf", pdf, "application/pdf")},
        data={"title": "Scholarship Guidelines 2026"},
    )
    assert r.status_code == 201, r.text
    doc_id = r.json()["id"]
    doc = _wait_doc(client, doc_id)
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
        got = _wait_doc(client, up["id"])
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
    doc = _wait_doc(client, up["id"])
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
    import contextlib
    from uuid import uuid4

    from app.config import get_settings
    from app.ingest import (
        LeaseLostError,
        PermanentIngestError,
        claim_job,
        enqueue_document,
        fail_exhausted_jobs,
        ingest_document,
        process_document,
        run_job,
        worker_loop,
    )
    from app.main import app
    from app.rag.embed import FakeEmbedder

    settings = get_settings()
    monkeypatch.setattr(settings, "ingest_retry_base_s", 0.01)
    monkeypatch.setattr(settings, "ingest_poll_s", 0.02)

    async def stop_app_worker():
        app.state.ingest_worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await app.state.ingest_worker

    async def start_app_worker():
        app.state.ingest_worker = asyncio.create_task(
            worker_loop(
                app.state.pool,
                settings,
                app.state.embedder,
                f"api-{uuid4().hex[:8]}",
                app.state.ingest_wake,
            )
        )

    client.portal.call(stop_app_worker)
    created_ids = []
    try:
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
        created_ids.append(doc1_id)

        async def test_claims_and_enqueue_guard():
            await enqueue_document(app.state.pool, doc1_id, max_attempts=3)
            c1, c2 = await asyncio.gather(
                claim_job(app.state.pool, "worker-a", 60, doc_id=doc1_id),
                claim_job(app.state.pool, "worker-b", 60, doc_id=doc1_id),
            )
            assert (c1 is None) != (c2 is None)
            claimed_by = (c1 or c2)["locked_by"]

            # Review point 1a: enqueue_document leaves a running job alone.
            await enqueue_document(app.state.pool, doc1_id, max_attempts=3)
            async with app.state.pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT status, attempt, locked_by FROM ingestion_jobs WHERE document_id = %s",
                        (doc1_id,),
                    )
                ).fetchone()
            assert row["status"] == "running" and row["attempt"] == 1 and row["locked_by"] == claimed_by

            # Simulate crash: backdate lease_expires_at so a restarted worker reclaims it.
            async with app.state.pool.connection() as conn:
                await conn.execute(
                    "UPDATE ingestion_jobs SET lease_expires_at = now() - interval '5 seconds' WHERE document_id = %s",
                    (doc1_id,),
                )
            reclaimed = await claim_job(app.state.pool, "worker-restarted", 60, doc_id=doc1_id)
            assert reclaimed is not None and reclaimed["attempt"] == 2

            # Review point 1b: stale worker that lost its lease cannot save chunks or mark ready.
            with pytest.raises(LeaseLostError):
                await ingest_document(
                    app.state.pool, settings, app.state.embedder, doc1_id, worker_id=claimed_by
                )
            async with app.state.pool.connection() as conn:
                chunk_cnt = (
                    await (
                        await conn.execute(
                            "SELECT count(*) AS c FROM chunks WHERE document_id = %s", (doc1_id,)
                        )
                    ).fetchone()
                )["c"]
                doc_status = (
                    await (
                        await conn.execute("SELECT status FROM documents WHERE id = %s", (doc1_id,))
                    ).fetchone()
                )["status"]
            assert chunk_cnt == 0 and doc_status != "ready"

            await run_job(app.state.pool, settings, app.state.embedder, reclaimed)

        client.portal.call(test_claims_and_enqueue_guard)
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
        created_ids.append(doc2_id)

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
        created_ids.append(doc3_id)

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

        # 4. Review point 3: crashed job at max_attempts is not reclaimed and is marked failed.
        f4 = tmp_path / "exhausted.txt"
        f4.write_text("# Exhausted\n\nCrashed every time.\n", encoding="utf-8")
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            doc4 = conn.execute(
                "INSERT INTO documents (workspace_id, title, filename, mime_type, sha256, storage_path, status) "
                "VALUES ('public', 'Exhausted Doc', 'exhausted.txt', 'text/plain', 'sha-exhausted-4', %s, 'parsing') "
                "RETURNING id",
                (str(f4),),
            ).fetchone()[0]
        doc4_id = str(doc4)
        created_ids.append(doc4_id)

        async def test_exhausted():
            await enqueue_document(app.state.pool, doc4_id, max_attempts=2)
            async with app.state.pool.connection() as conn:
                await conn.execute(
                    "UPDATE ingestion_jobs SET status = 'running', attempt = 2, "
                    "lease_expires_at = now() - interval '5 seconds' WHERE document_id = %s",
                    (doc4_id,),
                )
            assert await claim_job(app.state.pool, "w5", 60, doc_id=doc4_id) is None
            assert await fail_exhausted_jobs(app.state.pool) == 1

        client.portal.call(test_exhausted)
        got4 = client.get(f"/documents/{doc4_id}").json()
        assert got4["status"] == "failed" and got4["attempt"] == 2

        # 5. Review point 2: worker_loop logs claim_job errors and carries on.
        f5 = tmp_path / "loop.txt"
        f5.write_text("# Loop\n\nWorker survives transient DB error.\n", encoding="utf-8")
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            doc5 = conn.execute(
                "INSERT INTO documents (workspace_id, title, filename, mime_type, sha256, storage_path, status) "
                "VALUES ('public', 'Loop Doc', 'loop.txt', 'text/plain', 'sha-loop-5', %s, 'queued') "
                "RETURNING id",
                (str(f5),),
            ).fetchone()[0]
        doc5_id = str(doc5)
        created_ids.append(doc5_id)

        import app.ingest as ingest_mod

        real_claim = ingest_mod.claim_job
        calls = 0

        async def flaky_claim(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient db error")
            return await real_claim(*args, **kwargs)

        monkeypatch.setattr(ingest_mod, "claim_job", flaky_claim)

        async def test_loop_recovers():
            await enqueue_document(app.state.pool, doc5_id, max_attempts=3)
            wake = asyncio.Event()
            task = asyncio.create_task(
                worker_loop(app.state.pool, settings, app.state.embedder, "w-loop", wake)
            )
            try:
                for _ in range(50):
                    row = await (
                        await (await app.state.pool.connection().__aenter__()).execute(
                            "SELECT status FROM documents WHERE id = %s", (doc5_id,)
                        )
                    ).fetchone()
                    if row["status"] == "ready":
                        break
                    await asyncio.sleep(0.02)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        client.portal.call(test_loop_recovers)
        assert client.get(f"/documents/{doc5_id}").json()["status"] == "ready"
    finally:
        client.portal.call(start_app_worker)
        for did in created_ids:
            client.delete(f"/documents/{did}")

    # 6. Review point 4: re-uploading a failed document starts it again instead of returning duplicate=True.
    reup_pdf = _make_pdf()
    import hashlib

    reup_sha = hashlib.sha256(reup_pdf).hexdigest()
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        failed_id = conn.execute(
            "INSERT INTO documents (workspace_id, title, filename, mime_type, sha256, storage_path, status, error) "
            "VALUES ('public', 'Reupload Doc', 'reupload.pdf', 'application/pdf', %s, %s, 'failed', 'missing') "
            "RETURNING id",
            (reup_sha, str(tmp_path / "missing-reupload.pdf")),
        ).fetchone()[0]
    try:
        r = client.post("/documents", files={"file": ("reupload.pdf", reup_pdf, "application/pdf")})
        assert r.status_code == 201
        assert r.json()["duplicate"] is False
        assert r.json()["id"] == str(failed_id)
        got_reup = _wait_doc(client, str(failed_id))
        assert got_reup["status"] == "ready" and got_reup["chunk_count"] >= 2
    finally:
        client.delete(f"/documents/{failed_id}")
