"""Verification: compare the original, reproduction and verification executions and state what they establish.

The server never modifies the application or its data. "After change" only means the operator changed the system
under test outside QA-MCP; this module only compares what was observed. A pass is not read as proof of a fix unless
the same recipe was shown to fail first, in the same kind of isolated run, and the pass was established by the
server itself and not merely reported by the host.
"""

from __future__ import annotations

from typing import Any

from coded_autonomous_qa.safety.masking import mask_text

STILL = "still_reproducible"
FIXED = "not_reproducible_after_change"
INCONCLUSIVE = "inconclusive"
BLOCKED = "blocked"
SERVER_ESTABLISHED = {"independently_verified", "engine_confirmed"}


def execution_row(role: str, **values: Any) -> dict[str, Any]:
    return {"role": role, **values}


def compare(
    analysis: dict[str, Any],
    reproduction: dict[str, Any] | None,
    verification: dict[str, Any],
    verification_kinds: list[str],
) -> dict[str, Any]:
    """The three-way comparison and its verdict. ``verification`` is an ``evaluate_outcome`` result plus run facts."""
    original = execution_row(
        "original",
        run_id=analysis["target"]["run_id"],
        outcome="failed",
        failing_step_id=analysis.get("failing_step_id"),
        error=mask_text(analysis.get("failing_error") or "")[:300],
        evidence_kinds=sorted({i["kind"] for i in analysis.get("inventory", []) if i.get("verification") == "ok"}),
    )
    repro_row = (
        execution_row(
            "reproduction",
            run_id=reproduction.get("run_id"),
            outcome=reproduction.get("outcome"),
            same_failure=reproduction.get("same_failure"),
            evidence_kinds=reproduction.get("evidence", {}).get("kinds", []),
            verification_levels=reproduction.get("verification_levels", []),
        )
        if reproduction
        else execution_row("reproduction", run_id=None, outcome="not_performed", evidence_kinds=[])
    )
    verif_row = execution_row(
        "verification",
        run_id=verification.get("run_id"),
        outcome=verification["outcome"],
        same_failure=verification.get("same_failure"),
        evidence_kinds=verification_kinds,
        verification_levels=verification.get("verification_levels", []),
    )
    baseline = bool(reproduction and reproduction.get("outcome") == "reproduced")
    levels = set(verification.get("verification_levels", []))
    outcome = verification["outcome"]
    notes: list[str] = []
    if outcome == "reproduced":
        verdict, reason = STILL, "The same failure occurred again at the same step after the change."
    elif outcome == "blocked":
        verdict, reason = BLOCKED, verification.get("reason") or "A step was blocked."
    elif outcome == "not_reproduced":
        if not baseline:
            verdict = INCONCLUSIVE
            reason = (
                "Every replayed step passed, but this recipe was never shown to fail under the same isolated "
                "conditions, so a pass does not show that a change fixed anything."
            )
        elif not levels or not levels <= SERVER_ESTABLISHED:
            verdict = INCONCLUSIVE
            reason = "The steps passed, but only as reported by the host; the server did not establish the result."
        else:
            verdict = FIXED
            reason = (
                "The recipe that reproduced the failure now passes through the failing step, established by the "
                "server's own execution. This shows the failure no longer occurs for this recipe, not that the "
                "cause is understood."
            )
    else:
        verdict = INCONCLUSIVE
        reason = verification.get("reason") or "The verification run did not give a decisive result."
    if outcome == "inconclusive" and verification.get("same_failure") is False:
        notes.append("A different failure occurred; the original defect is neither confirmed nor ruled out.")
    missing = sorted(set(repro_row.get("evidence_kinds", [])) - set(verification_kinds))
    if missing:
        notes.append(f"Evidence kinds present in the reproduction but missing from the verification: {missing}.")
    return {
        "verdict": verdict,
        "reason": reason,
        "baseline_reproduced": baseline,
        "executions": [original, repro_row, verif_row],
        "notes": notes,
        "scope": (
            "The server replays the recorded recipe through the existing engine. The approved test code itself is "
            "not executed here; the system under test is only ever changed by the operator, outside QA-MCP."
        ),
    }
