"""Document ingestion: parse -> chunk -> embed -> index.

Jobs are persisted in PostgreSQL (`ingestion_jobs`) so they survive server restarts,
can be claimed atomically by workers, and retry transient failures with backoff."""

import asyncio
import contextlib
import csv
import hashlib
import logging
import shutil
from pathlib import Path
from uuid import uuid4

from psycopg_pool import AsyncConnectionPool

from app.config import Settings
from app.rag.chunk import chunk_blocks, embedding_text
from app.rag.embed import Embedder
from app.rag.parse import SUPPORTED, parse_file, unread_pages

log = logging.getLogger("documind.ingest")


class PermanentIngestError(Exception):
    """Non-retryable ingestion failure (e.g., missing file or unreadable scan)."""


class LeaseLostError(Exception):
    """Raised when another worker reclaimed this job before we finished."""


async def _set_status(pool: AsyncConnectionPool, doc_id: str, status: str, **extra) -> None:
    cols = ", ".join(f"{k} = %({k})s" for k in extra)
    sql = f"UPDATE documents SET status = %(status)s{', ' + cols if cols else ''} WHERE id = %(id)s"
    async with pool.connection() as conn:
        await conn.execute(sql, {"status": status, "id": doc_id, **extra})


async def _set_job(pool: AsyncConnectionPool, doc_id: str, *, worker_id: str | None = None, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = %({k})s" for k in fields)
    where = "WHERE document_id = %(doc_id)s"
    params = {"doc_id": doc_id, **fields}
    if worker_id is not None:
        where += " AND status = 'running' AND locked_by = %(worker_id)s"
        params["worker_id"] = worker_id
    sql = f"UPDATE ingestion_jobs SET {cols}, updated_at = now() {where}"
    async with pool.connection() as conn:
        cur = await conn.execute(sql, params)
        if worker_id is not None and cur.rowcount == 0:
            raise LeaseLostError(f"lost lease on document {doc_id} for worker {worker_id}")


ENQUEUE_SQL = (
    "INSERT INTO ingestion_jobs "
    "(document_id, status, stage, progress_done, progress_total, attempt, max_attempts, next_run_at) "
    "VALUES (%s, 'pending', 'queued', 0, 0, 0, %s, now()) "
    "ON CONFLICT (document_id) DO UPDATE SET "
    "status = 'pending', stage = 'queued', progress_done = 0, progress_total = 0, "
    "attempt = 0, max_attempts = EXCLUDED.max_attempts, next_run_at = now(), "
    "locked_by = NULL, lease_expires_at = NULL, last_error = NULL, updated_at = now() "
    "WHERE ingestion_jobs.status IN ('completed', 'failed')"
)


async def enqueue_document(
    pool: AsyncConnectionPool, doc_id: str, max_attempts: int = 3, *, conn=None
) -> None:
    """Create a durable ingestion job, or reset a completed/failed one; leave active jobs alone."""
    if conn is not None:
        await conn.execute(ENQUEUE_SQL, (doc_id, max_attempts))
        return
    async with pool.connection() as c:
        await c.execute(ENQUEUE_SQL, (doc_id, max_attempts))


async def fail_exhausted_jobs(pool: AsyncConnectionPool) -> int:
    """Mark jobs whose lease expired (or that are pending) at attempt >= max_attempts as failed."""
    msg = "Ingestion failed after reaching the maximum number of attempts."
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "UPDATE ingestion_jobs "
            "SET status = 'failed', stage = 'failed', locked_by = NULL, lease_expires_at = NULL, "
            "last_error = COALESCE(last_error, %s), updated_at = now() "
            "WHERE attempt >= max_attempts "
            "AND ((status = 'pending') OR (status = 'running' AND lease_expires_at <= now())) "
            "RETURNING document_id, last_error",
            (msg,),
        )
        rows = await cur.fetchall()
        for row in rows:
            await conn.execute(
                "UPDATE documents SET status = 'failed', error = %s WHERE id = %s AND status <> 'ready'",
                ((row["last_error"] or msg)[:1000], row["document_id"]),
            )
        return len(rows)


