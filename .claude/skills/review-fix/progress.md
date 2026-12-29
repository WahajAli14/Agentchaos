# Review progress

Updated by the review-fix skill. One line per area: status, date, outcome.

## Backend

- [x] `llm.py` (2026-12-25): fixed: a 200 with no completion crashed the batch (e587aba).
- [x] `llm_pool.py` (2026-12-25): no defect found.
- [x] `live.py` (2026-12-25): fixed: "stopping" did not stop the batch (a7070c5); run counts below 1 refused (f49eb17).
- [x] `live_agent.py` (2026-12-25): fixed: verdict read from the first RESULT line, not the last (350f221).
- [x] `controls.py` (2026-12-25): fixed: saga escalation counted as verified without reading state (964fc4a); dedupe store replayed a response for a different request (4ef3411, D63).
- [x] `proxy.py` (2026-12-25): no defect; `response.json()` assumes JSON, which the in-process services always return.
- [x] `engine.py` (2026-12-25): fixed: agent crash left a run "running" (7545cfa, D61); run id collision across processes (dae5a31).
- [x] `metrics.py` (2026-12-25): fixed: unfinished runs counted in denominators (c73cd75).
- [x] `invariants/order.py` (2026-12-25): added invoice_amount_matches_order (D60) and confirmed_order_references_its_records (D62).
- [x] `services/base.py`, `services/orders.py` (2026-12-25): flaws are deliberate (documented); no defect.
- [x] `api.py` (2026-12-25): no defect.
- [x] `bench.py` (2026-12-25): seed count below 1 refused (f49eb17).
- [x] `services/inventory.py`, `services/billing.py`, `services/notifications.py` (2026-12-28): fixed: integers past SQLite's range raised out of billing and orders instead of a 422 (D64). Left alone: an idempotent replay keeps answering the stored `202`/`4xx` after the deferred commit settles; D9 makes that deliberate.
- [x] `faults.py`, `scheduler.py`, `clock.py`, `ids.py` (2026-12-28): no defect fixed. Left alone: `make_policy` raises `KeyError`, not `ValueError`, for an unknown fault type, but `RunConfig` refuses unknown types first, so it is unreachable. A fault that hit a tool's first attempt even when it was rejected is fixed by the owner's Phase 2 decision (D68).
- [x] `results/store.py`, `results/states.py` (2026-12-28): fixed: a seed past SQLite's range answered 500 after running the whole workflow, and a benchmark range could store a partial batch (D65). Left alone: `recorded_at` has one-second resolution, so batches finished in the same second sort by id; ordering only.
- [x] `classifier.py` (2026-12-28): no defect; matches its documented table. Left alone: a verified escalation with the order confirmed and no duplicates is `verified_recovery`; escalations only follow a workflow failure, and all 20 stored escalated runs are `manual_intervention_required`.
- [x] `workflows/order.py`, `agent.py` (scripted agent) (2026-12-28): no defect. Left alone: `_live_order` matches sku and quantity but not price; each run starts from reset services with one customer, so only one order can match.
- [x] `tracing.py`, `config.py` (2026-12-28): fixed: a malformed OTLP endpoint stopped the API from starting; an endpoint with credentials was logged and returned by `/api/settings` (D66). Code review ran 3 rounds; the round-3 findings (redaction ordering) were fixed with tests but not reviewed again, per the 3-round limit. One round-3 finding was not applied: `insecure=True` does not send headers in clear over `https`, because the installed exporter forces TLS for that scheme (pinned in `test_the_otlp_exporter_uses_tls_for_an_https_endpoint`).

## Web

- [x] `pages/ScenariosPage.tsx` (2026-12-25): fixed false empty states and column overflow (c9fb389, 3e62a0f).
- [x] `pages/RunsPage.tsx`, `pages/RunDetailPane.tsx`, `components/Timeline.tsx`, `lib/timeline.ts` (2026-12-28): fixed: Enter on a focused control was swallowed (fix in `lib/useKeys.ts`); j/k then Enter after a click re-activated the clicked control; the count read "0 runs" while loading or after an error (DESIGN_REVIEW 14-16). Left alone: unknown event kinds (`agent_crashed`, `model_output_error`) show as raw JSON in the timeline; readable, and only 1 stored run has one.
- [x] `pages/BenchmarkPage.tsx`, `pages/InvariantsPage.tsx`, `pages/ProvidersPage.tsx`, `pages/SettingsPage.tsx` (2026-12-28): fixed: the Invariants empty state claimed five invariants; failed actions offered a "Retry" that only dismissed (also on Scenarios) (DESIGN_REVIEW 17-18). Left alone: the Benchmark batch picker has no entry for `?batch=adhoc`, which no link produces.
- [x] `lib/api.ts`, `lib/useKeys.ts`, `lib/format.ts` (2026-12-28): fixed: 422 errors showed raw validation JSON, and an error body without `detail` showed "undefined" (DESIGN_REVIEW 19); the `useKeys` Enter fix is in the Runs entry above. `format.ts`: no defect.

