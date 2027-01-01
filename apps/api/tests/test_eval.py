"""Tests for evals/run_eval.py. The end-to-end one needs TEST_DATABASE_URL (its schema gets wiped)."""

import importlib.util
import os
from pathlib import Path

import psycopg
import pytest

from app.config import Settings
from app.db import make_pool
from app.ingest import ingest_folder
from app.migrate import migrate
from app.rag.embed import make_embedder
from app.rag.retrieve import retrieve

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("run_eval", ROOT / "evals" / "run_eval.py")
run_eval = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run_eval)

TEST_DB = os.environ.get("TEST_DATABASE_URL")
RIGHT = [{"filename": "a.pdf", "page": 3}]
WRONG = ("b.pdf", 3, 3)


@pytest.mark.parametrize(
    "results, expected",
    [
        ([("a.pdf", 3, 3)], (1.0, 1.0)),
        ([WRONG, ("a.pdf", 2, 4)], (1.0, 0.5)),
        ([WRONG] * 5 + [("a.pdf", 3, 3)], (0.0, 1 / 6)),
        ([WRONG], (0.0, 0.0)),
        ([], (0.0, 0.0)),
    ],
)
def test_score(results, expected):
    assert run_eval.score(results, RIGHT) == expected


def test_load_golden_skips_unanswerable():
    golden = run_eval.load_golden(ROOT / "evals" / "golden.template.jsonl")
    assert [q["id"] for q in golden] == ["q001", "q002", "q003"]


def test_append_row_keeps_old_rows(tmp_path):
    path = tmp_path / "results.md"
    path.write_text("old\n", encoding="utf-8")
    metrics = {"recall_at_5": 0.5, "mrr": 0.25, "questions": 2}
    run_eval.append_row(path, "abc", "hybrid", "fake", metrics, "g.jsonl")
    text = path.read_text(encoding="utf-8")
    assert text.startswith("old\n")
    assert "| 0.500 | 0.250 |" in text


@pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")
async def test_scores_repeat_after_reingest(tmp_path):
    settings = Settings(
        database_url=TEST_DB,
        embed_provider="fake",
        embed_dim=256,
        ts_config="english",
        storage_dir=str(tmp_path),
    )
    golden = run_eval.load_golden(ROOT / "evals" / "golden.sample.jsonl")
    runs = []
    for _ in range(2):
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        await migrate(settings)
        pool = make_pool(settings)
        await pool.open()
        try:
            embedder = make_embedder(settings)
            await ingest_folder(pool, settings, embedder, ROOT / "apps" / "api" / "samples")
            runs.append(await run_eval.evaluate(pool, settings, embedder, golden))
        finally:
            await pool.close()
    assert runs[0] == runs[1]
    assert runs[0]["questions"] == len(golden)


@pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")
async def test_tied_dense_results_are_ordered_by_content(tmp_path):
    settings = Settings(
        database_url=TEST_DB,
        embed_provider="fake",
        embed_dim=256,
        ts_config="english",
        storage_dir=str(tmp_path),
    )
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    await migrate(settings)
    pool = make_pool(settings)
    await pool.open()
    try:
        embedder = make_embedder(settings)
        await ingest_folder(pool, settings, embedder, ROOT / "apps" / "api" / "samples")
        qvec = embedder.embed(["anything"])[0]
        async with pool.connection() as conn:
            await conn.execute("UPDATE chunks SET embedding = %s", (qvec,))  # every distance now ties
            cur = await conn.execute("SELECT content FROM chunks ORDER BY content")
            expected = [row["content"] for row in await cur.fetchall()]
        rows = await retrieve(pool, settings, "anything", qvec, settings.default_workspace, "dense")
    finally:
        await pool.close()
    assert [row["content"] for row in rows] == expected
