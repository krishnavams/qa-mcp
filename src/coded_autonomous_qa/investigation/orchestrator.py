"""InvestigationEngine: the only writer of investigation state.

It validates references, applies the state machine, stores every transition together with its event, and makes
stages idempotent. Stage logic (analysis, reproduction, ...) lives in sibling modules and returns values; it
never writes state itself.
"""

from __future__ import annotations

import json
from typing import Any

from coded_autonomous_qa.engines.context import EngineContext
from coded_autonomous_qa.evidence.completeness import case_completeness
from coded_autonomous_qa.investigation.analysis import EvidenceAnalyzer
from coded_autonomous_qa.investigation.models import (
    Investigation,
    InvestigationEvent,
    InvestigationRecord,
    InvestigationState,
    RecordKind,
    ReproductionOutcome,
    ReproductionPlan,
    TestProposal,
)
from coded_autonomous_qa.investigation.report import ReportBuilder, render_markdown
from coded_autonomous_qa.investigation.reproduction import ReproductionPlanner, business_evaluation, evaluate_outcome
from coded_autonomous_qa.investigation.rootcause import MAX_HOST_CARRIED, MAX_HOST_HYPOTHESES, RootCauseAnalyzer
from coded_autonomous_qa.investigation.states import TERMINAL, check_resume, check_transition
from coded_autonomous_qa.investigation.testgen import ConventionScanner, RegressionTestGenerator
from coded_autonomous_qa.investigation.verification import BLOCKED as V_BLOCKED
from coded_autonomous_qa.investigation.verification import FIXED, compare
from coded_autonomous_qa.knowledge import NotFound, StaleInvestigation
from coded_autonomous_qa.knowledge.models import (
    ApprovalStatus,
    ArtifactSource,
    EvidenceKind,
    TestCase,
    new_id,
    stable_hash,
)
from coded_autonomous_qa.safety.guards import SafetyError, require_execution_permission, require_test_environment

S = InvestigationState


