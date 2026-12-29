# Design review

Screenshots in `docs/screenshots/` are taken by Playwright (`make e2e`) from the
real API after a real 20-seed benchmark (360 stored runs). No fixture data.
Each screen was captured in dark and light and reviewed against spec section 4.

## Round 1 findings and fixes

| # | Screen | Finding | Fix |
|---|---|---|---|
| 1 | Benchmark | Charts encoded outcome by colour only; no legend. | Added a legend row using the same icon + label badges as the tables. |
| 2 | Scenarios | Detail pane was a single narrow column with a large empty area. | Added a second column: the latest benchmark batch for the selected fault (real counts, each row links to its runs) and the workflow steps the fault can hit. |
| 3 | All | Page titles were bare nouns ("Runs", "Benchmark"). | Titles now say what the screen holds, e.g. "Benchmark: fault type × controls config". |
| 4 | Run detail | "Run started" row dumped the order as raw JSON and wrapped badly. | Rendered as a sentence: quantity × SKU at price for customer. |
| 5 | Benchmark | Chart y-axis reserved 230px, squeezing the bars. | Reduced to 200px. |
| 6 | Tokens | Dark-theme violation red was below 4.5:1 on the raised surface (caught by the contrast test). | Lightened `--violation` in the dark theme. |
| 7 | Run detail | Timeline grid used an arbitrary Tailwind value (caught by the design lint). | Moved to a named grid token in `tailwind.config.ts`. |
| 8 | Scenarios | Evidence table overflowed its column at 1440px. | Fixed table layout with wrapping outcome labels. |

## Checks that are automated

- `web/scripts/lint-design.mjs` fails the build on gradients, blur, radius above
  6px, heavy shadows, indigo/violet/purple/fuchsia classes, emoji, arbitrary
  Tailwind values, long or bouncy animation, and raw hex outside `tokens.css`.
- `web/src/lib/tokens.test.ts` computes WCAG contrast for every text and outcome
  colour on every background, in both themes, and requires 4.5:1.
- `OutcomeBadge.test.tsx` requires every outcome to have its own icon and label.
- The Tailwind theme is replaced rather than extended, so default palettes,
  large radii and shadows do not exist as classes.

## Per-screen verdict: would a senior SRE trust this?

- **Run detail (hero):** yes. Three lanes share one time axis; the fault row is
  marked and says what the agent was told and what the databases show; the
  verdict states what the agent reported against what is true.
- **Benchmark:** yes. A plain matrix of counts with the denominator in every
  cell, a delta table, and charts whose titles are the question they answer.
- **Runs:** yes. Dense 32px rows, sortable, filter state in the URL.
- **Scenarios:** yes after fix 2.

## Round 2: Invariants, Providers, Settings, keyboard

| # | Screen | Finding | Fix |
|---|---|---|---|
| 9 | Invariants | Example-records table overflowed the pane; long JSON did not wrap. | Fixed table layout, detail column breaks anywhere. |
| 10 | Providers | Disabled providers showed no model or priority and sorted last in arbitrary order. | Disabled rows keep their configured model and priority; the table is in routing order. |
| 11 | Runs | Keyboard cursor used stale state when keys were pressed quickly. | Cursor position kept in a ref; covered by an end-to-end test. |

Verdicts: Invariants and Providers read as operational tables and pass.
Settings is a plain read-only table; acceptable, not a showcase screen.

## Round 3: Providers with stored live runs

Captured by `make screenshots-live` (`providers-live-*.png`): the real API on a
read-only copy of the local results database, with every provider key blank, so
the live-model tables show every stored live run and no key, masked or not,
can appear.

| # | Screen | Finding | Fix |
|---|---|---|---|
| 12 | Providers | The per-model totals dropped the "smoke test, not statistically meaningful" label once a model passed 20 runs, so Gemini's n=82 read like a measured rate. The total mixes scenarios and each scenario has 3–20 runs. | Every live model row is labelled a smoke test, whatever its n. |
| 13 | Providers | Long per-model notes (excluded and model-output-error runs) wrap to four lines in the Sample column. | Accepted: the wording is what makes the exclusions auditable. |

Verdict: passes. Each model's outcomes are compared one scenario at a time, and
the denominator sits next to every count.

## Round 4: Scenarios evidence panel

| # | Screen | Finding | Fix |
|---|---|---|---|
| 14 | Scenarios | While the benchmark was still loading, or if the request failed, the evidence panel said "No benchmark runs for this scenario". The light screenshot had shown that false empty state since it was first taken, because the test only waited for the Run button. | Loading shows a skeleton and a failed request shows the error with a retry. The screenshot test now waits for the evidence table. |
| 15 | Scenarios | `idempotency_client_only` ran into the next column at 1440px (listed as a known gap). | Config names wrap at underscores only (`<wbr>`), so no arbitrary Tailwind value is needed. |

