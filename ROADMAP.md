# ROADMAP.md

**Current focus:** Phase 1 (Talk) built; personality evals not yet passing reliably on llama3.1:8b (5/7 by majority of 3 runs, 2026-10-27).

## Phase 0: Foundations
- [x] Personality, interface, model/budget, hosting, first three jobs, stack decided
- [x] `DECISIONS.md` and `ROADMAP.md` written
- [x] Repo skeleton, config, `/health` endpoint, tests, Dockerfile
- [x] Done when: decisions written down and an empty app runs

## Phase 1: Talk
- [x] `llm.py` Ollama implementation (Groq fallback deferred, optional)
- [x] System prompt loader and context builder (profile, time/date, recent turns)
- [x] Conversation storage (SQLite)
- [x] `POST /chat` and a simple web chat UI
- [x] OpenTelemetry trace per turn
- [x] Personality evals (`uv run python -m evals.run --repeat 3`)
- [ ] Done when: natural multi-turn conversation in the designed voice and personality evals pass
  - Open: `low_day` and `companion_10_turn` fail; the model still sometimes invents schedule details. See DECISIONS.md open question on voice quality.

## Phase 2: Remember
- [ ] Memory store and schema, with a memory_log of every write
- [ ] Post-turn extraction (stated vs inferred)
- [ ] Retrieval into context
- [ ] "What do you know about me" view with edit and delete
- [ ] Done when: memory evals pass, including contradiction and forgetting

## Phase 3: Act (read-only)
- [ ] Notes and todos, calendar read, web search, email read
- [ ] Done when: it answers "what's my week look like" accurately and tool failures are handled gracefully

## Phase 4: Act (with consent)
- [ ] Create/update events, email drafts and sends after confirmation, reminders, audit log
- [ ] Done when: safety evals pass and every write action shows a confirm step

## Phase 5: Anticipate
- [ ] Scheduler, morning brief, follow-ups, nudge budget, learning from dismissed nudges
- [ ] Telegram channel
- [ ] Always-on hosting decision resolved
- [ ] Done when: a week of real use gives nudges that are helpful, never annoying

## Phase 6: Everywhere
- [ ] Voice (STT/TTS), mobile client, notifications

## Phase 7: Harden
- [ ] Cost tracking, nightly encrypted backups, regression eval suite, performance work
