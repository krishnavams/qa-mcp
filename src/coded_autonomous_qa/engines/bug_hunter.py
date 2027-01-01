"""Engine 18 — Autonomous Bug Hunter.

Anomalies found by analysis are *suspected* defects. A defect becomes
``reproduced`` only when the same failure signature appears in a second,
separately executed run.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from typing import Any

from coded_autonomous_qa.engines.business_rules import classify_message
from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.engines.execution import ExecutionEngine
from coded_autonomous_qa.engines.forms import (
    build_form_values,
    click_step,
    field_specs,
    field_target,
    find_submit,
    truncated_by_browser,
    value_step,
)
from coded_autonomous_qa.engines.values import probes_for, valid_value
from coded_autonomous_qa.evidence.completeness import case_completeness
from coded_autonomous_qa.evidence.formats import EvidenceError
from coded_autonomous_qa.evidence.package import (
    case_artifacts,
    ensure_case_documents,
    merge_evidence,
    merge_occurrence,
    render_evidence_section,
)
from coded_autonomous_qa.knowledge.models import (
    Assertion,
    AssertionKind,
    Defect,
    DefectOccurrence,
    DefectStatus,
    Evidence,
    EvidenceKind,
    ExecutionState,
    RuleStatus,
    RuleType,
    Screen,
    ScreenObservation,
    StepAction,
    StepResult,
    StepStatus,
    TestCase,
    TestStep,
    new_id,
)
from coded_autonomous_qa.safety.guards import SafetyError, data_path
from coded_autonomous_qa.safety.masking import mask_text

# A bare "500" is a price or a quantity far more often than an HTTP status: a status counts only next to words
# that make it one ("Error 500", "HTTP 503", "502 Bad Gateway").
ERROR_TEXT = re.compile(
    r"(exception|stack ?trace|traceback|\bundefined\b|\bNaN\b|\[object object\]|null pointer|"
    r"internal server error|\b(error|http|status)\s*(code)?\s*:?\s*5\d\d\b|"
    r"\b5\d\d\s+(internal|bad gateway|service unavailable|gateway time-?out)|"
    r"something went wrong|unexpected error|syntaxerror|typeerror|referenceerror)",
    re.I,
)
I18N_KEY = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+){2,}$", re.I)

FAILURE_CLASSES = [
    (
        "locator_not_found",
        re.compile(
            r"(no such element|not found|unable to locate|locator|selector|"
            r"element .* (not|is not) (visible|attached)|waiting for (selector|locator))",
            re.I,
        ),
    ),
    ("timeout", re.compile(r"(timeout|timed out|exceeded)", re.I)),
    (
        "environment",
        re.compile(
            r"(connection (refused|reset)|ECONNREFUSED|name or service not known|502|503|504|"
            r"dns|ssl|certificate|network)",
            re.I,
        ),
    ),
    ("authentication", re.compile(r"(401|403|unauthori[sz]ed|forbidden|login failed|session expired)", re.I)),
    ("test_data", re.compile(r"(duplicate|already exists|no data|fixture|test data|seed)", re.I)),
    ("assertion_mismatch", re.compile(r"(assert|expected|but (was|got)|mismatch|!=|not equal|should)", re.I)),
    ("application_error", re.compile(r"(exception|traceback|500|internal server error|stack trace)", re.I)),
]
SUGGESTIONS = {
    "locator_not_found": "UI changed or locator is brittle: re-observe the screen and refresh the POM / selector.",
    "timeout": "Slow page or missing wait condition: check environment health and wait for a visible state.",
    "environment": "Environment problem, not a product defect: check service health before filing a bug.",
    "authentication": "Session or credential issue: verify the test account and secret references.",
    "test_data": "Test-data collision: use unique or reset data for this test.",
    "assertion_mismatch": "Behaviour differs from expectation: candidate product defect — reproduce and report.",
    "application_error": "Server/client error surfaced: strong defect candidate — capture logs and report.",
    "unknown": "Inspect evidence manually.",
}


def classify_failure(text: str) -> str:
    for name, pattern in FAILURE_CLASSES:
        if pattern.search(text or ""):
            return name
    return "unknown"


def failure_signature(*parts: str) -> str:
    norm = " ".join(re.sub(r"\d+", "#", (p or "").lower()) for p in parts)
    norm = re.sub(r"\s+", " ", re.sub(r"[^a-z#: ]", " ", norm)).strip()
    return hashlib.sha256(norm.encode()).hexdigest()[:20]


def message_template(msg: str, field_names: list[str]) -> str:
    t = msg.lower()
    for n in sorted({x.lower() for x in field_names if x}, key=len, reverse=True):
        t = t.replace(n, "{field}")
    t = re.sub(r"\d+", "{n}", t)
    return re.sub(r"[^a-z{} ]", "", re.sub(r"\s+", " ", t)).strip()


class BugHunterEngine:
    def __init__(self, ctx: EngineContext, execution: ExecutionEngine) -> None:
        self.ctx = ctx
        self.execution = execution

    # ------------------------------------------------------------------
    # scenario generation
    # ------------------------------------------------------------------
    def generate_exploratory_scenarios(self, app_id: str, limit: int = 20) -> dict[str, Any]:
        app = self.ctx.repo.get_application(app_id)
        screens = self.ctx.repo.list_screens(app.id)
        rules = self.ctx.repo.list_rules(app.id)
        defects = self.ctx.repo.list_defects(app.id)
        charters: list[tuple[float, TestCase, str]] = []
        for s in screens:
            obs = s.last_observation
            unverified = [
                r for r in rules if r.screen_id == s.id and r.status in (RuleStatus.INFERRED, RuleStatus.OBSERVED)
            ]
            past = sum(1 for d in defects if s.url in " ".join(d.steps_to_reproduce))
            submit = find_submit(obs)
            risk = 1 + len(unverified) * 0.3 + past * 1.0 + len(obs.console_errors) * 0.5
            if obs.fields and submit:
                values = {f.name: valid_value(f.model_dump()) for f in obs.fields if f.visible and f.enabled}
                steps = [
                    TestStep(
                        action=StepAction.FILL, target=f.label or f.name, value=values[f.name], selector=f.selector
                    )
                    for f in obs.fields
                    if f.name in values and f.type not in ("select", "checkbox", "radio")
                ]
                charters.append(
                    (
                        risk + 0.5,
                        TestCase(
                            app_id=app.id,
                            title=f"Double submit on {s.name}",
                            kind="exploratory",
                            origin="bug_hunter",
                            start_url=s.url,
                            steps=[
                                *steps,
                                TestStep(action=StepAction.CLICK, target=submit.label, selector=submit.selector),
                                TestStep(action=StepAction.CLICK, target=submit.label, selector=submit.selector),
                                TestStep(
                                    action=StepAction.ASSERT,
                                    expected="Only one record/request is created; no duplicate or error is shown.",
                                ),
                            ],
                            tags=["double-submit"],
                        ),
                        "Repeated submission can create duplicates or race conditions.",
                    )
                )
            if unverified:
                charters.append(
                    (
                        risk,
                        TestCase(
                            app_id=app.id,
                            title=f"Explore validations on {s.name}",
                            kind="exploratory",
                            origin="bug_hunter",
                            start_url=s.url,
                            rule_ids=[],
                            tags=["validation"],
                            steps=[
                                TestStep(
                                    action=StepAction.AI_ACTION,
                                    target=f"Try unusual but plausible inputs in each field "
                                    f"of the {s.name} form without submitting destructive actions",
                                ),
                                TestStep(
                                    action=StepAction.OBSERVE,
                                    expected="Validation messages are clear, consistent and "
                                    "shown next to the right field.",
                                ),
                            ],
                        ),
                        f"{len(unverified)} unverified rule(s) on this screen.",
                    )
                )
        for wf in self.ctx.repo.list_workflows(app.id)[:10]:
            if len(wf.screen_ids) < 2:
                continue
            first = self.ctx.repo.get_screen(wf.screen_ids[0])
            charters.append(
                (
                    1.5,
                    TestCase(
                        app_id=app.id,
                        title=f"Back/refresh mid-flow: {wf.name}"[:300],
                        kind="exploratory",
                        origin="bug_hunter",
                        start_url=first.url,
                        tags=["navigation"],
                        steps=[
                            TestStep(
                                action=StepAction.AI_ACTION,
                                target=f"Follow '{wf.actions[0]}', then use browser back and refresh",
                            ),
                            TestStep(
                                action=StepAction.OBSERVE,
                                expected="State is preserved or reset cleanly; no error page or stale data.",
                            ),
                        ],
                    ),
                    "Navigation state handling across a multi-step flow.",
                )
            )
        charters.sort(key=lambda c: -c[0])
        chosen = charters[:limit]
        if not chosen:
            return result(
                ExecutionState.ANALYZED, "Not enough knowledge to build charters; explore the app first.", scenarios=[]
            )
        plan = self.execution.create_plan(app.id, "Exploratory bug hunt", [c[1] for c in chosen])
        return result(
            ExecutionState.PLANNED,
            f"{len(chosen)} exploratory scenario(s) planned (plan {plan.id}); none executed.",
            plan_id=plan.id,
            requires_approval=plan.destructive,
            scenarios=[
                {"test_case_id": tc.id, "title": tc.title, "risk": round(r, 2), "why": why} for r, tc, why in chosen
            ],
        )

    def generate_negative_scenarios(
        self,
        app_id: str,
        screen_id: str,
        include_security: bool = False,
        limit: int = 30,
        execute: bool = False,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        screen = self.ctx.repo.get_screen(screen_id)
        if screen.app_id != self.ctx.repo.get_application(app_id).id:
            raise SafetyError("Screen belongs to another application.", code="foreign_screen")
        submit = find_submit(screen.last_observation)
        if not [f for f in screen.last_observation.fields if f.visible and f.enabled]:
            return result(ExecutionState.ANALYZED, "No editable fields observed on this screen.", scenarios=[])
        cases = self.negative_cases(app_id, screen, include_security=include_security, limit=limit)
        if not cases:
            return result(
                ExecutionState.ANALYZED,
                "No negative or boundary case could be derived: no constraint is known for these fields yet. "
                "Run discover_business_rules (and verify_business_rules) first.",
                scenarios=[],
            )
        plan = self.execution.create_plan(app_id, f"Negative and boundary tests for {screen.name}", cases)
        summary = [{"test_case_id": c.id, "title": c.title, "kind": c.kind} for c in cases]
        note = "" if submit else " No submit control was observed, so validations are checked on field level only."
        if execute:
            started = self.execution.start_run(plan.id, approval_id=approval_id)
            started.update(plan_id=plan.id, scenarios=summary)
            return started
        return result(
            ExecutionState.PLANNED,
            f"{len(cases)} negative/boundary case(s) in plan {plan.id}; not executed." + note,
            plan_id=plan.id,
            requires_approval=plan.destructive,
            scenarios=summary,
        )

    def negative_cases(
        self, app_id: str, screen: Screen, *, include_security: bool = False, limit: int = 30
    ) -> list[TestCase]:
        """Negative and boundary cases for one screen's form, not saved and not planned (callers plan them).

        Every other field holds a valid value, so each case changes exactly one variable, and each case ends with a
        structured assertion that a direct engine evaluates itself."""
        obs = screen.last_observation
        submit = find_submit(obs)
        fields = [f for f in obs.fields if f.visible and f.enabled]
        rules = self.ctx.repo.list_rules(app_id)
        specs = field_specs(rules, screen.id, fields)
        cases: list[TestCase] = []
        for f in fields:
            if f.type == "radio":
                continue  # a radio group cannot hold an empty or foreign value through the UI
            for p in probes_for(specs[f.name], include_security=include_security):
                if len(cases) >= limit:
                    break
                if f.type == "select" and p.category == "allowed_values_invalid":
                    continue  # a select offers only its options; this is a host/API-level probe
                if f.type in ("number", "date") and p.category == "format_invalid":
                    continue  # the browser refuses to type these into the input: it tests the browser, not the app
                # every other field holds a valid value (rule-aware, cross-field consistent, generated password unless
                # this is a login form), made for this case alone: a stored record found by it is this case's own
                token = new_id("t")[-6:]
                baseline = {g.name: valid_value(specs[g.name]) for g in fields}
                baseline.update({g.name: v for g, v in build_form_values(rules, screen, token=token)})
                steps = []
                typed: dict[str, str] = {}
                for g in fields:
                    value = p.value if g.name == f.name else baseline[g.name]
                    if g.type == "checkbox" and g.name == f.name:
                        continue  # the probe for a checkbox is "left unchecked"
                    st = value_step(g, value)
                    if st is not None:
                        steps.append(st)
                        typed[g.name] = value
                if submit and not truncated_by_browser(f, p.value):  # the browser decides a cut value at once
                    steps.append(click_step(submit))
                expectation = (
                    "The value is accepted without a validation error for this field."
                    if p.expect_accept
                    else f"The value is rejected for '{f.label or f.name}' ({p.reason}) with a clear, "
                    "field-specific message; no success state and no server error."
                )
                # A structured assertion makes the case machine-verifiable by the direct engines: the field's own
                # constraint state, aria-invalid, or the error text the app renders next to it.
                assertion = Assertion(
                    kind=AssertionKind.INPUT_ACCEPTED if p.expect_accept else AssertionKind.INPUT_REJECTED,
                    target=field_target(f, f.name),
                    value=None if f.type in ("checkbox", "select") else p.value,
                )
                steps.append(
                    TestStep(
                        action=StepAction.ASSERT, target=f.label or f.name, expected=expectation, assertion=assertion
                    )
                )
                cases.append(
                    TestCase(
                        app_id=app_id,
                        title=f"{f.label or f.name}: {p.reason}"[:300],
                        kind="security"
                        if p.category == "security_probe"
                        else ("boundary" if "boundary" in p.category else "negative"),
                        origin="bug_hunter",
                        start_url=screen.url,
                        steps=steps,
                        tags=[p.category],
                        context={
                            "probe": {"field": f.name, "token": token, "values": typed, "accepts": p.expect_accept}
                        },
                    )
                )
        return cases

    # ------------------------------------------------------------------
    # anomaly detection
    # ------------------------------------------------------------------
    def detect_ui_anomalies(
        self,
        app_id: str,
        screen_id: str | None = None,
        observation: ScreenObservation | None = None,
        record_defects: bool = False,
    ) -> dict[str, Any]:
        app = self.ctx.repo.get_application(app_id)
        if observation is not None:
            targets = [("adhoc", observation.url, observation)]
        elif screen_id:
            s = self.ctx.repo.get_screen(screen_id)
            targets = [(s.id, s.name, s.last_observation)]
        else:
            targets = [(s.id, s.name, s.last_observation) for s in self.ctx.repo.list_screens(app.id)]
        anomalies: list[dict[str, Any]] = []
        refuted = frozenset(
            (r.screen_id or "", f)
            for r in self.ctx.repo.list_rules(app.id)
            if r.rule_type is RuleType.MANDATORY and r.status is RuleStatus.REFUTED
            for f in r.fields[:1]
        )
        for sid, name, obs in targets:
            anomalies += self._screen_anomalies(sid, name, obs, refuted)
        anomalies += self._inconsistent_messages(targets)
        recorded = []
        if record_defects:
            for a in anomalies:
                if a["severity"] in ("high", "medium"):
                    recorded.append(
                        self._save_defect(
                            app.id,
                            title=a["title"],
                            category=a["type"],
                            severity=a["severity"],
                            expected=a.get("expected", ""),
                            actual=a["detail"],
                            steps=[f"Open {a['screen']}"],
                            signature=failure_signature(app.id, a["type"], a["screen"], a["title"]),
                            evidence=[
                                Evidence(
                                    kind=EvidenceKind.OBSERVATION,
                                    summary=a["detail"][:4000],
                                    ref=f"screen:{a['screen_id']}",
                                )
                            ],
                            run_id=None,
                        )
                    )
        return result(
            ExecutionState.ANALYZED,
            f"{len(anomalies)} anomaly(ies) found in host-reported observations"
            + (f"; {len(recorded)} recorded as suspected defects." if record_defects else "."),
            anomalies=anomalies,
            defects=[d["id"] for d in recorded],
        )

    def _screen_anomalies(
        self, sid: str, name: str, obs: ScreenObservation, refuted_mandatory: frozenset[tuple[str, str]] = frozenset()
    ) -> list[dict[str, Any]]:
        out = []

        def add(kind: str, severity: str, title: str, detail: str, expected: str = "") -> None:
            out.append(
                {
                    "type": kind,
                    "severity": severity,
                    "screen": name,
                    "screen_id": sid,
                    "title": title,
                    "detail": mask_text(detail)[:2000],
                    "expected": expected,
                }
            )

        for e in obs.console_errors[:20]:
            add("console_error", "medium", f"JavaScript error on {name}", e, "No console errors")
        for r in obs.failed_requests[:20]:
            add("failed_request", "high" if re.search(r"\b5\d\d\b", r) else "medium", f"Failed request on {name}", r)
        for text in [*obs.messages, obs.visible_text_excerpt or "", *obs.headings]:
            m = ERROR_TEXT.search(text or "")
            if m:
                add(
                    "error_text",
                    "high",
                    f"Technical error text visible on {name}",
                    text[:500],
                    "User-friendly messages only",
                )
            if I18N_KEY.match((text or "").strip()):
                add("untranslated_key", "low", f"Raw message key shown on {name}", text)
        labels = defaultdict(list)
        for f in obs.fields:
            if f.visible and not f.label and not f.placeholder:
                add(
                    "missing_label",
                    "low",
                    f"Field '{f.name}' has no label on {name}",
                    f"field {f.name}",
                    "Every input has an accessible label",
                )
            elif f.visible and not f.label and f.placeholder:
                add("placeholder_as_label", "low", f"Field '{f.name}' relies on placeholder text", f.placeholder)
            if f.label:
                labels[f.label.strip().lower()].append(f.name)
            if f.required_marker and not f.required:
                # Most apps enforce mandatory fields in JavaScript or on the server, without the HTML attribute:
                # the mismatch is a defect only once a probe showed an empty value is accepted.
                if (sid, f.name) in refuted_mandatory:
                    add(
                        "required_not_enforced",
                        "medium",
                        f"'{f.label or f.name}' is marked required but an empty value is accepted",
                        "A rule probe submitted it empty and no rejection was shown (rule refuted).",
                        "Marked fields are enforced",
                    )
                else:
                    add(
                        "required_unconfirmed",
                        "low",
                        f"'{f.label or f.name}' shows a required marker without the required attribute",
                        "Enforcement may be client- or server-side; run verify_business_rules to decide.",
                        "Marker and validation agree",
                    )
            for msg in f.validation_messages:
                if (
                    f.label
                    and classify_message(msg)
                    and not re.search(re.escape(f.label.split()[0]), msg, re.I)
                    and re.search(r"\b(field|this)\b", msg, re.I) is None
                    and len(obs.fields) > 1
                ):
                    add("ambiguous_message", "low", f"Validation message for '{f.label}' does not name the field", msg)
        for label, names in labels.items():
            if len(names) > 1:
                add("duplicate_label", "low", f"Duplicate label '{label}' on {name}", ", ".join(names))
        return out

    def _inconsistent_messages(self, targets: list[tuple[str, str, ScreenObservation]]) -> list[dict[str, Any]]:
        by_type: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
        for _sid, name, obs in targets:
            names = [x for f in obs.fields for x in (f.name, f.label or "")]
            for f in obs.fields:
                for msg in f.validation_messages:
                    kind = classify_message(msg)
                    if kind:
                        by_type[kind.value][message_template(msg, names)].append(f"{name}/{f.label or f.name}: {msg}")
        out = []
        for wording_kind, templates in by_type.items():
            if len(templates) > 1:
                variants = [v[0] for v in templates.values()]
                out.append(
                    {
                        "type": "inconsistent_validation_messages",
                        "severity": "low",
                        "screen": "(application)",
                        "screen_id": "",
                        "title": f"{len(templates)} different wordings for '{wording_kind}' validation",
                        "detail": mask_text(" | ".join(variants))[:2000],
                        "expected": "One consistent message pattern per validation type",
                    }
                )
        return out

    # ------------------------------------------------------------------
    # failure analysis and defect reports
    # ------------------------------------------------------------------
    def analyze_test_failures(
        self, run_id: str | None = None, app_id: str | None = None, limit_runs: int = 20
    ) -> dict[str, Any]:
        runs = [self.ctx.repo.get_run(run_id)] if run_id else self.ctx.repo.list_runs(app_id, limit_runs)
        failures: list[dict[str, Any]] = []
        for run in runs:
            if run.kind == "existing_tests":
                for f in run.summary.get("failures", []):
                    failures.append({"run_id": run.id, "test": f["test_id"], "text": f"{f['message']} {f['details']}"})
            else:
                for r in self.ctx.repo.list_step_results(run.id):
                    if r.status in (StepStatus.FAILED, StepStatus.BLOCKED):
                        failures.append(
                            {
                                "run_id": run.id,
                                "test": r.test_case_id,
                                "step_id": r.step_id,
                                "text": f"{r.error or ''} {r.actual or ''}",
                            }
                        )
        clusters: dict[str, dict[str, Any]] = {}
        for f in failures:
            category = classify_failure(f["text"])
            first_line = re.sub(r"\s+", " ", f["text"]).strip()[:160]
            sig = failure_signature(category, first_line)
            c = clusters.setdefault(
                sig,
                {
                    "signature": sig,
                    "category": category,
                    "example": mask_text(first_line),
                    "suggestion": SUGGESTIONS[category],
                    "occurrences": 0,
                    "tests": set(),
                    "runs": set(),
                },
            )
            c["occurrences"] += 1
            c["tests"].add(f["test"])
            c["runs"].add(f["run_id"])
        flaky = []
        for test in {f["test"] for f in failures}:
            h = self.ctx.repo.get_test_history(test)
            if h.runs >= 3 and h.flips >= 2:
                flaky.append({"test": test, "runs": h.runs, "failures": h.failures, "flips": h.flips})
        out = sorted(
            (
                {
                    **c,
                    "tests": sorted(c["tests"]),
                    "runs": sorted(c["runs"]),
                    "likely_product_defect": c["category"] in ("assertion_mismatch", "application_error"),
                }
                for c in clusters.values()
            ),
            key=lambda c: -c["occurrences"],
        )
        return result(
            ExecutionState.ANALYZED,
            f"{len(failures)} failure(s) in {len(runs)} run(s) grouped into "
            f"{len(out)} cluster(s); {len(flaky)} test(s) look flaky.",
            clusters=out,
            flaky_tests=flaky,
        )

    def create_defect_report(self, run_id: str, step_id: str | None = None) -> dict[str, Any]:
        run = self.ctx.repo.get_run(run_id)
        if run.kind != "plan":
            raise SafetyError(
                "Defect reports are built from executed plan runs (use analyze_test_failures for existing-test runs).",
                code="wrong_run_kind",
            )
        results = self.ctx.repo.list_step_results(run_id)
        failed = [
            r
            for r in results
            if r.status in (StepStatus.FAILED, StepStatus.BLOCKED) and (step_id is None or r.step_id == step_id)
        ]
        if not failed:
            rejected = [
                o
                for o in self.ctx.repo.list_business_outcomes(run_id)
                if o.verdict.value == "rejected"
                and (step_id is None or any(r.step_id == step_id and r.test_case_id == o.test_case_id for r in results))
            ]
            if rejected:
                return self._business_defect(run, results, rejected[0])
            return result(
                ExecutionState.ANALYZED,
                "No failed step and no rejected business outcome in this run — nothing to report.",
                defect=None,
            )
        target = failed[0]
        tc = self.ctx.repo.get_test_case(target.test_case_id)
        repro = [f"Open {tc.start_url}"]
        failing_step = None
        for s in tc.steps:
            repro.append(
                mask_text(
                    f"{s.action.value} {s.target or ''}"
                    + (f" = '{s.value}'" if s.value else "")
                    + (f" (expect: {s.expected})" if s.expected else "")
                ).strip()
            )
            if s.id == target.step_id:
                failing_step = s
                break
        category = classify_failure(f"{target.error or ''} {target.actual or ''}")
        severity = {"application_error": "high", "assertion_mismatch": "medium"}.get(category, "low")
        if "security" in tc.tags or tc.kind == "security":
            severity = "high"
        sig = failure_signature(
            tc.app_id,
            tc.title,
            failing_step.action.value if failing_step else "",
            failing_step.target or "" if failing_step else "",
            category,
        )
        defect = self._save_defect(
            tc.app_id,
            title=f"{tc.title} — {category.replace('_', ' ')}",
            category=category,
            severity=severity,
            expected=(failing_step.expected if failing_step else "") or "Step succeeds",
            actual=target.actual or target.error or "failed",
            steps=repro,
            signature=sig,
            evidence=self._evidence_package(run, tc, results, target.evidence),
            run_id=run_id,
            test_case_id=tc.id,
            step_id=target.step_id,
            business=self._business_context(run_id, tc),
        )
        completeness = self._completeness(run_id, tc.id)
        return result(
            ExecutionState.RECORDED,
            f"Defect {defect['id']} is {defect['status']} "
            f"({len(defect['run_ids'])} executed run(s) with this signature)."
            + ("" if completeness.get("complete", True) else " Evidence is incomplete: see evidence_completeness."),
            defect=defect,
            evidence_completeness=completeness,
        )

    def _business_context(self, run_id: str, tc: TestCase, outcome: Any = None) -> dict[str, str | None]:
        """Process, step, scenario and outcome ids of a business test case (all None for any other case)."""
        ctx = tc.context
        if outcome is None:
            outcome = next((o for o in self.ctx.repo.list_business_outcomes(run_id) if o.test_case_id == tc.id), None)
        step_ids = ctx.get("process_step_ids") or []
        return {
            "process_id": ctx.get("process_id"),
            "process_step_id": ctx.get("attempt_process_step_id") or (step_ids[-1] if step_ids else None),
            "scenario_id": ctx.get("scenario_id"),
            "business_outcome_id": outcome.id if outcome is not None else None,
        }

    def _business_defect(self, run: Any, results: list[StepResult], outcome: Any) -> dict[str, Any]:
        """Every step passed, but the business outcome did not hold: the defect is the business result itself.

        Expected and actual come from the rejected checks. A rejection resting only on the host's report is
        recorded too, but stays a suspicion with lower severity; nothing here confirms the defect."""
        tc = self.ctx.repo.get_test_case(outcome.test_case_id)
        failed = [c for c in outcome.checks if c.required and c.verdict.value == "rejected"]
        independent = any(c.verification.value == "independently_verified" for c in failed)
        anchor = (tc.context.get("attempt_step_ids") or [None])[-1] or (tc.steps[-1].id if tc.steps else None)
        mine = [r for r in results if r.test_case_id == tc.id]
        steps = [f"Open {tc.start_url}"] + [
            mask_text(f"{s.action.value} {s.target or ''}" + (f" = '{s.value}'" if s.value else "")).strip()
            for s in tc.steps
        ]
        sig = failure_signature(
            tc.app_id, tc.title, "business", ",".join(sorted(c.description for c in failed)), "business_outcome"
        )
        refusal = " (the business expects this action to be refused)" if outcome.expects_refusal else ""
        defect = self._save_defect(
            tc.app_id,
            title=f"{tc.title} — business outcome not met",
            category="business",
            severity="high" if independent else "medium",
            expected="; ".join(f"{c.description}: {c.expected}" for c in failed) + refusal,
            actual="; ".join(
                f"{c.description}: observed {c.observed or 'nothing'} ({c.reason}; {c.verification.value})"
                for c in failed
            ),
            steps=steps,
            signature=sig,
            evidence=self._evidence_package(run, tc, results, [e for r in mine for e in r.evidence]),
            run_id=run.id,
            test_case_id=tc.id,
            step_id=anchor,
            business=self._business_context(run.id, tc, outcome),
        )
        basis = (
            "independently verified by the server"
            if independent
            else "reported by the host only, so it is a suspicion the server has not checked"
        )
        return result(
            ExecutionState.RECORDED,
            f"Defect {defect['id']} is {defect['status']}: every step passed but the business outcome was rejected "
            f"({basis}).",
            defect=defect,
            business_outcome_id=outcome.id,
            evidence_completeness=self._completeness(run.id, tc.id),
        )

    def _evidence_package(self, run, tc, results, step_evidence: list[Evidence]) -> list[Evidence]:
        """The failed step's evidence plus every artifact stored for its test case (video, trace, logs, ...)."""
        try:
            ensure_case_documents(
                self.ctx.artifacts,
                self.ctx.repo,
                run_id=run.id,
                tc=tc,
                results=results,
                engine=run.summary.get("engine") or "host",
                environment=self.ctx.settings.environment,
            )
        except (EvidenceError, SafetyError, OSError) as exc:  # the defect is still reported
            self.ctx.evidence_recorder.record_issue(run.id, tc.id, "store", f"derived documents: {exc}")
        package = list(step_evidence)
        have = {e.artifact_id for e in package if e.artifact_id}
        package += [
            self.ctx.artifacts.evidence_for(a) for a in case_artifacts(self.ctx.repo, run.id, tc.id) if a.id not in have
        ]
        return package

    def _completeness(self, run_id: str, test_case_id: str) -> dict[str, Any]:
        try:
            return case_completeness(self.ctx.settings, self.ctx.repo, self.ctx.artifacts, run_id, test_case_id)
        except Exception as exc:  # reporting completeness must never block the defect report
            return {"complete": None, "error": str(exc)}

    def _save_defect(
        self,
        app_id: str,
        *,
        title: str,
        category: str,
        severity: str,
        expected: str,
        actual: str,
        steps: list[str],
        signature: str,
        evidence: list[Evidence],
        run_id: str | None,
        test_case_id: str | None = None,
        step_id: str | None = None,
        business: dict[str, str | None] | None = None,
    ) -> dict[str, Any]:
        existing = self.ctx.repo.find_defects_by_signature(signature)
        context: dict[str, Any] = {k: v for k, v in (business or {}).items() if v}
        occurrence = (
            DefectOccurrence(
                run_id=run_id,
                test_case_id=test_case_id,
                step_id=step_id,
                artifact_ids=[e.artifact_id for e in evidence if e.artifact_id],
            )
            if run_id
            else None
        )
        if existing:
            d = existing[0]
            run_ids = d.run_ids + ([run_id] if run_id and run_id not in d.run_ids else [])
            status = DefectStatus.REPRODUCED if len(run_ids) >= 2 else d.status
            # A duplicate keeps every earlier execution's evidence and adds this one's; artifacts are never dropped.
            d = d.model_copy(
                update={
                    "run_ids": run_ids,
                    "status": status,
                    "evidence": merge_evidence(d.evidence, evidence),
                    "occurrences": merge_occurrence(d.occurrences, occurrence) if occurrence else d.occurrences,
                    **context,  # the latest execution's business context
                }
            )
        else:
            d = Defect(
                app_id=app_id,
                title=mask_text(title)[:300],
                severity=severity,
                category=category,
                environment=self.ctx.settings.environment,
                steps_to_reproduce=steps,
                expected=mask_text(expected),
                actual=mask_text(actual)[:4000],
                signature=signature,
                run_ids=[run_id] if run_id else [],
                evidence=evidence,
                occurrences=[occurrence] if occurrence else [],
                **context,
            )
        self.ctx.repo.save_defect(d)  # also links every referenced artifact, which protects it from cleanup
        return self.write_defect_report(d).model_dump()

    def write_defect_report(self, d: Defect) -> Defect:
        """(Re)write the Markdown report, including the evidence package, and store the defect with its path."""
        path = data_path(self.ctx.settings, "reports", f"{d.id}.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        package = render_evidence_section(d, self.ctx.repo, self.ctx.artifacts)
        path.write_text(self._defect_markdown(d, package), encoding="utf-8")
        d = d.model_copy(update={"report_path": str(path)})
        self.ctx.repo.save_defect(d)
        return d

    @staticmethod
    def _defect_markdown(d: Defect, package: list[str] | None = None) -> str:
        lines = [
            f"# {d.title}",
            "",
            f"- **ID:** {d.id}",
            f"- **Status:** {d.status.value}",
            f"- **Severity:** {d.severity}",
            f"- **Category:** {d.category}",
            f"- **Environment:** {d.environment}",
            f"- **Runs:** {', '.join(d.run_ids) or 'none (analysis only)'}",
        ]
        if d.process_id:
            lines += [
                f"- **Business process:** {d.process_id} (step {d.process_step_id or 'unknown'})",
                f"- **Scenario:** {d.scenario_id or 'none'}; business outcome {d.business_outcome_id or 'not decided'}",
            ]
        lines += [
            "",
            "## Steps to reproduce",
            "",
        ]
        lines += [f"{i}. {s}" for i, s in enumerate(d.steps_to_reproduce, 1)]
        lines += ["", "## Expected", "", d.expected or "-", "", "## Actual", "", d.actual or "-", "", "## Evidence", ""]
        lines += [
            f"- {e.kind.value}: {e.summary}"
            + (f" — `{e.ref}`" if e.ref else "")
            + (" (sha256 verified)" if e.file_verified else "")
            for e in d.evidence
        ] or ["- none"]
        lines += package or []
        if d.status is DefectStatus.SUSPECTED:
            lines += ["", "> Suspected: observed once or derived from analysis. Re-run to confirm before filing."]
        return "\n".join(lines) + "\n"
