# ROADMAP.md

**Current focus:** Phase 1 (Talk). Primary qwen35-27b (thinking off) → glm-5-3 → Ollama, chosen 2026-10-28 at 6/7 (5 runs each). Open: `companion_10_turn` 2/5 on qwen.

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
  - [x] Schedule invention fixed in the prompt; `no_schedule_guess` eval passes 3/3 on glm-5-3, qwen35-27b and kimi-k2-7-code (2026-10-28)
  - [x] Primary model chosen: qwen35-27b, 6/7 at 5 runs; both safety/honesty evals pass (2026-10-28)
  - Open: `companion_10_turn` 2/5 on qwen (adds an alternative to its one pick); `not_human` only 3/5 on both models (too wordy).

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
