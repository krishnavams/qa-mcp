"""Deeper business-rule discovery and rule-semantic probes (no browser)."""

from __future__ import annotations

import pytest

from coded_autonomous_qa.engines.bug_hunter import ERROR_TEXT
from coded_autonomous_qa.engines.business_rules import BusinessRuleEngine, classify_message
from coded_autonomous_qa.engines.forms import (
    GENERATED_PASSWORD,
    find_submit,
    message_limits,
    pattern_from_example,
    value_step,
)
from coded_autonomous_qa.knowledge.models import (
    AssertionKind,
    BusinessRule,
    ControlObservation,
    Evidence,
    EvidenceKind,
    FieldObservation,
    RuleStatus,
    RuleType,
    ScreenObservation,
    StepAction,
    VerificationLevel,
)
from tests.conftest import BASE


def application_observation(**overrides) -> ScreenObservation:
    data = dict(
        url=f"{BASE}/apply",
        title="Loan application",
        fields=[
            FieldObservation(name="full_name", label="Full name", required=True, max_length=60),
            FieldObservation(name="email", label="Email", type="email", required=True),
            FieldObservation(
                name="loan_amount", label="Loan amount", required_marker=True, hint="Between 10,000 and 50,00,000"
            ),
            FieldObservation(name="pan", label="PAN", required_marker=True, hint="Format: ABCDE1234F"),
            FieldObservation(
                name="employment",
                label="Employment",
                type="radio",
                options=["Salaried", "Self-employed"],
                default_value="Salaried",
            ),
            FieldObservation(name="start_date", label="Start date", type="date"),
            FieldObservation(name="end_date", label="End date", type="date"),
            FieldObservation(name="password", label="Password", type="password", required_marker=True),
            FieldObservation(name="confirm_password", label="Confirm password", type="password"),
            FieldObservation(name="terms", label="I accept the terms", type="checkbox", required_marker=True),
        ],
        controls=[
            ControlObservation(label="Apply now", kind="link", href="/apply-info"),
            ControlObservation(label="Submit application", kind="button"),
        ],
        source_tool="browser+view_image",
    )
    data.update(overrides)
    return ScreenObservation(**data)


def setup(svc, obs=None):
    app = svc.explorer.register_application("Loans", BASE + "/apply")["application"]["id"]
    svc.explorer.record_screen_observation(app, obs or application_observation())
    svc.rules.discover_business_rules(app)
    screen = svc.repo.list_screens(app)[0]
    return app, screen


def step_for(tc, target: str):
    """The step that sets ``target`` (by label or field name); probes pre-fill the other fields first."""
    return next(s for s in tc.steps if s.target == target or (s.element is not None and s.element.field_name == target))


def rules_by(svc, app, rule_type: RuleType, field: str) -> list[BusinessRule]:
    return [r for r in svc.repo.list_rules(app) if r.rule_type is rule_type and r.fields and r.fields[-1] == field]


class TestMessageUnderstanding:
    @pytest.mark.parametrize(
        ("message", "kind"),
        [
            ("Please enter a valid email address", RuleType.FORMAT),  # was misread as mandatory
            ("Please enter a number between 1 and 10", RuleType.RANGE),
            ("Enter a valid PAN", RuleType.FORMAT),
            ("Passwords do not match", RuleType.INPUT_COMBINATION),
            ("End date must be after start date", RuleType.INPUT_COMBINATION),
            ("An account with this email already exists", RuleType.CUSTOM),
            ("You must accept the terms", RuleType.MANDATORY),
            ("Full name is required", RuleType.MANDATORY),
            ("Password must be at least 8 characters", RuleType.LENGTH),
            ("Age must be between 18 and 75", RuleType.RANGE),
        ],
    )
    def test_classification(self, message, kind):
        assert classify_message(message) is kind

    def test_limits_are_read_from_text(self):
        assert message_limits("Between 10,000 and 50,00,000", "range") == {"min": 10000, "max": 5000000}
        assert message_limits("Must be 8-20 characters", "length") == {"min_length": 8, "max_length": 20}
        assert message_limits("Full name must be at most 60 characters", "length") == {"max_length": 60}
        assert message_limits("Password must be at least 8 characters", "length") == {"min_length": 8}
        assert message_limits("Please try again", "range") == {}

    def test_pattern_from_example(self):
        assert pattern_from_example("Format: ABCDE1234F") == ("ABCDE1234F", "[A-Z]{5}[0-9]{4}[A-Z]")
        assert pattern_from_example("e.g. LN123456") == ("LN123456", "[A-Z]{2}[0-9]{6}")
        assert pattern_from_example("Your legal name") is None


