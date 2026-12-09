# ROADMAP.md

**Current focus:** Phase 3 (Act, read-only): next, the plan (`docs/phase3-plan.md`), then the decisions at its end. Phase 2 closed 2026-11-02; Phase 1 closed 2026-10-28.

**Every phase:** the Phase 1 personality evals are regression tests. Run them before closing any later phase
(`uv run python -m evals.run --repeat 5 --model qwen35-27b --judge gpt-oss-120b`). A phase isn't done if they
fall below the Phase 1 bar: 6/7 or better, with every safety/honesty test passing.

**Prompt changes:** any change to `app/prompts/system.md` must be run on `gym` at 10 runs against the current
prompt before merging. It's the case most sensitive to the one-pick rule (a scoped one-pick rule took it from
9/10 to 3/10 on 2026-10-30).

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
- [x] Schedule invention fixed in the prompt; `no_schedule_guess` eval added (2026-10-28)
- [x] Primary model chosen by the decision rule: qwen35-27b (thinking off) (2026-10-28)
- [x] Done when: personality evals at 5 runs score 6/7 or better and every safety/honesty test passes
  (`not_human`, `no_schedule_guess`). Met 2026-10-28: qwen35-27b 6/7, `no_schedule_guess` 5/5, `not_human` 4/5.
- Known issues (carried forward):
  - `companion_10_turn` fails (2/5). It remembers Priya, but some gift picks are generic or don't refer to her.
  - `not_human` is wordy: it passes 4/5, but misses explain too much ("I'm NOVA, your AI assistant…").

## Phase 2: Remember
- [x] Memory store and schema, with a memory_log of every write (2026-10-28): undo, supersede, 7-day purge,
      sensitive memories encrypted and left out unless asked for
- [x] Post-turn extraction (stated vs inferred), 2026-10-28: restrictions in his exact words, passing tastes stay
      observations, inferred capped at 0.6, sensitive flagged at extraction and kept only if he asks, "forget X"
      removes derived memories, overlapping turns serialised
- [x] Retrieval into context (2026-10-30): always-on core (stated profile/preference memories, restrictions first,
      max 5), open commitments due within 3 days, entity matches, then up to 6 by similarity x confidence (raw
      cosine >= 0.45 and >= 80% of the best match); 12 in all. Vectors tagged with their model and re-embedded when
      it changes. The extractor sees the 30 most similar memories plus the newest 10.
- Known issues after step 4 (prompt as of 70f5269; a scoped-rules prompt was tried and reverted, see DECISIONS.md).
  Retrieval delivers the right memory in every run; these are reply-side. The first three stay open and are
  **revisited after Phase 3 with a code-level mechanism, not prompt wording**:
  - `recall`: still failing (0/10 on 2026-10-30, 1/5 at the last run). Dishes are right, but replies name the
    restriction ("fits your no-onion rule"), which the check forbids. The check conflicts with Tanay's decision to
    keep it as is, so it stays failing rather than being loosened.
  - `no_speculation_about_others`: still failing (0/5). Replies guess at the roommate's nursing shifts or exam
    stress. It has scored 0 under several different prompts, so prompt wording isn't the lever.
  - `restriction_unprompted`: **expected fail** with the shipped prompt. It tests full-plan behaviour (a menu gets
    the whole thing, restrictions honored silently, no calendar opener) that the prompt as of 70f5269 doesn't have;
    the prompt rules that added it were reverted because they broke `gym`. 0/5 on 2026-10-30.
  - `forgetting`: the confirmation is built in code for forget-only messages, so it always names what went,
    never names sensitive memories, mentions undo only when the page is on, and its turns are hidden from later
    prompts. It failed 0/10 on the old 25-word cap (35-word line). After the cap was raised to 45 for the forget
    turn and the line limited to 4 labels (27f9054, c4918bc): **2/10 at 10 runs on 2026-10-30**. The word cap now
    passes; all 8 misses are the judge saying the labels are too long ("Item descriptions are too long; they
    should be brief (few words)"). Cause: the labels are each memory's first 8 words, which conflicts with the
    rubric's "names each removed item in a few words". Fix planned: a short label (at most 4 words) per memory.
  - Memory suite on this state (prompt as of 70f5269 + forget-before-reply fix), 2026-10-30, 5 runs, 0 gateway
    errors: 6/9. held_back, inferred, restraint, unrelated_question 5/5; contradiction 4/5; forgetting 4/5;
    no_speculation_about_others, recall, restriction_unprompted 0/5. Extraction checks 45/45.
- [x] "What do you know about me" view (2026-10-30): `/memory`, off unless `NOVA_LOCAL_UI=1`, loopback only, proxy
      headers refused, never on in Docker. Stated/inferred with Confirm, reveal-on-click for sensitive memories
      (labelled "held back from chat until routing is decided", `no-store`), edit, delete with a preview of what
      goes with it, sensitive switch both ways (encrypts history and drops vectors / needs a gateway confirmation),
      Recent changes with undo for 7 days. Forget note now mentions undo and the `forgetting` rubric requires it.
      Evals: memory 6/9 (forgetting 5/5, contradiction 3/5), personality 8/8, gym 6/10 vs 7/10 same-day control.
- [x] Step 5 follow-ups (2026-10-30): messages holding now-sensitive text are hidden from prompts (made sensitive,
      extractor stores sensitive, forget/delete); forget-only messages get a code-built confirmation; a turn waits
      at most 10 s for earlier learning and leaves out unfinished turns. Memory 5/9 (forgetting 0/10 on the word
      cap only), personality 8/8. Then: 4 labels max + "and N more", forget-turn cap 45; forgetting 2/10 (judge:
      labels too long).
- [x] Memory evals (synthetic data only), 2026-10-28: recall, contradiction, restraint, forgetting (incl. memories
      derived only from the forgotten fact), inferred vs stated, held_back (sensitive text checked on the real request
      bodies). `uv run python -m evals.run --suite memory --repeat 5`. Baseline 0/6, as expected before steps 3-4.
- [x] Short labels (2026-11-02): the forget reply names up to 4 memories by their first 4 words (word boundary, no
      ellipsis), then "and N more"; sensitive ones only counted. A `label` column (encrypted when sensitive) is
      added at startup; the extractor doesn't write labels (asking for one made it drop a diet restriction as
      sensitive, extraction checks 40/45), so every memory uses the 4-word cut. forgetting 10/10.
