# job-radar

Personal job-vacancy pipeline: collectors, LLM extraction, a work-eligibility classifier, evals.
Architecture and roadmap: [`docs/architecture.md`](docs/architecture.md).

## Run locally

Requires Docker and [uv](https://docs.astral.sh/uv/).

```sh
./scripts/init_env.sh            # .env with random secrets
docker compose up -d --build     # app, worker, Postgres+pgvector, Redis, self-hosted Langfuse
curl localhost:8000/health       # {"status":"ok",...}
uv run python scripts/langfuse_smoke.py   # one test trace -> http://localhost:3000
```

Tests: `docker compose up -d db redis && uv run alembic upgrade head && uv run pytest`.

## Evals

- **Retrieval** (`job-radar rag eval`): recall@k of two chunking strategies × four search methods on a private
  question set; relevance is a gold quote or an LLM judge, checked blind by the owner.
- **Letters** (`job-radar letter eval`): the unsupported-claim rate of cover-letter drafts from two models. It
  measures whether each line is supported by the indexed text it cites, not whether it is true: a wrong
  figure in the CV is "supported". The judge is the same vendor as both letter models and is validated only on
  a small blind sample so far.
