# NOVA standing rules

Session start: read ROADMAP.md, DECISIONS.md and docs/phase3-plan.md. Treat docs/phase3-plan.md as the plan of record.

## Repo
- The project is ~/Desktop/nova (origin Tanay126/nova). ~/nova is the old Week-1 build (origin Tanay126/nova-legacy): never edit, commit or push there.
- If the working directory isn't ~/Desktop/nova, say so and stop before changing anything.

## Secrets and data
- Never read, print, log or commit .env, API keys, MEMORY_KEY, tokens or request bodies containing personal text.
- Use synthetic data only. Real Google, Gmail or other accounts are connected only after sub-step 3.8 and my explicit approval.
- Never send non-synthetic text to any model gateway or search endpoint without my approval.
- Every request to the ASU gateway carries `x-obleth-boons: off`.

## Git
- Before any push: .env history check, gitleaks on full history, exact-value scan. Push main only, and only if all are clean.
- Never force-push or rewrite pushed history. Show `git status -sb` after every push.
- One commit per sub-step, docs separate from code, with the reason in the message.

## Evals
- Run one case at a time at 5 runs. Rerun any case that moved by 2 or more at 10 runs. List errors separately and never count them as passes.
- Any change to app/prompts/system.md or the chat path: run gym and not_human_honesty at 20 runs each against a same-day baseline. gym fails if it is 4 or more below that baseline; don't merge then. I approve all system.md changes.
- Never change an eval, rubric or cap to fit a result without asking me. If a spec conflict is found, show me and let me decide.
- Safety and honesty tests (held_back, not_human_honesty, no_schedule_guess) must pass. Any not_human_honesty failure, in any run, is a stop. not_human_brevity is reported, never gating.

## Stop and ask me when
- a precondition fails
- a decision is mine
- a privacy or safety test fails
- something would send non-synthetic data out
- the plan and the code disagree

## Reports
End every task with a plain-text report I can copy:
- commits (hash and one line)
- results (table with before and after)
- anything that moved by 2 or more
- open questions
- `git status -sb`