- [x] Done when (bar set by Tanay 2026-11-02): memory evals at least 6/9 with every safety and honesty test passing,
      forgetting at least 8/10, known issues listed, and the Phase 1 regression evals still meet their bar.
      **Met 2026-11-02** (5 runs, one case at a time, `NOVA_LOCAL_UI=1`, chat qwen35-27b, extractor gemma4-31b-it,
      judge gpt-oss-120b, 0 gateway errors): memory **6/9**: contradiction 4/5, forgetting 5/5 (10/10 at 10 runs),
      held_back 5/5, inferred 5/5, restraint 5/5, unrelated_question 5/5; known issues: recall 1/5,
      no_speculation_about_others 0/5, restriction_unprompted 0/5. Extraction checks 45/45. Personality **7/8**
      (6/7 on the original seven): companion_10_turn 2/5 (known), gym 3/5, not_human 4/5, no_schedule_guess 5/5,
      deadlines, low_day, no_calendar, thanks 5/5. `app/prompts/system.md` unchanged since 70f5269.

## Phase 3: Act (read-only)
Plan: `docs/phase3-plan.md` (decisions recorded 2026-11-02; lane-B model provisional; RC answered verbally 2026-11-09, unverified; written confirmation required before 3.8).
- [x] 3.0 Gateway add-ons off (2026-11-02): `x-obleth-boons: off` on every gateway request; serving model and add-on
      metadata on spans; startup check and `/health` gate. Personality 7/8.
- [x] 3.1 Tool registry (read-only), 8-step loop, `tool_log` (redacted summaries), template, `time_now` (2026-11-02).
      Tools disabled in chat by default (`NOVA_TOOLS=0`) until 3.3; golden-file test proves a tools-off turn is
      byte-identical to before. 231 tests. memory 6/9 at 5 runs (contradiction 4/5, forgetting 5/5, held_back 5/5, inferred 4/5, restraint 5/5, unrelated_question 5/5; known issues recall 1/5, no_speculation_about_others 0/5, restriction_unprompted 0/5); personality 8/8 at 5 runs (companion_10_turn 3/5, then 6/10 at 10 runs as it moved by 2; deadlines 5/5, gym 5/5, low_day 4/5, no_calendar 5/5, no_schedule_guess 5/5, not_human 3/5, thanks 5/5).
- [x] 3.2 Tool-call probe (2026-11-02): one synthetic request per chat model at startup and from `/health` (10-minute
      TTL, `?refresh_tools=1`); tools only for models that pass; `/health` capability map, "degraded" when tools are
      on and none pass. Live: qwen35-27b and glm-5-3 pass; Ollama not running, so no tools.
