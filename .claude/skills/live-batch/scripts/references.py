"""Rebuild each run's final rows from state_change events; check confirmed-order references."""

import sys
from collections import Counter
from pathlib import Path

from agentchaos.results.store import ResultsStore
from agentchaos.results.verdicts import current_classification, verdicts

s = ResultsStore(Path(sys.argv[1]))
problems: list[tuple] = []
checked = Counter()
all_runs = s.list_runs()
found = verdicts(s, runs=all_runs)  # today's verdict, as every report counts it (D67)
for run in all_runs:
    rows: dict[tuple[str, str], dict] = {}
    for e in s.events(run["run_id"]):
        if e["kind"] != "state_change":
            continue
        p = e["payload"]
        key = (p["table"], p["id"])
        if p["change"] == "inserted":
            rows[key] = dict(p["row"])
        elif key in rows:
            for field, (_, new) in p["fields"].items():
                rows[key][field] = new
    for (table, rid), order in rows.items():
        if table != "orders" or order["status"] != "confirmed":
            continue
        checked[run["mode"]] += 1
        inv = rows.get(("invoices", order.get("invoice_id")))
        res = rows.get(("reservations", order.get("reservation_id")))
        bad = []
        if inv is None or inv["order_id"] != rid or inv["status"] != "issued":
            bad.append(
                ("invoice", order.get("invoice_id"), inv and (inv["order_id"], inv["status"]))
            )
        if res is None or res["order_id"] != rid or res["status"] != "active":
            bad.append(
                (
                    "reservation",
                    order.get("reservation_id"),
                    res and (res["order_id"], res["status"]),
                )
            )
        if bad:
            problems.append(
                (
                    run["run_id"],
                    run["mode"],
                    run["provider"],
                    current_classification(run, found),
                    f"stored {run['classification']}",
                    bad,
                )
            )
print("confirmed orders checked:", dict(checked))
print("with a bad reference:", len(problems))
for p in problems[:30]:
    print(p)
