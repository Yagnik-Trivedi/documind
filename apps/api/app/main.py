import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.db import make_pool
from app.ingest import ingest_folder, worker_loop
from app.migrate import migrate
from app.rag.embed import make_embedder
from app.rag.llm import make_llm
from app.routers import chat, documents

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

SAMPLES = Path(__file__).parent.parent / "samples"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if settings.auto_migrate:
        applied = await migrate(settings)
        if applied:
            logging.getLogger("documind").info("applied migrations: %s", applied)
    app.state.pool = make_pool(settings)
    await app.state.pool.open()
    app.state.embedder = make_embedder(settings)
    app.state.llm = make_llm(settings)
    app.state.ingest_wake = asyncio.Event()
    app.state.ingest_worker = asyncio.create_task(
        worker_loop(
            app.state.pool,
            settings,
            app.state.embedder,
            f"api-{uuid4().hex[:8]}",
            app.state.ingest_wake,
        )
    )
    if settings.demo_questions_per_day:  # in the background: the page opens while the samples are read
        app.state.samples = asyncio.create_task(
            ingest_folder(app.state.pool, settings, app.state.embedder, SAMPLES)
        )
    yield
    app.state.ingest_worker.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await app.state.ingest_worker
    await app.state.pool.close()


app = FastAPI(title="DocuMind API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in get_settings().cors_origins.split(",") if o.strip()],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(documents.router)
app.include_router(chat.router)


@app.get("/health")
async def health():
    async with app.state.pool.connection() as conn:
        await conn.execute("SELECT 1")
    s = get_settings()
    return {
        "status": "ok",
        "chat_model": s.chat_model,
        "embed_provider": s.embed_provider,
        "demo": s.demo_questions_per_day > 0,
    }


# Last, so that every API route comes first.
app.mount("/", StaticFiles(directory=Path(__file__).parent / "page", html=True), name="page")