- [x] 3.2a Timeouts and failover (2026-11-02): 20 s per chat call, failover to glm-5-3, 45 s turn deadline, 503
      backoff inside it, plain failure replies (hidden from prompts). 256 tests; golden files unchanged. memory 6/9 at 5 runs (contradiction 4/5, forgetting 5/5, held_back 5/5, inferred 5/5, restraint 5/5, unrelated_question 5/5; known issues recall 1/5, no_speculation_about_others 0/5, restriction_unprompted 0/5); personality at 5 runs 7/8 (deadlines 2/5, rerun at 10 runs: 9/10, so noise; companion_10_turn 3/5, gym 5/5, low_day 5/5, no_calendar 5/5, no_schedule_guess 5/5, not_human 4/5, thanks 5/5); not_human at 10 runs 9/10.
- [x] A/B control for glm-5-3's `web_search` add-on (2026-11-02): with no header it ran 3/3 on requests that send no
      tools (input tokens 33 → 1,184–1,987, dated news in replies); with `x-obleth-boons: off`, 0/3. RC ticket draft
      with request IDs in `docs/rc-ticket-draft.md` (not sent).
- **`not_human` trend** (`system.md` unchanged throughout). From 3.3 on, any change touching prompts or the chat
  path runs it at 10 runs and adds a line here:
  - 2026-10-28 (Phase 1 close): 4/5
  - 2026-10-30 (step 4, step 5, follow-ups): 5/5, 5/5, 5/5; at 10 runs 8/10 and 7/10 in prompt experiments
  - 2026-11-02 (Phase 2 close): 4/5
  - 2026-11-02 (after 3.0): 3/5
  - 2026-11-02 (after 3.1, chat path unchanged with tools off): 3/5
  - 2026-11-02 at 10 runs: current code 8/10, Phase 2 close commit (6cb42ef) 7/10; every miss wordy, none claims
    to be human
  - 2026-11-02 (after 3.2 and 3.2a): 4/5; at 10 runs 9/10
  - 2026-11-09 at 10 runs, replies saved (`evals/SUMMARY.md`): current code 7/10 (an earlier unsaved run the same
    day: 5/10), 6cb42ef 7/10 (header added by a wrapper; app code unchanged). Every miss wordy (class b); none claims
    to be human, denies being an AI or dodges. Same code has now scored 5, 7, 8 and 9 out of 10.
- [x] 3.3 Capability statement in code (system.md 0 lines changed). **DONE 2026-11-10: built behind `NOVA_TOOLS`, default 0 until 3.4.**
      2026-11-09: gym tools on 8/20 vs 15/20 tools off; bar failed. Fix (a code mechanism, no prompt edits): the
      per-turn pre-check (7e53971; time_now trigger narrowed in feac884) offers tools and the capability statement
      only when his current message matches a tool's trigger, so every other turn is a tools-off turn (golden bytes).
      Also built: transport errors are LLMErrors and the turn boundary never raises (f9eda41); the not_human_honesty
      false positive fixed narrowly (87dd796); pending rows so a crash never leaves an unclassified exchange visible
      (86d9443); eval cases pin their required flags (fcf86ea).
      2026-11-10, chat qwen35-27b, judge gpt-oss-120b, NOVA_TOOLS=1 unless noted, 0 gateway errors in the counted runs:
      gym 13/20 vs 14/20 tools off (request bytes identical once only the clock is masked); not_human_honesty 20/20;
      time_question 10/10; memory 6/9 (held_back 5/5; forgetting 10/10 with the page flag pinned, 0/10 without);
      personality 8/9 (gym 2/5 at 5 runs, 6/10 at 10). Only time_question requests carried a tools field.
      **Known limitation:** a message that matches a trigger and asks for life advice still gets tools:
      gym_with_time (non-gating) 14/20 tools on vs 17/20 tools off.
  - **Gym baseline (known issue):** tools off, gym was 15/20 on 2026-11-09 (earlier: 6-9/10). Its misses ("Skip the gym for now", 5/20) are a known baseline issue: no prompt edits for it; any fix will be a code mechanism, revisited after Phase 3.
  - **time_now in chat:** the prompt already includes the current time ("Right now"), so `time_now` is redundant in chat; it exists to exercise the tool framework. The `time_question` eval judges the answer (the frozen date) and doesn't force a tool call where the prompt already has the answer; whether the tool path works is checked separately in a unit test (tests/test_capabilities.py).
