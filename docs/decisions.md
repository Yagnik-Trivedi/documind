# Decision Log

Short records of why we chose things. New decision → new entry at the bottom.

### D1: Postgres + pgvector instead of a separate vector database (Oct 11)
One database for documents, chunks, vectors, full-text search and chat history. Hybrid search is a
single SQL query, with transactions and backups in one place. Qdrant/Pinecone would add a second
system to keep in sync for no benefit at our scale (thousands of chunks).

### D2: Hybrid retrieval with Reciprocal Rank Fusion (Oct 11)
Dense vectors miss exact tokens (scheme codes, acronyms like "PMAY-G"); keyword search misses
paraphrases. RRF fuses *ranks*, not raw scores, so it needs no score normalisation between cosine
distance and `ts_rank_cd`. k=60 is the standard constant and is tunable. Built-in `tsvector` is not
true BM25. ParadeDB `pg_search` is an option later, but it's AGPL-licensed.

### D3: FastAPI (Python) backend (Oct 11)
The RAG/ML ecosystem is Python; async streaming is first-class in FastAPI.

### D4: Any OpenAI-compatible endpoint; Gemini default, Ollama local (Oct 11)
Gemini, Ollama, OpenAI, Groq and most hosts expose the OpenAI API, so one client (`openai` SDK +
`base_url`) covers them all and switching is a config change. Gemini's free tier gives strong
quality for development and the hosted demo. Ollama gives a free, private, offline mode on your own graphics card.
A fast/cheap model handles rewriting, judging and reranking; a stronger model writes answers.

### D4b: Matryoshka truncation for embeddings (Oct 11)
Gemini embeddings return 3072 dims, but pgvector's HNSW index supports at most 2000. Matryoshka-trained
models keep most quality in their first dims, so we store the first `EMBED_DIM` (768) and re-normalise.
Fewer dims also mean a smaller index and faster search. To be verified once the test questions exist (768 vs 1536).

### D5: Fake providers for tests (Oct 11)
`LLM_PROVIDER=fake` / `EMBED_PROVIDER=fake` let CI run the full pipeline offline, deterministically
and for free. Real-model quality is measured separately by the eval harness.

### D6: Plain SQL migrations instead of Alembic (Oct 11)
The schema is small and hand-written SQL is easier to read and explain. Revisit if the schema churns a lot.

### D7: Background tasks now, queue later (Oct 11)
FastAPI BackgroundTasks are enough for a curated corpus ingested by admins. A queue comes later, for retries and restart safety.

### D8: Models chosen (Oct 11)
- CHAT_MODEL: `gemini-3.8-flash`
- FAST_MODEL: `gemini-3.5-flash-lite`
- EMBED_MODEL / EMBED_DIM: `gemini-embedding-001` / 768 (truncated from 3072)
- Reason: pinned, non-preview ids (no `-latest` aliases) so eval numbers stay reproducible.
  Chat: newest stable Flash; warm latency on a tiny prompt was 3.5–7 s vs 6.5–12 s for `gemini-3.7-flash`
  (first call had a ~70 s cold start). Fast: ~2 s, the quickest stable model that answered.
  Embeddings: `gemini-embedding-001` and `gemini-embedding-2` both return 3072 dims and gave the same
  ranking at 3072/1536/768 on a 6-sentence probe (truncation is safe); 001 separated the right passage
  from the runner-up more clearly (cosine gap 0.20 vs 0.13). A smoke test, not an eval: compare
  `gemini-embedding-2` and 768 vs 1536 once the test questions exist.
- `LLM_REASONING_EFFORT=low`: on a tiny 2-page doc, time to first token dropped from ~24 s (default
  thinking) to 6–12 s with the same answer and citations. Confirm it costs no faithfulness.

### D9: A website served by the API (Dec 29)
People need something to use and to contribute to now. `apps/api/app/page/` is HTML, CSS and JavaScript without a build
step, so one command runs everything, on a laptop or a server. A phone or desktop app would add work and no new ability:
the documents and the model are on the server anyway.

### D10: The public demo is read-only (Dec 30)
There are no accounts, so on an open website anyone could remove documents, read other people's questions and use up the AI key.
One setting, `DEMO_QUESTIONS_PER_DAY`, closes all three. The samples are made up and part of the repository, because free hosts
keep no files: they are copied in again at every start.

### D11: The fast model steps in (Dec 30)
On the first day online `gemini-3.8-flash` did not start one answer within 100 seconds, and others report the same on busy days.
`FAST_MODEL` now answers when `CHAT_MODEL` has not started within `LLM_PATIENCE_S`, or fails. Every answer is stored with the model
that wrote it, so scores can leave these out. The public demo uses the fast model from the start.

### D12: PDF.js shows the cited page (Jan 1)
The viewer inside the browser can open a page but cannot mark words in it. [PDF.js](../apps/api/app/page/pdfjs/README.md) can, and it
is the same on every browser. D9 says no build step, so a fixed version is in the repository with its licence (3 MB), and nothing
comes from another website. It loads only when a cited page is opened. If it fails, the browser's own viewer is used as before.
A passage that is not found, or is on the page twice, gets no mark: a wrong mark is worse than none.