## Round 4: Runs, run detail and timeline (2026-12-28)

Checked in a real browser (Playwright Chromium against `web/e2e/serve.sh`):
loaded, loading, empty, filtered-empty and error states, an unknown run, both
themes, reload, console and network errors.

| # | Screen | Finding | Fix |
|---|---|---|---|
| 14 | Runs | `useKeys` cancelled Enter on every element, so a focused sort header, "clear" button or link did nothing on Enter. | Enter on a focused link or button is left to the browser (unit and end-to-end tests). |
| 15 | Runs | After a mouse click a sort header keeps focus, so j/k then Enter re-activated it instead of opening the highlighted row (found in code review). | j/k take focus off the clicked control. |
| 16 | Runs | The footer read "0 runs" while loading and after an error. | It reads "loading runs" or "runs not loaded" when there is no data, and counts cached rows when a refetch fails. |

Verdict: passes. The timeline reads every stored event payload; a read-only
check of the stored results found none missing a field it uses.

## Round 5: Benchmark, Invariants, Providers, Settings (2026-12-28)

Checked in a real browser (Playwright Chromium against `web/e2e/serve.sh`):
each screen with real data in both themes, loading, empty and error states
(mocked responses), and an invalid seed count; no console or network errors.
The Providers health check was never pressed (no provider calls).

| # | Screen | Finding | Fix |
|---|---|---|---|
| 17 | Invariants | The empty state said "the five invariants"; there are seven (D60, D62). | It says "every invariant", so it cannot go stale again. |
| 18 | Benchmark, Providers, Scenarios | A failed action (Run matrix, health check, run scenario) offered "Retry", but the button only cleared the message. | The button says "Dismiss"; "Retry" stays where it really refetches. |
| 19 | All (lib/api.ts) | A 422 showed FastAPI's raw validation JSON (`[{"type":"greater_than_equal","loc":["body","seeds"],...}]`); a JSON error body without `detail` showed "undefined". | Validation errors read `seeds: Input should be greater than or equal to 1`; a body without `detail` keeps the HTTP status text. |

### Round 6 (2026-12-28): verdicts judged again (D67)

| # | Screen | Finding | Fix |
|---|---|---|---|
| 20 | Runs, run detail | A stored run can now have two verdicts: the one recorded and the one today's invariants give it. Showing only one would either hide the stored record or keep counting a run the reports no longer count. | The badge shows the current verdict with a `*` marker (tooltip and screen-reader text "judged again"); the list footer explains the marker, since a "judged again" label did not fit the Outcome column. The verdict panel shows the stored verdict, the reason and the stored explanation, and the invariants table marks an invariant checked after the run as "checked now, added after this run". |

### Round 7 (2026-12-29): live results and the Scenarios form (D73-D76)

| # | Screen | Finding | Fix |
|---|---|---|---|
| 21 | Scenarios | A step chosen for one fault stayed chosen after j/k or back/forward. The dropdown then read "chosen by seed" (or was hidden on `no_fault`) while the form still sent the old step, and the server answered 422. | The chosen step belongs to the fault it was chosen for; the form sends a step only if the fault on screen can hit it. |
| 22 | Scenarios | `r` submits the form directly, so a disabled Run button did not stop it: two presses stored two runs, and a read-only server still got a request. | The submit handler refuses while a run is in progress (a ref, so a second press before React re-renders is caught) or when the server cannot run scenarios. |
| 23 | Benchmark, Invariants | The batch picker listed live batches, which then showed cut-short runs and verified percentages. | The picker lists deterministic matrix batches only; the API refuses a live batch with a pointer to the Providers screen, and the error panel shows it. |
| 24 | Runs, run detail | A run the provider cut short had a normal outcome badge; only "Agent reported: provider_error" hinted that no statistic counts it. | The Runs list marks it with `†` (tooltip and screen-reader text say why, the footer explains the marker; a word label wrapped the narrow Outcome column, as in #20); the verdict panel says "Not counted" and why. |
| 25 | Providers | A provider out of quota looked healthy with a closed circuit; the failover empty state did not mention quota; latency mixed in our own waits. | The Reason column shows "quota exhausted, resets in ..."; the empty state lists quota; a note under the live table says what latency measures. |

## Known gaps (not fixed)

- The populated Providers screenshots come from a local database and are not
  part of CI, which has no live runs. The populated state is covered there by
  API tests.
- Screens are designed for 1280px and wider only, as specified.
