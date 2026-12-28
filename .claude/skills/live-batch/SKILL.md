---
name: live-batch
description: Use when asked to run today's live LLM batches for agentchaos, add new live runs, or refresh the README live results. Runs one batch per provider on fresh seeds, recomputes every hand-written number in the README findings from the results database, refreshes the live screenshots, tests, commits and pushes.
---

# Live batch routine

Adds real-model runs to the results database and brings the README up to date
with them. Every number in the README must come from the database, never from
memory or an earlier conversation.

## 0. Preconditions (stop if one fails)

- Work in `~/code/agentchaos`. If the session started in `~/Documents/agentchaos`
  (the stale iCloud copy), say so and use `~/code/agentchaos` for every command.
- `git status` is clean and `main` is level with `origin/main`.
- Provider keys exist in `.env` (check with values masked:
  `sed -E 's/(KEY=).+/\1<set>/' .env`). Never print a key.
- Live mode stays off in `.env`; enable it per command with
  `AGENTCHAOS_LIVE_MODE_ENABLED=true`.

## 1. Pick seeds

Read the per-model lines in README.md (`grep -n "runs in [0-9]* batch" README.md`).
Each lists the seeds already used. Use the next unused block of 3 for Gemini and
Groq (e.g. 500-502, then 600-602), and the next unused seeds for a model with
fewer runs. New seeds sample new orders and faulted steps (D55).

## 2. Run batches one at a time

They share one SQLite database and batch ids come from the run count, so never
run two at once. Write every command out in full: in zsh, `for spec in "groq 3 500"`
does not split into arguments and runs nothing.

```
cd ~/code/agentchaos && export PYTHONPATH=src AGENTCHAOS_LIVE_MODE_ENABLED=true
.venv/bin/python -m agentchaos.live smoke --provider gemini --runs 3 --seed <S> 2>&1 | tail -25
.venv/bin/python -m agentchaos.live smoke --provider groq --runs 3 --seed <S> 2>&1 | tail -25
.venv/bin/python -m agentchaos.live smoke --provider openrouter --runs 2 --seed <S> 2>&1 | tail -25
```

Run them in the background (one Bash call, sequential) and wait for the
notification. `--runs 3` = 3 faults x 2 control settings x 3 seeds = 18 runs.

Read the output and handle:
- **Daily quota (Groq 429 with a long Retry-After):** one run is cut short and the
  batch stops (D58). Fine; that run is excluded automatically.
- **Health check fails (e.g. Nemotron HTTP 404 upstream):** retry once later. Never
  swap in a different model under the same provider name (D50). Say in the
  README that the model got no new runs and why.
- **`AgentCrashed`:** a harness bug (D61). Stop the routine, investigate, fix
  test-first, then resume.

## 3. Recompute the findings

```
.venv/bin/python .claude/skills/live-batch/scripts/findings.py data/results/results.db
.venv/bin/python .claude/skills/live-batch/scripts/references.py data/results/results.db
```

(Both with `PYTHONPATH=src`.) `findings.py` prints, from counted runs only
(provider-aborted runs excluded, as in the README statistics):
lost-response behaviour per model and step, duplicate-delivery outcomes, outage
beliefs and token ranges, controls-on maxima, model-output errors, aborted runs
per batch, cost and latency ranges, garbled-id notifications and swallowed or
refused dedupe calls. `references.py` checks every confirmed order points at its
own live records. Both count each run by its current verdict from
`agentchaos.results.verdicts`, the same function the README tables, API and UI
use, and print the stored verdict beside it where a newer invariant changed it
(D67).

Then:
1. `make live-report WRITE=README.md` regenerates the tables between the
   `live-report` markers.
2. Update every hand-written number below the tables ("What the models actually
   did", cost, latency, cut-short runs, Limitations: runs per scenario and seeds
   per model) to match the script output. Change only the numbers unless a
   finding no longer holds; if one stops holding, rewrite it and say so.
3. `grep -n -E "[0-9]+ (of [0-9]+ )?runs" README.md` and check each hit against
   the output. Look for counts that quietly included excluded runs.

## 4. Screenshots

`make screenshots-live` (needs Playwright Chromium: `cd web && npx playwright install chromium`).
Open both `providers-live-*.png` and check the per-model totals match the
README and that no key, masked or not, appears.

## 5. Check, commit, push

- `make lint` and `PYTHONPATH=src uv run pytest -q` pass.
- One commit, `docs: add the seed-<S> live batches ...`, body naming each batch id,
  runs counted and excluded, and anything that stopped holding. No co-author or
  AI attribution. Stage explicit paths (README.md, the two screenshots).
- Push to `main` (allowed once tests pass), then
  `gh run watch <id> --repo WahajAli14/Agentchaos --exit-status` and report
  each job's result.

## Report

Per model: runs added, seeds, anything cut short or skipped and why, which
findings changed, CI result. State what still needs the user (e.g. a model
that stays unavailable).
