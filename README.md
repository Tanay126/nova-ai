# NOVA

Tanay's memory-first personal companion. See `DECISIONS.md` for what is locked
and `ROADMAP.md` for where the build stands.

## Run it

```bash
uv sync
cp .env.example .env
uv run uvicorn app.main:app --reload
# open http://localhost:8000/health
```

## Test it

```bash
uv run pytest
```
