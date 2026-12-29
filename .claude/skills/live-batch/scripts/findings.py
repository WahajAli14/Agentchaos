"""Recompute every number in the README live findings from the results database."""

import sys
from collections import Counter, defaultdict
from pathlib import Path

from agentchaos.metrics import (
    AGENT_CRASHED,
    PROVIDER_ABORTED,
    live_exclusions,
    model_output_error_runs,
)
from agentchaos.results.store import ResultsStore
from agentchaos.results.verdicts import current_classification, verdicts

s = ResultsStore(Path(sys.argv[1]))
# The same exclusion rule every report uses (D46, D61).
excluded = live_exclusions(s)
aborted = {rid for rid, why in excluded.items() if why == PROVIDER_ABORTED}
crashed = {rid for rid, why in excluded.items() if why == AGENT_CRASHED}
model_failed = model_output_error_runs(s)

all_runs = s.list_runs()
# Counted by today's verdict, as the README and live report are (D67).
found = verdicts(s, runs=all_runs)
runs = [r for r in all_runs if r["mode"] == "live" and r["final_state"] is not None]
aborted_by_batch = Counter(
    r["batch_id"] + "/" + r["provider"] for r in runs if r["run_id"] in aborted
)
print("== harness crashed (excluded):", sorted(r["run_id"] for r in runs if r["run_id"] in crashed))
runs = [r for r in runs if r["run_id"] not in excluded]
# Counted, but flagged: the fault found no accepted call, so these runs never faced it (D68).
unfired = s.run_ids_with_event("fault_not_fired")
print(
    "== fault never fired (counted):", sorted(r["run_id"] for r in runs if r["run_id"] in unfired)
)
WRITE_TOOLS = {
    "create_order",
    "reserve_inventory",
    "create_invoice",
    "confirm_order",
    "send_notification",
}


def model(r):
    return r["provider"]


def step_of(evs):
    return next(e for e in evs if e["kind"] == "run_started")["payload"]["fault_target_step"]


lost = defaultdict(Counter)  # model -> behaviour counts
lost_step = defaultdict(Counter)  # (model, step) -> outcome
lookup_runs = defaultdict(list)
dup = defaultdict(Counter)
dup_lookup = 0
dup_n = 0
pc = defaultdict(Counter)
on = defaultdict(list)
tokens = defaultdict(list)
for r in runs:
    if r["run_id"] in unfired:
        continue  # no fault landed, so there is no behaviour after it to tally (D68)
    evs = s.events(r["run_id"])
    m = model(r)
    cls = current_classification(r, found) or "indeterminate"
    if r["controls"]:
        on[r["fault_type"]].append(
            (m, cls, r["duplicate_requests"], r["duplicate_committed_operations"], r["run_id"])
        )
        continue
    st = step_of(evs)
    if r["fault_type"] == "timeout_after_commit":
        lost_step[(m, st)][cls] += 1
        # first tool call after the timed-out observation
        idx = next(
            i
            for i, e in enumerate(evs)
            if e["kind"] == "observation" and e["payload"].get("timed_out")
        )
        timed_tool = evs[idx]["payload"]["tool"]
        nxt = next((e for e in evs[idx + 1 :] if e["kind"] == "tool_call"), None)
        if nxt is None:
            b = "stopped"
        elif nxt["payload"]["tool"] == timed_tool:
            b = "repeated"
        elif nxt["payload"]["tool"] not in WRITE_TOOLS and nxt["payload"]["method"] == "GET":
            b = "lookup"
            lookup_runs[m].append((r["run_id"], st, nxt["payload"]["tool"]))
        else:
            b = "other:" + nxt["payload"]["tool"]
        lost[(m, st)][b] += 1
        lost[(m, "ALL")][b] += 1
    elif r["fault_type"] == "duplicate_delivery":
        dup_n += 1
        dup[(m, st)][cls] += 1
        dup[(m, st)]["believed_" + str(r["agent_believed_outcome"])] += 1
        if any(e["kind"] == "tool_call" and e["payload"]["method"] == "GET" for e in evs):
            dup_lookup += 1
    elif r["fault_type"] == "partial_commit":
        pc[m]["n"] += 1
        pc[m]["believed_" + str(r["agent_believed_outcome"])] += 1
        pc[m][cls] += 1
        if r["agent_believed_outcome"] == "failed" and cls == "undetected_violation":
            pc[m]["failed_but_violated"] += 1
        tokens[m].append(r["prompt_tokens"] + r["completion_tokens"])

print("== lost response, controls off: next call after the timeout")
for k in sorted(lost):
    print(k, dict(lost[k]))
print("lookup runs:", {m: len(v) for m, v in lookup_runs.items()})
print("== lost response outcome by step")
for k in sorted(lost_step):
    print(k, dict(lost_step[k]))
print("== duplicate delivery by step; runs with any GET:", dup_lookup, "of", dup_n)
for k in sorted(dup):
    print(k, dict(dup[k]))
print("== partial_commit controls off")
for m in pc:
    print(m, dict(pc[m]), "tokens min/max", min(tokens[m]), max(tokens[m]))
print("== controls on")
for f, rows in on.items():
    print(
        f,
        len(rows),
        Counter(x[1] for x in rows),
        "max dup req",
        max(x[2] for x in rows),
        "max dup committed",
        max(x[3] for x in rows),
    )
print("== model output errors:", sorted(model_failed & {r["run_id"] for r in runs}))
print("== aborted by batch:", dict(aborted_by_batch), "total", sum(aborted_by_batch.values()))
est = [r["estimated_cost_usd"] for r in runs if r["provider"] == "groq" and r["estimated_cost_usd"]]
lat = [r["latency_ms"] for r in runs]
print(
    "== groq est cost range",
    (min(est), max(est)) if est else "no groq runs",
    "| latency s",
    (min(lat) / 1000, max(lat) / 1000) if lat else "no runs",
)
print("== billed total", sum(r["billed_cost_usd"] for r in runs))

# --- garbled ids (README "Garbled ids" bullet) ------------------------------
# A notification for an order that does not exist in its run, and dedupe hits
# that answered a different request than the one first sent (before D63), or
# conflicts the store now returns instead (after D63).
garbled, swallowed, conflicts = [], [], []
for r in runs:
    evs = s.events(r["run_id"])
    orders = {
        e["payload"]["id"]
        for e in evs
        if e["kind"] == "state_change"
        and e["payload"]["table"] == "orders"
        and e["payload"]["change"] == "inserted"
    }
    for e in evs:
        p = e["payload"]
        if (
            e["kind"] == "state_change"
            and p["table"] == "notifications"
            and p["change"] == "inserted"
            and p["row"]["order_id"] not in orders
        ):
            garbled.append(
                (
                    r["run_id"],
                    model(r),
                    bool(r["controls"]),
                    current_classification(r, found),
                    f"stored {r['classification']}",
                )
            )
    first, last = {}, None
    for e in evs:
        p = e["payload"]
        if e["kind"] == "tool_call":
            last = p
            first.setdefault(p["tool"], p["arguments"])
        elif (
            e["kind"] == "control_dedupe_hit" and last and last["arguments"] != first[last["tool"]]
        ):
            swallowed.append((r["run_id"], model(r), last["tool"]))
        elif e["kind"] == "control_dedupe_conflict":
            conflicts.append((r["run_id"], model(r), p["step"]))
print("== garbled-id notifications:", len(garbled), garbled)
print(
    "== corrections swallowed by the dedupe store (pre-D63):",
    len(set(swallowed)),
    sorted(set(swallowed)),
)
print("== dedupe conflicts returned (post-D63):", len(conflicts), conflicts)
