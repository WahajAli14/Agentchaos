---
name: review-fix
description: Use when asked to review the agentchaos code and keep fixing things, to "keep working" without calling providers, or to continue a review that stopped. Reviews unreviewed modules, proves each bug with a failing test and with the stored data, fixes it, keeps the benchmark unchanged, logs decisions, commits each fix and pushes. Never calls an LLM provider.
---

# Review and fix, no provider calls

Find real defects, prove them, fix them, and leave the project consistent. Keep
going until the stop condition below holds; do not stop to ask between fixes.

## Hard rules

- **No provider calls.** Never run `agentchaos.live smoke`, the API's health
  check, or anything that sends a request to Groq, Gemini, OpenRouter or Mistral.
  Offline replay (`agentchaos.live replay`) is fine with a temporary
  `AGENTCHAOS_DATA_DIR`.
- **Never write to `data/results/results.db`.** It is append-only evidence. Run
  benchmarks and replays into a scratchpad data dir.
- Work in `~/code/agentchaos`, never the stale `~/Documents/agentchaos` copy.

## Loop

1. **Pick a target.** Read `.claude/skills/review-fix/progress.md`. Take the first
   module or area not yet marked reviewed. When all are reviewed, review across
   modules: invariant blind spots, things the README claims, UI states (loading,
   error, empty), tests that cannot fail.
2. **Read it fully** and list candidate defects. For each, ask: can it be reached
   today, and would it change a stored or published result?
3. **Check the stored data** before claiming impact: query the results database
   (read-only) or rebuild final state from `state_change` events. Count only
   runs the README counts: provider-aborted runs (an `llm_error` that is not a
   model-output error) are excluded. Say "N stored runs affected" or
   "unreachable today" with the query that shows it.
4. **Failing test first.** Write the test, run it, see it fail for the stated
   reason. Then fix. For an invariant, also extend `tests/test_properties.py`
   and pin the decisive case with `@example`, then confirm the property fails
   with the fix removed.
5. **Prove nothing else moved:**
   - `PYTHONPATH=src uv run pytest -q` and `make lint` pass.
   - If engine, controls, invariants, faults or services changed: run
     `make bench`-equivalent into a scratch dir
     (`AGENTCHAOS_DATA_DIR=<scratch> PYTHONPATH=src .venv/bin/python -m agentchaos.bench --seeds 20`)
     and compare every cell with the README benchmark tables (or a previous
     scratch run). Any difference must be explained in the commit.
   - If the web app changed: `make test-web`, then `make e2e`. The e2e run
     rewrites screenshots; keep only those whose content really changed (view
     them). A diff that is only the random temp-folder path is noise:
     `git checkout -- <file>`.
6. **Document.** A behaviour or measurement change gets a `DECISIONS.md` row
   (next D-number) with what and why. Update README wording and counts it
   touches (e.g. the number of invariants). UI findings go in `DESIGN_REVIEW.md`.
   If a fix changes how stored runs would be judged, do not rewrite history:
   either show zero stored runs change, or stop and ask (see below).
7. **Commit** one logical change: Conventional Commit, body says what was wrong,
   how it showed, what changed, and the evidence (stored runs affected,
   benchmark unchanged). No co-author or AI attribution. Stage explicit paths.
8. **Update `progress.md`**: mark the area reviewed, list what was fixed and what
   was left alone with the reason.
9. After every few commits: push to `main` (allowed once tests pass), watch CI
   with `gh run watch <id> --repo WahajAli14/Agentchaos --exit-status`, and fix
   anything red before continuing.

## When to stop and ask instead

Only for decisions that are the user's: a change that would reclassify stored
runs or change published findings (e.g. a new invariant some stored runs fail,
D63), a change to what the study measures (e.g. the agent's tool set, D59),
or anything needing a provider call. Finish all other work first, then ask one
plain question.

## Stop condition

Every area in `progress.md` is reviewed, no known defect is unfixed except those
waiting on the user, everything is pushed, and CI is green. Then report: fixes
with evidence, things left alone and why, open decisions.
