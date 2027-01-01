"""Reproduction planning and outcome evaluation. Pure logic: planning reads records, evaluation reads results;
persistence, approvals and execution are coordinated by the orchestrator through the existing ExecutionEngine."""

from __future__ import annotations

import re
from typing import Any

from coded_autonomous_qa.config import Settings
from coded_autonomous_qa.engines.context import EngineContext
from coded_autonomous_qa.investigation.models import (
    Investigation,
    ReproductionOutcome,
    ReproductionPlan,
    StepAssessment,
)
from coded_autonomous_qa.knowledge.models import StepAction, StepResult, StepStatus, TestCase, TestStep
from coded_autonomous_qa.safety.guards import SafetyError, destructive_terms
from coded_autonomous_qa.safety.masking import mask_text
from coded_autonomous_qa.safety.secrets import SECRET_REF, secret_names

# Beyond the configured destructive keywords: verbs that submit, approve or persist business data.
STATE_CHANGING = re.compile(
    r"(?<![a-z])(submit|approve|approval|confirm|save|create|add|send|apply|register|sign up|signup|book|update|"
    r"edit|upload|reset|activate|deactivate|enrol|enroll|authori[sz]e|accept|reject|publish|post|cancel order|"
    r"place|complete|finali[sz]e)(?![a-z])",
    re.IGNORECASE,
)
# Controls that only navigate, reveal or authenticate (no business record is written).
READ_ONLY_CONTROL = re.compile(
    r"(?<![a-z])(log ?in|sign ?in|search|filter|sort|view|show|open|next|previous|back|close|cancel|expand|"
    r"collapse|details?|tab|menu|help|learn more)(?![a-z])",
    re.IGNORECASE,
)
#: "open", "close" and "cancel" followed by anything but a part of the screen may act on a business record.
_ACTS_ON_RECORD = re.compile(
    r"(?<![a-z])(?:open|close|cancel)\s+(?!(?:the\s+)?(?:menu|dialog|modal|panel|tab|drawer|pop-?up|details?|filters?|"
    r"search|help|window|sidebar|dropdown|navigation|nav|button|link)(?![a-z]))[a-z]",
    re.IGNORECASE,
)
NAVIGATION_KEYS = {
    "tab",
    "escape",
    "esc",
    "arrowup",
    "arrowdown",
    "arrowleft",
    "arrowright",
    "home",
    "end",
    "pageup",
    "pagedown",
}
LOCAL_ACTIONS = {
    StepAction.NAVIGATE: "navigation only",
    StepAction.OBSERVE: "observation only",
    StepAction.ASSERT: "assertion only",
    StepAction.WAIT: "wait only",
    StepAction.FILL: "types into a field; this step submits nothing",
    StepAction.SELECT: "chooses an option; this step submits nothing",
    StepAction.CHECK: "toggles a control; this step submits nothing",
}


def _describe(step: TestStep) -> str:
    """A description that never shows literal typed values (they may be credentials or personal data)."""
    value = step.value or ""
    if step.action in (StepAction.FILL, StepAction.SELECT, StepAction.PRESS) and value and not SECRET_REF.search(value):
        shown = f"<literal, {len(value)} chars>"
    else:
        shown = mask_text(value)[:120]
    return " ".join(p for p in (step.action.value, mask_text(step.target or "")[:120], shown) if p).strip()


def _step_text(step: TestStep) -> str:
    el = step.element
    extra = [el.name, el.text, el.label] if el else []
    return " ".join(filter(None, [step.target, step.value, step.expected, step.selector, *extra]))


