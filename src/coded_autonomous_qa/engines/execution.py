"""Execution core shared by Engines 17, 18, 19 and 20.

Plans become runs; runs hand the host action requests; the host reports each
step with ``record_step_result``; when every step is reported the run becomes
``executed`` and its outcome is computed from the reports — never assumed.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from coded_autonomous_qa.adapters.browser import AdapterError, StepOutcome, assertion_for_step
from coded_autonomous_qa.adapters.framework import ResultParseError, parse_junit_xml
from coded_autonomous_qa.engines.context import EngineContext, file_evidence, result
from coded_autonomous_qa.evidence.formats import EvidenceError
from coded_autonomous_qa.evidence.recorder import CaseSession
from coded_autonomous_qa.evidence.redaction import Redactor
from coded_autonomous_qa.knowledge.models import (
    Approval,
    ApprovalStatus,
    ArtifactSource,
    AssertionKind,
    BusinessRule,
    Evidence,
    EvidenceKind,
    ExecutionState,
    RuleStatus,
    StepAction,
    StepResult,
    StepStatus,
    TestCase,
    TestPlan,
    TestRun,
    TestStep,
    VerificationLevel,
    stable_hash,
    utcnow,
)
from coded_autonomous_qa.safety.guards import (
    SafetyError,
    destructive_terms,
    require_execution_permission,
    resolve_readable_path,
    step_text,
)
from coded_autonomous_qa.safety.masking import mask_text, mask_value
from coded_autonomous_qa.safety.secrets import SecretUnavailable, resolve_secrets, secret_names

log = logging.getLogger("coded_autonomous_qa.execution")

STEP_REPORT_TOOL = "record_step_result"
_SAFE_TEST_ID = re.compile(r"^[\w./:\-\[\]=,@ ]{1,300}$")
ASSERTION_ERROR = re.compile(r"assert|expected|mismatch|not (shown|displayed|visible)|did not|should", re.I)


def _tests_without_result(requested: list[str], outcomes: list[Any]) -> list[str]:
    """Requested test ids with no passed, failed or errored entry in the results (a skip proves nothing)."""

    def dotted(text: str) -> str:
        return (
            "."
            + re.sub(r"\.py(?=$|::|/)", "", text.strip().removeprefix("./").rstrip("/"))
            .replace("::", ".")
            .replace("/", ".")
            + "."
        )

    ran = []
    for o in outcomes:
        if o.status != "skipped":
            name = o.test_id.rsplit("::", 1)[-1]
            ran += [dotted(o.test_id), dotted(f"{o.classname}::{name}")]
    missing = []
    for test_id in requested:
        want = dotted(test_id)
        have = ran if "[" in test_id else [re.sub(r"\[.*\]", "", r) for r in ran]
        if not any(want in r for r in have):
            missing.append(test_id)
    return missing


class ExecutionEngine:
    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx
        #: Called for every finished test case with (case, its step results, run id); each returns knowledge updates
        #: reported with the run (e.g. the submission engine learning rules from a rejected valid submission).
        self.case_hooks: list[Callable[[TestCase, list[StepResult], str], list[dict[str, Any]]]] = []
        #: Called once a run is finished and saved, with (run, all step results). Each returns extra result keys
        #: (e.g. ``business_acceptance``); ``message_note`` is appended to the message. A failing hook is reported in
        #: ``finish_hook_errors`` and never changes the run's outcome.
        self.finish_hooks: list[Callable[[TestRun, list[StepResult]], dict[str, Any]]] = []
        #: Called as soon as one case of a run has a final result for every step, with (run, case, its results,
        #: server_timed). ``server_timed`` is True only when the server ran the case itself and no later case had
        #: started; host reports can't establish when an action happened. A hook may update ``run.summary`` in
        #: place (the engine saves the run); a failing hook is logged and never changes the run.
        self.case_done_hooks: list[Callable[[TestRun, TestCase, list[StepResult], bool], None]] = []

    # ------------------------------------------------------------------
    # plans
    # ------------------------------------------------------------------
    def create_plan(self, app_id: str, instruction: str, cases: list[TestCase]) -> TestPlan:
        terms: set[str] = set()
        flagged = False
        for tc in cases:
            for step in tc.steps:
                hits = destructive_terms(step_text(step), self.ctx.settings)
                if hits:
                    step.destructive = True
                    terms.update(hits)
                flagged = flagged or step.destructive
            self.ctx.repo.save_test_case(tc)
        content = [tc.model_dump(exclude={"id"}) for tc in cases]
        plan = TestPlan(
            app_id=app_id,
            instruction=mask_text(instruction)[:4000],
            test_case_ids=[c.id for c in cases],
            destructive=bool(terms) or flagged,
            destructive_terms=sorted(terms),
            content_hash=stable_hash(content),
        )
        return self.ctx.repo.save_plan(plan)

    def plan_cases(self, plan: TestPlan) -> list[TestCase]:
        return [self.ctx.repo.get_test_case(i) for i in plan.test_case_ids]

    def current_hash(self, plan: TestPlan) -> str:
        return stable_hash([tc.model_dump(exclude={"id"}) for tc in self.plan_cases(plan)])

    # ------------------------------------------------------------------
    # approvals (decided out of band with the `coded-qa approve` CLI)
    # ------------------------------------------------------------------
    def request_approval(self, subject_type: str, subject_id: str, content_hash: str, reason: str) -> Approval:
        for existing in self.ctx.repo.list_approvals(ApprovalStatus.PENDING):
            if existing.subject_id == subject_id and existing.content_hash == content_hash:
                return existing
        return self.ctx.repo.save_approval(
            Approval(
                subject_type=subject_type,
                subject_id=subject_id,
                content_hash=content_hash,
                reason=mask_text(reason)[:1000],
            )
        )

    def decide_approval(self, approval_id: str, approve: bool, decided_by: str) -> Approval:
        """Only called from the local CLI, never from an MCP tool."""
        a = self.ctx.repo.get_approval(approval_id)
        if a.status is not ApprovalStatus.PENDING:
            raise SafetyError(f"Approval {approval_id} is already {a.status.value}.")
        now = datetime.now(UTC)
        a = a.model_copy(
            update={
                "status": ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED,
                "decided_at": now.isoformat(timespec="seconds"),
                "decided_by": decided_by,
                "expires_at": (now + timedelta(minutes=self.ctx.settings.approval_ttl_minutes)).isoformat(
                    timespec="seconds"
                ),
            }
        )
        return self.ctx.repo.save_approval(a)

    def _check_approval(self, approval_id: str | None, subject_id: str, content_hash: str) -> Approval | None:
        if not approval_id:
            return None
        a = self.ctx.repo.get_approval(approval_id)
        if a.subject_id != subject_id or a.content_hash != content_hash:
            raise SafetyError(
                "Approval does not match this content (it changed after approval).", code="approval_mismatch"
            )
        if a.status is not ApprovalStatus.APPROVED:
            raise SafetyError(f"Approval {approval_id} is {a.status.value}.", code="approval_not_granted")
        if a.used_at:
            raise SafetyError(
                f"Approval {approval_id} was already used for a run; ask for a new one.", code="approval_used"
            )
        if a.expires_at and datetime.fromisoformat(a.expires_at) < datetime.now(UTC):
            raise SafetyError(f"Approval {approval_id} expired.", code="approval_expired")
        return a

    def _use_approval(self, approval: Approval | None) -> None:
        if approval is not None:
            self.ctx.repo.save_approval(approval.model_copy(update={"used_at": utcnow()}))

    def _destructive_steps(self, cases: list[TestCase]) -> tuple[list[str], list[str]]:
        """Destructive keywords in flagged steps, and flagged steps that match no keyword.

        A step flagged ``destructive`` (for example a business step that changes data, such as an "Approve" click)
        needs approval whether or not its text contains a keyword."""
        terms: set[str] = set()
        flagged: list[str] = []
        for tc in cases:
            for st in tc.steps:
                if not st.destructive:
                    continue
                hits = destructive_terms(step_text(st), self.ctx.settings)
                terms.update(hits)
                if not hits:
                    flagged.append(f"{tc.title}: {st.action.value} {st.target or ''}".strip()[:200])
        return sorted(terms), flagged

    @staticmethod
    def _dependencies(tc: TestCase) -> list[str]:
        return list(tc.context.get("depends_on_case_ids") or [])

    def _check_dependencies(self, cases: list[TestCase]) -> None:
        """A case may depend only on cases selected in the same run that come before it."""
        seen: set[str] = set()
        for tc in cases:
            for dep in self._dependencies(tc):
                if dep not in seen:
                    raise SafetyError(
                        f"Test case '{tc.title}' depends on {dep}, which is not selected before it in this run. "
                        "Select its dependencies too (they run first, in plan order).",
                        code="dependency_not_selected",
                    )
            seen.add(tc.id)

    # ------------------------------------------------------------------
    # runs
    # ------------------------------------------------------------------
    def start_run(
        self,
        plan_id: str,
        test_case_ids: list[str] | None = None,
        approval_id: str | None = None,
        change_id: str | None = None,
    ) -> dict[str, Any]:
        require_execution_permission(self.ctx.settings)
        plan = self.ctx.repo.get_plan(plan_id)
        app = self.ctx.repo.get_application(plan.app_id)
        if self.current_hash(plan) != plan.content_hash:
            raise SafetyError("Plan content changed after it was created; generate a new plan.", code="plan_tampered")
        cases = [tc for tc in self.plan_cases(plan) if not test_case_ids or tc.id in test_case_ids]
        if not cases:
            raise SafetyError("No test cases selected.", code="empty_selection")
        self._check_dependencies(cases)
        destructive, flagged = self._destructive_steps(cases)
        approval = self._check_approval(approval_id, plan.id, plan.content_hash)
        if (destructive or flagged) and approval is None:
            what = ", ".join(destructive)
            if flagged:
                what = ", ".join(filter(None, [what, f"{len(flagged)} step(s) flagged as state-changing"]))
            pending = self.request_approval(
                "plan", plan.id, plan.content_hash, f"Plan contains destructive steps: {what}"
            )
            return result(
                ExecutionState.REQUIRES_APPROVAL,
                f"Plan contains destructive steps ({what}). Nothing was executed. A person must "
                f"approve it locally: `coded-qa approve {pending.id}`, then call execute_test_plan again with "
                f"approval_id='{pending.id}'.",
                approval_id=pending.id,
                destructive_terms=destructive,
                flagged_steps=flagged,
            )
        # Every navigation target goes through the single resolver before anything runs (finding B).
        start_urls: dict[str, str] = {}
        for tc in cases:
            start_urls[tc.id] = self.ctx.resolve_url(tc.start_url or app.base_url, app.base_url)
            for step in tc.steps:
                if step.action is StepAction.NAVIGATE:
                    self.ctx.resolve_url(step.value or step.target or "", start_urls[tc.id])

        engine = self.ctx.engine()  # fails closed on unknown/unavailable/mismatched engines
        run = TestRun(
            app_id=app.id, plan_id=plan.id, approval_id=approval.id if approval else None, change_id=change_id
        )
        if engine.mode == "direct":
            self._use_approval(approval)
            return self._execute_direct(run, cases, start_urls, engine.name)

        # Host-mediated: build every request first, so an unverified/unsupported tool refuses the whole run
        # before any run or step record exists (finding A).
        actions, secret_note = [], None
        for tc in cases:
            hint = {"run_id": run.id, "test_case_id": tc.id, "report_each_step": True}
            notes = []
            if deps := self._dependencies(tc):
                hint["depends_on_case_ids"] = deps
                notes.append("Run this case only after the cases it depends on passed; otherwise report it blocked.")
            if tc.context.get("expects_refusal"):
                notes.append(
                    "The business expects a refusal here: if the application refuses or does not offer the action, "
                    "report that step failed; report blocked only if you could not try it."
                )
            if notes:
                hint["note"] = " ".join(notes)
            reqs = self.ctx.planner.execute_steps(
                start_urls[tc.id],
                tc.steps,
                purpose=f"Execute: {tc.title}",
                report_with=STEP_REPORT_TOOL,
                report_hint=hint,
            )
            for req in reqs:
                if req.contains_secret_refs:
                    if self.ctx.settings.allow_secret_injection:
                        try:
                            req.arguments = resolve_secrets(req.arguments)
                            req.contains_secret_refs = False
                        except SecretUnavailable as exc:
                            raise SafetyError(str(exc), code="secret_unavailable") from exc
                    else:
                        secret_note = (
                            "Arguments contain ${secret:NAME} references that were NOT resolved "
                            "(CODED_QA_ALLOW_SECRET_INJECTION is off). Configure the test account in the "
                            "host, or enable injection; values are never stored or logged."
                        )
                actions.append(req.model_dump())
        self._use_approval(approval)
        for tc in cases:
            for step in tc.steps:
                self.ctx.repo.save_step_result(StepResult(run_id=run.id, test_case_id=tc.id, step_id=step.id))
        run.summary = {
            "test_cases": [tc.id for tc in cases],
            "steps": sum(len(tc.steps) for tc in cases),
            "engine": engine.name,
            "engine_mode": engine.mode,
        }
        self.ctx.repo.save_run(run)
        return result(
            ExecutionState.AWAITING_HOST_EXECUTION,
            f"Run {run.id} created with {run.summary['steps']} step(s) for engine '{engine.name}'. Nothing has "
            f"executed yet: perform the action requests with the host tools and report every step with "
            f"{STEP_REPORT_TOOL}. Host reports are recorded as host_reported, never as independently verified.",
            run_id=run.id,
            engine=engine.name,
            action_requests=actions,
            secret_note=secret_note,
        )

    # ------------------------------------------------------------------
    # direct engines (Playwright, Selenium): the server executes and verifies itself
    # ------------------------------------------------------------------
    @staticmethod
    def _redactor(cases: list[TestCase]) -> Redactor:
        """Knows the secret values these cases refer to, so that no step result is stored with one."""
        redactor = Redactor()
        for name in secret_names([tc.model_dump() for tc in cases]):
            try:
                redactor.add(resolve_secrets(f"${{secret:{name}}}"))
            except SecretUnavailable:
                continue
        return redactor

    @staticmethod
    def _redact_outcome(out: StepOutcome, redactor: Redactor) -> None:
        checked = out.assertion_result or {}
        observed = checked.get("observed")
        # A secret too short to search for is still removed from the field the assertion about it read.
        if "${secret:" in str(checked.get("assertion")) and isinstance(observed, dict) and observed.get("value"):
            shown = f"'value': {observed['value']!r}"
            out.actual = (out.actual or "").replace(shown, "'value': '***'")
            out.error = (out.error or "").replace(shown, "'value': '***'")
            observed["value"] = "***"
        out.actual = redactor.text(out.actual or "")
        out.error = redactor.text(out.error or "")
        out.url = redactor.text(out.url) if out.url else out.url
        out.assertion_result = redactor.scrub(out.assertion_result) if out.assertion_result else None
        out.console_errors = [redactor.text(c) for c in out.console_errors]
        out.network_failures = [redactor.text(n) for n in out.network_failures]
        out.notes = redactor.scrub(out.notes)

    def _execute_direct(
        self, run: TestRun, cases: list[TestCase], start_urls: dict[str, str], engine: str
    ) -> dict[str, Any]:
        adapter = self.ctx.direct_adapter(run.id)
        run.summary = {
            "test_cases": [tc.id for tc in cases],
            "steps": sum(len(tc.steps) for tc in cases),
            "engine": engine,
            "engine_mode": "direct",
        }
        for tc in cases:
            for step in tc.steps:
                self.ctx.repo.save_step_result(StepResult(run_id=run.id, test_case_id=tc.id, step_id=step.id))
        self.ctx.repo.save_run(run)

        redactor = self._redactor(cases)

        def resolve_value(v: str) -> str:
            # Secrets are resolved inside the server process only, at the moment of typing; never stored.
            try:
                return resolve_secrets(v)
            except SecretUnavailable as exc:
                raise AdapterError(str(exc)) from exc

        try:
            adapter.start()
        except Exception as exc:
            msg = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            for r in self.ctx.repo.list_step_results(run.id):
                self._save_direct(
                    r,
                    StepOutcome(
                        StepStatus.BLOCKED, VerificationLevel.UNVERIFIED, error=f"{engine} could not start: {msg}"
                    ),
                    engine,
                    None,
                )
            return self._finish_run(self.ctx.repo.get_run(run.id), self.ctx.repo.list_step_results(run.id))
        try:
            session = adapter.describe()
            run.summary["session"] = session
            self.ctx.repo.save_run(run)
            pending = {r.step_id: r for r in self.ctx.repo.list_step_results(run.id)}
            passed_cases: set[str] = set()
            for tc in cases:
                unmet = [d for d in self._dependencies(tc) if d not in passed_cases]
                if unmet:
                    for i, step in enumerate(tc.steps):
                        out = StepOutcome(
                            StepStatus.BLOCKED,
                            VerificationLevel.UNVERIFIED,
                            error=f"Not run: dependency {', '.join(unmet)} did not pass",
                        )
                        self._save_direct(pending[step.id], out, engine, session, index=i)
                    continue
                base = start_urls[tc.id]
                case = self.ctx.evidence_recorder.case(
                    run_id=run.id, test_case=tc, adapter=adapter, engine=engine, base_url=base
                )
                case.begin()  # fresh context, recording started before the first action
                failed_at: str | None = None
                completed = False
                executed: list[tuple[TestStep, StepOutcome | None]] = []
                try:
                    try:
                        adapter.navigate(base)
                    except Exception as exc:
                        failed_at = f"could not open start URL {base}: {exc}"
                    for i, step in enumerate(tc.steps):
                        if failed_at:
                            out = StepOutcome(
                                StepStatus.BLOCKED, VerificationLevel.UNVERIFIED, error=f"Not run: {failed_at}"
                            )
                            executed.append((step, None))
                        else:
                            out = adapter.run_step(
                                step,
                                base_url=base,
                                resolve_value=resolve_value,
                                resolve_url=partial(self.ctx.resolve_url, base_url=base),
                                shot_name=f"{tc.id}_{i:02d}_{step.action.value}",
                            )
                            self._redact_outcome(out, redactor)
                            executed.append((step, out))
                            if out.status in (StepStatus.FAILED, StepStatus.BLOCKED):
                                failed_at = f"step {i + 1} ({step.action.value}) did not pass"
                        self._save_direct(pending[step.id], out, engine, session, case=case, index=i)
                    completed = True
                    if failed_at is None:
                        passed_cases.add(tc.id)
                    self._case_done(run, tc, server_timed=True)
                finally:
                    # Never raises; an exception above (not a failed step) also keeps all evidence.
                    run.summary.setdefault("evidence", {})[tc.id] = case.finish(
                        failed_at is not None or not completed, executed
                    )
                    self.ctx.repo.save_run(run)
        finally:
            adapter.stop()
        return self._finish_run(self.ctx.repo.get_run(run.id), self.ctx.repo.list_step_results(run.id))

    def _save_direct(
        self,
        rec: StepResult,
        out: StepOutcome,
        engine: str,
        session: dict[str, Any] | None,
        case: CaseSession | None = None,
        index: int = 0,
    ) -> None:
        provenance = {
            "reporter": "server",
            "engine": engine,
            "session": session,
            "url": out.url,
            "duration_ms": out.duration_ms,
            "notes": out.notes,
        }
        evidence = [
            Evidence(
                kind=EvidenceKind.EXECUTION,
                run_id=rec.run_id,
                source_tool=engine,
                verification=out.verification,
                provenance={**provenance, "assertion": out.assertion_result},
                summary=mask_text(f"{out.status.value}: {out.actual or ''} {out.error or ''}".strip())[:4000],
            )
        ]
        # Prefer the artifact store (per-run/per-case layout); a store failure falls back to the plain file reference.
        stored = case.register_screenshot(rec.step_id, out, index) if case else None
        if stored is not None:
            evidence.append(stored)
        elif out.screenshot_path and (
            shot := file_evidence(
                self.ctx,
                out.screenshot_path,
                kind=EvidenceKind.SCREENSHOT,
                summary="engine screenshot after step",
                source_tool=engine,
                run_id=rec.run_id,
            )
        ):
            evidence.append(shot)
        if out.console_errors or out.network_failures:
            log = "\n".join(
                [*(f"console: {c}" for c in out.console_errors), *(f"network: {n}" for n in out.network_failures)]
            )
            evidence.append(
                Evidence(kind=EvidenceKind.LOG, summary=mask_text(log)[:4000], run_id=rec.run_id, source_tool=engine)
            )
        self.ctx.repo.save_step_result(
            rec.model_copy(
                update={
                    "status": out.status,
                    "actual": mask_text(out.actual or "")[:4000] or None,
                    "error": mask_text(out.error or "")[:4000] or None,
                    "evidence": evidence,
                    "recorded_at": utcnow(),
                    "verification": out.verification,
                    "provenance": provenance,
                    "assertion_result": mask_value(out.assertion_result) if out.assertion_result else None,
                }
            )
        )

    def record_step_result(
        self,
        run_id: str,
        step_id: str,
        status: StepStatus,
        source_tool: str,
        actual: str | None = None,
        error: str | None = None,
        screenshot_path: str | None = None,
        log_excerpt: str | None = None,
    ) -> dict[str, Any]:
        run = self.ctx.repo.get_run(run_id)
        if run.state in (ExecutionState.EXECUTED, ExecutionState.VERIFIED):
            raise SafetyError(f"Run {run_id} is already finished.", code="run_finished")
        pending = {r.step_id: r for r in self.ctx.repo.list_step_results(run_id)}
        if step_id not in pending:
            raise SafetyError(f"Step {step_id} is not part of run {run_id}.", code="unknown_step")
        if status is StepStatus.PENDING:
            raise SafetyError("Report a final status (passed, failed, blocked, skipped).", code="invalid_status")
        if run.summary.get("engine_mode") == "direct":
            raise SafetyError(
                "This run was executed by a direct engine; host reports are not accepted.", code="run_not_host_mediated"
            )
        self._check_host_dependency(run_id, pending, pending[step_id], status)
        if pending[step_id].status is not StepStatus.PENDING:
            raise SafetyError(
                f"Step {step_id} was already reported; a recorded result cannot be changed. Start a new run.",
                code="step_already_reported",
            )
        step = self._step(pending[step_id].test_case_id, step_id)
        assertion_check = self._check_host_assertion(step, status, actual)
        cases = [self.ctx.repo.get_test_case(i) for i in run.summary.get("test_cases", [])]
        redactor = self._redactor(cases)
        actual, error, log_excerpt = (redactor.text(t) if t else t for t in (actual, error, log_excerpt))
        provenance = {
            "reporter": "host",
            "source_tool": source_tool,
            "recorded_via": STEP_REPORT_TOOL,
            "assertion_check": assertion_check,
        }
        evidence = [
            Evidence(
                kind=EvidenceKind.EXECUTION,
                run_id=run_id,
                source_tool=source_tool,
                verification=VerificationLevel.HOST_REPORTED,
                provenance=provenance,
                summary=mask_text(f"{status.value}: {actual or ''} {error or ''}".strip())[:4000],
            )
        ]
        if ev := self._host_screenshot(pending[step_id], screenshot_path, source_tool):
            evidence.append(ev)
        if log_excerpt:
            evidence.append(
                Evidence(
                    kind=EvidenceKind.LOG, summary=mask_text(log_excerpt)[:4000], run_id=run_id, source_tool=source_tool
                )
            )
        rec = pending[step_id].model_copy(
            update={
                "status": status,
                "actual": mask_text(actual or "")[:4000] or None,
                "error": mask_text(error or "")[:4000] or None,
                "evidence": evidence,
                "recorded_at": utcnow(),
                "verification": VerificationLevel.HOST_REPORTED,
                "provenance": provenance,
            }
        )
        case_was_pending = self._case_state(list(pending.values()), rec.test_case_id) == "pending"
        self.ctx.repo.save_step_result(rec)
        self._block_unmet_dependents(run_id)
        results = self.ctx.repo.list_step_results(run_id)
        if case_was_pending and self._case_state(results, rec.test_case_id) != "pending":
            self._case_done(run, self.ctx.repo.get_test_case(rec.test_case_id), server_timed=False)
            self.ctx.repo.save_run(run)
        remaining = sum(r.status is StepStatus.PENDING for r in results)
        if remaining:
            run = run.model_copy(update={"state": ExecutionState.IN_PROGRESS})
            self.ctx.repo.save_run(run)
            return result(
                ExecutionState.IN_PROGRESS,
                f"Step recorded; {remaining} step(s) still unreported.",
                run_id=run_id,
                remaining=remaining,
            )
        return self._finish_run(run, results)

    def _case_done(self, run: TestRun, tc: TestCase, *, server_timed: bool) -> None:
        results = [r for r in self.ctx.repo.list_step_results(run.id) if r.test_case_id == tc.id]
        for hook in self.case_done_hooks:
            try:
                hook(run, tc, results, server_timed)
            except Exception as exc:  # must never change or lose the run
                log.warning("case-done hook failed", extra={"ctx": {"run": run.id, "case": tc.id, "error": str(exc)}})

    def _case_state(self, results: list[StepResult], test_case_id: str) -> str:
        """``passed``, ``not_passed`` or ``pending`` for one case of a run."""
        mine = [r for r in results if r.test_case_id == test_case_id]
        if any(r.status is StepStatus.PENDING for r in mine):
            return "pending"
        return "passed" if all(r.status is StepStatus.PASSED for r in mine) else "not_passed"

    def _check_host_dependency(
        self, run_id: str, pending: dict[str, StepResult], rec: StepResult, status: StepStatus
    ) -> None:
        if rec.provenance.get("reason") == "dependency_not_met":
            raise SafetyError(
                "This step was blocked by the server because a case it depends on did not pass.",
                code="dependency_not_met",
            )
        if status is not StepStatus.PASSED:
            return
        results = list(pending.values())
        deps = self._dependencies(self.ctx.repo.get_test_case(rec.test_case_id))
        waiting = [d for d in deps if self._case_state(results, d) == "pending"]
        if waiting:
            raise SafetyError(
                f"Report the case(s) this one depends on first ({', '.join(waiting)}); a step cannot pass before its "
                "dependencies did.",
                code="dependency_pending",
            )

    def _block_unmet_dependents(self, run_id: str) -> None:
        """Server-established: once a dependency finished without passing, its dependents' unreported steps are
        blocked (repeated, because blocking one case can make its own dependents unmet)."""
        changed = True
        while changed:
            changed = False
            results = self.ctx.repo.list_step_results(run_id)
            for case_id in {r.test_case_id for r in results}:
                deps = self._dependencies(self.ctx.repo.get_test_case(case_id))
                failed = [d for d in deps if self._case_state(results, d) == "not_passed"]
                if not failed:
                    continue
                for r in results:
                    if r.test_case_id == case_id and r.status is StepStatus.PENDING:
                        self.ctx.repo.save_step_result(
                            r.model_copy(
                                update={
                                    "status": StepStatus.BLOCKED,
                                    "error": f"Not run: dependency {', '.join(failed)} did not pass",
                                    "recorded_at": utcnow(),
                                    "provenance": {"reporter": "server", "reason": "dependency_not_met"},
                                }
                            )
                        )
                        changed = True

    def _host_screenshot(self, rec: StepResult, path: str | None, source_tool: str) -> Evidence | None:
        """A screenshot reported by the host: copied into the artifact store and re-hashed (verified ingestion).

        If the store refuses it (wrong type, too large, over quota) the plain hashed file reference is kept, as
        before, and the refusal is recorded as a capture issue."""
        if not path:
            return None
        try:
            art = self.ctx.artifacts.add_file(
                path,
                run_id=rec.run_id,
                test_case_id=rec.test_case_id,
                kind=EvidenceKind.SCREENSHOT,
                source=ArtifactSource.HOST,
                capture_engine=source_tool,
                step_id=rec.step_id,
                summary="step screenshot reported by the host",
            )
            return self.ctx.artifacts.evidence_for(art, summary="step screenshot")
        except (EvidenceError, SafetyError) as exc:
            self.ctx.evidence_recorder.record_issue(
                rec.run_id, rec.test_case_id, "ingest", f"host screenshot not stored: {exc}", EvidenceKind.SCREENSHOT
            )
        return file_evidence(
            self.ctx,
            path,
            kind=EvidenceKind.SCREENSHOT,
            summary="step screenshot",
            source_tool=source_tool,
            run_id=rec.run_id,
        )

    def _step(self, test_case_id: str, step_id: str) -> TestStep | None:
        return next((s for s in self.ctx.repo.get_test_case(test_case_id).steps if s.id == step_id), None)

    @staticmethod
    def _check_host_assertion(step: TestStep | None, status: StepStatus, actual: str | None) -> dict[str, Any]:
        """Assertion-specific evidence for host-reported results.

        A host may only report an assertion step as PASSED together with what it observed (``actual``). When the
        step has a text/URL/title assertion, the reported observation must be consistent with it — a PASS that
        contradicts its own evidence is refused. This is still host-reported evidence, never independent."""
        if step is None or (
            step.action not in (StepAction.ASSERT, StepAction.OBSERVE)
            and not (step.action is StepAction.WAIT and step.expected)
        ):
            return {"applies": False}
        if status is not StepStatus.PASSED:
            return {"applies": True, "checked": False}
        if not (actual or "").strip():
            raise SafetyError(
                "A PASSED assertion step must include `actual`: what was observed that satisfies the expectation.",
                code="assertion_evidence_required",
            )
        assertion = assertion_for_step(step)
        if assertion is None or assertion.kind not in (
            AssertionKind.TEXT_VISIBLE,
            AssertionKind.TEXT_ABSENT,
            AssertionKind.URL_CONTAINS,
            AssertionKind.TITLE_CONTAINS,
        ):
            return {"applies": True, "checked": False, "reason": "no text-checkable assertion"}
        norm = lambda t: " ".join((t or "").lower().split())  # noqa: E731
        present = norm(assertion.value) in norm(actual)
        absent = assertion.kind is AssertionKind.TEXT_ABSENT
        consistent = not present if absent else present
        if not consistent:  # contradictory evidence is refused for every text-checkable kind
            detail = "contains it, although it was expected to be absent" if absent else "does not contain it"
            raise SafetyError(
                f"Reported PASS is not supported by the reported observation: expected {assertion.kind.value} "
                f"{assertion.value!r}, but `actual` {detail}.",
                code="assertion_evidence_mismatch",
            )
        return {"applies": True, "checked": True, "assertion": assertion.model_dump(), "consistent": consistent}

    def _finish_run(self, run: TestRun, results: list[StepResult]) -> dict[str, Any]:
        counts = {s.value: 0 for s in StepStatus}
        verification = {v.value: 0 for v in VerificationLevel}
        for r in results:
            counts[r.status.value] += 1
            verification[r.verification.value] += 1
        if counts["failed"]:
            outcome = "failed"
        elif not results or counts["blocked"] or counts["skipped"]:
            outcome = "incomplete"
        else:
            outcome = "passed"
        by_case: dict[str, list[StepResult]] = {}
        for r in results:
            by_case.setdefault(r.test_case_id, []).append(r)
        rule_updates = []
        for tc_id, rs in by_case.items():
            tc = self.ctx.repo.get_test_case(tc_id)
            failed = any(r.status in (StepStatus.FAILED, StepStatus.BLOCKED) for r in rs)
            self._update_history(tc_id, "failed" if failed else "passed", 0.0)
            rule_updates += self._update_rules(tc, rs, run.id)
            for hook in self.case_hooks:
                try:
                    rule_updates += hook(tc, rs, run.id)
                except Exception as exc:  # learning must never change or lose the run's outcome
                    log.warning("case hook failed", extra={"ctx": {"run": run.id, "case": tc_id, "error": str(exc)}})
                    rule_updates.append({"test_case_id": tc_id, "verdict": f"not learned: {exc}"})
        assertion_steps = [
            r
            for r in results
            if (st := self._step(r.test_case_id, r.step_id)) is not None
            and st.action in (StepAction.ASSERT, StepAction.OBSERVE)
        ]
        independently = bool(assertion_steps) and all(
            r.status is StepStatus.PASSED and r.verification is VerificationLevel.INDEPENDENTLY_VERIFIED
            for r in assertion_steps
        )
        if outcome != "passed":
            pass_basis = None
        elif independently:
            pass_basis = VerificationLevel.INDEPENDENTLY_VERIFIED.value
        elif any(r.verification is VerificationLevel.HOST_REPORTED for r in results):
            pass_basis = VerificationLevel.HOST_REPORTED.value
        else:
            pass_basis = VerificationLevel.ENGINE_CONFIRMED.value if not assertion_steps else "unverified"
        direct = run.summary.get("engine_mode") == "direct"
        run = run.model_copy(
            update={
                "state": ExecutionState.EXECUTED,
                "outcome": outcome,
                "finished_at": utcnow(),
                "summary": {
                    **run.summary,
                    "step_counts": counts,
                    "verification_counts": verification,
                    "pass_basis": pass_basis,
                },
            }
        )
        self.ctx.repo.save_run(run)
        who = f"executed by the server with {run.summary.get('engine')}" if direct else "reported by the host"
        basis = f" Pass basis: {pass_basis}." if pass_basis else ""
        out = result(
            ExecutionState.EXECUTED,
            f"All steps {who}. Outcome: {outcome}.{basis}",
            run_id=run.id,
            outcome=outcome,
            pass_basis=pass_basis,
            step_counts=counts,
            verification_counts=verification,
            rule_updates=rule_updates,
        )
        for finish_hook in self.finish_hooks:
            try:
                extra = dict(finish_hook(run, results) or {})
            except Exception as exc:  # the run's outcome is already decided and saved
                log.warning("finish hook failed", extra={"ctx": {"run": run.id, "error": str(exc)}})
                out.setdefault("finish_hook_errors", []).append(f"{type(exc).__name__}: {exc}")
                continue
            if note := extra.pop("message_note", None):
                out["message"] = f"{out['message']} {note}"
            out.update(extra)
        return out

    def _update_rules(self, tc: TestCase, results: list[StepResult], run_id: str) -> list[dict[str, Any]]:
        """Decide rules from their *mapped assertion step* only (finding E).

        * independently verified assertion passed (and every earlier step passed) -> VERIFIED
        * independently verified assertion failed (earlier steps passed)           -> REFUTED
        * host-reported pass/fail -> status unchanged; confidence nudged; provenance recorded
        * no mapped assertion, or the probe did not reach it                      -> inconclusive, unchanged
        """
        updates: list[dict[str, Any]] = []
        by_step = {r.step_id: r for r in results}
        order = [s.id for s in tc.steps]
        for rule_id in tc.rule_ids:
            try:
                rule = self.ctx.repo.get_rule(rule_id)
            except KeyError:
                continue
            step_id = tc.rule_assertions.get(rule_id)
            step = self._step(tc.id, step_id) if step_id else None
            res = by_step.get(step_id or "")
            assertion = assertion_for_step(step) if step else None
            if not step_id or res is None or assertion is None:
                updates.append(
                    {
                        "rule_id": rule_id,
                        "status": rule.status.value,
                        "verdict": "not verifiable: the probe has no mapped, machine-checkable assertion",
                    }
                )
                continue
            before = order[: order.index(step_id)]
            reached = all(by_step[s].status is StepStatus.PASSED for s in before if s in by_step)
            level = res.verification
            provenance = {
                "level": level.value,
                "run_id": run_id,
                "test_case_id": tc.id,
                "step_id": step_id,
                "assertion": assertion.model_dump(),
                "engine": res.provenance.get("engine"),
                "reporter": res.provenance.get("reporter"),
                "observed": (res.assertion_result or {}).get("observed"),
                "at": utcnow(),
            }
            status, confidence = rule.status, rule.confidence
            if not reached or res.status not in (StepStatus.PASSED, StepStatus.FAILED):
                verdict = "inconclusive: the probe did not reach its assertion"
            elif level is VerificationLevel.INDEPENDENTLY_VERIFIED:
                if res.status is StepStatus.PASSED:
                    status, confidence, verdict = RuleStatus.VERIFIED, max(confidence, 0.95), "verified"
                else:
                    status, confidence, verdict = RuleStatus.REFUTED, max(confidence, 0.9), "refuted"
            elif res.status is StepStatus.PASSED:
                confidence = min(0.9, round(confidence + 0.1, 2))
                verdict = "host-reported confirmation (not independently verified; status unchanged)"
            else:
                confidence = max(0.05, round(confidence - 0.2, 2))
                verdict = "host-reported contradiction (not independently verified; status unchanged)"
            provenance["verdict"] = verdict
            ev = Evidence(
                kind=EvidenceKind.EXECUTION,
                run_id=run_id,
                source_tool=res.provenance.get("engine") or res.provenance.get("source_tool") or "host",
                verification=level,
                provenance=provenance,
                summary=mask_text(f"Rule probe '{tc.title}': assertion {res.status.value} ({level.value})")[:4000],
            )
            rule = BusinessRule.model_validate(
                {
                    **rule.model_dump(),
                    "status": status,
                    "confidence": confidence,
                    "evidence": [*rule.evidence, ev.model_dump()][-25:],
                    "verification": provenance,
                    "updated_at": utcnow(),
                }
            )
            self.ctx.repo.save_rule(rule)
            updates.append(
                {
                    "rule_id": rule_id,
                    "verdict": verdict,
                    "status": rule.status.value,
                    "confidence": rule.confidence,
                    "level": level.value,
                }
            )
        return updates

    def _update_history(
        self, test_id: str, status: str, duration: float, changed_files: list[str] | None = None
    ) -> None:
        h = self.ctx.repo.get_test_history(test_id)
        flips = h.flips + (1 if h.last_status and h.last_status != status and status in ("passed", "failed") else 0)
        runs = h.runs + 1
        h = h.model_copy(
            update={
                "runs": runs,
                "failures": h.failures + (status == "failed"),
                "last_status": status,
                "flips": flips,
                "last_failed_at": utcnow() if status == "failed" else h.last_failed_at,
                "avg_duration_s": round((h.avg_duration_s * h.runs + duration) / runs, 3),
            }
        )
        self.ctx.repo.save_test_history(h)
        for f in changed_files or []:
            self.ctx.repo.record_failure_association(f, test_id, status == "failed")

    # ------------------------------------------------------------------
    # existing automated tests (run by the host's own test tooling)
    # ------------------------------------------------------------------
    def run_existing_tests(self, test_ids: list[str], change_id: str | None = None) -> dict[str, Any]:
        require_execution_permission(self.ctx.settings)
        if not test_ids:
            raise SafetyError("No test ids given.", code="empty_selection")
        for t in test_ids:
            if not _SAFE_TEST_ID.match(t) or t.startswith("-"):
                raise SafetyError(f"Unsafe test id: {t!r}", code="invalid_test_id")
        if change_id:
            self.ctx.repo.get_change_set(change_id)
        run = TestRun(kind="existing_tests", change_id=change_id, summary={"test_ids": test_ids})
        junit: Path | None = self.ctx.settings.results_dir / f"{run.id}.xml"
        cmd = list(self.ctx.settings.test_runner_cmd)
        if any("{junit}" in c for c in cmd):
            cmd = [c.replace("{junit}", str(junit)) for c in cmd]
        elif "pytest" in " ".join(cmd):
            cmd.append(f"--junitxml={junit}")
        else:
            junit = None
        command = " ".join(shlex.quote(c) for c in [*cmd, *test_ids])
        req = self.ctx.planner.run_tests(
            command,
            purpose="Run the selected existing tests with the project's runner.",
            report_with="ingest_test_results",
            report_hint={"run_id": run.id, "junit_path": str(junit) if junit else None},
        )
        run.summary["command"] = command
        run.summary["junit_path"] = str(junit) if junit else None
        self.ctx.repo.save_run(run)
        return result(
            ExecutionState.AWAITING_HOST_EXECUTION,
            "Tests have NOT been run by this server. Run the command with the host's execution tool, then call "
            "ingest_test_results with the run_id" + ("." if junit else " and the JUnit XML path your runner wrote."),
            run_id=run.id,
            action_requests=[req.model_dump()],
        )

    def ingest_test_results(self, run_id: str, junit_path: str | None = None) -> dict[str, Any]:
        run = self.ctx.repo.get_run(run_id)
        if run.kind != "existing_tests":
            raise SafetyError("Only existing-test runs take JUnit results.", code="wrong_run_kind")
        if run.state is ExecutionState.EXECUTED:
            raise SafetyError("Results for this run were already ingested.", code="run_finished")
        path = resolve_readable_path(junit_path or run.summary.get("junit_path") or "", self.ctx.settings)
        try:
            summary = parse_junit_xml(path)
        except ResultParseError as exc:
            return result(ExecutionState.FAILED, f"Could not parse results: {exc}", run_id=run_id)
        changed = []
        if run.change_id:
            changed = [f["path"] for f in self.ctx.repo.get_change_set(run.change_id).files]
        for o in summary.outcomes:
            if o.status != "skipped":
                self._update_history(
                    o.test_id, "failed" if o.status in ("failed", "error") else "passed", o.duration_s, changed
                )
        counts = summary.counts
        failures = [
            {
                "test_id": o.test_id,
                "status": o.status,
                "message": mask_text(o.message)[:1000],
                "details": mask_text(o.details)[:3000],
            }
            for o in summary.outcomes
            if o.status in ("failed", "error")
        ]
        ev = file_evidence(self.ctx, str(path), kind=EvidenceKind.TEST_RESULT, summary=json.dumps(counts))
        missing = []
        if "pytest" in run.summary.get("command", ""):  # only pytest ids can be matched to JUnit entries
            missing = _tests_without_result(run.summary.get("test_ids", []), summary.outcomes)
        if failures:
            outcome = "failed"
        elif missing or not counts["passed"]:
            outcome = "incomplete"
        else:
            outcome = "passed"
        run = run.model_copy(
            update={
                "state": ExecutionState.EXECUTED,
                "outcome": outcome,
                "finished_at": utcnow(),
                "summary": {
                    **run.summary,
                    "counts": counts,
                    "failures": failures,
                    "tests_without_result": missing,
                    "evidence": ev.model_dump() if ev else None,
                    "outcomes": [o.__dict__ for o in summary.outcomes][:2000],
                },
            }
        )
        self.ctx.repo.save_run(run)
        return result(
            ExecutionState.EXECUTED,
            f"Ingested {len(summary.outcomes)} result(s) from the runner: {counts}. Outcome: {outcome}. "
            + (f"No result for: {', '.join(missing[:10])}. " if missing else "")
            + "Test history updated.",
            run_id=run_id,
            outcome=outcome,
            counts=counts,
            failures=failures[:50],
            tests_without_result=missing,
        )