## Known, left alone


- [x] Concurrent CLI batches on one data dir (D71): each process now has a private work folder for the mock services and dedupe store, and a new results database is created race-safely. (The earlier note here wrongly named `make api`; the API always had its own `api-services`.) Review: 3 rounds; the round-3 fixes (host-scoped cleanup, bounded lock retries, safe liveness check) were not reviewed again (3-round cap).

## Owner decisions (2026-12-28)

- [x] Phase 1, D63 option C (D67): added `notification_references_existing_order`; stored runs are judged again at report time by `results/verdicts.py`, never rewritten. Rebuilding all 711 stored runs from their events reproduced all 3,555 stored invariant results; 6 Groq runs change (`run_000367`, `run_000385`, `run_000417`, `run_000570`, `run_000573`, `run_000610`, all `verified_recovery` -> `undetected_violation`; `run_000367` is provider-aborted, so 5 counted). The D60/D62 invariants change none. Benchmark unchanged.
- [x] Phase 2, fault placement option B (D68): `timeout_after_commit` and `duplicate_delivery` fire on the first accepted (2xx) call to the target step, once per run; rejected calls pass through; `fault_not_fired` is recorded when nothing was accepted. 0 stored runs affected (480 stored timeout/duplicate fault events, all on accepted calls). Benchmark unchanged. The timeline's mismatch panel now looks back to the accepted delivery. Runs whose fault never fired stay counted and are flagged (matrix, live stats, live report, by-step table, findings). Code review ran 3 rounds; the round-3 fixes (findings.py crash on an unfired run, by-step row "fault never fired") have tests but were not reviewed again.
- [x] Phase 3, batch ids (D69): ids are reserved atomically in an append-only `batches` table, same format, skipping ids stored runs use. Proved with a deterministic two-benchmark race (both got `batch_000001` before) and a four-process reservation test.
- [x] Phase 4, `stale_read` (D70): deterministic-only fault; the next check of the step shows the state before the write. Verify-after-write alone drops to 4/20 (same as no controls); idempotency still 20/20. Live batches keep the original three faults (`LIVE_FAULT_TYPES`).

## Second-opinion review, bugs 1-15 (2026-12-29)

A review of the older `~/Documents` copy listed 15 bugs and 2 minor issues; each was checked against this repo before fixing.
- [x] Bug 1 (batch did not stop on quota): already fixed here (a7070c5); the reproduction stops after one run.
- [x] Bugs 2-3, `Retry-After` `inf`/date (D72): reset of the limit that ran out; quota decided by reset length on any attempt.
- [x] Bugs 6, 11, 12, health-check quota, `select_or_wait` spin (D73).
- [x] Bugs 4, 5, 7 (D74): one exclusion rule, `metrics.live_exclusions`, for the report, smoke summary, API, UI and `findings.py` (which also missed crashed runs; 0 stored runs are crashed, so its output is unchanged).
- [x] Bugs 8, 9, 10, 13, 15, duplicated controls (D75); UI findings in DESIGN_REVIEW 21-25.
- [x] Never-fired `partial_commit` and never-called steps (D76).
- [x] Bug 14, tracing from the command line (D77).
- Evidence: 0 stored runs reclassified; the README live block regenerates identically; `results.db` hash unchanged; 20-seed benchmark identical to the D71 run. Found on the way: the e2e test "Enter on a focused control" pressed `j` before the Runs list loaded (it now waits for the rows); `/api/runs` now looks up exclusions only for the rows it returns.
- Code review: round 1 ran against the stale `~/Documents` copy (its findings were already fixed here, except that a quota just past 300 s ended the batch, now waited out up to 360 s). Round 2 (on this repo): mixed-zone HTTP dates crashed, a last-attempt 429 counted against the circuit, smoke did not wait out a startup quota. Round 3: an outage carrying rate-limit headers read as a quota, and a smoke batch that ran nothing exited 0. All fixed with tests; the round-3 fixes were not reviewed again (3-round cap).