async def claim_job(
    pool: AsyncConnectionPool, worker_id: str, lease_s: int, doc_id: str | None = None
) -> dict | None:
    """Atomically claim the next eligible job (or a specific document's job) using SKIP LOCKED."""
    doc_filter = "document_id = %(doc_id)s AND " if doc_id is not None else ""
    sql = f"""
    WITH candidate AS (
      SELECT id
      FROM ingestion_jobs
      WHERE {doc_filter}(
        (status = 'pending' AND next_run_at <= now())
        OR (status = 'running' AND lease_expires_at <= now())
      )
      AND attempt < max_attempts
      ORDER BY next_run_at ASC, created_at ASC
      FOR UPDATE SKIP LOCKED
      LIMIT 1
    )
    UPDATE ingestion_jobs j
    SET status = 'running',
        locked_by = %(worker_id)s,
        lease_expires_at = now() + (%(lease_s)s * interval '1 second'),
        attempt = j.attempt + 1,
        updated_at = now()
    FROM candidate
    WHERE j.id = candidate.id
    RETURNING j.*
    """
    params = {"worker_id": worker_id, "lease_s": lease_s}
    if doc_id is not None:
        params["doc_id"] = doc_id
    async with pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchone()


async def renew_lease(pool: AsyncConnectionPool, job_id: str, worker_id: str, lease_s: int) -> bool:
    """Extend an active worker lease so long-running jobs are not reclaimed."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE ingestion_jobs "
            "SET lease_expires_at = now() + (%s * interval '1 second'), updated_at = now() "
            "WHERE id = %s AND locked_by = %s AND status = 'running'",
            (lease_s, job_id, worker_id),
        )
        return cur.rowcount == 1


async def release_worker_leases(pool: AsyncConnectionPool, worker_id: str) -> None:
    """Release leases held by this worker on clean shutdown so a restart resumes immediately."""
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE ingestion_jobs "
            "SET status = 'pending', locked_by = NULL, lease_expires_at = NULL, "
            "attempt = GREATEST(attempt - 1, 0), next_run_at = now(), updated_at = now() "
            "WHERE status = 'running' AND locked_by = %s",
            (worker_id,),
        )


async def _heartbeat(pool: AsyncConnectionPool, job_id: str, worker_id: str, lease_s: int) -> None:
    interval = max(1.0, lease_s / 3.0)
    while True:
        await asyncio.sleep(interval)
        try:
            if not await renew_lease(pool, job_id, worker_id, lease_s):
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning(
                "heartbeat failed for job %s (worker %s); will retry", job_id, worker_id, exc_info=True
            )


async def ingest_document(
    pool: AsyncConnectionPool,
    settings: Settings,
    embedder: Embedder,
    doc_id: str,
    *,
    worker_id: str | None = None,
) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT * FROM documents WHERE id = %s", (doc_id,))
        doc = await cur.fetchone()
    if doc is None:
        raise ValueError(f"document {doc_id} not found")

    try:
        storage_path = Path(doc["storage_path"])
        if not await asyncio.to_thread(storage_path.is_file):
            raise PermanentIngestError(
                f"Uploaded file is missing on disk ({doc['filename']}). Please re-upload it."
            )

        await _set_job(pool, doc_id, worker_id=worker_id, stage="parsing", progress_done=0, progress_total=0)
        await _set_status(pool, doc_id, "parsing", error=None)

        try:
            blocks, page_count = await asyncio.to_thread(parse_file, storage_path)
        except ValueError as exc:
            raise PermanentIngestError(str(exc)) from exc

        chunks = chunk_blocks(blocks)
        if not chunks:
            raise PermanentIngestError("No extractable text. Scanned PDFs need OCR (not supported yet).")

        unread = await asyncio.to_thread(unread_pages, storage_path)
        await _set_job(
            pool,
            doc_id,
            worker_id=worker_id,
            stage="embedding",
            progress_done=0,
            progress_total=len(chunks),
        )
        await _set_status(pool, doc_id, "embedding", page_count=page_count, unread_pages=unread)

        texts = [embedding_text(doc["title"], c) for c in chunks]
        batch_size = max(1, settings.embed_batch_size)
        vectors = []
        for start in range(0, len(texts), batch_size):
            batch_vecs = await asyncio.to_thread(embedder.embed, texts[start : start + batch_size])
            vectors.extend(batch_vecs)
            await _set_job(pool, doc_id, worker_id=worker_id, progress_done=len(vectors))

        await _set_job(pool, doc_id, worker_id=worker_id, stage="indexing")
        rows = [
            (
                doc["workspace_id"],
                doc_id,
                c.ordinal,
                c.section_path,
                c.page_start,
                c.page_end,
                c.content,
                c.token_count,
                v,
            )
            for c, v in zip(chunks, vectors, strict=True)
        ]
        async with pool.connection() as conn, conn.transaction():
            if worker_id is not None:
                cur = await conn.execute(
                    "UPDATE ingestion_jobs "
                    "SET status = 'completed', stage = 'ready', progress_done = %s, progress_total = %s, "
                    "locked_by = NULL, lease_expires_at = NULL, last_error = NULL, updated_at = now() "
                    "WHERE document_id = %s AND status = 'running' AND locked_by = %s "
                    "RETURNING id",
                    (len(chunks), len(chunks), doc_id, worker_id),
                )
                if await cur.fetchone() is None:
                    raise LeaseLostError(f"lost lease on document {doc_id} before saving chunks")
            else:
                await conn.execute(
                    "UPDATE ingestion_jobs "
                    "SET status = 'completed', stage = 'ready', progress_done = %s, progress_total = %s, "
                    "locked_by = NULL, lease_expires_at = NULL, last_error = NULL, updated_at = now() "
                    "WHERE document_id = %s",
                    (len(chunks), len(chunks), doc_id),
                )
            await conn.execute("DELETE FROM chunks WHERE document_id = %s", (doc_id,))
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO chunks (workspace_id, document_id, ordinal, section_path, page_start, "
                    "page_end, content, token_count, embedding) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    rows,
                )
            await conn.execute(
                "UPDATE documents SET status = 'ready', chunk_count = %s, error = NULL WHERE id = %s",
                (len(chunks), doc_id),
            )
        log.info("ingested %s: %d pages, %d chunks", doc["title"], page_count, len(chunks))
        return len(chunks)
    except LeaseLostError:
        log.warning("worker %s lost lease on %s; skipping status update", worker_id, doc_id)
        raise
    except Exception as exc:
        log.exception("ingestion failed for %s", doc_id)
        if worker_id is None:
            await _set_status(pool, doc_id, "failed", error=str(exc)[:1000])
        raise


async def run_job(pool: AsyncConnectionPool, settings: Settings, embedder: Embedder, job: dict) -> int:
    """Execute a claimed job with heartbeat renewal and retry/failure state transitions."""
    doc_id = str(job["document_id"])
    worker_id = job["locked_by"]
    hb = asyncio.create_task(_heartbeat(pool, str(job["id"]), worker_id, settings.ingest_lease_s))
    try:
        return await ingest_document(pool, settings, embedder, doc_id, worker_id=worker_id)
    except LeaseLostError:
        return 0
    except PermanentIngestError as exc:
        msg = str(exc)[:1000]
        with contextlib.suppress(LeaseLostError):
            await _set_job(
                pool,
                doc_id,
                worker_id=worker_id,
                status="failed",
                stage="failed",
                locked_by=None,
                lease_expires_at=None,
                last_error=msg,
            )
            await _set_status(pool, doc_id, "failed", error=msg)
        raise
    except Exception as exc:
        msg = str(exc)[:1000]
        if job["attempt"] >= job["max_attempts"]:
            with contextlib.suppress(LeaseLostError):
                await _set_job(
                    pool,
                    doc_id,
                    worker_id=worker_id,
                    status="failed",
                    stage="failed",
                    locked_by=None,
                    lease_expires_at=None,
                    last_error=msg,
                )
                await _set_status(pool, doc_id, "failed", error=msg)
        else:
            delay = min(
                settings.ingest_retry_base_s * (2 ** max(0, job["attempt"] - 1)),
                settings.ingest_retry_max_s,
            )
            async with pool.connection() as conn:
                cur = await conn.execute(
                    "UPDATE ingestion_jobs "
                    "SET status = 'pending', stage = 'queued', locked_by = NULL, lease_expires_at = NULL, "
                    "next_run_at = now() + (%s * interval '1 second'), last_error = %s, updated_at = now() "
                    "WHERE id = %s AND status = 'running' AND locked_by = %s",
                    (delay, msg, job["id"], worker_id),
                )
                if cur.rowcount == 1:
                    await _set_status(
                        pool,
                        doc_id,
                        "queued",
                        error=f"Retrying ({job['attempt']}/{job['max_attempts']}): {msg}"[:1000],
                    )
        raise
    finally:
        hb.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await hb


async def process_document(
    pool: AsyncConnectionPool,
    settings: Settings,
    embedder: Embedder,
    doc_id: str,
    worker_id: str | None = None,
) -> int | None:
    """Claim and run a specific document's job if available; returns None if already claimed."""
    wid = worker_id or f"task-{uuid4().hex[:8]}"
    job = await claim_job(pool, wid, settings.ingest_lease_s, doc_id=doc_id)
    if job is None:
        return None
    return await run_job(pool, settings, embedder, job)


