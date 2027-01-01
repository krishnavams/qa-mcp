"""Business Outcome Validation: whether a test case achieved its business outcome, decided apart from whether its
steps passed.

* The **execution outcome** (passed / failed / incomplete) says whether the steps ran. The **business verdict**
  (accepted / rejected / unverified / blocked) says whether the business result the case exists for actually happened.
  A run's ``outcome`` and ``pass_basis`` keep their meaning; ``business_acceptance`` is reported next to them.
* ``accepted`` needs every required outcome check to hold **and** to be independently verified by the server: a
  read-only query it ran itself, a HAR or backend log it captured itself, or a UI assertion a direct engine evaluated.
  Host-reported checks are never more than ``host_reported`` (decision Q5), so they can reject but never accept.
* A source that is not available (database not allow-listed, artifact missing) makes a check ``unverified`` with the
  reason; it is never treated as success.
* A case with no outcome check is ``unverified``: "no business assertion".
* A duplicate-submission or failure-recovery case is ``accepted`` only with a check that can tell one item from two:
  "a record exists" cannot.
* A case that did not reach the point its outcome depends on (a failed or blocked step before it, a dependency that
  did not pass) is ``blocked``. For a scenario that expects a refusal, the attempted step itself may fail: a refused
  action is the expected result, and the checks decide. An attempt that was never made (blocked, skipped, not run) is
  ``blocked``, not a refusal.
* An input probe (negative or boundary scenario) is judged by what was stored once its input was sent; whether the
  field showed the right message is the run's own result. Probes never change process, step or transition statuses.
* The validator runs as an :class:`ExecutionEngine` finish hook: it cannot change the step results or the run outcome,
  and its errors are reported, not raised.
* Process, step and transition statuses change only on outcomes decided by independently verified checks.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from coded_autonomous_qa.adapters.database import resolve_database, run_readonly_postgres
from coded_autonomous_qa.adapters.framework import ReadOnlyQueryError, run_readonly_query
from coded_autonomous_qa.business.models import (
    COUNT_OPS,
    AcceptanceVerdict,
    BusinessOutcome,
    BusinessProcess,
    CheckResult,
    Expectation,
    ExpectOp,
    OutcomeCheck,
    OutcomeSource,
    decimal_of,
)
from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.engines.execution import ExecutionEngine
from coded_autonomous_qa.knowledge.models import (
    Artifact,
    ArtifactSource,
    Evidence,
    EvidenceKind,
    ExecutionState,
    RuleStatus,
    StepResult,
    StepStatus,
    TestCase,
    TestRun,
    VerificationLevel,
    utcnow,
)
from coded_autonomous_qa.logging_setup import get_logger
from coded_autonomous_qa.safety.guards import SafetyError, resolve_readable_path
from coded_autonomous_qa.safety.masking import mask_text

log = get_logger("business.outcomes")

A = AcceptanceVerdict
IV = VerificationLevel.INDEPENDENTLY_VERIFIED
HOST = VerificationLevel.HOST_REPORTED
#: A verdict for a group (scenario or run): any rejection decides, then anything blocked, then anything unverified.
_PRECEDENCE = [A.REJECTED, A.BLOCKED, A.UNVERIFIED, A.ACCEPTED]
#: Scenarios that exist to show there is exactly one item afterwards.
_ONE_ITEM_KINDS = {"duplicate_submission", "failure_recovery"}
#: Scenarios that test input validation, not the process.
_PROBE_KINDS = {"negative", "boundary"}
_SHOWN = 200


def combine(verdicts: Iterable[AcceptanceVerdict]) -> AcceptanceVerdict:
    found = set(verdicts)
    if not found:
        return A.UNVERIFIED
    return next(v for v in _PRECEDENCE if v in found)


def is_business_case(tc: TestCase) -> bool:
    return bool(tc.context.get("scenario_id") or tc.context.get("outcome_checks"))


def case_checks(tc: TestCase) -> list[OutcomeCheck]:
    return [OutcomeCheck.model_validate(c) for c in tc.context.get("outcome_checks") or []]


def _json_safe(found: dict[str, Any]) -> dict[str, Any]:
    return {k: (v.value if isinstance(v, (A, VerificationLevel)) else v) for k, v in found.items()}


def _shown(value: Any) -> str:
    return mask_text("NULL" if value is None else str(value))[:_SHOWN]


class OutcomeValidator:
    def __init__(self, ctx: EngineContext, execution: ExecutionEngine) -> None:
        self.ctx = ctx
        self.execution = execution
        execution.finish_hooks.append(self.on_run_finished)
        execution.case_done_hooks.append(self.on_case_done)

    def on_case_done(self, run: TestRun, tc: TestCase, results: list[StepResult], server_timed: bool) -> None:
        """Read the case's 'after_case' checks now, before a later case can change what they observe. The reading is
        kept in the run (``business_case_checks``) and used when the run's business outcome is decided."""
        try:
            checks = [c for c in case_checks(tc) if c.when == "after_case"]
        except ValidationError:
            return  # reported when the case is decided
        if not checks:
            return
        readings = run.summary.setdefault("business_case_checks", {}).setdefault(tc.id, {})
        for c in checks:
            readings[c.id] = {
                "result": _json_safe(self._database(c)),
                "read_at": utcnow(),
                "server_timed": server_timed,
            }

    # ------------------------------------------------------------------ hook and tools
    def on_run_finished(self, run: TestRun, results: list[StepResult]) -> dict[str, Any]:
        cases = self._cases(results)
        if not any(is_business_case(tc) for tc in cases):
            return {}  # runs without business cases are reported exactly as before
        acceptance = self._evaluate(run.id, cases, results)
        return {
            "business_acceptance": acceptance,
            "message_note": f"Business acceptance: {acceptance['verdict']} "
            f"({self._counts_text(acceptance['counts'])}); the execution outcome alone is not an acceptance.",
        }

    def verify(self, run_id: str, *, keep_readings: bool = False) -> dict[str, Any]:
        """Re-evaluate a finished run (for example after a database became reachable). With ``keep_readings``, checks
        already read stay as they were: a late host report must not re-read a database that has since changed."""
        run = self._finished(run_id)
        results = self.ctx.repo.list_step_results(run.id)
        cases = self._cases(results)
        if not any(is_business_case(tc) for tc in cases):
            return result(
                ExecutionState.ANALYZED,
                "This run has no business test case (no scenario and no outcome check); nothing to decide.",
                run_id=run.id,
                business_acceptance=None,
            )
        acceptance = self._evaluate(run.id, cases, results, keep_readings=keep_readings)
        return result(
            ExecutionState.ANALYZED,
            f"Business acceptance re-evaluated: {acceptance['verdict']} ({self._counts_text(acceptance['counts'])}).",
            run_id=run.id,
            business_acceptance=acceptance,
        )

    def acceptance(self, run_id: str) -> dict[str, Any]:
        run = self.ctx.repo.get_run(run_id)
        outcomes = self.ctx.repo.list_business_outcomes(run.id)
        summary = run.summary.get("business_acceptance")
        if not outcomes:
            note = (
                "No business outcome recorded: the run is not finished."
                if run.state is not ExecutionState.EXECUTED
                else "No business outcome recorded: the run has no business test case."
            )
            return result(ExecutionState.ANALYZED, note, run_id=run.id, business_acceptance=None, outcomes=[])
        return result(
            ExecutionState.ANALYZED,
            f"Execution outcome: {run.outcome}. Business acceptance: {summary['verdict'] if summary else 'unknown'}.",
            run_id=run.id,
            execution_outcome=run.outcome,
            business_acceptance=summary,
            outcomes=[o.model_dump(mode="json") for o in outcomes],
        )

    def reset_verified(self, *, apply: bool = False) -> dict[str, Any]:
        """Every process, step and transition status that says 'verified', in every stored version; with ``apply``,
        set back to 'inferred' so that new runs have to earn it again. A person's decision (``coded-qa
        reset-verified``), not a tool a host can call. Past run outcomes are history and stay as recorded."""
        items: list[dict[str, Any]] = []
        for app in self.ctx.repo.list_applications():
            for latest in self.ctx.repo.list_processes(app.id):
                for process in self.ctx.repo.list_process_versions(latest.id):
                    changed, notes = _verified_as_inferred(process)
                    if not notes:
                        continue
                    items += [{**n, "process": process.name, "version": process.version} for n in notes]
                    if apply:
                        evidence = Evidence(
                            kind=EvidenceKind.HUMAN,
                            summary=f"Reset from verified to inferred by a person: {len(notes)} status(es).",
                            source_tool="cli:reset-verified",
                            provenance={"reset": [f"{n['kind']} {n['id']}" for n in notes]},
                        )
                        self.ctx.repo.update_process_status(_apply(process, changed, evidence))
        return {"items": items, "applied": apply}

    def record_host_check(
        self,
        run_id: str,
        test_case_id: str,
        check_id: str,
        verdict: AcceptanceVerdict,
        observed: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """A result the host determined for a ``host`` check. Stored as host_reported: it can reject, never accept."""
        if verdict not in (A.ACCEPTED, A.REJECTED):
            raise SafetyError("A host can report a check as accepted or rejected only.", code="invalid_verdict")
        run = self.ctx.repo.get_run(run_id)
        tc = self.ctx.repo.get_test_case(test_case_id)
        if test_case_id not in {r.test_case_id for r in self.ctx.repo.list_step_results(run.id)}:
            raise SafetyError(f"Test case {test_case_id} is not part of run {run_id}.", code="case_not_in_run")
        check = next((c for c in case_checks(tc) if c.id == check_id), None)
        if check is None:
            raise SafetyError(f"Test case {test_case_id} has no outcome check {check_id}.", code="not_found")
        if check.source is not OutcomeSource.HOST:
            raise SafetyError(
                f"Check {check_id} is a {check.source.value} check; the server decides it itself.",
                code="check_not_host",
            )
        reports = dict(run.summary.get("business_host_checks") or {})
        reports.setdefault(test_case_id, {})[check_id] = {
            "verdict": verdict.value,
            "observed": _shown(observed) if observed is not None else None,
            "note": mask_text(note)[:1000],
            "recorded_at": utcnow(),
        }
        run = run.model_copy(update={"summary": {**run.summary, "business_host_checks": reports}})
        self.ctx.repo.save_run(run)
        if run.state is not ExecutionState.EXECUTED:
            return result(
                ExecutionState.RECORDED,
                "Host check result stored (host_reported). It is evaluated when the run finishes.",
                run_id=run.id,
            )
        out = self.verify(run.id, keep_readings=True)
        out["execution_state"] = ExecutionState.RECORDED.value
        out["message"] = "Host check result stored (host_reported; it can reject, never accept). " + out["message"]
        return out

    # ------------------------------------------------------------------ evaluation
    def _cases(self, results: list[StepResult]) -> list[TestCase]:
        ids = list(dict.fromkeys(r.test_case_id for r in results))
        return [self.ctx.repo.get_test_case(i) for i in ids]

    def _finished(self, run_id: str) -> TestRun:
        run = self.ctx.repo.get_run(run_id)
        if run.state is not ExecutionState.EXECUTED:
            raise SafetyError(
                f"Run {run_id} is not finished ({run.state.value}); its business outcome is decided when it is.",
                code="run_not_finished",
            )
        return run

    def _evaluate(
        self, run_id: str, cases: list[TestCase], results: list[StepResult], *, keep_readings: bool = False
    ) -> dict[str, Any]:
        run = self.ctx.repo.get_run(run_id)
        host = run.summary.get("business_host_checks") or {}
        earlier: dict[str, dict[str, CheckResult]] = {}
        if keep_readings:
            for old in self.ctx.repo.list_business_outcomes(run.id):
                earlier[old.test_case_id] = {c.check_id: c for c in old.checks if c.source is not OutcomeSource.HOST}
        outcomes: list[BusinessOutcome] = []
        for tc in cases:
            if not is_business_case(tc):
                continue
            mine = [r for r in results if r.test_case_id == tc.id]
            outcome = self._case(run, tc, mine, host.get(tc.id) or {}, earlier.get(tc.id) or {})
            outcomes.append(self.ctx.repo.save_business_outcome(outcome))
        scenarios: dict[str, dict[str, Any]] = {}
        for o in outcomes:
            if o.scenario_id:
                entry = scenarios.setdefault(
                    o.scenario_id, {"scenario_id": o.scenario_id, "kind": o.scenario_kind, "test_case_ids": []}
                )
                entry["test_case_ids"].append(o.test_case_id)
                entry.setdefault("_verdicts", []).append(o.verdict)
        for entry in scenarios.values():
            entry["verdict"] = combine(entry.pop("_verdicts")).value
        counts = {v.value: sum(o.verdict is v for o in outcomes) for v in A}
        acceptance = {
            "verdict": combine(o.verdict for o in outcomes).value,
            "counts": counts,
            "scenarios": list(scenarios.values()),
            "cases": [
                {"test_case_id": o.test_case_id, "verdict": o.verdict.value, "outcome_id": o.id, "reason": o.reason}
                for o in outcomes
            ],
            "evaluated_at": utcnow(),
        }
        acceptance["knowledge_updates"] = self._update_knowledge(run.id, outcomes, cases)
        run = self.ctx.repo.get_run(run_id)
        self.ctx.repo.save_run(run.model_copy(update={"summary": {**run.summary, "business_acceptance": acceptance}}))
        log.info("business acceptance", extra={"ctx": {"run": run_id, "verdict": acceptance["verdict"], **counts}})
        return acceptance

    def _case(
        self,
        run: TestRun,
        tc: TestCase,
        rs: list[StepResult],
        host: dict[str, Any],
        earlier: dict[str, CheckResult],
    ) -> BusinessOutcome:
        ctx = tc.context
        base: dict[str, Any] = {
            "run_id": run.id,
            "test_case_id": tc.id,
            "scenario_id": ctx.get("scenario_id"),
            "scenario_kind": ctx.get("scenario_kind"),
            "process_id": ctx.get("process_id"),
            "process_version": ctx.get("process_version"),
            "expects_refusal": bool(ctx.get("expects_refusal")),
            "attempted_step_id": ctx.get("attempt_process_step_id"),
            "execution_outcome": _execution_outcome(rs),
        }
        try:
            checks = case_checks(tc)
        except ValidationError as exc:
            return BusinessOutcome(**base, verdict=A.UNVERIFIED, reason=f"Outcome checks are not valid: {exc}"[:4000])
        if not checks:
            return BusinessOutcome(
                **base,
                verdict=A.UNVERIFIED,
                reason="No business assertion: no outcome check is defined for this case, so passing steps are not "
                "an acceptance. Add checks to the process step's postconditions.",
            )
        by_step = {r.step_id: r for r in rs}
        results = [earlier.get(c.id) or self._check(run, tc, c, by_step, host) for c in checks]
        reached, why = _reached(tc, checks, by_step)
        required = [r for r in results if r.required]
        if not reached:
            verdict, reason = A.BLOCKED, f"Not evaluated as a business outcome: {why}"
        elif not required:
            verdict, reason = A.UNVERIFIED, "Only optional checks are defined; nothing required to decide."
        elif failed := [r for r in required if r.verdict is A.REJECTED]:
            verdict = A.REJECTED
            reason = "Required check(s) did not hold: " + "; ".join(f"{r.description} ({r.reason})" for r in failed)
        elif all(r.verdict is A.ACCEPTED and r.verification is IV for r in required) and (
            base["scenario_kind"] in _ONE_ITEM_KINDS
            and ctx.get("proves_one_item", True)  # not the cases that only set the item up
            and not any(c.required and c.counts_items() for c in checks)
        ):
            verdict, reason = (
                A.UNVERIFIED,
                (
                    "The checks held, but none of them can tell one item from two, so a duplicate is not ruled out. "
                    "Add a check that counts the items (for example SELECT COUNT(*) ... equals_number 1)."
                ),
            )
        elif all(r.verdict is A.ACCEPTED and r.verification is IV for r in required):
            verdict = A.ACCEPTED
            reason = f"All {len(required)} required check(s) held, independently verified by the server."
            if base["expects_refusal"]:
                reason += " The refusal the business expects happened."
            elif (ctx.get("input_probe") or {}).get("accepts") is False:
                reason += " No record of this rejected input was found."
        elif blocked := [r for r in required if r.verdict is A.BLOCKED]:
            verdict, reason = A.BLOCKED, "; ".join(f"{r.description}: {r.reason}" for r in blocked)
        else:
            open_ = [r for r in required if not (r.verdict is A.ACCEPTED and r.verification is IV)]
            verdict = A.UNVERIFIED
            reason = "Not independently verified: " + "; ".join(f"{r.description}: {r.reason}" for r in open_)
        return BusinessOutcome(**base, verdict=verdict, checks=results, reason=reason[:4000])

    def _check(
        self, run: TestRun, tc: TestCase, c: OutcomeCheck, by_step: dict[str, StepResult], host: dict[str, Any]
    ) -> CheckResult:
        common: dict[str, Any] = {
            "check_id": c.id,
            "description": c.description,
            "source": c.source,
            "required": c.required,
            "process_step_id": c.process_step_id,
        }
        try:
            if c.source is OutcomeSource.UI:
                return CheckResult(**common, **self._ui(c, by_step))
            if c.source is OutcomeSource.DATABASE and c.when == "after_case":
                return CheckResult(**common, **self._after_case(run, tc, c))
            if c.source is OutcomeSource.DATABASE:
                return CheckResult(**common, **self._database(c))
            if c.source is OutcomeSource.API_HAR:
                return CheckResult(**common, **self._artifacts(run, tc, c, EvidenceKind.HAR))
            if c.source is OutcomeSource.API_GET:
                from coded_autonomous_qa.business.api_checks import run_api_check

                assert c.api is not None and c.expect is not None
                return CheckResult(**common, **run_api_check(c.api, c.expect, self.ctx.settings))
            if c.source is OutcomeSource.BACKEND_LOG:
                return CheckResult(**common, **self._artifacts(run, tc, c, EvidenceKind.BACKEND_LOG))
            return CheckResult(**common, **self._host(c, host.get(c.id)))
        except Exception as exc:  # one broken check must not hide the others
            log.warning("outcome check failed", extra={"ctx": {"check": c.id, "error": str(exc)}})
            return CheckResult(
                **common,
                verdict=A.UNVERIFIED,
                reason=f"could not be evaluated: {type(exc).__name__}: {exc}"[:2000],
                reason_code="check_error",
            )

    # ------------------------------------------------------------------ sources
    @staticmethod
    def _ui(c: OutcomeCheck, by_step: dict[str, StepResult]) -> dict[str, Any]:
        expected = f"{c.ui.kind.value} {c.ui.value or ''}".strip() if c.ui else ""
        r = by_step.get(c.step_id or "")
        if r is None or r.status is StepStatus.PENDING:
            return {"verdict": A.BLOCKED, "expected": expected, "reason": "the UI assertion step did not run"}
        observed = _shown(r.actual) if r.actual else None
        refs = [e.ref for e in r.evidence if e.ref]
        if r.status in (StepStatus.BLOCKED, StepStatus.SKIPPED):
            return {
                "verdict": A.BLOCKED,
                "expected": expected,
                "observed": observed,
                "reason": f"the UI assertion step was {r.status.value}: {r.error or ''}".strip(),
                "evidence_refs": refs,
            }
        if r.status is StepStatus.FAILED:
            return {
                "verdict": A.REJECTED,
                "verification": r.verification,
                "expected": expected,
                "observed": observed,
                "reason": f"the UI does not show it ({r.verification.value}): {r.error or ''}".strip(),
                "evidence_refs": refs,
            }
        if r.verification is not IV:
            return {
                "verdict": A.UNVERIFIED,
                "verification": r.verification,
                "expected": expected,
                "observed": observed,
                "reason": f"passed, but {r.verification.value}: only a direct engine's own evaluation can accept it",
                "reason_code": "not_independently_verified",
                "evidence_refs": refs,
            }
        return {
            "verdict": A.ACCEPTED,
            "verification": IV,
            "expected": expected,
            "observed": observed,
            "reason": "the direct engine evaluated the assertion",
            "evidence_refs": refs,
        }

    @staticmethod
    def _after_case(run: TestRun, tc: TestCase, c: OutcomeCheck) -> dict[str, Any]:
        """The reading taken when the case finished; never read again later, when a later case may have changed it."""
        expected = c.expect.describe() if c.expect else ""
        reading = (run.summary.get("business_case_checks") or {}).get(tc.id, {}).get(c.id)
        if reading is None:
            return {
                "verdict": A.UNVERIFIED,
                "expected": expected,
                "reason": "not read when the case finished (the case did not complete), and it is not read later "
                "because a later case may have changed it",
                "reason_code": "not_read_after_case",
            }
        found = dict(reading["result"])
        found["verdict"] = A(found["verdict"])
        if "verification" in found:
            found["verification"] = VerificationLevel(found["verification"])
        if reading["server_timed"]:
            found["reason"] = f"{found.get('reason', '')}; read right after the case, before any later case ran"
            return found
        seen = found.get("observed")
        return {
            "verdict": A.UNVERIFIED,
            "expected": expected,
            "observed": seen,
            "reason": (
                f"read when the host reported the case's last step (it would have been {found['verdict'].value}); the "
                "server can't establish that no later case had acted by then, so this is not decided"
            )[:2000],
            "reason_code": "timing_not_established",
        }

    def _database(self, c: OutcomeCheck) -> dict[str, Any]:
        expected = c.expect.describe() if c.expect else ""

        def unverified(reason: str, code: str) -> dict[str, Any]:
            return {"verdict": A.UNVERIFIED, "expected": expected, "reason": reason[:2000], "reason_code": code}

        if c.database is not None:
            try:
                target = resolve_database(c.database, self.ctx.settings)
            except SafetyError as exc:
                return unverified(f"database not available ({exc}); nothing was read", "source_not_configured")
            run = lambda: run_readonly_postgres(target, c.query or "", list(c.params), max_rows=50)  # noqa: E731
        else:
            allowed = [p.resolve() for p in self.ctx.settings.app_db_paths]
            try:
                path = resolve_readable_path(c.db_path or "", self.ctx.settings)
            except SafetyError as exc:
                path, problem = None, str(exc)
            else:
                problem = "" if path in allowed else "it is not listed in CODED_QA_APP_DB_PATHS"
            if path is None or problem:
                return unverified(f"database not available ({problem}); nothing was read", "source_not_configured")
            run = lambda: run_readonly_query(Path(path), c.query or "", list(c.params), max_rows=50)  # noqa: E731
        try:
            data = run()
        except ReadOnlyQueryError as exc:
            return unverified(f"the read-only query failed: {exc}", "query_failed")
        verdict, observed, reason = _compare_rows(c.expect, data["rows"], truncated=bool(data.get("truncated")))
        return {
            "verdict": verdict,
            "verification": IV,
            "expected": expected,
            "observed": observed,
            "reason": reason + " (read-only query run by the server)",
        }

    def _artifacts(self, run: TestRun, tc: TestCase, c: OutcomeCheck, kind: EvidenceKind) -> dict[str, Any]:
        what = "HAR" if kind is EvidenceKind.HAR else "backend log"
        want = c.expect.describe() if c.expect else ""
        if kind is EvidenceKind.HAR and c.har:
            expected = (
                f"requests to '{c.har.url_contains}'"
                + (f" {c.har.method}" if c.har.method else "")
                + (f" with status {c.har.status}" if c.har.status else "")
                + f": {want}"
            )
        else:
            expected = f"log lines containing '{c.log.contains if c.log else ''}': {want}"
        artifacts = self.ctx.repo.list_artifacts(run_id=run.id, test_case_id=tc.id, kind=kind.value)
        if not artifacts:
            return {
                "verdict": A.UNVERIFIED,
                "expected": expected,
                "reason": f"no {what} was captured for this case (the engine may not record it, or it was not "
                "configured)",
                "reason_code": "artifact_missing",
            }
        count, refs, used = 0, [], []
        for art in artifacts:
            check = self.ctx.artifacts.verify(art)
            if check["status"] != "ok":
                return {
                    "verdict": A.UNVERIFIED,
                    "expected": expected,
                    "reason": f"{what} artifact {art.id} failed verification ({check['status']})",
                    "reason_code": "artifact_corrupt",
                }
            count += (
                _count_har(self.ctx.artifacts.resolve(art), c)
                if kind is EvidenceKind.HAR
                else _count_log(self.ctx.artifacts.resolve(art), c)
            )
            refs.append(art.id)
            used.append(art)
        verdict, reason = _compare_count(c.expect, count)
        level = IV if all(a.source is ArtifactSource.SERVER for a in used) else HOST
        if level is HOST and verdict is A.ACCEPTED:
            verdict, reason = A.UNVERIFIED, reason + "; the artifact came from the host (host_reported)"
        return {
            "verdict": verdict,
            "verification": level,
            "expected": expected,
            "observed": f"{count} match(es)",
            "reason": f"{reason} ({what} {_source_text(used)})",
            "evidence_refs": refs,
            **({"reason_code": "not_independently_verified"} if verdict is A.UNVERIFIED else {}),
        }

    @staticmethod
    def _host(c: OutcomeCheck, report: dict[str, Any] | None) -> dict[str, Any]:
        expected = c.expect.describe() if c.expect else c.description
        if report is None:
            return {
                "verdict": A.UNVERIFIED,
                "expected": expected,
                "reason": "no host report yet (record_business_check_result)",
                "reason_code": "awaiting_host",
            }
        if report["verdict"] == A.REJECTED.value:
            return {
                "verdict": A.REJECTED,
                "verification": HOST,
                "expected": expected,
                "observed": report.get("observed"),
                "reason": f"the host reported it did not hold: {report.get('note') or ''}".strip(),
            }
        return {
            "verdict": A.UNVERIFIED,
            "verification": HOST,
            "expected": expected,
            "observed": report.get("observed"),
            "reason": "the host reported it held; a host report is never an acceptance",
            "reason_code": "not_independently_verified",
        }

    # ------------------------------------------------------------------ knowledge
    def _update_knowledge(
        self, run_id: str, outcomes: list[BusinessOutcome], cases: list[TestCase]
    ) -> list[dict[str, Any]]:
        """Process, step and transition statuses from outcomes decided by independently verified checks only."""
        updates: list[dict[str, Any]] = []
        keys = {(o.process_id, o.process_version) for o in outcomes if o.process_id and o.process_version}
        for pid, version in sorted(keys):
            try:
                process = self.ctx.repo.get_process(pid, version)
            except KeyError:
                continue
            mine = [
                o
                for o in outcomes
                if o.process_id == pid and o.process_version == version and o.scenario_kind not in _PROBE_KINDS
            ]
            covered = {tc.id: set(tc.context.get("process_step_ids") or []) for tc in cases}
            changed, notes = _decide(process, mine, covered)
            if not changed:
                continue
            evidence = Evidence(
                kind=EvidenceKind.EXECUTION,
                summary=f"Business outcomes of run {run_id}: " + "; ".join(n["verdict"] for n in notes),
                source_tool="server:outcome_validator",
                run_id=run_id,
                verification=IV,
                provenance={"run_id": run_id, "business_outcome_ids": [o.id for o in mine]},
            )
            process = _apply(process, changed, evidence)
            self.ctx.repo.update_process_status(process)
            updates += [{**n, "process_id": pid, "process_version": version} for n in notes]
        return updates

    @staticmethod
    def _counts_text(counts: dict[str, int]) -> str:
        return ", ".join(f"{n} {v}" for v, n in counts.items() if n) or "no case"


# ----------------------------------------------------------------------------- helpers
def _execution_outcome(rs: list[StepResult]) -> str:
    if any(r.status is StepStatus.FAILED for r in rs):
        return "failed"
    if any(r.status is not StepStatus.PASSED for r in rs):
        return "incomplete"
    return "passed"


def _reached(tc: TestCase, checks: list[OutcomeCheck], by_step: dict[str, StepResult]) -> tuple[bool, str]:
    """Did the case get as far as its business outcome depends on?

    Normally every step except the UI checks' own assertion steps must pass. For a scenario that expects a refusal,
    the steps before the attempt must pass and the attempt must have been made: it may pass or fail (a refusal looks
    like that), but a blocked, skipped or unrun attempt shows nothing."""
    order = [s.id for s in tc.steps]
    ui_steps = {c.step_id for c in checks if c.source is OutcomeSource.UI and c.step_id}
    probe = tc.context.get("input_probe")
    attempt = [i for i in tc.context.get("attempt_step_ids") or [] if i in order]
    if tc.context.get("expects_refusal") and attempt:
        gate = order[: min(order.index(i) for i in attempt)]
        what = "the steps before the attempt"
    elif probe:  # the input must have been sent; the field's own message does not decide what was stored
        gate = [i for i in order if i not in ui_steps and i != probe.get("assert_step_id")]
        what = "the input was not sent: the steps that send it"
    else:
        gate = [i for i in order if i not in ui_steps]
        what = "the case's steps"
    for n, step_id in enumerate(order, start=1):
        if step_id not in gate:
            continue
        r = by_step.get(step_id)
        if r is None or r.status is not StepStatus.PASSED:
            status = r.status.value if r else "missing"
            detail = f": {r.error}" if r is not None and r.error else ""
            return False, f"{what} did not all pass (step {n} {status}{detail})"[:1000]
    if tc.context.get("expects_refusal") and attempt:
        for step_id in attempt:
            r = by_step.get(step_id)
            if r is not None and r.status is StepStatus.PASSED:
                continue
            if r is not None and r.status is StepStatus.FAILED:
                break  # refused here; what follows could not be done
            status = r.status.value if r else "missing"
            detail = f": {r.error}" if r is not None and r.error else ""
            return False, f"the refusal was never attempted (the attempt was {status}{detail})"[:1000]
    return True, ""


def _compare_rows(
    expect: Expectation | None, rows: list[list[Any]], *, truncated: bool = False
) -> tuple[AcceptanceVerdict, str | None, str]:
    assert expect is not None  # guaranteed by OutcomeCheck for database checks
    n = len(rows)
    if expect.op in COUNT_OPS:
        if truncated and expect.op is ExpectOp.COUNT_EQUALS:
            return (
                A.UNVERIFIED,
                f">= {n} row(s)",
                f"query result was truncated at {n} rows; use COUNT(*) or narrow the query",
            )
        verdict, reason = _compare_count(expect, n)
        return verdict, f"{n} row(s)", reason
    if n == 0:
        if expect.op in (ExpectOp.NOT_EQUALS, ExpectOp.NOT_MATCHES):
            return A.UNVERIFIED, "no row", "no row matched, so there is nothing to compare (check the query)"
        return A.REJECTED, "no row", "the expected record is missing"
    if n > 1:
        return A.UNVERIFIED, f"{n} rows", f"{n} rows matched; a value check needs exactly one (narrow the query)"
    value = rows[0][0] if rows[0] else None
    shown = _shown(value)
    text = "" if value is None else str(value)
    if expect.op is ExpectOp.EQUALS:
        ok = value is not None and text == expect.value
    elif expect.op is ExpectOp.NOT_EQUALS:
        ok = value is None or text != expect.value
    elif expect.op is ExpectOp.MATCHES:
        ok = re.search(expect.value or "", text) is not None
    elif expect.op is ExpectOp.NOT_MATCHES:
        ok = re.search(expect.value or "", text) is None
    else:  # EQUALS_NUMBER
        got, want = decimal_of(value), decimal_of(expect.value)
        if want is None and "{" in (expect.value or ""):
            return A.UNVERIFIED, shown, f"unresolved placeholder in expected value {expect.value!r}"
        if got is None or want is None:
            return A.REJECTED, shown, "the value is not a number"
        tolerance = decimal_of(expect.tolerance) or Decimal(0)
        diff = abs(got - want)
        ok = diff <= tolerance
        if not ok:
            return A.REJECTED, shown, f"differs by {diff} (tolerance {tolerance})"
    return (A.ACCEPTED, shown, "holds") if ok else (A.REJECTED, shown, f"observed {shown!r}")


def _compare_count(expect: Expectation | None, n: int) -> tuple[AcceptanceVerdict, str]:
    assert expect is not None
    if expect.op is ExpectOp.EXISTS:
        ok = n > 0
    elif expect.op is ExpectOp.ABSENT:
        ok = n == 0
    else:
        ok = n == int(expect.value or 0)
    return (A.ACCEPTED, f"{n} match(es): holds") if ok else (A.REJECTED, f"{n} match(es): does not hold")


def _count_har(path: Path, c: OutcomeCheck) -> int:
    assert c.har is not None
    entries = (json.loads(path.read_text(encoding="utf-8")).get("log") or {}).get("entries") or []
    n = 0
    for e in entries:
        req, resp = e.get("request") or {}, e.get("response") or {}
        if c.har.url_contains not in str(req.get("url", "")):
            continue
        if c.har.method and str(req.get("method", "")).upper() != c.har.method:
            continue
        if c.har.status is not None and resp.get("status") != c.har.status:
            continue
        n += 1
    return n


def _count_log(path: Path, c: OutcomeCheck) -> int:
    assert c.log is not None
    with path.open(encoding="utf-8", errors="replace") as fh:
        return sum(c.log.contains in line for line in fh)


def _source_text(used: list[Artifact]) -> str:
    sources = {a.source.value for a in used}
    return "captured by the server" if sources == {"server"} else "supplied by the host"


def _independently_rejected(o: BusinessOutcome) -> bool:
    return o.verdict is A.REJECTED and any(
        c.required and c.verdict is A.REJECTED and c.verification is IV for c in o.checks
    )


def _decide(
    process: BusinessProcess, outcomes: list[BusinessOutcome], covered: dict[str, set[str]]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """New statuses for the process, its steps and transitions, from independently decided outcomes only.

    * a step is verified when its own checks held (independently verified) in an accepted case, refuted when one
      of them did not hold in a case that reached it;
    * the process is verified when an end-to-end (positive) scenario was run in full (``covered`` maps each case to
      the process steps it performs) and accepted, refuted when one of its
      cases was rejected by an independently verified check;
    * a transition is refuted when its step is refuted or a refusal attempt of its step was not refused; it is
      verified when its step is verified and, if it forbids actors, a refusal attempt was accepted."""
    steps: dict[str, RuleStatus] = {}
    for o in outcomes:
        if o.expects_refusal or o.verdict not in (A.ACCEPTED, A.REJECTED):
            continue
        for c in o.checks:
            if not (c.process_step_id and c.required and c.verification is IV):
                continue
            if c.verdict is A.REJECTED:
                steps[c.process_step_id] = RuleStatus.REFUTED
            elif c.verdict is A.ACCEPTED and o.verdict is A.ACCEPTED:
                steps.setdefault(c.process_step_id, RuleStatus.VERIFIED)
    positive: dict[str, list[BusinessOutcome]] = {}
    for o in outcomes:
        if o.scenario_kind == "positive" and o.scenario_id:
            positive.setdefault(o.scenario_id, []).append(o)
    proc: RuleStatus | None = None
    every_step = {s.id for s in process.steps}
    if any(
        all(o.verdict is A.ACCEPTED for o in group)
        and every_step <= set().union(*(covered.get(o.test_case_id, set()) for o in group))
        for group in positive.values()
    ):
        proc = RuleStatus.VERIFIED
    elif any(_independently_rejected(o) for group in positive.values() for o in group):
        proc = RuleStatus.REFUTED
    transitions: dict[str, RuleStatus] = {}
    for t in process.transitions:
        if not t.step_id:
            continue
        attempts = [o for o in outcomes if o.expects_refusal and o.attempted_step_id == t.step_id]
        if steps.get(t.step_id) is RuleStatus.REFUTED or any(_independently_rejected(o) for o in attempts):
            transitions[t.id] = RuleStatus.REFUTED
        elif steps.get(t.step_id) is RuleStatus.VERIFIED and (
            not t.forbidden_actor_ids or any(o.verdict is A.ACCEPTED for o in attempts)
        ):
            transitions[t.id] = RuleStatus.VERIFIED
    names = {s.id: s.name for s in process.steps}
    changed: dict[str, Any] = {"process": None, "steps": {}, "transitions": {}}
    notes: list[dict[str, Any]] = []
    if proc and proc is not process.status:
        changed["process"] = proc
        notes.append({"kind": "process", "id": process.id, "name": process.name, "verdict": proc.value})
    for s in process.steps:
        if (new := steps.get(s.id)) and new is not s.status:
            changed["steps"][s.id] = new
            notes.append({"kind": "step", "id": s.id, "name": names[s.id], "verdict": new.value})
    for t in process.transitions:
        if (new := transitions.get(t.id)) and new is not t.status:
            changed["transitions"][t.id] = new
            notes.append(
                {"kind": "transition", "id": t.id, "name": f"{t.from_state} -> {t.to_state}", "verdict": new.value}
            )
    return (changed if notes else {}), notes


def _verified_as_inferred(process: BusinessProcess) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The change, in ``_apply``'s shape, that takes 'verified' off a process version, and what it covers."""
    was, now = RuleStatus.VERIFIED, RuleStatus.INFERRED
    steps = [s for s in process.steps if s.status is was]
    transitions = [t for t in process.transitions if t.status is was]
    notes = [{"kind": "process", "id": process.id, "name": process.name}] if process.status is was else []
    notes += [{"kind": "step", "id": s.id, "name": s.name} for s in steps]
    notes += [{"kind": "transition", "id": t.id, "name": f"{t.from_state} -> {t.to_state}"} for t in transitions]
    changed = {
        "process": now if process.status is was else None,
        "steps": {s.id: now for s in steps},
        "transitions": {t.id: now for t in transitions},
    }
    return changed, notes


def _apply(process: BusinessProcess, changed: dict[str, Any], evidence: Evidence) -> BusinessProcess:
    steps = [
        s.model_copy(update={"status": changed["steps"][s.id], "evidence": [*s.evidence, evidence]})
        if s.id in changed["steps"]
        else s
        for s in process.steps
    ]
    transitions = [
        t.model_copy(update={"status": changed["transitions"][t.id], "evidence": [*t.evidence, evidence]})
        if t.id in changed["transitions"]
        else t
        for t in process.transitions
    ]
    update: dict[str, Any] = {"steps": steps, "transitions": transitions, "updated_at": utcnow()}
    if changed["process"]:
        update |= {"status": changed["process"], "evidence": [*process.evidence, evidence]}
    return BusinessProcess.model_validate(process.model_copy(update=update).model_dump())
