# NOVA

Tanay's memory-first personal companion. See `DECISIONS.md` for what is locked
and `ROADMAP.md` for where the build stands.

## Run it

```bash
uv sync
cp .env.example .env
uv run uvicorn app.main:app --reload
# open http://localhost:8000 to chat (needs `ollama serve` and `ollama pull llama3.1:8b`)
# optional: cp profile.example.md data/profile.md and fill it in
```

## The memory page (off by default)

```bash
NOVA_LOCAL_UI=1 uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
# open http://127.0.0.1:8000/memory
```

It only answers this machine: loopback clients, a `localhost`/`127.0.0.1` Host header, and no proxy headers.
It is never on inside Docker. Run it directly, not behind a proxy or tunnel.

## Talk to it on the Echo (Alexa, off by default)

```bash
ALEXA_ENABLED=1 uv run python -m app.serve   # chat on 127.0.0.1:8000, Alexa on 127.0.0.1:8001
tailscale funnel --bg 8001                   # exposes only the Alexa port
```

One-time setup (skill, allow-list, funnel): `docs/alexa-setup.md`. Talk and memory only for now.

## Test it

```bash
uv run pytest
```

## Personality evals (needs Ollama running)

```bash
uv run python -m evals.run --repeat 5   # each case 5x, passes on a majority
```

Cases live in `evals/conversations/personality/`. Run them after every edit to
`app/prompts/system.md`. Traces for each turn are in `data/traces.jsonl`.