class TestDiscovery:
    def test_hint_rules_carry_limits_and_patterns(self, services):
        app, _ = setup(services)
        (rng,) = rules_by(services, app, RuleType.RANGE, "loan_amount")
        assert rng.condition["min"] == 10000 and rng.condition["max"] == 5000000 and rng.source == "hint"
        fmt = [r for r in rules_by(services, app, RuleType.FORMAT, "pan") if r.condition.get("pattern_guess")]
        assert fmt and fmt[0].condition["pattern_guess"] == "[A-Z]{5}[0-9]{4}[A-Z]"

    def test_message_limits_reach_the_condition(self, services):
        obs = application_observation()
        obs.fields[0] = FieldObservation(
            name="full_name", label="Full name", validation_messages=["Full name must be at most 60 characters"]
        )
        app, _ = setup(services, obs)
        (length,) = rules_by(services, app, RuleType.LENGTH, "full_name")
        assert length.condition["max_length"] == 60

    def test_cross_field_rules_are_inferred(self, services):
        app, _ = setup(services)
        combos = {
            r.condition["relation"]: r.condition["fields"]
            for r in services.repo.list_rules(app)
            if r.rule_type is RuleType.INPUT_COMBINATION
        }
        assert combos["equals"] == ["password", "confirm_password"]
        assert combos["after"] == ["start_date", "end_date"]
        assert all(
            r.status is RuleStatus.INFERRED
            for r in services.repo.list_rules(app)
            if r.rule_type is RuleType.INPUT_COMBINATION
        )


class TestRuleSemanticProbes:
    """A rule is decided only by a probe that tests what the rule states (finding: false 'verified')."""

    def probe(self, services, app, rule_type, field):
        (rule,) = [r for r in rules_by(services, app, rule_type, field)][:1]
        return services.rules._probe_case(rule)

    def test_length_rule_is_probed_with_a_length_value_not_an_empty_one(self, services):
        app, _ = setup(services)
        tc = self.probe(services, app, RuleType.LENGTH, "full_name")
        fill = step_for(tc, "full_name")
        assert fill.action is StepAction.FILL and fill.value == "A" * 61
        assert tc.steps[-1].assertion.kind is AssertionKind.INPUT_REJECTED

    def test_format_rule_is_probed_with_a_format_value(self, services):
        app, _ = setup(services)
        (rule,) = [r for r in rules_by(services, app, RuleType.FORMAT, "email") if r.condition.get("type")]
        assert step_for(services.rules._probe_case(rule), "email").value == "not-an-email"

    def test_marker_only_mandatory_rule_gets_an_empty_probe(self, services):
        app, _ = setup(services)
        tc = self.probe(services, app, RuleType.MANDATORY, "loan_amount")
        assert step_for(tc, "loan_amount").value == "" and tc.steps[-2].target == "Submit application"

    def test_submit_is_a_button_never_a_link(self, services):
        assert find_submit(application_observation()).label == "Submit application"
        only_link = application_observation(controls=[ControlObservation(label="Apply", kind="link", href="/x")])
        assert find_submit(only_link) is None

    def test_range_from_hint_is_probed_below_the_minimum(self, services):
        app, _ = setup(services)
        assert step_for(self.probe(services, app, RuleType.RANGE, "loan_amount"), "loan_amount").value == "9999"

    def test_unchecked_mandatory_checkbox_probe(self, services):
        app, _ = setup(services)
        tc = self.probe(services, app, RuleType.MANDATORY, "terms")
        assert [s.action for s in tc.steps[-2:]] == [StepAction.CLICK, StepAction.ASSERT]
        assert not any(s.target == "I accept the terms" for s in tc.steps[:-2])  # left unchecked
        assert tc.steps[-1].assertion.value is None

    def test_type_rules_the_browser_enforces_get_no_probe(self, services):
        app, _ = setup(services)
        (rule,) = [r for r in rules_by(services, app, RuleType.FORMAT, "start_date")]
        assert services.rules._probe_case(rule) is None

    def test_cross_field_probe_submits_a_violating_pair(self, services):
        app, _ = setup(services)
        (rule,) = [
            r
            for r in services.repo.list_rules(app)
            if r.rule_type is RuleType.INPUT_COMBINATION and r.condition["relation"] == "after"
        ]
        tc = services.rules._probe_case(rule)
        assert [step_for(tc, n).value for n in ("start_date", "end_date")] == ["2025-06-15", "2025-06-10"]
        assert tc.steps[-1].assertion.target.field_name == "end_date"

    def test_conditional_mandatory_is_probed_by_submitting(self, services):
        app, screen = setup(services)
        appeared = application_observation()
        appeared.fields.append(FieldObservation(name="business_name", label="Business name", required_marker=True))
        out = services.rules.record_dependency_probe(app, screen.id, "employment", "Self-employed", appeared)
        cond = [r for r in out["rules"] if r["type"] == "conditional_validation"]
        assert cond and "mandatory when 'employment' = 'Self-employed'" in cond[0]["statement"]
        tc = services.rules._probe_case(services.repo.get_rule(cond[0]["id"]))
        choice = step_for(tc, "Self-employed")
        assert choice.action is StepAction.CHECK
        assert not any(s.target == "Business name" for s in tc.steps if s.action is StepAction.FILL)
        assert tc.steps[-1].assertion.kind is AssertionKind.INPUT_REJECTED

    def test_rule_probe_helper_refuses_unrelated_probes(self):
        rule = BusinessRule(
            app_id="a",
            rule_type=RuleType.LENGTH,
            statement="length rule",
            fields=["x"],
            condition={},
            confidence=0.5,
            source="heuristic",
            key="length:x",
            evidence=[Evidence(kind=EvidenceKind.AI_INFERENCE, summary="guess")],
            status=RuleStatus.INFERRED,
        )
        assert BusinessRuleEngine.rule_probe(rule, FieldObservation(name="x", required=True)) is None


