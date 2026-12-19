"""InvestigationEngine: the only writer of investigation state.

It validates references, applies the state machine, stores every transition together with its event, and makes
stages idempotent. Stage logic (analysis, reproduction, ...) lives in sibling modules and returns values; it
never writes state itself.
"""

from __future__ import annotations

from typing import Any

from coded_autonomous_qa.engines.context import EngineContext
from coded_autonomous_qa.investigation.models import (
    Investigation,
    InvestigationEvent,
    InvestigationRecord,
    InvestigationState,
    RecordKind,
)
from coded_autonomous_qa.investigation.states import TERMINAL, check_resume, check_transition
from coded_autonomous_qa.knowledge import NotFound, StaleInvestigation
from coded_autonomous_qa.knowledge.models import stable_hash
from coded_autonomous_qa.safety.guards import SafetyError, require_test_environment

S = InvestigationState


class InvestigationEngine:
    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx
        self.repo = ctx.repo

    # ------------------------------------------------------------------ create / read
    def start(
        self, defect_id: str, run_id: str | None = None, test_case_id: str | None = None
    ) -> tuple[Investigation, bool]:
        """Create an investigation, or return the open one for the same defect/run/test case (idempotent).

        References are validated against the existing records; nothing is copied. ``created`` is False when an
        existing non-terminal investigation was returned for resumption."""
        env = require_test_environment(self.ctx.settings)
        try:
            defect = self.repo.get_defect(defect_id)
        except NotFound as exc:
            raise SafetyError(f"Defect {defect_id} does not exist.", code="not_found") from exc
        run_id, test_case_id = self._resolve_target(defect, run_id, test_case_id)
        for inv in self.repo.list_investigations(defect_id=defect_id):
            if inv.run_id == run_id and inv.test_case_id == test_case_id and inv.state not in TERMINAL:
                return inv, False
        inv = Investigation(defect_id=defect_id, run_id=run_id, test_case_id=test_case_id, environment=env)
        event = InvestigationEvent(
            investigation_id=inv.id, kind="stage", to_state=S.PENDING, outcome="created", tool="start_bug_investigation"
        )
        return self.repo.save_investigation(inv, event=event), True

    def _resolve_target(
        self, defect: Any, run_id: str | None, test_case_id: str | None
    ) -> tuple[str | None, str | None]:
        """Default to the defect's latest occurrence; refuse a run/test case the defect never saw."""
        occ = defect.occurrences
        if run_id is None and test_case_id is None:
            if not occ and not defect.run_ids:
                return None, None  # an analysis-only defect: investigation continues on what evidence exists
            last = occ[-1] if occ else None
            return (last.run_id, last.test_case_id) if last else (defect.run_ids[-1], None)
        known_runs = {o.run_id for o in occ} | set(defect.run_ids)
        if run_id is not None and run_id not in known_runs:
            raise SafetyError(f"Run {run_id} is not an execution of defect {defect.id}.", code="unknown_run")
        if test_case_id is not None:
            cases = {o.test_case_id for o in occ if run_id in (None, o.run_id)}
            if test_case_id not in cases:
                raise SafetyError(
                    f"Test case {test_case_id} is not recorded for defect {defect.id}.", code="unknown_test_case"
                )
        return run_id, test_case_id

    def get(self, investigation_id: str) -> Investigation:
        try:
            return self.repo.get_investigation(investigation_id)
        except NotFound as exc:
            raise SafetyError(f"Investigation {investigation_id} does not exist.", code="not_found") from exc

    def events(self, investigation_id: str) -> list[InvestigationEvent]:
        self.get(investigation_id)
        return self.repo.list_investigation_events(investigation_id)

    # ------------------------------------------------------------------ transitions
    def transition(
        self,
        investigation_id: str,
        to: InvestigationState,
        *,
        tool: str | None = None,
        actor: str = "server",
        outcome: str = "",
        error_code: str | None = None,
        message: str = "",
        data: dict[str, Any] | None = None,
        expected_state: InvestigationState | None = None,
    ) -> Investigation:
        """Move to ``to`` if legal. ``expected_state`` guards against acting on a stale read; a concurrent writer
        surfaces as ``investigation_conflict``, never as a silent overwrite."""
        inv = self.get(investigation_id)
        if expected_state is not None and inv.state is not expected_state:
            raise SafetyError(
                f"Investigation is {inv.state.value}, expected {expected_state.value}.", code="investigation_conflict"
            )
        check_transition(inv.state, to)
        updated = inv.model_copy(
            update={
                "state": to,
                "resume_state": inv.state if to in (S.BLOCKED, S.FAILED) else None,
                "error_code": error_code if to in (S.BLOCKED, S.FAILED, S.INCONCLUSIVE) else None,
                "message": message,
            }
        )
        event = InvestigationEvent(
            investigation_id=inv.id,
            kind="transition",
            from_state=inv.state,
            to_state=to,
            actor=actor,
            tool=tool,
            outcome=outcome or to.value,
            error_code=error_code,
            message=message,
            data=data or {},
        )
        try:
            return self.repo.save_investigation(updated, event=event, expected_version=inv.version)
        except StaleInvestigation as exc:
            raise SafetyError(str(exc), code="investigation_conflict") from exc

    def resume(self, investigation_id: str, *, tool: str | None = None, actor: str = "operator") -> Investigation:
        """Re-enter the stage a blocked/failed investigation stopped in. The recorded history is kept; the cause
        must have been cleared by the caller (approval granted, environment fixed, ...)."""
        inv = self.get(investigation_id)
        target = inv.resume_state if inv.resume_state not in (None, S.PENDING) else S.ANALYSING
        check_resume(inv.state, target)
        updated = inv.model_copy(update={"state": target, "resume_state": None, "error_code": None, "message": ""})
        event = InvestigationEvent(
            investigation_id=inv.id,
            kind="transition",
            from_state=inv.state,
            to_state=target,
            actor=actor,
            tool=tool,
            outcome="resumed",
        )
        try:
            return self.repo.save_investigation(updated, event=event, expected_version=inv.version)
        except StaleInvestigation as exc:
            raise SafetyError(str(exc), code="investigation_conflict") from exc

    def note_error(self, investigation_id: str, tool: str, error_code: str, message: str) -> None:
        """Record a failed tool call without changing state (e.g. a refused argument)."""
        self.repo.append_investigation_event(
            InvestigationEvent(
                investigation_id=investigation_id,
                kind="error",
                tool=tool,
                outcome="error",
                error_code=error_code,
                message=message[:2000],
            )
        )

    # ------------------------------------------------------------------ stage records
    def add_record(
        self, investigation_id: str, kind: RecordKind, payload: dict[str, Any], *, input_hash: Any = None
    ) -> tuple[InvestigationRecord, bool]:
        """Append an immutable stage record. ``input_hash`` (any JSON-able value) makes the stage idempotent."""
        self.get(investigation_id)
        digest = stable_hash(input_hash) if input_hash is not None else None
        rec = InvestigationRecord(investigation_id=investigation_id, kind=kind, input_hash=digest, payload=payload)
        return self.repo.save_investigation_record(rec)

    def last_record(self, investigation_id: str, kind: RecordKind) -> InvestigationRecord | None:
        records = self.repo.list_investigation_records(investigation_id, kind)
        return records[-1] if records else None

    def resume_point(self, investigation_id: str) -> dict[str, Any]:
        """What an interrupted investigation still has to do, derived from persisted records only."""
        inv = self.get(investigation_id)
        done = {r.kind.value for r in self.repo.list_investigation_records(investigation_id)}
        order = [k.value for k in RecordKind if k is not RecordKind.REPORT]
        return {
            "state": inv.state.value,
            "completed_stages": [k for k in order if k in done],
            "next_stage": next((k for k in order if k not in done), None),
            "terminal": inv.state in TERMINAL,
        }