def classify_step(step: TestStep, settings: Settings) -> tuple[str, str]:
    """(classification, reason). Anything that cannot be shown to be read-only is not read-only."""
    text = _step_text(step)
    if step.destructive or (hits := destructive_terms(text, settings)):
        hits = destructive_terms(text, settings)
        return "state_changing", f"destructive keyword: {', '.join(hits) or 'flagged destructive'}"
    if m := STATE_CHANGING.search(text):
        return "state_changing", f"the step text names a state-changing action ('{m.group(1).lower()}')"
    if step.action in LOCAL_ACTIONS:
        return "read_only", LOCAL_ACTIONS[step.action]
    if step.action is StepAction.PRESS:
        if (step.value or step.target or "").strip().lower() in NAVIGATION_KEYS:
            return "read_only", "navigation key"
        return "unknown", "this key can submit a form"
    if step.action is StepAction.CLICK:
        el = step.element
        labels = [step.target, *([el.name, el.text, el.label] if el else [])]
        if any(_ACTS_ON_RECORD.search(x) for x in labels if x):
            return "unknown", "this control may open, close or cancel a business record"
        if READ_ONLY_CONTROL.search(text):
            return "read_only", "a navigation, search or sign-in control"
        return "unknown", "the effect of this click cannot be established from the step"
    return "unknown", f"'{step.action.value}' steps cannot be classified"


class ReproductionPlanner:
    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx

    def build(
        self, inv: Investigation, analysis: dict[str, Any], tc: TestCase
    ) -> tuple[ReproductionPlan, list[TestStep]]:
        """The plan and the (copied) steps to replay: up to and including the original failing step."""
        settings = self.ctx.settings
        failing_id = analysis.get("failing_step_id")
        idx = next((i for i, s in enumerate(tc.steps) if s.id == failing_id), None)
        steps = list(tc.steps[: idx + 1] if idx is not None else tc.steps)
        app = self.ctx.repo.get_application(tc.app_id)
        base = tc.start_url or app.base_url
        blockers: list[str] = []
        try:
            start = self.ctx.resolve_url(base, app.base_url)
            for s in steps:
                if s.action is StepAction.NAVIGATE:
                    self.ctx.resolve_url(s.value or s.target or "", start)
        except SafetyError as exc:
            blockers.append(f"navigation target refused by the URL guard: {exc}")
        if idx is None:
            blockers_note = "the original failing step is unknown, so the whole test case would be replayed"
        else:
            blockers_note = ""
        try:
            engine = self.ctx.engine_name
            self.ctx.engine()
        except SafetyError as exc:
            blockers.append(f"engine unavailable: {exc}")
            engine = self.ctx.engine_name
        assessments = []
        for i, s in enumerate(steps):
            cls, why = classify_step(s, settings)
            assessments.append(
                StepAssessment(
                    index=i,
                    step_id=s.id,
                    action=s.action.value,
                    description=_describe(s),
                    classification=cls,
                    reason=why,
                )
            )
        risky = [a for a in assessments if a.classification != "read_only"]
        names = sorted(secret_names([s.model_dump() for s in steps]))
        literal = sum(
            1
            for s in steps
            if s.action in (StepAction.FILL, StepAction.SELECT) and s.value and not SECRET_REF.search(s.value)
        )
        failing_step = steps[idx] if idx is not None else None
        business = analysis.get("business") or {}
        rejected = business.get("rejected_check_ids") or [] if business.get("verdict") == "rejected" else []
        if rejected:  # the steps passed; recurrence is decided by the same business checks
            check_names = [c["description"] for c in business.get("checks", []) if c["check_id"] in rejected]
            blockers_note = "business check(s) rejected again: " + "; ".join(check_names)
        plan = ReproductionPlan(
            investigation_id=inv.id,
            defect_id=inv.defect_id,
            source_run_id=inv.run_id or "",
            source_test_case_id=tc.id,
            source_failing_step_id=failing_id,
            source_failing_error=analysis.get("failing_error"),
            app_id=tc.app_id,
            environment=settings.environment,
            engine=engine,
            base_url=base,
            preconditions=[mask_text(p)[:300] for p in tc.preconditions],
            environment_requirements=[
                f"CODED_QA_ENVIRONMENT must be a test environment (currently '{settings.environment}')",
                f"execution permission mode and engine '{engine}' available",
                f"start URL host allowed by CODED_QA_ALLOWED_HOSTS: {mask_text(base)[:200]}",
            ],
            test_data_requirements={
                "secret_names": names,
                "literal_inputs": literal,
                "note": "secret values are resolved inside the server at typing time and are never stored or shown",
            },
            actions=[
                {"index": i, "action": a.action, "step": a.description, "classification": a.classification}
                for i, a in enumerate(assessments)
            ],
            expected_result=mask_text(
                (failing_step.expected if failing_step and failing_step.expected else "")
                or (
                    "every step passes and the business outcome is accepted"
                    if rejected
                    else "the failing step completes without the error recorded originally"
                )
            )[:500],
            failure_indicators=[
                x
                for x in (
                    f"step {idx + 1} fails" if idx is not None else blockers_note,
                    f"error: {analysis.get('failing_error')}" if analysis.get("failing_error") else None,
                )
                if x
            ],
            evidence_to_collect=[
                "video",
                "playwright_trace",
                "har",
                "console_log",
                "network_log",
                "dom_snapshot",
                "screenshot",
            ],
            assessments=assessments,
            requires_approval=bool(risky),
            approval_reason=(
                "Steps that may change business state: "
                + "; ".join(f"#{a.index + 1} {a.description} ({a.classification}: {a.reason})" for a in risky)
                if risky
                else ""
            ),
            blockers=blockers,
            failing_index=idx,
            business_outcome_id=business.get("outcome_id") if rejected else None,
            business_rejected_check_ids=list(rejected),
        )
        return plan, steps