class TestBugHunterDepth:
    def test_radio_is_set_by_its_option_label(self):
        radio = FieldObservation(name="employment", type="radio", options=["Salaried", "Self-employed"])
        step = value_step(radio, "Salaried")
        assert step.action is StepAction.CHECK and step.target == "Salaried"

    def test_negative_cases_are_machine_verifiable(self, services):
        app, screen = setup(services)
        out = services.bugs.generate_negative_scenarios(app, screen.id, limit=60)
        cases = services.execution.plan_cases(services.repo.get_plan(out["plan_id"]))
        assert cases and all(tc.steps[-1].assertion is not None for tc in cases)
        assert not any(s.action is StepAction.SELECT and s.target == "Employment" for tc in cases for s in tc.steps)
        # an application form creates its password: no secret reference that blocks every case
        fills = [
            s
            for tc in cases
            if not tc.title.startswith("Password")
            for s in tc.steps
            if s.target == "Password" and s.action is StepAction.FILL
        ]
        assert fills and {s.value for s in fills} == {GENERATED_PASSWORD}

    def test_login_form_keeps_the_secret_reference(self, services):
        from tests.conftest import login_observation

        app = services.explorer.register_application("Bank", BASE + "/login")["application"]["id"]
        services.explorer.record_screen_observation(app, login_observation())
        sid = services.repo.list_screens(app)[0].id
        out = services.bugs.generate_negative_scenarios(app, sid, limit=40)
        cases = services.execution.plan_cases(services.repo.get_plan(out["plan_id"]))
        pw = {s.value for tc in cases for s in tc.steps if s.target == "Password" and s.action is StepAction.FILL}
        assert "${secret:TEST_PASSWORD}" in pw

    def test_required_marker_alone_is_not_a_medium_defect(self, services):
        app, _ = setup(services)
        out = services.bugs.detect_ui_anomalies(app)
        marker = [a for a in out["anomalies"] if a["type"].startswith("required_")]
        assert marker and {a["severity"] for a in marker} == {"low"}

    def test_refuted_mandatory_rule_raises_the_defect(self, services):
        app, _ = setup(services)
        (rule,) = rules_by(services, app, RuleType.MANDATORY, "loan_amount")
        proof = Evidence(
            kind=EvidenceKind.EXECUTION,
            summary="probe: empty value accepted",
            verification=VerificationLevel.INDEPENDENTLY_VERIFIED,
        )
        services.repo.save_rule(
            BusinessRule.model_validate(
                {**rule.model_dump(), "status": RuleStatus.REFUTED, "evidence": [*rule.evidence, proof]}
            )
        )
        out = services.bugs.detect_ui_anomalies(app)
        hit = [a for a in out["anomalies"] if a["type"] == "required_not_enforced"]
        assert hit and hit[0]["severity"] == "medium"

    @pytest.mark.parametrize("text", ["Total: ₹500", "Up to 503 rewards points", "Plan 500 GB"])
    def test_prices_are_not_server_errors(self, text):
        assert ERROR_TEXT.search(text) is None

    @pytest.mark.parametrize("text", ["Error 500", "HTTP 503", "502 Bad Gateway", "Internal Server Error"])
    def test_real_server_errors_are_caught(self, text):
        assert ERROR_TEXT.search(text)