async def worker_loop(
    pool: AsyncConnectionPool,
    settings: Settings,
    embedder: Embedder,
    worker_id: str,
    wake_event: asyncio.Event | None = None,
) -> None:
    """Continuously drain pending and lease-expired ingestion jobs until cancelled."""
    try:
        while True:
            try:
                await fail_exhausted_jobs(pool)
                while job := await claim_job(pool, worker_id, settings.ingest_lease_s):
                    with contextlib.suppress(Exception):
                        await run_job(pool, settings, embedder, job)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("ingestion worker %s error; retrying after poll interval", worker_id)
            if wake_event is None:
                await asyncio.sleep(settings.ingest_poll_s)
            else:
                wake_event.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake_event.wait(), timeout=settings.ingest_poll_s)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await release_worker_leases(pool, worker_id)
        raise


def _copy_in(folder: Path, storage: Path) -> list[tuple[Path, str, Path, dict]]:
    """Copies each document to the storage folder. Returns (file, sha256, copy, its line in sources.csv)."""
    meta: dict[str, dict] = {}
    if (folder / "sources.csv").exists():
        with open(folder / "sources.csv", encoding="utf-8") as f:
            meta = {r["filename"]: r for r in csv.DictReader(f)}
    storage.mkdir(parents=True, exist_ok=True)
    found = []
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in SUPPORTED or path.name.upper().startswith("README"):
            continue
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        copy = storage / f"{sha}{path.suffix.lower()}"
        shutil.copyfile(path, copy)
        found.append((path, sha, copy.resolve(), meta.get(path.name, {})))
    return found