def business_evaluation(
    plan: ReproductionPlan, evaluation: dict[str, Any], outcome: Any, dropped: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """For a business defect, recurrence is the business outcome, not the steps: the same required check rejected
    again is ``reproduced``; an accepted outcome is ``not_reproduced``; anything undecided is ``inconclusive``. A
    replay that could not be set up, or was blocked, keeps the step-level result.

    ``dropped`` are the checks a partial replay could not carry (their assertion step was not replayed). They are
    always reported, and when one of them is a check that was rejected originally, the replay cannot show that the
    failure is gone: an accepted outcome is then ``inconclusive``, not ``not_reproduced``."""
    if not plan.business_outcome_id:
        return evaluation
    if evaluation["outcome"] in (ReproductionOutcome.SETUP_FAILED.value, ReproductionOutcome.BLOCKED.value):
        return evaluation
    if evaluation["outcome"] == ReproductionOutcome.INCONCLUSIVE.value and "did not finish" in evaluation["reason"]:
        return evaluation
    dropped = list(dropped or [])
    missing = [d for d in dropped if d.get("check_id") in plan.business_rejected_check_ids]
    gap = (
        "; the replay did not include the originally rejected check(s) "
        + ", ".join(f"{d['check_id']} ({mask_text(d.get('description', ''))[:80]})" for d in missing)
        + " because their steps were not replayed"
        if missing
        else ""
    )
    steps = {k: v for k, v in evaluation.items() if k not in ("outcome", "reason", "same_failure")}
    steps["dropped_checks"] = dropped
    if outcome is None:
        return {
            **steps,
            "outcome": ReproductionOutcome.INCONCLUSIVE.value,
            "reason": "the replay has no business outcome (its outcome checks were not evaluated)" + gap,
            "business_verdict": None,
        }
    again = [c.check_id for c in outcome.checks if c.verdict.value == "rejected" and c.required]
    same = sorted(set(again) & set(plan.business_rejected_check_ids))
    common = {**steps, "business_outcome_id": outcome.id, "business_verdict": outcome.verdict.value}
    if outcome.verdict.value == "rejected" and same:
        independent = all(
            c.verification.value == "independently_verified" for c in outcome.checks if c.check_id in same
        )
        return {
            **common,
            "outcome": ReproductionOutcome.REPRODUCED.value,
            "same_failure": True,
            "business_independently_verified": independent,
            "reason": f"the business outcome was rejected again by the same check(s): {', '.join(same)}" + gap,
        }
    if outcome.verdict.value == "accepted" and not missing:
        return {
            **common,
            "outcome": ReproductionOutcome.NOT_REPRODUCED.value,
            "reason": "every required business check held in the replay (independently verified)",
        }
    return {
        **common,
        "outcome": ReproductionOutcome.INCONCLUSIVE.value,
        "same_failure": False,
        "reason": f"the replay's business outcome was {outcome.verdict.value}: {mask_text(outcome.reason)[:200]}" + gap,
    }


#: Numbers vary from run to run (rows, timings, ids), except the HTTP status that says what went wrong.
_NUMBER = re.compile(r"((?:http|status|code)[ :=]*[1-5]\d\d(?!\d))|\d+")


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", _NUMBER.sub(lambda m: m.group(1) or "#", (text or "").lower())).strip()


def same_failure(original: str | None, observed: str | None) -> bool:
    a, b = _norm(original), _norm(observed)
    return bool(a and b and (a == b or a in b or b in a))


def evaluate_outcome(
    plan: ReproductionPlan, results: list[StepResult], step_order: list[str], run_state: str | None
) -> dict[str, Any]:
    """Map the reproduction run's step results to one of the five outcomes, with the reason."""
    by_id = {r.step_id: r for r in results}
    ordered = [by_id[s] for s in step_order if s in by_id]
    verif = sorted({r.verification.value for r in ordered})
    base = {"step_statuses": [r.status.value for r in ordered], "verification_levels": verif}
    if run_state != "executed":
        return {
            "outcome": ReproductionOutcome.INCONCLUSIVE.value,
            "reason": f"the run did not finish (state {run_state})",
            **base,
        }
    if not ordered or all(r.status is StepStatus.BLOCKED for r in ordered):
        why = next((r.error for r in ordered if r.error), "no step could run")
        return {"outcome": ReproductionOutcome.SETUP_FAILED.value, "reason": mask_text(why or "")[:300], **base}
    fail_at = plan.failing_index
    for i, r in enumerate(ordered):
        if r.status is StepStatus.PASSED:
            continue
        if r.status is StepStatus.SKIPPED:
            return {
                "outcome": ReproductionOutcome.INCONCLUSIVE.value,
                "failed_at_index": i,
                "reason": f"step {i + 1} was skipped, so the replay does not show whether the failure recurs",
                **base,
            }
        if fail_at is not None and i < fail_at:
            return {
                "outcome": ReproductionOutcome.SETUP_FAILED.value,
                "failed_at_index": i,
                "reason": f"step {i + 1} failed before the original failing step ({fail_at + 1}): "
                + mask_text(r.error or "")[:200],
                **base,
            }
        if r.status is StepStatus.BLOCKED:
            return {
                "outcome": ReproductionOutcome.BLOCKED.value,
                "failed_at_index": i,
                "reason": mask_text(r.error or "step blocked")[:300],
                **base,
            }
        same = same_failure(plan.source_failing_error, r.error)
        at_same_step = fail_at is None or i == fail_at
        if at_same_step and same:
            return {
                "outcome": ReproductionOutcome.REPRODUCED.value,
                "failed_at_index": i,
                "same_failure": True,
                "reason": "the original failing step failed again with the same failure message",
                **base,
            }
        return {
            "outcome": ReproductionOutcome.INCONCLUSIVE.value,
            "failed_at_index": i,
            "same_failure": same,
            "reason": f"step {i + 1} failed with a different message than the original: "
            + mask_text(r.error or "")[:200],
            **base,
        }
    if len(ordered) < len(step_order):
        return {
            "outcome": ReproductionOutcome.INCONCLUSIVE.value,
            "reason": f"only {len(ordered)} of {len(step_order)} replayed steps have a result",
            **base,
        }
    return {
        "outcome": ReproductionOutcome.NOT_REPRODUCED.value,
        "reason": "every replayed step passed, including the one that failed originally",
        **base,
    }
