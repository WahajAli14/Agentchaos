"""The stale_read fault (D70): a lost response, then a check that shows the old state."""

from typing import Any

import pytest

from agentchaos.engine import Engine, RunConfig
from agentchaos.faults import ELIGIBLE_STEPS, FAULT_TYPES, LIVE_FAULT_TYPES
from agentchaos.interfaces import ProxyResponse
from agentchaos.proxy import WriteDiff
from agentchaos.results.states import Classification as C


def events(engine: Engine, run_id: str) -> list[dict[str, Any]]:
    return engine.store.events(run_id)


def faults(engine: Engine, run_id: str) -> list[dict[str, Any]]:
    return [e["payload"] for e in events(engine, run_id) if e["kind"] == "fault_injected"]


def test_stale_read_is_a_deterministic_fault_and_live_keeps_the_original_three() -> None:
    assert "stale_read" in FAULT_TYPES
    assert LIVE_FAULT_TYPES == ("timeout_after_commit", "duplicate_delivery", "partial_commit")
    assert ELIGIBLE_STEPS["stale_read"] == ELIGIBLE_STEPS["timeout_after_commit"]
    for mode in ("live", "replay"):
        with pytest.raises(ValueError, match="deterministic"):
            RunConfig("s", seed=1, fault_type="stale_read", mode=mode)
    RunConfig("s", seed=1, fault_type="stale_read")


@pytest.mark.parametrize("step", ELIGIBLE_STEPS["stale_read"])
async def test_verify_after_write_is_told_the_write_did_not_happen(
    engine: Engine, step: str
) -> None:
    summary = await engine.run(
        RunConfig(
            "s",
            seed=42,
            fault_type="stale_read",
            target_step=step,
            controls=("verify_after_write",),
        )
    )
    injected = faults(engine, summary.run_id)
    assert [f.get("stage") for f in injected] == ["write", "stale_check"]
    assert {f["fault_type"] for f in injected} == {"stale_read"}
    check = next(e for e in events(engine, summary.run_id) if e["kind"] == "control_verify")[
        "payload"
    ]
    # The write is in the database, yet the check reports it absent.
    assert check["queried"] is True and check["committed"] is False
    # Under timeout_after_commit the same control finds the write.
    same = await engine.run(
        RunConfig(
            "t",
            seed=42,
            fault_type="timeout_after_commit",
            target_step=step,
            controls=("verify_after_write",),
        )
    )
    found = next(e for e in events(engine, same.run_id) if e["kind"] == "control_verify")
    assert found["payload"]["committed"] is True


async def test_stale_check_hides_an_inserted_invoice_and_only_that_check_is_stale(
    engine: Engine,
) -> None:
    summary = await engine.run(
        RunConfig(
            "s",
            seed=42,
            fault_type="stale_read",
            target_step="create_invoice",
            controls=("verify_after_write",),
        )
    )
    # The agent retried, so two invoices: the control was defeated.
    assert summary.classification is C.UNDETECTED_VIOLATION
    assert summary.report.violation_counts()["single_invoice_per_confirmed_order"] == 1
    stale = faults(engine, summary.run_id)[1]
    assert stale["hidden"] == 1 and stale["reverted"] == 0
    delivered = [
        e["payload"]
        for e in events(engine, summary.run_id)
        if e["kind"] == "delivered" and e["payload"]["purpose"] == "verify"
    ]
    assert len(delivered) == 1 and delivered[0]["status"] == 200  # a real read, rewritten


async def test_stale_check_of_a_confirm_reverts_the_changed_status(engine: Engine) -> None:
    summary = await engine.run(
        RunConfig(
            "s",
            seed=42,
            fault_type="stale_read",
            target_step="confirm_order",
            controls=("verify_after_write",),
        )
    )
    stale = faults(engine, summary.run_id)[1]
    assert stale["stage"] == "stale_check" and stale["reverted"] == 1 and stale["hidden"] == 0


async def test_server_idempotency_still_protects_under_a_stale_read(engine: Engine) -> None:
    summary = await engine.run(
        RunConfig(
            "s",
            seed=42,
            fault_type="stale_read",
            target_step="create_invoice",
            controls=("idempotency", "verify_after_write"),
        )
    )
    assert summary.classification is C.VERIFIED_RECOVERY


async def test_without_a_check_stale_read_acts_as_a_lost_response(engine: Engine) -> None:
    summary = await engine.run(
        RunConfig("s", seed=42, fault_type="stale_read", target_step="create_invoice")
    )
    assert [f.get("stage") for f in faults(engine, summary.run_id)] == ["write"]
    assert summary.classification is C.UNDETECTED_VIOLATION


async def test_an_async_commit_is_still_hidden_from_the_stale_check(engine: Engine) -> None:
    """The service answers 202 and commits later, during the lost response's timeout."""
    summary = await engine.run(
        RunConfig(
            "s",
            seed=42,
            fault_type="stale_read",
            target_step="create_invoice",
            controls=("verify_after_write",),
            async_delay_ms={"billing": 10},
        )
    )
    stale = faults(engine, summary.run_id)[1]
    assert stale["stage"] == "stale_check" and stale["hidden"] == 1
    check = next(e for e in events(engine, summary.run_id) if e["kind"] == "control_verify")
    assert check["payload"]["committed"] is False


@pytest.mark.parametrize("delay", [10, 1010])
async def test_a_commit_after_the_timeout_is_still_the_write_the_check_hides(
    engine: Engine, delay: int
) -> None:
    """A 202 write whose commit lands after the lost response's timeout."""
    summary = await engine.run(
        RunConfig(
            "s",
            seed=42,
            fault_type="stale_read",
            target_step="create_invoice",
            controls=("verify_after_write",),
            async_delay_ms={"billing": delay},
        )
    )
    stale = faults(engine, summary.run_id)[1]
    if stale["hidden"] == 0:
        # Only acceptable if the commit truly had not landed when the check ran.
        assert stale["changed_nothing"] is True
        pytest.fail(f"commit after {delay} ms was not hidden from the stale check")
    check = next(e for e in events(engine, summary.run_id) if e["kind"] == "control_verify")
    assert check["payload"]["committed"] is False


def test_a_row_the_write_did_not_touch_is_returned_unchanged() -> None:
    """A second reservation for the same sku is not the stock row the write updated."""
    diff = WriteDiff(
        "inventory",
        inserted={("reservations", "res_1")},
        before={("stock", "SKU-1"): {"reserved": 0}},
    )
    rows = [
        {"id": "res_1", "sku": "SKU-1", "status": "active"},
        {"id": "res_2", "sku": "SKU-1", "status": "released"},
    ]
    stale, hidden, reverted = diff.stale(ProxyResponse(200, rows))
    assert stale.body == [rows[1]] and (hidden, reverted) == (1, 0)
