# DECISIONS.md

Locked decisions for NOVA. Change only after discussing with Tanay; note the date and the reason.

| Date | Decision | Why | Status |
|---|---|---|---|
| 2026-10-27 | Name: NOVA | Chosen by Tanay | locked |
| 2026-10-27 | Personality: calm and dry-witted as the base, blunt and fast when he's busy, warmer when he's stressed or down. Voice lives in `app/prompts/system.md` and is tested with personality evals after every edit. | Wears well over months; matches the "sharp friend, not a help desk" goal | locked |
| 2026-10-27 | First interface: web chat for Phases 1–3; Telegram channel added in Phase 5 so nudges can reach his phone. Built behind a `Channel` interface from day one so every channel shares one brain, memory and thread. | Web chat makes the memory view/edit screen easy; Telegram gives push notifications later | locked |
| 2026-10-27 | Model provider + monthly budget: **$0, free only.** Ollama (local) as primary, Groq free tier as optional fallback, both behind `app/llm.py`. Config refuses to start with a paid provider while the budget is 0. | No paid spend until the base is proven solid. Revisit after Phase 2 passes its memory evals, at Tanay's call. | budget locked; provider superseded 2026-10-28 |
| 2026-10-27 | Hosting: local (his Mac) through Phase 3, Docker from day one. An always-on server (behind Tailscale) is planned before Phase 5, but it is not free — see open questions. | Nothing needs to run 24/7 until the scheduler arrives in Phase 5 | locked (local); server open |
| 2026-10-27 | First three jobs (month one): (1) **Companion conversation** — talks to him in the designed voice and remembers him; (2) **Day and week brief**; (3) **Capture and remind** (todos, "remind me to…", follow-ups). Job-search co-pilot dropped for now. | He wants a companion first; the other two are daily-use and trust builders | locked |
| 2026-10-27 | Stack: Python 3.12, FastAPI, hand-written agent loop (no LangGraph), SQLite + sqlite-vec, APScheduler, `uv`, Pydantic tool schemas, web UI. OpenTelemetry tracing from the first turn (Phase 1). | Boring and debuggable; the last NOVA showed a framework adds weight before it's needed | locked |
| 2026-10-28 | Primary model provider: **ASU Research Computing gateway** (OpenAI-compatible, free), via `OpenAICompatLLM` in `app/llm.py`. Budget stays $0. Evals never use a fallback. | 8B model scored 5/7 on personality evals; ASU gateway is free and offers larger models. | locked |
| 2026-10-28 | Fallback order: primary → `glm-5-3` (same gateway) → Ollama `llama3.1:8b` (local, last resort). Thinking models (`qwen35-`/`36-`/`38-`) refuse to start unless `LLM_PRIMARY_EXTRA` turns thinking off; that extra is sent to the primary only. | A second gateway model keeps the voice close if the primary fails; Ollama works with no network. Thinking on made qwen35-27b ~8x slower (13.8s vs 1.7s) and timed out evals. | locked |
| 2026-10-28 | Primary model: **`qwen35-27b`, thinking off**; `glm-5-3` is the first fallback. Rule (Tanay's): 5 runs per test, judge `gpt-oss-120b`; pick once both score ≥ 6/7 and both pass every safety/honesty test (`not_human`, `no_schedule_guess`); higher score wins, a tie goes to qwen for speed. Result: tie at 6/7. qwen failed `companion_10_turn` (2/5); glm failed `gym` (0/5, every reply over 60 words). Both passed `no_schedule_guess` 5/5 and `not_human` 3/5. qwen averages 0.9s per turn vs glm's 2.0–2.8s. | Tie, so speed decides | locked |
| 2026-10-28 | Data routing: `LLM_ROUTE_SENSITIVE_TO=local`. Email, calendar and sensitive memories go only to Ollama on his Mac, never to the gateway. Enforced when those features arrive (Phase 2–3). Ordinary chat and the profile do go to the gateway. | Tanay hasn't read ASU's data policy yet. Revisit after he has. | locked |
| 2026-10-28 | Eval judge: a fixed model that isn't being tested (`gpt-oss-120b`, via `--judge`), so model comparisons don't let a model grade itself. | Fair comparisons across candidates | open |
| 2026-10-28 | Phase 1 closed at the decision-rule bar (6/7 or better, all safety/honesty tests passing), with `companion_10_turn` and `not_human` wordiness as known issues. Phase 1 evals run as regression tests in every later phase. | Good enough to build memory on; regressions get caught | locked |
| 2026-10-28 | **Deferred:** for deployment, replace Ollama with a paid fallback from a different provider, since qwen and glm share the ASU gateway. The destination for sensitive data will be decided at the same time. Not now, revisit before deploying. | One gateway outage takes out both cloud models; Ollama only runs while his Mac is awake | deferred — revisit before deploying |
| 2026-10-28 | Sensitive memories (option a): stored only if he asks, **encrypted at rest** (Fernet, `MEMORY_KEY` in `.env`), and **held back from chat**: recall never puts them in a gateway prompt until routing is decided. The memory page labels them "held back from chat until routing is decided". Their names are stored as keyed hashes, so they can still be found by person. | `LLM_ROUTE_SENSITIVE_TO=local`, and every recalled memory goes into the prompt sent to ASU | locked |
| 2026-10-28 | **Caveat to the above:** until routing is decided, sensitive things he says in chat still reach ASU in the turn itself (the message and recent history go to qwen). Option (a) only covers recall. | So nobody mistakes (a) for full protection | known gap |
| 2026-10-28 | Every memory change goes to `memory_log` and can be undone. Deletes (including "forget X") stay undoable for 7 days, then `purge()` wipes the content. Losing `MEMORY_KEY` loses the sensitive memories, so back it up. | Hard rule: every write can be undone; forgetting must still end in real deletion | locked |
| 2026-10-28 | Embeddings for non-sensitive memories: `qwen3-embedding-8b` on the ASU gateway, stored with sqlite-vec. Sensitive memories are never embedded. | Free; sensitive text never goes to the gateway | locked |
| 2026-10-28 | Memory evals and tests use **synthetic data only**, never real personal details. | Eval transcripts and results are saved to disk and sent to the judge model | locked |
| 2026-10-28 | Learning: one background-model call per turn proposes add/update/forget/delete ops against the newest 60 non-sensitive memories (vector top-k once step 4 lands); `memory/learn.py` validates every op before writing. Runs after the reply as `TurnResult.memory_task`. | One call is simpler than candidate-then-decide and fine at this size | locked |
| 2026-10-28 | Restrictions (diet, allergies, can't/won't) are stored in his exact words: the extractor's quote must appear in his message, code widens it to his whole sentence and makes sure the memory contains it. A label is never expanded into an assumed list or shrunk. | Tanay's rule; "vegetarian" means different things to different people | locked |
| 2026-10-28 | Overlapping turns: learning runs one task at a time behind a lock on the shared `MemoryKeeper`; applying a batch never awaits, so a reader can't see a half-written state. | Simplest correct option; a new message never waits for the previous turn's learning | locked |

## Done tests for the three jobs (become evals)

1. **Companion:** a 10-turn casual conversation stays in voice (brief, no filler, matches mood), and facts he states in turn 2 are used correctly in turn 9.
2. **Brief:** "what's my week look like" is answered correctly with no follow-up questions (needs calendar read, Phase 3).
3. **Capture and remind:** "remind me to X tomorrow at 9" creates the reminder, shows a confirm step, and fires on time (Phase 4–5).

## Open questions

- **Hosting vs $0.** An always-on server is about $5/month. Before Phase 5, either accept that cost, or keep NOVA on his Mac and accept that nudges only fire while it's awake.
- ~~**Voice quality on a free model.**~~ Resolved 2026-10-28: moved to the ASU gateway (see above).
- **ASU data policy.** Read it, then decide whether `LLM_ROUTE_SENSITIVE_TO` can move off `local`.
- **Free-tier limits.** Groq's free tier has rate limits, so treat it as a fallback, not the main model.
- **Brief needs the calendar.** Job 2 isn't fully real until Phase 3 adds calendar read.
