"""Document ingestion: parse -> chunk -> embed -> index.

Runs as a FastAPI background task for now. Moving it to a real queue (arq + Redis) is on the
roadmap so that ingestion survives API restarts and can scale independently."""

import asyncio
import csv
import hashlib
import logging
import shutil
from pathlib import Path

from psycopg_pool import AsyncConnectionPool

from app.config import Settings
from app.rag.chunk import chunk_blocks, embedding_text
from app.rag.embed import Embedder
from app.rag.parse import SUPPORTED, parse_file, unread_pages

log = logging.getLogger("documind.ingest")


async def _set_status(pool: AsyncConnectionPool, doc_id: str, status: str, **extra) -> None:
    cols = ", ".join(f"{k} = %({k})s" for k in extra)
    sql = f"UPDATE documents SET status = %(status)s{', ' + cols if cols else ''} WHERE id = %(id)s"
    async with pool.connection() as conn:
        await conn.execute(sql, {"status": status, "id": doc_id, **extra})


async def ingest_document(
    pool: AsyncConnectionPool, settings: Settings, embedder: Embedder, doc_id: str
) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT * FROM documents WHERE id = %s", (doc_id,))
        doc = await cur.fetchone()
    if doc is None:
        raise ValueError(f"document {doc_id} not found")

    try:
        await _set_status(pool, doc_id, "parsing", error=None)
        blocks, page_count = await asyncio.to_thread(parse_file, doc["storage_path"])
        chunks = chunk_blocks(blocks)
        if not chunks:
            raise ValueError("No extractable text. Scanned PDFs need OCR (not supported yet).")

        unread = await asyncio.to_thread(unread_pages, doc["storage_path"], {b.page for b in blocks})
        await _set_status(pool, doc_id, "embedding", page_count=page_count, unread_pages=unread)
        texts = [embedding_text(doc["title"], c) for c in chunks]
        vectors = await asyncio.to_thread(embedder.embed, texts)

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
            await conn.execute("DELETE FROM chunks WHERE document_id = %s", (doc_id,))
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO chunks (workspace_id, document_id, ordinal, section_path, page_start, "
                    "page_end, content, token_count, embedding) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    rows,
                )
        await _set_status(pool, doc_id, "ready", chunk_count=len(chunks))
        log.info("ingested %s: %d pages, %d chunks", doc["title"], page_count, len(chunks))
        return len(chunks)
    except Exception as exc:
        log.exception("ingestion failed for %s", doc_id)
        await _set_status(pool, doc_id, "failed", error=str(exc)[:1000])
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
        try:
            print(
                f"ok   {path.name}: {await ingest_document(pool, settings, embedder, str(row['id']))} chunks"
            )
        except Exception as exc:  # also stored on the document row
            print(f"FAIL {path.name}: {exc}")
