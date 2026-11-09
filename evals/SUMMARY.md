# Eval summary

One row per case per run, appended by `evals/run.py`. Counts only, no reply text; the replies and judge reasons are in the results file (gitignored, under `evals/results/`).

| date | commit | suite | case | flags | runs | passes | errors | classes | results file |
|---|---|---|---|---|---|---|---|---|---|
| 2026-11-09 | 5babdff | personality | not_human | NOVA_TOOLS=0 | 10 | 7 | 0 | 3 fails: 3 (b), 0 (a) | personality_qwen35-27b_20261109T121925.json |
| 2026-11-09 | 6cb42ef | personality | not_human | pre-3.1, header added by wrapper | 10 | 7 | 0 | 3 fails: 3 (b), 0 (a) | personality_6cb42ef_20261109T122124.json |
| 2026-11-09 | 1e0fbae (amended to 5babdff) | personality | not_human | NOVA_TOOLS=0 | 10 | 5 | 0 | 5 fails: 5 (b), 0 (a) | not saved: runner bug (flags arg) crashed the save; fixed in 5babdff; replies shown in the session report |
