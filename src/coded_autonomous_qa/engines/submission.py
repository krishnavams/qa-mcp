"""Full valid-form submission tests.

Negative probes show what a form *refuses*; these tests show what it *accepts*, and they test the knowledge itself:
if the server rejects a form that satisfies every known rule, the rejection reveals a rule nobody had seen (a field
that is mandatory without a marker, a uniqueness check, a cross-field constraint). Variants:

* ``full``        — every visible field valid;
* ``minimal``     — only mandatory fields (proves the known mandatory set is sufficient, or reveals a missing one);
* ``choice``      — one case per observed dependency choice, with the fields that choice reveals filled in;
* ``boundary``    — every field at its largest allowed value (max length, max of range).

Each case ends with a ``form_accepted`` assertion. After a run, :meth:`SubmissionEngine.learn` turns the outcome into
knowledge: an accepted submission verifies the submit transition; a rejected one stores each message it showed as
an observed rule, with the execution as evidence. Values are unique per case (a second valid submission must not
collide with the first one's data).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

from coded_autonomous_qa.engines.business_rules import classify_message
from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.engines.execution import ExecutionEngine
from coded_autonomous_qa.engines.forms import build_form_values, click_step, field_specs, find_submit, form_steps
from coded_autonomous_qa.knowledge.models import (
    Assertion,
    AssertionKind,
    BusinessRule,
    Evidence,
    EvidenceKind,
    ExecutionState,
    RuleStatus,
    RuleType,
    StepAction,
    StepResult,
    StepStatus,
    TestCase,
    TestStep,
    VerificationLevel,
    new_id,
)
from coded_autonomous_qa.safety.guards import SafetyError
from coded_autonomous_qa.safety.masking import mask_text

TAG = "valid-submission"
VARIANTS = ("full", "minimal", "choice", "boundary")


class SubmissionEngine:
    def __init__(self, ctx: EngineContext, execution: ExecutionEngine) -> None:
        self.ctx = ctx
        self.execution = execution
        execution.case_hooks.append(self.learn)

    # ------------------------------------------------------------------
    # generation
    # ------------------------------------------------------------------
    def generate_valid_submission_tests(
        self,
        app_id: str,
        screen_id: str,
        variants: Sequence[str] | None = None,
        max_cases: int = 8,
        execute: bool = False,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        screen = self.ctx.repo.get_screen(screen_id)
        app = self.ctx.repo.get_application(app_id)
        if screen.app_id != app.id:
            raise SafetyError("Screen belongs to another application.", code="foreign_screen")
        unknown = set(variants or []) - set(VARIANTS)
        if unknown:
            raise SafetyError(f"Unknown variant(s): {sorted(unknown)}; use {list(VARIANTS)}.", code="bad_variant")
        wanted = list(variants or VARIANTS)
        obs = screen.last_observation
        submit = find_submit(obs)
        if submit is None:
            return result(
                ExecutionState.ANALYZED,
                "No submit button was observed on this screen (links are never used as submit), so a form "
                "submission cannot be built. Re-observe the screen or record the button.",
                scenarios=[],
            )
        rules = self.ctx.repo.list_rules(app.id)
        plans: list[tuple[str, dict[str, Any]]] = []
        if "full" in wanted:
            plans.append(("full", {}))
        if "minimal" in wanted:
            plans.append(("minimal", {"mode": "minimal"}))
        if "choice" in wanted:
            for ctrl, val in self._choices(rules, screen.id):
                plans.append((f"choice {ctrl}={val}", {"choice": {ctrl: val}}))
        if "boundary" in wanted and self._has_limits(rules, screen):
            plans.append(("boundary", {"boundary": True}))
        cases: list[TestCase] = []
        full_fields: set[str] | None = None
        for variant, opts in plans:
            if len(cases) >= max_cases:
                break
            token = new_id("t")[-6:]
            values = build_form_values(rules, screen, token=token, **opts)
            names = {f.name for f, _ in values}
            if variant == "full":
                full_fields = names
            elif variant == "minimal" and names == full_fields:
                continue  # no optional field: the minimal submission would repeat the full one
            assert_step = TestStep(
                action=StepAction.ASSERT,
                expected=f"The form is accepted: no field or page error, and the page leaves {screen.url} or shows "
                "a success message.",
                assertion=Assertion(kind=AssertionKind.FORM_ACCEPTED, value=screen.url),
            )
            cases.append(
                TestCase(
                    app_id=app.id,
                    title=f"Valid submission ({variant}) of {screen.name}"[:300],
                    kind="positive",
                    origin="valid_submission",
                    start_url=screen.url,
                    steps=[*form_steps(values), click_step(submit), assert_step],
                    tags=[TAG, variant.split()[0]],
                    context={"variant": variant, "screen_id": screen.id, "filled": [f.name for f, _ in values]},
                )
            )
        if not cases:
            return result(
                ExecutionState.ANALYZED, "No valid submission could be built for these variants.", scenarios=[]
            )
        plan = self.execution.create_plan(app.id, f"Valid submissions of {screen.name}", cases)
        summary = [
            {"test_case_id": tc.id, "title": tc.title, "variant": tc.context["variant"], "fields": tc.context["filled"]}
            for tc in cases
        ]
        if execute:
            started = self.execution.start_run(plan.id, approval_id=approval_id)
            started.update(plan_id=plan.id, scenarios=summary)
            return started
        return result(
            ExecutionState.PLANNED,
            f"{len(cases)} valid-submission case(s) in plan {plan.id}; not executed. Each submits the form and "
            "asserts it is accepted; outcomes are learned into rules when the run finishes.",
            plan_id=plan.id,
            requires_approval=plan.destructive,
            scenarios=summary,
        )

    @staticmethod
    def _choices(rules: list[BusinessRule], screen_id: str) -> list[tuple[str, str]]:
        """Distinct (controller, value) pairs that observed dependency rules react to."""
        out: list[tuple[str, str]] = []
        for r in rules:
            when = (r.condition or {}).get("when") or {}
            if r.screen_id != screen_id or r.status is RuleStatus.REFUTED or len(when) != 1:
                continue
            pair = next(iter(when.items()))
            if r.rule_type in (RuleType.DEPENDENCY, RuleType.CONDITIONAL_VALIDATION) and pair not in out:
                out.append(pair)
        return out

    @staticmethod
    def _has_limits(rules: list[BusinessRule], screen: Any) -> bool:
        specs = field_specs(rules, screen.id, list(screen.last_observation.fields))
        return any(s.get("max_length") or s.get("max") is not None for s in specs.values())

    # ------------------------------------------------------------------
    # learning from the outcome
    # ------------------------------------------------------------------
    def learn(self, tc: TestCase, results: list[StepResult], run_id: str) -> list[dict[str, Any]]:
        """Called by the execution engine for every finished case; acts only on valid-submission cases."""
        if TAG not in tc.tags or not tc.steps:
            return []
        step = tc.steps[-1]
        res = next((r for r in results if r.step_id == step.id), None)
        if res is None or res.status not in (StepStatus.PASSED, StepStatus.FAILED) or not res.assertion_result:
            return [{"test_case_id": tc.id, "verdict": "inconclusive: the submission did not reach its assertion"}]
        if res.verification is not VerificationLevel.INDEPENDENTLY_VERIFIED:
            return [{"test_case_id": tc.id, "verdict": "host-reported outcome: nothing learned automatically"}]
        observed = res.assertion_result.get("observed") or {}
        screen = self.ctx.repo.get_screen(tc.context.get("screen_id") or "")
        variant = tc.context.get("variant", "full")
        evidence = Evidence(
            kind=EvidenceKind.EXECUTION,
            run_id=run_id,
            source_tool=res.provenance.get("engine") or "engine",
            verification=VerificationLevel.INDEPENDENTLY_VERIFIED,
            provenance={"test_case_id": tc.id, "step_id": step.id, "variant": variant, "observed": observed},
            summary=mask_text(f"Valid submission ({variant}): {observed.get('verdict')}")[:4000],
        )
        updates: list[dict[str, Any]] = []
        if res.status is StepStatus.PASSED:
            to = urlsplit(observed.get("url") or "").path or "the same page"
            rule = BusinessRule(
                app_id=tc.app_id,
                screen_id=screen.id,
                rule_type=RuleType.WORKFLOW_TRANSITION,
                statement=f"A valid submission of {screen.name} is accepted"
                + (f" and leads to {to}." if observed.get("left_form") else " (success shown on the same page)."),
                fields=[],
                condition={
                    "from": screen.id,
                    "action": "submit valid form",
                    "to_url": observed.get("url"),
                    "success_text": observed.get("success_text", []),
                },
                status=RuleStatus.VERIFIED,
                confidence=0.95,
                source="execution",
                key=f"workflow_transition:{screen.fingerprint}:valid-submit",
                evidence=[evidence],
                verification={"level": str(evidence.verification), "run_id": run_id, "verdict": "verified"},
            )
            saved, _ = self.ctx.repo.upsert_rule(rule)
            updates.append(
                {
                    "rule_id": saved.id,
                    "verdict": "verified",
                    "status": saved.status.value,
                    "learned": f"valid {variant} submission accepted",
                }
            )
            return updates
        labels = {f.name: (f.label or f.name) for f in screen.last_observation.fields}
        filled = set(tc.context.get("filled", []))
        for fe in observed.get("field_errors", []):
            name = fe.get("field") or ""
            for msg in fe.get("messages", []):
                if msg.startswith(("aria-invalid", "browser constraint")) and len(fe["messages"]) > 1:
                    continue  # the visible message is the informative one
                kind = classify_message(msg) or (RuleType.MANDATORY if name not in filled else RuleType.CUSTOM)
                updates.append(
                    self._learned(
                        screen, kind, name, labels.get(name, name), msg, variant, evidence, unfilled=name not in filled
                    )
                )
        for msg in observed.get("page_errors", []):
            kind = classify_message(msg) or RuleType.CUSTOM
            name = next((n for n, lab in labels.items() if lab and re.search(re.escape(lab), msg, re.I)), "")
            updates.append(
                self._learned(
                    screen,
                    kind,
                    name,
                    labels.get(name, name) if name else "",
                    msg,
                    variant,
                    evidence,
                    unfilled=False,
                    page=True,
                )
            )
        if not updates:
            updates.append(
                {
                    "test_case_id": tc.id,
                    "verdict": f"not accepted: {observed.get('verdict')}",
                    "learned": "nothing (no message to learn from)",
                }
            )
        return updates

    def _learned(
        self,
        screen: Any,
        kind: RuleType,
        field: str,
        label: str,
        msg: str,
        variant: str,
        evidence: Evidence,
        *,
        unfilled: bool,
        page: bool = False,
    ) -> dict[str, Any]:
        masked = mask_text(msg)
        why = (
            "left empty by a minimal valid submission, which the application rejected"
            if unfilled
            else "rejected although the submitted value satisfied every known rule"
        )
        cond: dict[str, Any] = {"message": masked, "learned_from": f"valid submission ({variant})"}
        if kind is RuleType.CUSTOM and re.search(r"already|taken|in use|duplicate|exists", msg, re.I):
            cond["constraint"] = "unique"
        # A mandatory rule shares the key of the marker/attribute-derived one, so the two merge into one rule.
        slug = re.sub(r"[^a-z]+", "_", msg.lower())[:60]
        key = (
            f"{kind.value}:{screen.fingerprint}:{field}"
            if kind is RuleType.MANDATORY and field
            else f"{kind.value}:{screen.fingerprint}:{field or 'page'}:learned:{slug}"
        )
        rule = BusinessRule(
            app_id=screen.app_id,
            screen_id=screen.id,
            rule_type=kind,
            statement=(f"'{label}': {masked}" if label else f"{screen.name}: {masked}")[:1000],
            fields=[field] if field else [],
            condition=cond,
            status=RuleStatus.OBSERVED,
            confidence=0.8,
            source="execution",
            key=key,
            evidence=[
                evidence.model_copy(update={"summary": mask_text(f"{evidence.summary} — {why}: {msg!r}")[:4000]})
            ],
        )
        saved, created = self.ctx.repo.upsert_rule(rule)
        return {
            "rule_id": saved.id,
            "verdict": "learned" if created else "confirmed by a rejected submission",
            "status": saved.status.value,
            "type": kind.value,
            "learned": f"{'page message' if page else repr(label)}: {masked} ({why})",
        }