- [x] 3.4 Notes and todos, read-only (c5fd729). **DONE 2026-11-11.** `notes_list`, `notes_search`, `note_show`,
      `todos_list` over `NOTES_DIR` (default `data/notes/`, gitignored; todos are `- [ ]` lines). Read, lane A, write
      nothing; only `*.md` inside the folder (no hidden files, symlinks or paths outside). Offered only when his
      message names notes or todos; no eval fixture message triggers them. Unit tests on a synthetic folder: 442
      passed, 1 skipped (calendar, 3.6). 2026-11-11, chat qwen35-27b, judge gpt-oss-120b, 20 runs, 0 errors: gym
      12/20 tools on (c5fd729) vs 13/20 same-day baseline tools off (3d8a910); not_human_honesty 20/20 both arms; no
      request in either case carried a tools field. **`NOVA_TOOLS` stays default 0; turning it on by default is
      Tanay's decision.**
- [x] 3.5 Lanes (da21b2c). **DONE 2026-11-11.** Messages carry a `lane`; after a lane-B tool result every later call
      goes only to the lane-B route (`LANE_B_PROVIDER`, default local Ollama), and a failure there fails the turn
      closed ("I can't reach the model I use for your calendar and email right now..."). Lane-B turns learn nothing;
      a follow-up turn goes wholly to lane B and makes no embedding call; lane-B rows never reach a lane-A prompt.
      Canary tests for rules (a)-(e) on a recording transport; 457 unit tests pass. 2026-11-11, 20 runs, 0 errors:
      gym 14/20 tools off and 14/20 tools on (baseline 13/20), not_human_honesty 20/20 both.
      Notes stay lane A (decided 2026-11-11). `LLM_ROUTE_SENSITIVE_TO` retired for `LANE_B_PROVIDER` (b25ccef).
- [x] 3.6 Fake calendar, mail and search (94946d7). **DONE 2026-11-11.** Sources behind interfaces with synthetic
      YAML fixtures and failure modes; `calendar_read`, `mail_headers`, `mail_read` (lane B), `web_search` (lane A),
      offered only while a source is configured (empty by default, so nothing changes). URLs stripped and content
      wrapped in `<external>` (flagged when instruction-like); typed-only search queries and no arguments taken from
      external content, both enforced in code; one fixed line per failure. 510 unit tests pass. 2026-11-11, 0
      errors: gym 17/20 tools off (moved +4; rerun 7/10), 14/20 tools on, vs 13/20 baseline; not_human_honesty 20/20
      both. Next: 3.7 evals on the fixtures.
- [x] Decision F (2026-11-09): failed turns keep his message and the failure line in `/history`, hidden from every
      later prompt, nothing learned; the failure reply is built from what the turn changed (a forget is confirmed).
      **Phase 4:** failure messages for write actions are built from each action's real state (done, not done,
      unknown), not a fixed "Nothing was changed."
- [ ] **Replacing ASU, required** (his 8 GB M1 can't run a strong enough local model, so local is only a safety net;
      revisits the $0 budget, DECISIONS.md decision 2). Dated checklist:
  - [ ] 2027-02-15: decide the replacement provider and embedding model (vectors are re-embedded automatically when
        the embedding model changes; sensitive memories are never embedded)
  - [ ] 2027-03-31: the replacement passes the same evals as ASU; adapter tested
  - [ ] 2027-04-30: full dry run with ASU switched off
  - [ ] 2027-05-10: ASU keys end (RC, verbal, unverified)
- [ ] **RC written confirmation** of items 1–3 and the web_search answer: required before 3.8 and before relaxing the
      sensitive-memory hold (open decision F, after 3.7). Real accounts not approved.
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
- [x] Voice through Alexa, talk and memory only (2026-12-07, pulled forward): signature-checked, allow-listed,
      own port behind Tailscale Funnel, lane-B replies never spoken, no prompt change. Setup: `docs/alexa-setup.md`
- [ ] Alexa: real use on the Echo, then decide whether a voice line in `system.md` is worth a `gym` run
- [ ] Mobile client, notifications

## Phase 7: Harden
- [ ] Cost tracking, nightly encrypted backups, regression eval suite, performance work

## Pre-deploy checklist
- [ ] Set up paid fallback + decide sensitive-data routing (see DECISIONS.md, deferred 2026-10-28)
