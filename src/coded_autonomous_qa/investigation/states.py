"""The investigation state machine: which transitions are legal. Nothing else may change ``state``."""

from __future__ import annotations

from coded_autonomous_qa.investigation.models import InvestigationState as S
from coded_autonomous_qa.safety.guards import SafetyError

TERMINAL = frozenset({S.COMPLETED, S.FAILED, S.BLOCKED, S.INCONCLUSIVE})
# Terminal states an operator can resume from after fixing the cause (the resume_state is recorded).
RESUMABLE = frozenset({S.BLOCKED, S.FAILED})

_ENDS = {S.FAILED, S.BLOCKED, S.INCONCLUSIVE}
TRANSITIONS: dict[S, frozenset[S]] = {
    S.PENDING: frozenset({S.ANALYSING} | _ENDS),
    S.ANALYSING: frozenset({S.AWAITING_APPROVAL, S.REPRODUCING, S.DIAGNOSING} | _ENDS),
    S.AWAITING_APPROVAL: frozenset({S.REPRODUCING, S.DIAGNOSING} | _ENDS),
    S.REPRODUCING: frozenset({S.DIAGNOSING} | _ENDS),
    S.DIAGNOSING: frozenset({S.GENERATING_TEST, S.REPRODUCING, S.AWAITING_APPROVAL} | _ENDS | {S.COMPLETED}),
    S.GENERATING_TEST: frozenset({S.AWAITING_TEST_APPROVAL} | _ENDS | {S.COMPLETED}),
    S.AWAITING_TEST_APPROVAL: frozenset({S.VERIFYING, S.GENERATING_TEST, S.COMPLETED} | _ENDS),
    S.VERIFYING: frozenset({S.COMPLETED, S.AWAITING_TEST_APPROVAL} | _ENDS),
    S.COMPLETED: frozenset(),
    S.FAILED: frozenset(),
    S.BLOCKED: frozenset(),
    S.INCONCLUSIVE: frozenset(),
}


def check_transition(src: S, dst: S) -> None:
    if dst not in TRANSITIONS[src]:
        raise SafetyError(f"Illegal investigation transition {src.value} -> {dst.value}.", code="invalid_transition")


def check_resume(state: S, target: S) -> None:
    """Resuming a blocked/failed investigation re-enters the stage it stopped in, nothing else."""
    if state not in RESUMABLE:
        raise SafetyError(f"An investigation in state {state.value} cannot be resumed.", code="not_resumable")
    if target in TERMINAL or target is S.PENDING:
        raise SafetyError(f"Cannot resume into {target.value}.", code="invalid_transition")
