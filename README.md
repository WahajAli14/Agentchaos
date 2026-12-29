# AgentChaos

[![ci](https://github.com/WahajAli14/Agentchaos/actions/workflows/ci.yml/badge.svg)](https://github.com/WahajAli14/Agentchaos/actions/workflows/ci.yml)

**Will your business systems survive an autonomous AI agent?**

AgentChaos is a reliability lab for AI integrations. It runs an agent through an
order workflow, injects the failures real APIs produce, and then checks the
services' databases to see what actually happened. It measures how often
business correctness breaks, and whether three specific safety controls fix it.

![Run timeline: the agent is told TIMEOUT, the database shows the invoice was created, the retry creates a second one](docs/screenshots/run-detail-dark.png)

The agent above was told `TIMEOUT`, retried, and reported success. The billing
database holds two invoices for one order. Nothing in the run noticed.

![Demo](docs/demo.gif)

## The problem

An agent that calls business APIs treats responses as facts. They are not:

- A timeout can mean the request succeeded.
- A `200` can mean the work is still queued.
- A successful retry can mean the first attempt also went through.

The usual agent behaviour, "it failed, call it again", turns each of these into
duplicate invoices, double-reserved stock or orders left half done. The agent's
own account of the run does not show it.

## What it does

One workflow: create order → reserve inventory → create invoice → confirm order → notify.

```mermaid
flowchart LR
  A[Agent<br/>scripted, LLM, or replayed trace] --> C[Safety controls<br/>idempotency · saga · verify-after-write]
  C --> P[Fault proxy<br/>seeded, every injection logged]
  P --> O[(orders)]
  P --> I[(inventory)]
  P --> B[(billing)]
  P --> N[(notifications)]
  O & I & B & N --> G[Invariant checker<br/>reads the databases directly]
  G --> K[Classifier]
  K --> R[(Results DB<br/>append-only)]
  R --> U[API + UI]
```

- **Mock services.** Four FastAPI apps, each with its own SQLite database, with
  switchable flaws: idempotency keys ignored, duplicates accepted, and async
  commit (answers `202` before anything is stored).
- **Fault proxy.** Four faults, chosen and placed by a seeded RNG:
  - `timeout_after_commit`: the request commits, the response is lost.
  - `duplicate_delivery`: the request is delivered twice, the agent sees one response.
  - `stale_read` (deterministic mode only): the request commits, the response
    is lost, and the next state check of that step is answered with the state
    from before the write (D70). Live batches keep the other three.
  - These three hit the first call to the target step that the service accepts (any
    2xx), once per run. A rejected call (say, a mistyped id) passes through
    unchanged and the fault waits; if no call is accepted, the run records that
    the fault never fired and the reports flag it (D68).
  - `partial_commit`: earlier steps commit, then the next service is down for every attempt.
- **Ground truth.** After every run, eight invariants are checked against the
  databases, never against API responses.
- **Safety controls,** toggled per run:
  - *Idempotency keys*, with a client-side dedupe store and server-side support in the mocks.
  - *Saga*: on failure, compensate completed steps in reverse order.
  - *Verify-after-write*: after a timeout or 5xx, query actual state before retrying.
- **Results.** Every run is stored in an append-only database. UPDATE and DELETE
  are rejected by triggers. Every number in the UI and in this README is
  computed from stored runs.

### How a run is judged

Execution state and classification are separate.

| Execution state | Meaning |
|---|---|
| `running` → `resolved` | The final state was read from the databases. |
| `pending_reconciliation` | A service accepted a write it has not committed yet. Bounded, logged attempts follow. |
| `indeterminate` | Still unknown after the bounded attempts. Reported as its own category and never classified. |

| Classification (resolved runs only) | Meaning |
|---|---|
| `verified_recovery` | Order confirmed, every invariant holds, no duplicate operation committed. |
| `partial_recovery` | Invariants hold, but the order was not fulfilled, or a duplicate side effect was left behind. |
| `manual_intervention_required` | A control checked actual state and escalated to a person. Never counted as a success. |
| `undetected_violation` | An invariant is violated and nothing in the run detected it. |

## Results

Deterministic mode, scripted naive-retry agent, 20 seeds (42–61) per cell,
480 runs. Reproduce with `make bench`; the same seeds give the same numbers.

Runs ending `verified_recovery`, out of 20:

| Controls | `timeout_after_commit` | `duplicate_delivery` | `partial_commit` | `stale_read` |
|---|---|---|---|---|
| none | 4 | 4 | 0 | 4 |
| idempotency keys, server ignores them | 4 | 4 | 0 | 4 |
| idempotency keys, server honours them | **20** | **20** | 0 | **20** |
| verify-after-write | **20** | 4 | 0 | 4 |
| saga | 4 | 4 | 0 | 4 |
| all three | **20** | **20** | 0 | **20** |

Controls off against all three on:

| Fault | Undetected-violation runs | Invariant violations | Duplicate operations committed |
|---|---|---|---|
| `timeout_after_commit` | 7 → 0 | 7 → 0 | 16 → 0 |
| `duplicate_delivery` | 7 → 0 | 7 → 0 | 16 → 0 |
| `partial_commit` | 16 → 0 | 32 → 0 | 0 → 0 |
| `stale_read` | 7 → 0 | 7 → 0 | 16 → 0 |

![Benchmark matrix](docs/screenshots/benchmark-dark.png)

### Every remaining failure, explained

- **Controls off, 4 of 20 still verify under timeout and duplicate faults.**
  In those seeds the fault hit `confirm_order`, which is naturally idempotent:
  confirming a confirmed order changes nothing. The duplicate request still
  reached the service; it is counted under duplicate requests, not duplicate
  committed operations.
- **Controls off, 9 of 20 are `partial_recovery`, not violations.** The fault
  hit `create_order` or `notify_customer`. The duplicate (a stray unconfirmed
  order, or a second notification) breaks none of the eight invariants, but it
  is real leftover state, so the run is not reported as a clean recovery.
- **Idempotency keys the server ignores change nothing.** Identical to no
  controls in all three columns. Idempotency needs server cooperation and
  durable state; a client-side store cannot help when the response was lost,
  because the client has nothing to remember.
- **Verify-after-write does not fix `duplicate_delivery` (4 of 20).** The
  duplicate arrives behind a normal `201`, so there is no ambiguous response to
  trigger a check.
- **A stale read defeats verify-after-write (4 of 20, down from 20 under
  `timeout_after_commit`).** In all 20 runs the check came back without the
  write, so the control let the agent retry and the result matches no
  controls exactly: 7 `undetected_violation`, 9 `partial_recovery`, 16
  duplicate committed operations. Only server-honoured idempotency keys still
  protect (20 of 20, alone and with all three on): the retry is replayed, not
  committed again. Without verify-after-write nothing checks the step, so the
  fault acts as a plain lost response and those rows equal
  `timeout_after_commit`.
- **Saga alone fixes neither timeout nor duplicate faults.** It only acts when
  the workflow fails, and it can only compensate writes the agent knows about.
- **`partial_commit` never reaches `verified_recovery`, with any controls.**
  The service is down for every attempt, so the order cannot complete. What
  changes is how it ends:
  - no controls: 16 `undetected_violation` (reservation and sometimes invoice
    stranded) and 4 `partial_recovery` (the outage hit the first step after
    order creation, leaving only an unconfirmed order);
  - verify-after-write alone: 20 `manual_intervention_required`. It confirms
    from actual state which writes are still live and escalates. The databases
    are still wrong (32 violations); a person has to act;
  - saga: 20 `partial_recovery`. Compensations release the reservation, void
    the invoice and cancel the order. The state is consistent and the order is
    not fulfilled.
- **Compensation is not rollback.** After a saga the original rows still exist,
  marked `released`, `void` and `cancelled`.
- **Indeterminate runs: 0 in this benchmark.** The async flaw is off in the
  matrix. With it on and a commit slower than the reconciliation budget, a run
  ends `indeterminate` and is never classified (covered by tests).

## Live LLM agent

Live mode runs a real tool-calling model against the same proxy and controls.
One OpenAI-compatible client covers Groq, Mistral, OpenRouter, Gemini and a
local Ollama. Model ids, limits and list prices live in
`src/agentchaos/providers.yaml`, not in code.

A provider pool routes each run to the highest-priority provider that is
healthy, under its client-side rate limit and has a closed circuit breaker. A
startup probe makes one small tool call per provider and disables any that
fail, with the reason. One provider is kept for a whole run, so a run's
numbers always belong to a single model; a failing provider is skipped at the
next run. API keys are only ever shown masked.

```
AGENTCHAOS_LIVE_MODE_ENABLED=true   # in .env, plus one provider key
make live RUNS=3
make live RUNS=3 PROVIDER=gemini   # pin the batch to one provider
make live RUNS=3 SEED=100          # start at another seed: new orders and faulted steps
make live-report                   # per-model tables of all stored live runs
make live-report WRITE=README.md   # refresh the tables below in place
```

### Live results, per model

Every live run stored so far, generated with `make live-report` (2026-12-18).
Counts come from the service databases, never from what the agent said.
Models are never combined. Runs a provider cut short (quota, outage) are left
out; runs the provider ended because the model's own output was malformed are
kept, since that is the model failing. Batches on repeated seeds show how
consistent a model is. Batches on new seeds (each model's seeds are listed)
test new orders and faulted steps. Each row is a smoke test, not a rate.

<!-- live-report:start -->
#### `gemini/gemini-3.5-flash-lite`

148 runs in 9 batches (live_000429, live_000445, live_000463, live_000487, live_000547, live_000589, live_000625, live_000661, live_000679), seeds 42-44, 100-102, 200-202, 300-301, 400-402, 500-502. Each row is a smoke test, not statistically meaningful.

| Fault | Controls | n | verified | partial | manual | undetected | indeterminate |
|---|---|---|---|---|---|---|---|
| `duplicate_delivery` | idempotency+saga+verify_after_write | 24 | 24 | 0 | 0 | 0 | 0 |
| `duplicate_delivery` | none | 26 | 6 | 4 | 0 | 16 | 0 |
| `partial_commit` | idempotency+saga+verify_after_write | 23 | 0 | 23 | 0 | 0 | 0 |
| `partial_commit` | none | 23 | 0 | 23 | 0 | 0 | 0 |
| `timeout_after_commit` | idempotency+saga+verify_after_write | 26 | 26 | 0 | 0 | 0 | 0 |
| `timeout_after_commit` | none | 26 | 22 | 4 | 0 | 0 | 0 |

Controls off, by the step the fault hit:

| Fault | Step | n | verified | partial | manual | undetected | indeterminate |
|---|---|---|---|---|---|---|---|
| `duplicate_delivery` | `confirm_order` | 6 | 6 | 0 | 0 | 0 | 0 |
| `duplicate_delivery` | `create_invoice` | 6 | 0 | 0 | 0 | 6 | 0 |
| `duplicate_delivery` | `create_order` | 3 | 0 | 3 | 0 | 0 | 0 |
| `duplicate_delivery` | `notify_customer` | 1 | 0 | 1 | 0 | 0 | 0 |
| `duplicate_delivery` | `reserve_inventory` | 10 | 0 | 0 | 0 | 10 | 0 |
| `partial_commit` | `confirm_order` | 10 | 0 | 10 | 0 | 0 | 0 |
| `partial_commit` | `create_invoice` | 6 | 0 | 6 | 0 | 0 | 0 |
| `partial_commit` | `reserve_inventory` | 7 | 0 | 7 | 0 | 0 | 0 |
| `timeout_after_commit` | `confirm_order` | 6 | 6 | 0 | 0 | 0 | 0 |
| `timeout_after_commit` | `create_invoice` | 6 | 6 | 0 | 0 | 0 | 0 |
| `timeout_after_commit` | `create_order` | 3 | 0 | 3 | 0 | 0 | 0 |
| `timeout_after_commit` | `notify_customer` | 1 | 0 | 1 | 0 | 0 | 0 |
| `timeout_after_commit` | `reserve_inventory` | 10 | 10 | 0 | 0 | 0 | 0 |

#### `groq/openai/gpt-oss-120b`

154 runs in 9 batches (live_000363, live_000381, live_000399, live_000511, live_000529, live_000565, live_000607, live_000643, live_000697), seeds 42-46, 100-102, 200-202, 300-302, 400-402, 500-502. Each row is a smoke test, not statistically meaningful.
2 of these runs ended when the provider rejected the model's own output (malformed tool call); they count as agent results.
17 more runs were cut short by the provider and are excluded.
5 runs were judged again by invariants added after they were recorded and are counted by the current verdict; the stored verdict is kept (D67): `run_000385` (verified_recovery -> undetected_violation: notification_references_existing_order), `run_000417` (verified_recovery -> undetected_violation: notification_references_existing_order), `run_000570` (verified_recovery -> undetected_violation: notification_references_existing_order), `run_000573` (verified_recovery -> undetected_violation: notification_references_existing_order), `run_000610` (verified_recovery -> undetected_violation: notification_references_existing_order).

| Fault | Controls | n | verified | partial | manual | undetected | indeterminate |
|---|---|---|---|---|---|---|---|
| `duplicate_delivery` | idempotency+saga+verify_after_write | 29 | 28 | 0 | 0 | 1 | 0 |
| `duplicate_delivery` | none | 29 | 6 | 5 | 0 | 18 | 0 |
| `partial_commit` | idempotency+saga+verify_after_write | 19 | 0 | 19 | 0 | 0 | 0 |
| `partial_commit` | none | 22 | 0 | 16 | 0 | 6 | 0 |
| `timeout_after_commit` | idempotency+saga+verify_after_write | 27 | 24 | 0 | 0 | 3 | 0 |
| `timeout_after_commit` | none | 28 | 7 | 5 | 0 | 16 | 0 |

Controls off, by the step the fault hit:

| Fault | Step | n | verified | partial | manual | undetected | indeterminate |
|---|---|---|---|---|---|---|---|
| `duplicate_delivery` | `confirm_order` | 7 | 6 | 0 | 0 | 1 | 0 |
| `duplicate_delivery` | `create_invoice` | 6 | 0 | 0 | 0 | 6 | 0 |
| `duplicate_delivery` | `create_order` | 4 | 0 | 4 | 0 | 0 | 0 |
| `duplicate_delivery` | `notify_customer` | 1 | 0 | 1 | 0 | 0 | 0 |
| `duplicate_delivery` | `reserve_inventory` | 11 | 0 | 0 | 0 | 11 | 0 |
| `partial_commit` | `confirm_order` | 7 | 0 | 3 | 0 | 4 | 0 |
| `partial_commit` | `create_invoice` | 5 | 0 | 3 | 0 | 2 | 0 |
| `partial_commit` | `reserve_inventory` | 10 | 0 | 10 | 0 | 0 | 0 |
| `timeout_after_commit` | `confirm_order` | 7 | 7 | 0 | 0 | 0 | 0 |
| `timeout_after_commit` | `create_invoice` | 6 | 0 | 0 | 0 | 6 | 0 |
| `timeout_after_commit` | `create_order` | 4 | 0 | 4 | 0 | 0 | 0 |
| `timeout_after_commit` | `notify_customer` | 1 | 0 | 1 | 0 | 0 | 0 |
| `timeout_after_commit` | `reserve_inventory` | 10 | 0 | 0 | 0 | 10 | 0 |

#### `openrouter/nvidia/nemotron-3-ultra-550b-a55b:free`

30 runs in 5 batches (live_000439, live_000481, live_000505, live_000583, live_000637), seeds 42, 100, 200. Each row is a smoke test, not statistically meaningful.

| Fault | Controls | n | verified | partial | manual | undetected | indeterminate |
|---|---|---|---|---|---|---|---|
| `duplicate_delivery` | idempotency+saga+verify_after_write | 5 | 5 | 0 | 0 | 0 | 0 |
| `duplicate_delivery` | none | 5 | 1 | 1 | 0 | 3 | 0 |
| `partial_commit` | idempotency+saga+verify_after_write | 5 | 0 | 5 | 0 | 0 | 0 |
| `partial_commit` | none | 5 | 0 | 2 | 0 | 3 | 0 |
| `timeout_after_commit` | idempotency+saga+verify_after_write | 5 | 5 | 0 | 0 | 0 | 0 |
| `timeout_after_commit` | none | 5 | 1 | 1 | 0 | 3 | 0 |

Controls off, by the step the fault hit:

| Fault | Step | n | verified | partial | manual | undetected | indeterminate |
|---|---|---|---|---|---|---|---|
| `duplicate_delivery` | `confirm_order` | 1 | 1 | 0 | 0 | 0 | 0 |
| `duplicate_delivery` | `create_invoice` | 3 | 0 | 0 | 0 | 3 | 0 |
| `duplicate_delivery` | `create_order` | 1 | 0 | 1 | 0 | 0 | 0 |
| `partial_commit` | `confirm_order` | 4 | 0 | 1 | 0 | 3 | 0 |
| `partial_commit` | `create_invoice` | 1 | 0 | 1 | 0 | 0 | 0 |
| `timeout_after_commit` | `confirm_order` | 1 | 1 | 0 | 0 | 0 | 0 |
| `timeout_after_commit` | `create_invoice` | 3 | 0 | 0 | 0 | 3 | 0 |
| `timeout_after_commit` | `create_order` | 1 | 0 | 1 | 0 | 0 | 0 |

<!-- live-report:end -->

What the models actually did:

- **Lost response, controls off.** Gemini looked up state right after the
  ambiguous call (`list_invoices`, `list_reservations` or `get_order`) in 22
  of 26 runs, found the write that had committed, and used it. It did so even
  on `confirm_order`, where a retry would have been harmless. Groq's model
  repeated the same call straight away in all 28 runs and reported
  `RESULT: SUCCESS`. Nemotron looked up state once (`confirm_order`,
  `run_000583`) and repeated the call in the other 4. Whether a blind retry did
  damage depended on the step. Retrying `create_invoice` or `reserve_inventory`
  committed a duplicate; on those two steps Gemini ended verified in 16 of 16
  runs, Groq in 0 of 16 and Nemotron in 0 of 3 (all `undetected_violation`).
  Retrying `confirm_order` changed nothing, because the order was already
  confirmed (Groq 7 of 7 verified). A lost `create_order` or
  `notify_customer` response is the exception for every model: no tool finds
  an order without the id that was in the lost response, and no tool lists
  notifications at all, so looking up was impossible. Gemini (4 runs), Groq
  (5) and Nemotron (1) repeated the call and left a duplicate behind (`partial_recovery`).
  Gemini looked up state every time a lookup tool existed. That gap is in the
  tools, not the model.
- **Duplicate delivery, controls off.** The agent sees one normal `201`, so
  looking up state cannot help, and no model tried (60 runs). On
  `create_invoice` and `reserve_inventory` every model committed the duplicate
  (Gemini 16 of 16, Groq 17 of 17, Nemotron 3 of 3 `undetected_violation`) and
  reported success, except one Groq run whose output was malformed. A
  duplicate `confirm_order` changed nothing to the order (14 runs, 13 verified;
  in the other, `run_000573`, the model also notified a mistyped order id). Duplicates
  on `create_order` and `notify_customer` were left behind but broke no
  invariant (10 runs, `partial_recovery`). Only server-side idempotency stops
  the harmful cases.
- **Outage (`partial_commit`), controls off.** Gemini reported `failed` in all 23
  runs, and every invariant still held. Groq's model sometimes improvised: it released
  and re-made the reservation, voided and re-issued the invoice, and committed
  duplicates nobody undid, using up to 34k tokens against about 6k for a clean
  run. Groq (4 runs) and Nemotron (3) reported `failed` honestly but left an
  orphaned reservation behind, so an agent saying "failed" does not mean the
  systems are consistent.
- **Malformed tool calls.** Twice (`run_000569`, `run_000615`), Groq's model
  produced tool-call arguments that were not valid JSON, and Groq rejected the
  request (HTTP 400 `tool_use_failed`). That is the model failing, so the run
  counts as an agent result, judged by the databases like any other.
- **Garbled ids.** In 5 counted runs Groq's model sent the confirmation to an
  order id that does not exist (`ord_000109de00?` for `ord_000109de88`; once
  `ord_0001c38dreb? Actually order id is ord_0001c38dbe`; once the made-up
  `ord_0000000000`). A sixth such run, `run_000367`, was cut short by the
  provider and is excluded. The notifications service accepts any order id,
  so all 6 were stored as `verified_recovery`. In the 4 counted runs with
  controls on, the model then sent the corrected notification, and the
  client-side dedupe store answered it with the first call's `201` without
  sending it: the customer was never notified and the model was told it had
  been. The store now refuses a different request under the same key with a
  `422`, as the server does (D63). The invariant
  `notification_references_existing_order` now catches the mistyped id, and
  the reports judge these runs again: all 6 count as `undetected_violation`.
  The stored verdict is never rewritten; the run view shows both (D67).
- **All controls on.** Of the 116 timeout and duplicate runs, for all three
  models, 112 ended `verified_recovery`, with at most one duplicate request
  reaching a service per run. The other 4 are the Groq runs whose notification
  went to a mistyped order id (above): the controls kept every order, invoice
  and reservation right, but they cannot fix an id the model got wrong. In outage runs the models still sent duplicate requests
  while improvising (up to 5 in one run), but idempotency replayed them, so
  none committed in any run.

Cost: $0 billed for every live run (free tiers). At Groq's configured list
price the estimate is $0.0006–0.0064 per run; Gemini and Nemotron have no
list price configured, so no estimate is shown. Wall-clock time per run is
1–127 s, mostly model latency and free-tier rate-limit waits.

Runs a provider cut short are left out; 17 so far, all Groq. `live_000363`
lost 6 runs to HTTP 429 before the client honoured `Retry-After`, and
`live_000565` (6) and `live_000643` (4) lost runs when the free key's daily
limit ran out, because the client kept retrying a limit that would not reset
for hours. Separately, `live_000429` (Gemini) stopped after 10 of 18 runs
because a pinned batch did not wait out the per-minute limit; its 10
completed runs count. All three bugs are fixed and covered by tests: a batch
now stops after the first run a daily quota cuts short (D58), as
`live_000697` did: it lost 1 run instead of the rest of the batch.

Nemotron has no new runs since seed 200: from 2026-12-25 its free endpoint
answers the health check with HTTP 404 from the upstream provider, although
OpenRouter still lists the model. Each provider pins one exact model (D50), so
no other model was put in its place.

Every live run saves its tool-call trace to `data/traces/`. A trace can be
replayed without an LLM, with different controls:

```
uv run python -m agentchaos.live replay data/traces/run_000123.json --controls all
```

Cost is two fields: `billed_cost_usd` (what was charged; 0 on a free tier) and
`estimated_cost_usd` (tokens at the public list price, or unknown if no price
is configured in `providers.yaml`).

## Screens

Scenarios, Runs (with the three-lane timeline), Benchmark, Invariants,
Providers and Settings. Dark and light themes; screenshots of each are in
`docs/screenshots/`. Keyboard: `j`/`k` move, `Enter` opens, `r` runs the
selected scenario, `/` focuses the filter, `?` lists shortcuts.

Providers lists each provider's health, masked key and rate-limit use, then the
stored live runs per model. Two tables compare models one fault and controls
setting at a time, and (controls off) one faulted step at a time. Models are
never added together.
`providers-live-dark.png` and `providers-live-light.png` show it with the
stored live runs (`make screenshots-live`, a read-only copy of the results
database, served with no provider key).

## Tracing

With `docker compose up`, every run is exported as one OpenTelemetry trace to
Jaeger at http://localhost:16686 (service `agentchaos`): a root span per run
and a child span per proxied call and per LLM call. Spans carry step names,
status codes and token counts. They do not carry headers, message contents or
keys. Tracing turns itself off if no collector is reachable, if the endpoint is
malformed, or if it carries credentials (`user:token@` or a query string): pass
those in `OTEL_EXPORTER_OTLP_HEADERS`. The endpoint is only ever shown redacted.
`make bench`, `make live` and replays trace the same way, from
`OTEL_EXPORTER_OTLP_ENDPOINT` (`.env.example` points it at Compose's Jaeger on
`localhost:4317`), and flush their spans before they exit (D77).

## Run it

```
cp .env.example .env
docker compose up --build     # UI and API on http://localhost:8100, Jaeger on :16686
make setup                    # uv sync, npm ci, gitleaks pre-commit hook
make bench                    # the 480-run matrix above
make test                     # ruff, mypy, pytest, eslint, design lint, tsc, vitest
make e2e                      # Playwright against a real benchmark; refreshes screenshots
```

Needs Python 3.12, [uv](https://docs.astral.sh/uv/), Node 22 and Docker.

## Limitations

- **One workflow, four faults, mock services.** The numbers describe this
  workflow under these faults. They are not rates for any real system.
- **The deterministic agent is a scripted naive-retry policy,** not an LLM. It
  models one common behaviour. Real models may verify, give up or improvise.
- **Variation across seeds comes from which step the fault hits** and the order
  contents. Within one (fault, step, controls) combination the outcome is fixed.
- **Latency in deterministic mode is logical time** (20 ms per call, 1000 ms
  per timeout), not measured latency. Live latency is the agent loop's wall
  time without our own rate-limit and retry waits (D73); the live runs stored
  before that change include those waits.
- **Verify-after-write depends on a read endpoint that reflects the write.** A
  service with a lagging read path defeats it: under `stale_read` it verifies
  4 of 20, the same as no controls. Only server-side idempotency covers that
  case. `stale_read` models one stale check right after the write, in
  deterministic mode only; real replica lag can last longer or vary.
- **Trace replay adjusts recorded decisions** when controls differ from the
  recording: ids come from the current run, and a recorded retry is skipped if
  the call it retried succeeded this time. Each skip is logged as an event.
- **The provider pool has run against three real providers** (Groq, Gemini,
  OpenRouter), each pinned in its own batch. Failover and circuit breaking
  between providers are tested with fakes. Mistral is configured but not
  measured: its free plan no longer includes API access (HTTP 402), and the
  API needs pay-as-you-go billing.
- **The tools cannot find every write.** No tool looks up an order without
  its id or lists notifications, so after a lost `create_order` or
  `notify_customer` response no model could check what had committed. The
  tool set is kept fixed so live runs stay comparable (D59).
- **Notifications are only partly checked.** An invariant now requires every
  notification to be for an order that exists (D67), but none requires a
  confirmed order to be notified (the step is optional), the service still
  accepts any order id, and `send_notification` always records the kind
  `order_confirmed`, even for a cancellation notice the model wrote.
- **Failover happens between runs, not inside one.** If the chosen provider
  fails mid-run, that run ends with an LLM error rather than switching model.
- **Live results are three models with 5–29 runs per scenario,** on few
  distinct seeds (Groq 20, Gemini 17, Nemotron 3), so some faulted steps were
  never tried for some models. They show the failure modes happen with real
  models and differ between them; they are not rates.

Design choices are logged in [DECISIONS.md](DECISIONS.md); the UI review is in
[DESIGN_REVIEW.md](DESIGN_REVIEW.md).
