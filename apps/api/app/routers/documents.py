import asyncio
import hashlib
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from psycopg_pool import AsyncConnectionPool

from app.config import Settings
from app.deps import not_in_demo, pool_dep, settings_dep, workspace_dep
from app.ingest import enqueue_document
from app.rag.parse import SUPPORTED

router = APIRouter(prefix="/documents", tags=["documents"])

DOC_COLS = (
    "d.id, d.title, d.filename, d.mime_type, d.source_url, d.status, d.error, "
    "d.page_count, d.chunk_count, d.unread_pages, d.created_at, "
    "COALESCE(j.stage, d.status) AS stage, "
    "COALESCE(j.progress_done, 0) AS progress_done, "
    "COALESCE(j.progress_total, 0) AS progress_total, "
    "COALESCE(j.attempt, 0) AS attempt, "
    "COALESCE(j.max_attempts, 0) AS max_attempts, "
    "j.next_run_at"
)
DOC_FROM = "documents d LEFT JOIN ingestion_jobs j ON j.document_id = d.id"


def _write_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@router.post("", status_code=201, dependencies=[Depends(not_in_demo)])
async def upload(
    request: Request,
    file: UploadFile,
    title: str | None = Form(default=None),
    source_url: str | None = Form(default=None),
    pool: AsyncConnectionPool = Depends(pool_dep),
    settings: Settings = Depends(settings_dep),
    workspace: str = Depends(workspace_dep),
):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in SUPPORTED:
        raise HTTPException(415, f"Unsupported file type '{ext}'. Allowed: {', '.join(SUPPORTED)}")
    data = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"File larger than {settings.max_upload_mb} MB")
    if ext == ".pdf" and not data.startswith(b"%PDF-"):
        raise HTTPException(415, "File does not look like a PDF")

    sha = hashlib.sha256(data).hexdigest()
    path = Path(settings.storage_dir) / f"{sha}{ext}"
    await asyncio.to_thread(_write_file, path, data)

    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO documents (workspace_id, title, filename, mime_type, sha256, storage_path, source_url) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (workspace_id, sha256) DO NOTHING "
            "RETURNING id",
            (
                workspace,
                title or Path(file.filename).stem,
                file.filename,
                SUPPORTED[ext],
                sha,
                str(path.resolve()),
                source_url,
            ),
        )
        inserted = await cur.fetchone()
        if inserted is None:  # same file already uploaded
            cur = await conn.execute(
                f"SELECT {DOC_COLS} FROM {DOC_FROM} WHERE d.workspace_id = %s AND d.sha256 = %s",
                (workspace, sha),
            )
            existing = await cur.fetchone()
            if existing["status"] != "failed":
                return {**existing, "duplicate": True}
            await conn.execute(
                "UPDATE documents SET status = 'queued', error = NULL, storage_path = %s, "
                "title = COALESCE(%s, title), source_url = COALESCE(%s, source_url) WHERE id = %s",
                (str(path.resolve()), title, source_url, existing["id"]),
            )
            doc_id = str(existing["id"])
        else:
            doc_id = str(inserted["id"])

    await enqueue_document(pool, doc_id, max_attempts=settings.ingest_max_attempts)
    wake = getattr(request.app.state, "ingest_wake", None)
    if wake is not None:
        wake.set()
    async with pool.connection() as conn:
        cur = await conn.execute(f"SELECT {DOC_COLS} FROM {DOC_FROM} WHERE d.id = %s", (doc_id,))
        row = await cur.fetchone()
    return {**row, "duplicate": False}


@router.get("")
async def list_documents(
    pool: AsyncConnectionPool = Depends(pool_dep), workspace: str = Depends(workspace_dep)
):
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"SELECT {DOC_COLS} FROM {DOC_FROM} WHERE d.workspace_id = %s ORDER BY d.created_at DESC",
            (workspace,),
        )
        return await cur.fetchall()


@router.get("/{doc_id}")
async def get_document(
    doc_id: str, pool: AsyncConnectionPool = Depends(pool_dep), workspace: str = Depends(workspace_dep)
):
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"SELECT {DOC_COLS} FROM {DOC_FROM} WHERE d.id::text = %s AND d.workspace_id = %s",
            (doc_id, workspace),
        )
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Document not found")
    return row


@router.get("/{doc_id}/file")
async def get_file(
    doc_id: str, pool: AsyncConnectionPool = Depends(pool_dep), workspace: str = Depends(workspace_dep)
):
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT storage_path, filename, mime_type FROM documents WHERE id::text = %s AND workspace_id = %s",
            (doc_id, workspace),
        )
        row = await cur.fetchone()
    if not row or not await asyncio.to_thread(Path(row["storage_path"]).is_file):
        raise HTTPException(404, "Document not found")
    return FileResponse(
        row["storage_path"],
        media_type=row["mime_type"],
        filename=row["filename"],
        content_disposition_type="inline",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.delete("/{doc_id}", status_code=204, dependencies=[Depends(not_in_demo)])
async def delete_document(
    doc_id: str, pool: AsyncConnectionPool = Depends(pool_dep), workspace: str = Depends(workspace_dep)
):
    async with pool.connection() as conn:
        cur = await conn.execute(
            "DELETE FROM documents WHERE id::text = %s AND workspace_id = %s RETURNING storage_path",
            (doc_id, workspace),
        )
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Document not found")
    await asyncio.to_thread(Path(row["storage_path"]).unlink, missing_ok=True)
