"""Score retrieval against a golden set: Recall@5 and MRR. No LLM judge.

Usage (from apps/api):  uv run python ../../evals/run_eval.py [--golden FILE] [--mode hybrid|dense|lexical]
"""

import argparse
import asyncio
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

EVALS = Path(__file__).resolve().parent
sys.path.insert(0, str(EVALS.parent / "apps" / "api"))

from psycopg.types.json import Json  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import make_pool  # noqa: E402
from app.rag.embed import make_embedder  # noqa: E402
from app.rag.retrieve import retrieve  # noqa: E402


def score(results, relevant, k=5):
    """results: best first, as (filename, page_start, page_end). Returns (hit in top k, reciprocal rank)."""
    for rank, (name, start, end) in enumerate(results, 1):
        if start is None or end is None:
            continue
        if any(r["filename"] == name and start <= r["page"] <= end for r in relevant):
            return (1.0 if rank <= k else 0.0), 1 / rank
    return 0.0, 0.0


def load_golden(path):
    """Questions that can be scored: unanswerable ones have no right page, so they are left out."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    items = [json.loads(line) for line in lines if line.strip()]
    items = [q for q in items if q["type"] != "unanswerable"]
    if not items:
        raise ValueError(f"no scorable questions in {path}")
    return items


async def evaluate(pool, settings, embedder, golden, mode="hybrid"):
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, filename FROM documents WHERE workspace_id = %s AND status = 'ready'",
            (settings.default_workspace,),
        )
        names = {row["id"]: row["filename"] for row in await cur.fetchall()}
    missing = {r["filename"] for q in golden for r in q["relevant"]} - set(names.values())
    if missing:
        raise ValueError(f"not ingested: {', '.join(sorted(missing))}")

    scores = []
    for q in golden:
        qvec = embedder.embed([q["question"]])[0]
        rows = await retrieve(pool, settings, q["question"], qvec, settings.default_workspace, mode)
        results = [(names.get(r["document_id"]), r["page_start"], r["page_end"]) for r in rows]
        scores.append(score(results, q["relevant"]))
    return {
        "recall_at_5": sum(hit for hit, _ in scores) / len(scores),
        "mrr": sum(rr for _, rr in scores) / len(scores),
        "questions": len(scores),
    }


def git_sha():
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=EVALS, capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return out.stdout.strip()


def append_row(path, sha, mode, embed_model, metrics, golden_name):
    cells = [date.today().isoformat(), sha, mode, "", "", embed_model]
    cells += [f"{metrics['recall_at_5']:.3f}", f"{metrics['mrr']:.3f}", "", "", "", "", ""]
    cells += [f"{golden_name}, {metrics['questions']} questions"]
    with open(path, "a", encoding="utf-8") as f:
        f.write("| " + " | ".join(cells) + " |\n")


async def main(args):
    settings = get_settings()
    golden = load_golden(args.golden)
    embed_model = {
        "fake": "fake",
        "local": settings.local_embed_model,
        "openai_compat": settings.embed_model,
    }[settings.embed_provider]
    sha = git_sha()

    pool = make_pool(settings)
    await pool.open()
    try:
        metrics = await evaluate(pool, settings, make_embedder(settings), golden, args.mode)
        config = {"mode": args.mode, "embed_model": embed_model, "golden": args.golden.name}
        async with pool.connection() as conn:
            await conn.execute(
                "INSERT INTO eval_runs (git_sha, config, metrics) VALUES (%s, %s, %s)",
                (sha, Json(config), Json(metrics)),
            )
    finally:
        await pool.close()

    # Fake scores say nothing about real quality, so they never go into the committed table.
    if settings.embed_provider == "fake" and args.results.resolve() == EVALS / "results.md":
        print("fake embedder: results.md left unchanged")
    else:
        append_row(args.results, sha, args.mode, embed_model, metrics, args.golden.name)
    print(
        f"Recall@5 {metrics['recall_at_5']:.3f} | MRR {metrics['mrr']:.3f} | {metrics['questions']} questions"
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--golden", type=Path, default=EVALS / "golden.jsonl")
    ap.add_argument("--results", type=Path, default=EVALS / "results.md")
    ap.add_argument("--mode", default="hybrid", choices=["hybrid", "dense", "lexical"])
    asyncio.run(main(ap.parse_args()))