class InvestigationEngine:
    def __init__(self, ctx: EngineContext, execution: Any = None) -> None:
        self.ctx = ctx
        self.repo = ctx.repo
        self._execution = execution

    @property
    def execution(self) -> Any:
        if self._execution is None:
            raise SafetyError("Reproduction needs the execution engine.", code="not_configured")
        return self._execution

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

    def _declared_signal_ids(self, inv: Investigation) -> list[str]:
        try:
            app_id = self.repo.get_defect(inv.defect_id).app_id
        except NotFound:
            return []
        return sorted(s.id for s in self.repo.list_failure_signals(app_id)) if app_id else []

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

    def update_summary(self, investigation_id: str, **values: Any) -> Investigation:
        """Merge small status facts into ``summary`` (no state change, no event)."""
        inv = self.get(investigation_id)
        try:
            return self.repo.save_investigation(
                inv.model_copy(update={"summary": {**inv.summary, **values}}), expected_version=inv.version
            )
        except StaleInvestigation as exc:
            raise SafetyError(str(exc), code="investigation_conflict") from exc

    # ------------------------------------------------------------------ stage: evidence analysis
    def analyse(self, investigation_id: str, *, tool: str = "start_bug_investigation") -> dict[str, Any]:
        """Evidence intelligence. Read-only, so it runs without approval. Idempotent: unchanged evidence returns
        the stored analysis; changed evidence appends a new one. Analysis is only (re)run while the investigation
        is pending or analysing; later states just return what was recorded."""
        inv = self.get(investigation_id)
        if inv.state in (S.PENDING, S.ANALYSING):
            if inv.state is S.PENDING:
                inv = self.transition(inv.id, S.ANALYSING, tool=tool, outcome="analysis started")
            try:
                payload, key = EvidenceAnalyzer(self.ctx).analyse(inv)
            except Exception as exc:  # an analysis fault is a failure, never a quiet success
                self.transition(
                    inv.id,
                    S.FAILED,
                    tool=tool,
                    error_code="analysis_failed",
                    message=f"{type(exc).__name__}: {exc}"[:500],
                )
                raise
            rec, created = self.add_record(inv.id, RecordKind.ANALYSIS, payload, input_hash=key)
            self.repo.append_investigation_event(
                InvestigationEvent(
                    investigation_id=inv.id,
                    kind="stage",
                    tool=tool,
                    outcome="analysis recorded" if created else "analysis unchanged",
                    data={"record_id": rec.id, **rec.payload["summary"]},
                )
            )
            inv = self.update_summary(inv.id, analysis_record_id=rec.id, analysis=rec.payload["summary"])
            if rec.payload["summary"]["usable_evidence"] == 0:
                inv = self.transition(
                    inv.id,
                    S.INCONCLUSIVE,
                    tool=tool,
                    error_code="no_usable_evidence",
                    message="No verified evidence could be analysed; reproduction would be needed to produce some.",
                )
            return {"investigation": inv, "record": rec, "created": created}
        latest = self.last_record(inv.id, RecordKind.ANALYSIS)
        return {"investigation": inv, "record": latest, "created": False}

    def timeline(self, investigation_id: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        inv = self.get(investigation_id)
        rec = self.last_record(inv.id, RecordKind.ANALYSIS)
        if rec is None:
            raise SafetyError("No analysis has been recorded for this investigation yet.", code="no_analysis")
        entries = rec.payload["timeline"]
        return {
            "investigation": inv,
            "record_id": rec.id,
            "total": len(entries),
            "offset": offset,
            "entries": entries[offset : offset + limit],
            "untimed": rec.payload["untimed"] if offset == 0 else [],
            "truncated": rec.payload["timeline_truncated"],
        }

    # ------------------------------------------------------------------ stage: reproduction planning
    def plan_reproduction(
        self, investigation_id: str, *, new_attempt: bool = False, tool: str = "plan_bug_reproduction"
    ) -> dict[str, Any]:
        """Plan a safe reproduction. Nothing runs. The plan replays the original test case up to the failing step
        as a *new* case/plan (its own run id and evidence package). Steps that are not demonstrably read-only
        need a person's approval, bound to the generated plan's content hash (``coded-qa approve <id>``)."""
        inv = self.get(investigation_id)
        if inv.state is S.PENDING:
            self.analyse(inv.id, tool=tool)
            inv = self.get(inv.id)
        existing = self.last_record(inv.id, RecordKind.REPRODUCTION_PLAN)
        if existing is not None and not new_attempt:
            return {"investigation": inv, "record": existing, "created": False}
        if inv.state not in (S.ANALYSING, S.AWAITING_APPROVAL, S.DIAGNOSING):
            raise SafetyError(
                f"A reproduction cannot be planned while the investigation is {inv.state.value}.", code="invalid_state"
            )
        latest = self.last_record(inv.id, RecordKind.REPRODUCTION)
        if latest is not None and latest.payload.get("stage") != "finished":
            raise SafetyError(
                "A reproduction run is still in progress; it is not replaced or retried.",
                code="reproduction_in_progress",
            )
        analysis = self.last_record(inv.id, RecordKind.ANALYSIS)
        if analysis is None:
            raise SafetyError("Run the evidence analysis first.", code="no_analysis")
        if not inv.test_case_id:
            self.transition(inv.id, S.BLOCKED, tool=tool, error_code="no_test_case", message="no test case to replay")
            raise SafetyError("The investigation has no test case to replay.", code="no_test_case")
        try:
            tc = self.repo.get_test_case(inv.test_case_id or "")
        except NotFound as exc:
            self.transition(inv.id, S.BLOCKED, tool=tool, error_code="no_test_case", message="test case missing")
            raise SafetyError(
                f"Test case {inv.test_case_id} is not in the knowledge base.", code="no_test_case"
            ) from exc
        plan, steps = ReproductionPlanner(self.ctx).build(inv, analysis.payload, tc)
        if plan.blockers:
            rec, _ = self.add_record(inv.id, RecordKind.REPRODUCTION_PLAN, plan.model_dump(mode="json"))
            self.transition(
                inv.id, S.BLOCKED, tool=tool, error_code="reproduction_blocked", message="; ".join(plan.blockers)[:500]
            )
            return {"investigation": self.get(inv.id), "record": rec, "created": True}
        plan = self._replay_plan(inv, plan, steps, tc, purpose="Reproduce")
        if plan.requires_approval:
            approval = self.execution.request_approval("plan", plan.plan_id, plan.content_hash, plan.approval_reason)
            plan = plan.model_copy(update={"approval_id": approval.id})
            if inv.state in (S.ANALYSING, S.DIAGNOSING):
                inv = self.transition(
                    inv.id,
                    S.AWAITING_APPROVAL,
                    tool=tool,
                    outcome="approval requested",
                    data={"approval_id": approval.id},
                )
        rec, created = self.add_record(
            inv.id, RecordKind.REPRODUCTION_PLAN, plan.model_dump(mode="json"), input_hash={"plan_id": plan.plan_id}
        )
        self.update_summary(
            inv.id,
            reproduction_plan={
                "plan_id": plan.plan_id,
                "requires_approval": plan.requires_approval,
                "approval_id": plan.approval_id,
            },
        )
        return {"investigation": self.get(inv.id), "record": rec, "created": created}

    def _replay_plan(
        self, inv: Investigation, plan: ReproductionPlan, steps: list[Any], tc: TestCase, *, purpose: str
    ) -> ReproductionPlan:
        """Copy the replayable steps into a NEW test case and plan (own ids, so its own run, fresh browser context
        and evidence package). Steps not shown to be read-only are flagged destructive so the existing approval
        and run gates apply to them. Used by both reproduction and verification."""
        copies = [
            s.model_copy(update={"id": new_id("step"), "destructive": s.destructive or a.classification != "read_only"})
            for s, a in zip(steps, plan.assessments, strict=True)
        ]
        context = _business_replay_context(tc, {s.id: c.id for s, c in zip(steps, copies, strict=True)}, inv.id)
        case = TestCase(
            app_id=tc.app_id,
            title=f"{purpose}: {tc.title}"[:300],
            kind=tc.kind,
            origin="bug_hunter",
            priority=tc.priority,
            start_url=tc.start_url,
            preconditions=list(tc.preconditions),
            steps=copies,
            tags=["investigation", inv.id],
            context=context,
        )
        test_plan = self.execution.create_plan(
            tc.app_id, f"{purpose} defect {inv.defect_id} (investigation {inv.id})", [case]
        )
        return plan.model_copy(
            update={"plan_id": test_plan.id, "test_case_id": case.id, "content_hash": test_plan.content_hash}
        )

    # ------------------------------------------------------------------ stage: reproduction execution
    def run_reproduction(
        self, investigation_id: str, approval_id: str | None = None, *, tool: str = "run_bug_reproduction"
    ) -> dict[str, Any]:
        """Execute the planned reproduction through the existing ExecutionEngine. Gates, in order: execution
        permission and test environment, approval for anything not demonstrably read-only, the URL guard and engine
        checks inside ``start_run``. Never retried automatically; a second call resumes or returns the result."""
        inv = self.get(investigation_id)
        plan_rec = self.last_record(inv.id, RecordKind.REPRODUCTION_PLAN)
        if plan_rec is None:
            raise SafetyError("Plan the reproduction first.", code="no_reproduction_plan")
        plan = ReproductionPlan.model_validate(plan_rec.payload)
        if not plan.plan_id:
            raise SafetyError("The reproduction plan was blocked and has nothing to run.", code="reproduction_blocked")
        latest = self.last_record(inv.id, RecordKind.REPRODUCTION)
        refused = latest is not None and latest.payload.get("stage") == "finished" and not latest.payload.get("run_id")
        if latest is not None and latest.payload.get("plan_id") == plan.plan_id and not refused:
            if latest.payload.get("stage") == "finished":
                return {"investigation": inv, "record": latest, "finished": True, "created": False}
            return self._finalise_reproduction(inv, plan, tool)  # interrupted or host still reporting: resume
        if inv.state is S.BLOCKED and inv.resume_state is not None:
            inv = self.resume(inv.id, tool=tool)  # nothing was executed when a gate refused, so this is safe
        if inv.state not in (S.ANALYSING, S.AWAITING_APPROVAL, S.DIAGNOSING, S.REPRODUCING):
            raise SafetyError(f"Cannot reproduce while the investigation is {inv.state.value}.", code="invalid_state")
        try:
            require_execution_permission(self.ctx.settings)
            if plan.requires_approval:
                if not approval_id:
                    return self._await_approval(inv, plan, tool)
                approval = self.repo.get_approval(approval_id)
                if approval.status is ApprovalStatus.PENDING:
                    return self._await_approval(inv, plan, tool)
                self.execution._check_approval(approval_id, plan.plan_id, plan.content_hash)
        except NotFound as exc:
            raise SafetyError(f"Approval {approval_id} does not exist.", code="not_found") from exc
        except SafetyError as exc:
            self._refuse_reproduction(inv, plan, exc, tool)
            raise
        if inv.state is not S.REPRODUCING:
            inv = self.transition(inv.id, S.REPRODUCING, tool=tool, outcome="reproduction starting")
        self.add_record(
            inv.id,
            RecordKind.REPRODUCTION,
            {"stage": "started", "plan_id": plan.plan_id, "test_case_id": plan.test_case_id},
            input_hash={"started": plan.plan_id},
        )
        try:
            self.execution.start_run(plan.plan_id, approval_id=approval_id)
        except SafetyError as exc:
            self._refuse_reproduction(self.get(inv.id), plan, exc, tool)
            raise
        except Exception as exc:
            self.transition(
                inv.id,
                S.FAILED,
                tool=tool,
                error_code="reproduction_failed",
                message=f"{type(exc).__name__}: {exc}"[:500],
            )
            raise
        return self._finalise_reproduction(self.get(inv.id), plan, tool)

    def _await_approval(self, inv: Investigation, plan: ReproductionPlan, tool: str) -> dict[str, Any]:
        if inv.state in (S.ANALYSING, S.DIAGNOSING):
            inv = self.transition(inv.id, S.AWAITING_APPROVAL, tool=tool, outcome="approval required")
        return {"investigation": inv, "awaiting_approval": True, "approval_id": plan.approval_id, "plan": plan}

    def _refuse_reproduction(self, inv: Investigation, plan: ReproductionPlan, exc: SafetyError, tool: str) -> None:
        """A gate refused before anything executed: outcome ``blocked``, investigation blocked (resumable)."""
        self.add_record(
            inv.id,
            RecordKind.REPRODUCTION,
            {
                "stage": "finished",
                "plan_id": plan.plan_id,
                "outcome": ReproductionOutcome.BLOCKED.value,
                "error_code": exc.code,
                "reason": str(exc)[:500],
                "run_id": None,
            },
            input_hash={"refused": plan.plan_id, "code": exc.code, "at": inv.version},
        )
        if inv.state not in (S.BLOCKED, S.FAILED, S.COMPLETED, S.INCONCLUSIVE):
            self.transition(inv.id, S.BLOCKED, tool=tool, error_code=exc.code, message=str(exc)[:500])

    def _find_run(self, plan: ReproductionPlan) -> Any:
        runs = [r for r in self.repo.list_runs(plan.app_id, limit=200) if r.plan_id == plan.plan_id]
        return max(runs, key=lambda r: r.created_at) if runs else None

    def _finalise_reproduction(self, inv: Investigation, plan: ReproductionPlan, tool: str) -> dict[str, Any]:
        run = self._find_run(plan)
        if run is None:
            return self._finish_reproduction(
                inv,
                plan,
                None,
                {
                    "outcome": "inconclusive",
                    "reason": "the run was interrupted before it was created; it is not retried automatically",
                },
                tool,
            )
        direct = run.summary.get("engine_mode") == "direct"
        if not direct and run.state.value != "executed":
            return {"investigation": inv, "awaiting_host": True, "run_id": run.id, "plan": plan}
        case = self.repo.get_test_case(plan.test_case_id or "")
        results = [r for r in self.repo.list_step_results(run.id) if r.test_case_id == plan.test_case_id]
        evaluation = evaluate_outcome(plan, results, [s.id for s in case.steps], run.state.value)
        evaluation = business_evaluation(
            plan,
            evaluation,
            self._replay_outcome(run.id, plan.test_case_id),
            case.context.get("dropped_outcome_checks"),
        )
        return self._finish_reproduction(inv, plan, run, evaluation, tool)

    def _replay_outcome(self, run_id: str, test_case_id: str | None) -> Any:
        return next((o for o in self.repo.list_business_outcomes(run_id) if o.test_case_id == test_case_id), None)

    def _finish_reproduction(
        self, inv: Investigation, plan: ReproductionPlan, run: Any, evaluation: dict[str, Any], tool: str
    ) -> dict[str, Any]:
        artifacts = self.repo.list_artifacts(run_id=run.id, test_case_id=plan.test_case_id) if run else []
        if artifacts:  # protects the reproduction's evidence from cleanup exactly like the defect's own
            self.repo.link_defect_artifacts(inv.defect_id, [a.id for a in artifacts])
        completeness = (
            case_completeness(self.ctx.settings, self.repo, self.ctx.artifacts, run.id, plan.test_case_id or "")
            if run
            else {}
        )
        payload = {
            "stage": "finished",
            "plan_id": plan.plan_id,
            "run_id": run.id if run else None,
            "test_case_id": plan.test_case_id,
            "engine": plan.engine,
            "engine_mode": run.summary.get("engine_mode") if run else None,
            "original": {
                "run_id": plan.source_run_id,
                "test_case_id": plan.source_test_case_id,
                "failing_step_id": plan.source_failing_step_id,
                "error": plan.source_failing_error,
            },
            "evidence": {
                "artifact_ids": [a.id for a in artifacts],
                "kinds": sorted({a.kind.value for a in artifacts}),
                "complete": completeness.get("complete"),
                "incomplete_kinds": completeness.get("incomplete_kinds", []),
            },
            **evaluation,
        }
        rec, created = self.add_record(
            inv.id, RecordKind.REPRODUCTION, payload, input_hash={"finished": plan.plan_id, "run": payload["run_id"]}
        )
        inv = self.update_summary(inv.id, reproduction={"outcome": payload["outcome"], "run_id": payload["run_id"]})
        if payload["outcome"] == ReproductionOutcome.BLOCKED.value:
            inv = self.transition(
                inv.id, S.BLOCKED, tool=tool, error_code="reproduction_blocked", message=payload["reason"][:500]
            )
        elif inv.state is not S.DIAGNOSING:
            inv = self.transition(inv.id, S.DIAGNOSING, tool=tool, outcome=f"reproduction {payload['outcome']}")
        return {"investigation": inv, "record": rec, "finished": True, "created": created}

    # ------------------------------------------------------------------ stage: root-cause analysis
    def analyse_root_cause(
        self,
        investigation_id: str,
        host_hypotheses: list[dict[str, Any]] | None = None,
        *,
        tool: str = "analyse_root_cause",
    ) -> dict[str, Any]:
        """Rank evidence-backed hypotheses. Read-only and idempotent: the same evidence, reproduction outcome and
        host input return the stored record; anything new appends one. Host hypotheses are untrusted and carried
        forward (re-evaluated) in later calls."""
        inv = self.get(investigation_id)
        host_hypotheses = list(host_hypotheses or [])
        if len(host_hypotheses) > MAX_HOST_HYPOTHESES:
            raise SafetyError(f"At most {MAX_HOST_HYPOTHESES} host hypotheses per call.", code="too_many_hypotheses")
        stored = self.last_record(inv.id, RecordKind.HYPOTHESES)
        if inv.state in (S.GENERATING_TEST, S.AWAITING_TEST_APPROVAL, S.VERIFYING, S.COMPLETED) and stored:
            return {"investigation": inv, "record": stored, "created": False}
        if inv.state is S.REPRODUCING:
            raise SafetyError(
                "A reproduction is still running; finish it before analysing the root cause.",
                code="reproduction_in_progress",
            )
        if inv.state is S.PENDING or (analysis := self.last_record(inv.id, RecordKind.ANALYSIS)) is None:
            raise SafetyError("Run the evidence analysis first.", code="analysis_required")
        if inv.state in TERMINAL:
            if stored:
                return {"investigation": inv, "record": stored, "created": False}
            raise SafetyError(
                f"The investigation is {inv.state.value}; resume it before analysing the root cause.",
                code="investigation_terminal",
            )
        repro = self.last_record(inv.id, RecordKind.REPRODUCTION)
        repro_payload = repro.payload if repro and repro.payload.get("stage") == "finished" else None
        carried = stored.payload.get("host_inputs", []) if stored else []
        merged: dict[str, dict[str, Any]] = {}
        for raw in [*carried, *host_hypotheses]:
            merged.setdefault(stable_hash(raw), raw)
        inputs = list(merged.values())[-MAX_HOST_CARRIED:]
        key = {
            "analysis": analysis.id,
            "reproduction": repro.id if repro_payload and repro else None,
            "host": sorted(merged),
        }
        if signals := self._declared_signal_ids(inv):  # only when present, so earlier keys stay valid
            key["signals"] = signals
        if inv.state in (S.ANALYSING, S.AWAITING_APPROVAL):
            inv = self.transition(inv.id, S.DIAGNOSING, tool=tool, outcome="root-cause analysis started")
        try:
            payload = RootCauseAnalyzer(self.ctx).analyse(
                inv, {**analysis.payload, "record_id": analysis.id}, repro_payload, inputs
            )
        except Exception as exc:  # a fault here is a failure, never a quiet "no cause"
            self.transition(
                inv.id,
                S.FAILED,
                tool=tool,
                error_code="root_cause_failed",
                message=f"{type(exc).__name__}: {exc}"[:500],
            )
            raise
        rec, created = self.add_record(inv.id, RecordKind.HYPOTHESES, payload, input_hash=key)
        self.repo.append_investigation_event(
            InvestigationEvent(
                investigation_id=inv.id,
                kind="stage",
                tool=tool,
                outcome="hypotheses recorded" if created else "hypotheses unchanged",
                data={"record_id": rec.id, **payload["summary"]},
            )
        )
        inv = self.update_summary(
            inv.id,
            hypotheses_record_id=rec.id,
            root_cause_established=payload["root_cause_established"],
            hypotheses=payload["summary"],
        )
        return {"investigation": inv, "record": rec, "created": created}

    # ------------------------------------------------------------------ stage: regression-test proposal
    def generate_regression_test(
        self,
        investigation_id: str,
        host_test: dict[str, Any] | None = None,
        *,
        tool: str = "generate_regression_test",
    ) -> dict[str, Any]:
        """Propose a regression test from the investigation and the target framework's discovered conventions.
        Proposal-only: nothing is written to a repository. A proposal that is ready needs a person's approval
        (`coded-qa approve <id>`), bound to its content hash. Idempotent for unchanged inputs."""
        inv = self.get(investigation_id)
        if inv.state in (S.AWAITING_TEST_APPROVAL, S.VERIFYING, S.COMPLETED) and host_test is None:
            stored = self.last_record(inv.id, RecordKind.TEST_PROPOSAL)
            if stored:
                return self._proposal_view(inv, stored, created=False)
        if inv.state not in (S.DIAGNOSING, S.GENERATING_TEST, S.AWAITING_TEST_APPROVAL):
            raise SafetyError(
                f"A regression test is proposed from a diagnosed investigation; this one is {inv.state.value}.",
                code="diagnosis_required",
            )
        analysis = self.last_record(inv.id, RecordKind.ANALYSIS)
        if analysis is None:
            raise SafetyError("Run the evidence analysis first.", code="analysis_required")
        repro = self.last_record(inv.id, RecordKind.REPRODUCTION)
        repro_payload = repro.payload if repro and repro.payload.get("stage") == "finished" else None
        hyp = self.last_record(inv.id, RecordKind.HYPOTHESES)
        gen = RegressionTestGenerator(self.ctx)
        case = gen.case_for(inv)
        conv = ConventionScanner(self.ctx).discover()
        a_payload = {**analysis.payload, "record_id": analysis.id}
        hyp_payload = hyp.payload if hyp else None
        try:
            proposal = (
                gen.from_host(inv, case, host_test, a_payload, repro_payload, hyp_payload, conv)
                if host_test is not None
                else gen.propose(inv, case, a_payload, repro_payload, hyp_payload, conv)
            )
        except SafetyError:
            raise  # a refused host test stores nothing and changes no state
        except Exception as exc:
            self.transition(
                inv.id, S.FAILED, tool=tool, error_code="test_generation_failed",
                message=f"{type(exc).__name__}: {exc}"[:500],
            )  # fmt: skip
            raise
        key = {
            "analysis": analysis.id,
            "reproduction": repro.id if repro_payload and repro else None,
            "hypotheses": hyp.id if hyp else None,
            "conventions": conv.fingerprint(),
            "hash": proposal.content_hash,
        }
        if inv.state is S.DIAGNOSING or inv.state is S.AWAITING_TEST_APPROVAL:
            inv = self.transition(inv.id, S.GENERATING_TEST, tool=tool, outcome="test proposal started")
        rec, created = self.add_record(
            inv.id, RecordKind.TEST_PROPOSAL, proposal.model_dump(mode="json"), input_hash=key
        )
        self.repo.append_investigation_event(
            InvestigationEvent(
                investigation_id=inv.id,
                kind="stage",
                tool=tool,
                outcome="test proposal recorded" if created else "test proposal unchanged",
                data={"record_id": rec.id, "code_status": proposal.code_status, "ready": proposal.ready_for_approval},
            )
        )
        approval = None
        if proposal.ready_for_approval:
            approval = self.execution.request_approval(
                "test_proposal",
                rec.id,
                proposal.content_hash,
                f"Regression test proposal for defect {inv.defect_id}: {proposal.title}",
            )
            inv = self.transition(inv.id, S.AWAITING_TEST_APPROVAL, tool=tool, outcome="awaiting test approval")
        inv = self.update_summary(
            inv.id,
            test_proposal={
                "record_id": rec.id,
                "code_status": proposal.code_status,
                "ready_for_approval": proposal.ready_for_approval,
                "approval_id": approval.id if approval else None,
            },
        )
        return self._proposal_view(inv, rec, created=created)

    def _proposal_view(self, inv: Investigation, rec: InvestigationRecord, *, created: bool) -> dict[str, Any]:
        info = inv.summary.get("test_proposal") or {}
        approval = None
        if info.get("record_id") == rec.id and info.get("approval_id"):
            approval = self.repo.get_approval(info["approval_id"])
        return {"investigation": inv, "record": rec, "created": created, "approval": approval}

    # ------------------------------------------------------------------ stage: approved verification
    def verify_regression_test(
        self,
        investigation_id: str,
        approval_id: str | None = None,
        run_approval_id: str | None = None,
        *,
        new_attempt: bool = False,
        tool: str = "verify_regression_test",
    ) -> dict[str, Any]:
        """Replay the recorded recipe once more, after the operator changed the system under test, and compare
        it with the original and reproduction executions. Gates, in order: an APPROVED test proposal whose content
        hash still matches (``approval_id``); execution permission and a test environment; a second approval of the
        verification run's plan when a step is not demonstrably read-only (``run_approval_id``); then the existing
        URL and engine checks. Nothing is retried automatically and the application is never modified."""
        inv = self.get(investigation_id)
        records = self.repo.list_investigation_records(inv.id, RecordKind.VERIFICATION)
        ran = [r for r in records if r.payload.get("stage") == "finished" and r.payload.get("run_id")]
        if ran and not new_attempt and records[-1].id == ran[-1].id:
            return {"investigation": inv, "record": ran[-1], "finished": True, "created": False}
        finished_plans = {r.payload.get("plan_id") for r in ran}
        planned = [r for r in records if r.payload.get("stage") == "planned"]
        pending = planned[-1] if planned and planned[-1].payload["plan"]["plan_id"] not in finished_plans else None
        info = inv.summary.get("test_proposal") or {}
        if not info.get("record_id") or inv.state not in (S.AWAITING_TEST_APPROVAL, S.VERIFYING, S.BLOCKED):
            raise SafetyError(
                f"Verification needs an approved regression-test proposal; this investigation is {inv.state.value}.",
                code="proposal_required",
            )
        proposal_rec = self.repo.get_investigation_record(info["record_id"])
        recomputed = RegressionTestGenerator.seal(TestProposal.model_validate(proposal_rec.payload)).content_hash
        if not approval_id:
            raise SafetyError(
                "Pass the approval of the test proposal (approve it with `coded-qa approve`).",
                code="approval_required",
            )
        try:
            self.execution._check_approval(approval_id, proposal_rec.id, recomputed)
        except NotFound as exc:
            raise SafetyError(f"Approval {approval_id} does not exist.", code="not_found") from exc
        if inv.state is S.BLOCKED and inv.resume_state is not None:
            inv = self.resume(inv.id, tool=tool)
        analysis = self.last_record(inv.id, RecordKind.ANALYSIS)
        if analysis is None or not inv.test_case_id:
            raise SafetyError("The investigation has no analysis or test case to verify against.", code="no_analysis")
        if pending is None:
            plan = self._start_verification(inv, analysis, tool)
        else:
            plan = ReproductionPlan.model_validate(pending.payload["plan"])
        try:
            require_execution_permission(self.ctx.settings)
            if plan.requires_approval:
                waiting = {
                    "investigation": inv,
                    "awaiting_approval": True,
                    "approval_id": plan.approval_id,
                    "plan": plan,
                }
                if not run_approval_id:
                    return waiting
                if self.repo.get_approval(run_approval_id).status is ApprovalStatus.PENDING:
                    return waiting
                if self._find_run(plan) is None:  # once the run exists, it has used the approval
                    self.execution._check_approval(run_approval_id, plan.plan_id, plan.content_hash)
        except NotFound as exc:
            raise SafetyError(f"Approval {run_approval_id} does not exist.", code="not_found") from exc
        except SafetyError as exc:
            self._refuse_verification(inv, plan, exc, tool)
            raise
        if inv.state is not S.VERIFYING:
            inv = self.transition(inv.id, S.VERIFYING, tool=tool, outcome="verification starting")
        if self._find_run(plan) is None:
            try:
                self.execution.start_run(plan.plan_id, approval_id=run_approval_id)
            except SafetyError as exc:
                self._refuse_verification(self.get(inv.id), plan, exc, tool)
                raise
            except Exception as exc:
                self.transition(
                    inv.id,
                    S.FAILED,
                    tool=tool,
                    error_code="verification_failed",
                    message=f"{type(exc).__name__}: {exc}"[:500],
                )
                raise
        return self._finalise_verification(self.get(inv.id), plan, analysis, tool)

    def _start_verification(self, inv: Investigation, analysis: InvestigationRecord, tool: str) -> ReproductionPlan:
        tc = self.repo.get_test_case(inv.test_case_id or "")
        plan, steps = ReproductionPlanner(self.ctx).build(inv, analysis.payload, tc)
        if plan.blockers:
            reason = "; ".join(plan.blockers)[:500]
            self.add_record(
                inv.id,
                RecordKind.VERIFICATION,
                {"stage": "finished", "verdict": V_BLOCKED, "reason": reason, "run_id": None},
                input_hash={"blocked": plan.blockers, "at": inv.version},
            )
            self.transition(inv.id, S.BLOCKED, tool=tool, error_code="verification_blocked", message=reason)
            raise SafetyError(reason, code="verification_blocked")
        plan = self._replay_plan(inv, plan, steps, tc, purpose="Verify")
        if plan.requires_approval:
            approval = self.execution.request_approval(
                "plan", plan.plan_id, plan.content_hash, f"Verification run: {plan.approval_reason}"
            )
            plan = plan.model_copy(update={"approval_id": approval.id})
        self.add_record(
            inv.id,
            RecordKind.VERIFICATION,
            {"stage": "planned", "plan": plan.model_dump(mode="json")},
            input_hash={"verification_plan": plan.plan_id},
        )
        return plan

    def _refuse_verification(self, inv: Investigation, plan: ReproductionPlan, exc: SafetyError, tool: str) -> None:
        self.add_record(
            inv.id,
            RecordKind.VERIFICATION,
            {
                "stage": "finished",
                "verdict": V_BLOCKED,
                "error_code": exc.code,
                "reason": str(exc)[:500],
                "plan_id": plan.plan_id,
                "run_id": None,
            },
            input_hash={"refused": plan.plan_id, "code": exc.code, "at": inv.version},
        )
        if inv.state not in (S.BLOCKED, S.FAILED, S.COMPLETED, S.INCONCLUSIVE):
            self.transition(inv.id, S.BLOCKED, tool=tool, error_code=exc.code, message=str(exc)[:500])

    def _finalise_verification(
        self, inv: Investigation, plan: ReproductionPlan, analysis: InvestigationRecord, tool: str
    ) -> dict[str, Any]:
        run = self._find_run(plan)
        if run is None:
            raise SafetyError("The verification run was not created.", code="verification_failed")
        direct = run.summary.get("engine_mode") == "direct"
        if not direct and run.state.value != "executed":
            return {"investigation": inv, "awaiting_host": True, "run_id": run.id, "plan": plan}
        case = self.repo.get_test_case(plan.test_case_id or "")
        results = [r for r in self.repo.list_step_results(run.id) if r.test_case_id == plan.test_case_id]
        evaluation = evaluate_outcome(plan, results, [s.id for s in case.steps], run.state.value)
        evaluation = business_evaluation(
            plan,
            evaluation,
            self._replay_outcome(run.id, plan.test_case_id),
            case.context.get("dropped_outcome_checks"),
        )
        artifacts = self.repo.list_artifacts(run_id=run.id, test_case_id=plan.test_case_id)
        if artifacts:
            self.repo.link_defect_artifacts(inv.defect_id, [a.id for a in artifacts])
        completeness = case_completeness(
            self.ctx.settings, self.repo, self.ctx.artifacts, run.id, plan.test_case_id or ""
        )
        repro = self.last_record(inv.id, RecordKind.REPRODUCTION)
        repro_payload = repro.payload if repro and repro.payload.get("stage") == "finished" else None
        comparison = compare(
            analysis.payload,
            repro_payload,
            {**evaluation, "run_id": run.id},
            sorted({a.kind.value for a in artifacts}),
        )
        payload = {
            "stage": "finished",
            "plan_id": plan.plan_id,
            "run_id": run.id,
            "test_case_id": plan.test_case_id,
            "engine_mode": run.summary.get("engine_mode"),
            "evidence": {
                "artifact_ids": [a.id for a in artifacts],
                "complete": completeness.get("complete"),
                "incomplete_kinds": completeness.get("incomplete_kinds", []),
            },
            "evaluation": evaluation,
            **comparison,
        }
        rec, created = self.add_record(
            inv.id, RecordKind.VERIFICATION, payload, input_hash={"finished": plan.plan_id, "run": run.id}
        )
        inv = self.update_summary(inv.id, verification={"verdict": payload["verdict"], "run_id": run.id})
        verdict = payload["verdict"]
        if verdict == V_BLOCKED:
            inv = self.transition(
                inv.id, S.BLOCKED, tool=tool, error_code="verification_blocked", message=payload["reason"][:500]
            )
        elif verdict == FIXED:
            inv = self.transition(inv.id, S.COMPLETED, tool=tool, outcome=f"verification: {verdict}")
        else:  # still reproducible / inconclusive: the investigation is not finished; another attempt is possible
            inv = self.transition(inv.id, S.AWAITING_TEST_APPROVAL, tool=tool, outcome=f"verification: {verdict}")
        return {"investigation": inv, "record": rec, "finished": True, "created": created}

    # ------------------------------------------------------------------ reports
    def export_report(self, investigation_id: str, *, tool: str = "export_investigation_report") -> dict[str, Any]:
        """Build the developer report (structured JSON and Markdown) from the stored records and keep both through
        the existing artifact store (hashed, manifest-indexed, linked to the defect so cleanup protects them).
        Read-only for the investigation: no state change. Idempotent: unchanged records return the latest export;
        a changed investigation stores a new version and every earlier export is kept."""
        inv = self.get(investigation_id)
        report = ReportBuilder(self.ctx).build(inv)
        content_hash = stable_hash(report)
        markdown = render_markdown(report)
        latest = self.last_record(inv.id, RecordKind.REPORT)
        if latest is not None and latest.payload.get("content_hash") == content_hash:
            return {"investigation": inv, "record": latest, "report": report, "markdown": markdown, "created": False}
        version = len(self.repo.list_investigation_records(inv.id, RecordKind.REPORT)) + 1
        stored: list[dict[str, Any]] = []
        if inv.run_id and inv.test_case_id:
            blobs = (
                ("markdown", ".md", markdown.encode()),
                ("json", ".json", json.dumps(report, indent=2, sort_keys=True).encode()),
            )
            arts = []
            for fmt, suffix, data in blobs:
                art = self.ctx.artifacts.add_bytes(
                    data,
                    suffix=suffix,
                    run_id=inv.run_id,
                    test_case_id=inv.test_case_id,
                    kind=EvidenceKind.INVESTIGATION_REPORT,
                    source=ArtifactSource.SERVER,
                    capture_engine="server",
                    redacted=True,
                    summary=f"Investigation {inv.id} report v{version} ({fmt})",
                    metadata={"investigation_id": inv.id, "version": version, "format": fmt},
                )
                arts.append(art)
                stored.append(
                    {
                        "format": fmt,
                        "artifact_id": art.id,
                        "sha256": art.sha256,
                        "size_bytes": art.size_bytes,
                        "path": str(self.ctx.artifacts.resolve(art)),
                    }
                )
            self.repo.link_defect_artifacts(inv.defect_id, [a.id for a in arts])
        rec, created = self.add_record(
            inv.id,
            RecordKind.REPORT,
            {"version": version, "content_hash": content_hash, "state": inv.state.value, "artifacts": stored,
             "stored": bool(stored)},
            input_hash={"report": content_hash},
        )  # fmt: skip
        self.repo.append_investigation_event(
            InvestigationEvent(
                investigation_id=inv.id,
                kind="stage",
                tool=tool,
                outcome=f"report v{version} exported" if stored else "report built (nothing to store it under)",
                data={"record_id": rec.id, "content_hash": content_hash},
            )
        )
        return {"investigation": inv, "record": rec, "report": report, "markdown": markdown, "created": created}


REPLAY_KEYS = ("outcome_checks", "outcome_evidence_kinds", "expects_refusal", "attempt_step_ids")


def _business_replay_context(tc: TestCase, new_ids: dict[str, str], investigation_id: str) -> dict[str, Any]:
    """The outcome checks of a business case, re-pointed at the replay's own step ids, so the replay's business
    outcome is decided the same way. Scenario, process and dependency keys are not copied: a replay is evidence for
    the investigation, never a scenario run that moves process statuses, and it runs on its own."""
    ctx = tc.context
    if not ctx.get("outcome_checks"):
        return {}
    checks, dropped = [], []
    for c in ctx["outcome_checks"]:
        c = dict(c)
        if c.get("step_id"):
            if c["step_id"] not in new_ids:  # its assertion step is not replayed: say so, never drop it silently
                dropped.append({"check_id": c.get("id"), "description": c.get("description", "")})
                continue
            c["step_id"] = new_ids[c["step_id"]]
        checks.append(c)
    out: dict[str, Any] = {k: ctx[k] for k in REPLAY_KEYS if k in ctx}
    out["outcome_checks"] = checks
    if dropped:
        out["dropped_outcome_checks"] = dropped
    out["attempt_step_ids"] = [new_ids[i] for i in ctx.get("attempt_step_ids") or [] if i in new_ids]
    if (probe := ctx.get("input_probe")) and probe.get("assert_step_id") in new_ids:
        out["input_probe"] = {**probe, "assert_step_id": new_ids[probe["assert_step_id"]]}
    out["replay_of"] = {"test_case_id": tc.id, "investigation_id": investigation_id}
    return out