async def ingest_folder(
    pool: AsyncConnectionPool, settings: Settings, embedder: Embedder, folder: Path
) -> None:
    """Every document in a folder. One that is ready already is only copied again, in case its file is gone."""
    worker_id = f"folder-{uuid4().hex[:8]}"
    for path, sha, copy, meta in await asyncio.to_thread(_copy_in, folder, Path(settings.storage_dir)):
        async with pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO documents (workspace_id, title, filename, mime_type, sha256, storage_path, source_url) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (workspace_id, sha256) DO UPDATE SET storage_path = EXCLUDED.storage_path "
                "RETURNING id, status",
                (
                    settings.default_workspace,
                    meta.get("title") or path.stem,
                    path.name,
                    SUPPORTED[path.suffix.lower()],
                    sha,
                    str(copy),
                    meta.get("source_url") or None,
                ),
            )
            row = await cur.fetchone()
        if row["status"] == "ready":
            print(f"skip (already there): {path.name}")
            continue
        doc_id = str(row["id"])
        await enqueue_document(pool, doc_id, max_attempts=settings.ingest_max_attempts)
        try:
            chunks = await process_document(pool, settings, embedder, doc_id, worker_id=worker_id)
            if chunks is not None:
                print(f"ok   {path.name}: {chunks} chunks")
        except Exception as exc:  # also stored on the document row
            print(f"FAIL {path.name}: {exc}")
