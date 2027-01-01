# Contributing to DocuMind

Thank you for helping. Code, design, translations, docs and testing all count. Taking part in Social Winter of Code? Read [docs/swoc.md](docs/swoc.md) too.

## Before you start

1. Run the project on your computer, as described below.
2. Pick an issue. `good first issue` and `Easy` are good places to begin.
3. Comment on it and wait until you are assigned. **At most three open issues at a time, counted across all four SWoC projects.**
4. For a `Hard` issue, post a short plan first, so that nobody builds the wrong thing.

An assigned issue with no news for seven days gets a reminder, then goes back to the pool.

## Run it

Install Git, [uv](https://docs.astral.sh/uv/) and Docker with the `docker compose` plugin. Start Docker and check that `docker info` can reach the engine and `docker compose version` prints a version. The first setup needs internet access to download the database image and Python packages. The `fake` providers run without an AI key or an internet connection once setup is complete.

```bash
git clone https://github.com/Yagnik-Trivedi/documind.git
cd documind
cp .env.example .env           # Copy-Item .env.example .env in PowerShell
```

In the `.env` file in the project root, set `LLM_PROVIDER=fake` and `EMBED_PROVIDER=fake`. From that same directory, start the database and wait for it to become healthy before launching the API:

```bash
docker compose up -d --wait db
cd apps/api
uv sync --frozen
uv run uvicorn app.main:app --reload
```

Open <http://localhost:8000> to see DocuMind. If the API cannot connect to the database, run `docker compose ps` and `docker compose logs db` from the project root. Stop the API with Ctrl+C and run `docker compose stop db` from the project root when you're done.

The `fake` answers only repeat the first passage found. To see real answers, use your own Gemini key or Ollama: [.env.example](.env.example) explains both.

## Test it

```bash
cd apps/api
uv run ruff check . && uv run ruff format --check .
uv run pytest -q
```

The database tests are skipped if `TEST_DATABASE_URL` is unset. Run them when you touch SQL or the routes. Compose creates `documind_test` when it initializes a fresh database volume. With the database running, launch the tests from `apps/api`. **The tests empty the database they are given**, so use `documind_test` only:

```bash
TEST_DATABASE_URL=postgresql://documind:documind@localhost:5432/documind_test uv run pytest -q
```

In PowerShell, set it first: `$env:TEST_DATABASE_URL="postgresql://..."`.

## Open the pull request

- Link the issue: `Closes #123`. Say what you changed and how you tested it.
- Change only what the issue asks for. Mention other problems you find; do not fix them in the same pull request.
- Fixing a bug? Add a test that fails without your fix.
- No new dependency without asking first.
- For anything people see: before and after screenshots, on a computer and on a phone.

## Rules of the project

- **Citations are the product.** Every answer shows where it came from. When the documents do not say, the answer is "not found".
- **Measure, do not guess.** A change to searching, splitting or prompts needs numbers from the test questions. Never invent a number.
- **Any provider.** Models go through `make_llm` and `make_embedder`. Tests never call a real one.
- **SQL with parameters only**, and a new numbered file for every change to the tables.
- **Never commit a key.** Settings go through `app/config.py`, with a line in `.env.example`.
- Reasons for larger choices are in [docs/decisions.md](docs/decisions.md). A new service or framework needs an entry there.

## Where things are

| You want to change | Look at |
|---|---|
| Reading PDFs | `apps/api/app/rag/parse.py`, `chunk.py` |
| Finding passages | `apps/api/app/rag/retrieve.py` |
| Answers and citations | `apps/api/app/rag/pipeline.py`, `prompt.py`, `citations.py` |
| The page | `apps/api/app/page/`, and "SSE protocol" in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Test questions | [evals/README.md](evals/README.md) |

## Using AI tools

They are allowed. If you use one, say so in your pull request: which tool, and for what. The template has a place for it. You must understand your change, have tested it, and be able to explain it. Pull requests that are clearly generated and unread will be closed.

## Licence

By contributing you agree that your work is published under the [MIT licence](LICENSE). Only add work that is yours or whose licence allows it.
