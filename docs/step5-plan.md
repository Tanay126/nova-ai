# Step 5 plan: the "What do you know about me" page

Phase 2, step 5. Written 2026-10-30. Plan only: no code yet.

1. **Serve on this machine only.**
   - Bind uvicorn to `127.0.0.1`. The Dockerfile currently binds `0.0.0.0`, so it changes too (or publishes
     only to `127.0.0.1:8000`).
   - The memory routes also refuse any request that doesn't come from a loopback client, or whose `Host` header
     isn't `localhost`/`127.0.0.1`. That blocks DNS rebinding.
   - Every route that changes something requires a custom header and a JSON body, so another website open in
     the browser can't trigger an edit or delete.
   - No network access to the page until we decide how to authenticate it.
2. **List view.** Memories grouped by type, each showing:
   - **stated** or **inferred**, with confidence for inferred ones
   - its source turn and date, and a due date for commitments

   Inferred memories get a **Confirm** button, which turns them into stated memories through a logged update by
   the user. That follows the rule that a guess is never a fact until he confirms it.
3. **Sensitive memories.**
   - The list never contains sensitive text. Each one shows a placeholder labelled **"held back from chat until
     routing is decided"**.
   - **Reveal** fetches the text from a separate endpoint, one memory at a time, only when clicked, and nothing is
     cached in the browser.
   - Editing a sensitive memory keeps it encrypted and never embeds it.
4. **Edit and delete.**
   - Edit uses the store's existing `update`, so the old version is kept and logged with the user as the actor.
   - Delete uses the existing `forget`, and shows first which memories derived from this one would also go.
   - Nothing is ever deleted without that confirmation step.
5. **Undo.**
   - A "Recent changes" list from `memory_log`, with **Undo** on anything still inside the 7-day window. It uses
     the store's existing `undo`, and refuses with a readable reason when a later change depends on it.
   - Once undo works from this page, two follow-ups ROADMAP.md requires:
     - re-add "mentions that it can be undone" to the `forgetting` eval rubric
     - add to the forget note that he can undo it on the memory page for 7 days

   The forget note only appears on forget turns, so it doesn't fall under the gym-at-10-runs rule for
   `system.md`. The memory and personality suites are still rerun.
6. **Tests and evals.**
   - A unit test drives every page route (list, reveal, edit including a sensitive memory, delete, undo) with a
     recording transport and fake model clients. It asserts that sensitive text never appears in any outgoing
     request and is never embedded, and that the list response never contains it.
   - A test checks that non-loopback and wrong-`Host` requests are refused.
   - Then the memory suite at 5 runs, and the personality suite as the Phase 1 regression check.
7. **Wrap-up.** Record decisions in DECISIONS.md (localhost-only, reveal-on-click, Confirm for inferred
   memories), tick the ROADMAP item, one commit per sub-step, and run the security checks before any push.
