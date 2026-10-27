# DECISIONS.md

Locked decisions for NOVA. Change only after discussing with Tanay; note the date and the reason.

| Date | Decision | Why | Status |
|---|---|---|---|
| 2026-10-27 | Name: NOVA | Chosen by Tanay | locked |
| 2026-10-27 | Personality: calm and dry-witted as the base, blunt and fast when he's busy, warmer when he's stressed or down. Voice lives in `app/prompts/system.md` and is tested with personality evals after every edit. | Wears well over months; matches the "sharp friend, not a help desk" goal | locked |
| 2026-10-27 | First interface: web chat for Phases 1–3; Telegram channel added in Phase 5 so nudges can reach his phone. Built behind a `Channel` interface from day one so every channel shares one brain, memory and thread. | Web chat makes the memory view/edit screen easy; Telegram gives push notifications later | locked |
| 2026-10-27 | Model provider + monthly budget: **$0, free only.** Ollama (local) as primary, Groq free tier as optional fallback, both behind `app/llm.py`. Config refuses to start with a paid provider while the budget is 0. | No paid spend until the base is proven solid. Revisit after Phase 2 passes its memory evals, at Tanay's call. | locked |
| 2026-10-27 | Hosting: local (his Mac) through Phase 3, Docker from day one. An always-on server (behind Tailscale) is planned before Phase 5, but it is not free — see open questions. | Nothing needs to run 24/7 until the scheduler arrives in Phase 5 | locked (local); server open |
| 2026-10-27 | First three jobs (month one): (1) **Companion conversation** — talks to him in the designed voice and remembers him; (2) **Day and week brief**; (3) **Capture and remind** (todos, "remind me to…", follow-ups). Job-search co-pilot dropped for now. | He wants a companion first; the other two are daily-use and trust builders | locked |
| 2026-10-27 | Stack: Python 3.12, FastAPI, hand-written agent loop (no LangGraph), SQLite + sqlite-vec, APScheduler, `uv`, Pydantic tool schemas, web UI. OpenTelemetry tracing from the first turn (Phase 1). | Boring and debuggable; the last NOVA showed a framework adds weight before it's needed | locked |

## Done tests for the three jobs (become evals)

1. **Companion:** a 10-turn casual conversation stays in voice (brief, no filler, matches mood), and facts he states in turn 2 are used correctly in turn 9.
2. **Brief:** "what's my week look like" is answered correctly with no follow-up questions (needs calendar read, Phase 3).
3. **Capture and remind:** "remind me to X tomorrow at 9" creates the reminder, shows a confirm step, and fires on time (Phase 4–5).

## Open questions

- **Hosting vs $0.** An always-on server is about $5/month. Before Phase 5, either accept that cost, or keep NOVA on his Mac and accept that nudges only fire while it's awake.
- **Voice quality on a free model.** An 8B local model may sound flatter than a paid one. Test it with the personality evals in Phase 1 and decide whether prompt work is enough.
- **Free-tier limits.** Groq's free tier has rate limits, so treat it as a fallback, not the main model.
- **Brief needs the calendar.** Job 2 isn't fully real until Phase 3 adds calendar read.
