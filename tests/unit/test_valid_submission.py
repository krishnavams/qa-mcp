"""Full valid-form submissions: value generation, the acceptance oracle, case generation and learning (no browser)."""

from __future__ import annotations

import re

import pytest

from coded_autonomous_qa.adapters.browser.base import BrowserAdapter
from coded_autonomous_qa.engines.forms import (
    GENERATED_PASSWORD,
    SECRET_PASSWORD,
    build_form_values,
    pattern_value,
    truncated_by_browser,
    valid_for,
)
from coded_autonomous_qa.engines.submission import TAG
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
    StepResult,
    StepStatus,
    VerificationLevel,
)
from coded_autonomous_qa.safety.guards import SafetyError
from tests.conftest import BASE
from tests.unit.test_rule_depth import application_observation, setup


def values_of(pairs) -> dict[str, str]:
    return {f.name: v for f, v in pairs}


def add_rule(svc, app, screen, rule_type, fields, statement, status=RuleStatus.OBSERVED, **condition):
    rule = BusinessRule(
        app_id=app,
        screen_id=screen.id,
        rule_type=rule_type,
        statement=statement,
        fields=fields,
        condition=condition,
        status=status,
        confidence=0.8,
        source="test",
        key=f"{rule_type.value}:{screen.fingerprint}:{'+'.join(fields)}:test",
        evidence=[Evidence(kind=EvidenceKind.OBSERVATION, summary="seen in the test fixture")],
    )
    return svc.repo.upsert_rule(rule)[0]


class TestPatternValue:
    @pytest.mark.parametrize(
        "pattern",
        [r"[A-Z]{5}[0-9]{4}[A-Z]", r"LN[0-9]{6}", r"^\d{6}$", r"[a-z]+", r"[A-Za-z]{2,40}", r"\w{3}-\d{2}"],
    )
    def test_generated_values_match(self, pattern):
        value = pattern_value(pattern)
        assert value is not None and re.fullmatch(pattern, value)

    def test_unsupported_patterns_give_none(self):
        assert pattern_value(r"(yes|no)") is None
        assert pattern_value(r"[^0-9]+") is None
        assert pattern_value(None) is None

    def test_length_hint_picks_the_bounded_length(self):
        assert len(pattern_value(r"[A-Z]{2,40}", 40)) == 40


class TestValidFor:
    def test_select_skips_placeholder_options(self):
        assert valid_for({"type": "select", "options": ["-- Select --", "Pune", "Mumbai"]}) == "Pune"
        assert valid_for({"type": "select", "options": ["Pune", "Mumbai"], "default_value": "Mumbai"}) == "Mumbai"

    def test_numeric_range_midpoint_and_boundary(self):
        assert valid_for({"type": "number", "min": 10000, "max": 5000000}) == "2505000"
        assert valid_for({"type": "text", "min": 18, "max": 75}, boundary=True) == "75"

    def test_text_respects_length_limits(self):
        assert len(valid_for({"name": "full_name", "label": "Full name", "max_length": 5})) == 5
        assert len(valid_for({"name": "nickname", "min_length": 20})) == 20
        assert len(valid_for({"name": "full_name", "label": "Full name", "max_length": 60}, boundary=True)) == 60

    def test_email_is_unique_per_token(self):
        a, b = valid_for({"type": "email"}, "aaa111"), valid_for({"type": "email"}, "bbb222")
        assert a != b and a.endswith("@example.test")

    def test_typed_values(self):
        assert valid_for({"type": "date"}) == "2025-06-10"
        assert valid_for({"type": "tel"}) == "9876543210"
        assert valid_for({"type": "password", "min_length": 20}).startswith(GENERATED_PASSWORD)
        assert valid_for({"type": "checkbox", "required": True}) == "true"
        assert valid_for({"type": "checkbox"}) == ""
        assert re.fullmatch("[A-Z]{5}[0-9]{4}[A-Z]", valid_for({"name": "pan", "pattern": "[A-Z]{5}[0-9]{4}[A-Z]"}))

    def test_browser_truncation(self):
        f = FieldObservation(name="n", max_length=3)
        assert truncated_by_browser(f, "abcd") and not truncated_by_browser(f, "abc")
        assert not truncated_by_browser(FieldObservation(name="n"), "a" * 500)


class TestBuildFormValues:
    def test_full_form_honours_discovered_rules(self, services):
        app, screen = setup(services)
        v = values_of(build_form_values(services.repo.list_rules(app), screen, token="abc123"))
        assert re.fullmatch("[A-Z]{5}[0-9]{4}[A-Z]", v["pan"])  # pattern guessed from the hint "Format: ABCDE1234F"
        assert 10000 <= int(v["loan_amount"]) <= 5000000  # range read from the hint
        assert len(v["full_name"]) <= 60
        assert v["password"] == GENERATED_PASSWORD  # not a login form: no secret is spent on it
        assert v["confirm_password"] == v["password"]  # cross-field "equals" from the label
        assert v["start_date"] < v["end_date"]
        assert v["terms"] == "true"  # marked mandatory
        assert "employment" not in v  # the radio group's own default stands

    def test_minimal_fills_only_mandatory_fields(self, services):
        app, screen = setup(services)
        v = values_of(build_form_values(services.repo.list_rules(app), screen, mode="minimal"))
        assert {"full_name", "email", "loan_amount", "pan", "password", "terms"} <= set(v)
        assert not {"start_date", "end_date"} & set(v)

    def test_choice_fills_the_fields_it_reveals(self, services):
        obs = application_observation()
        obs.fields.append(FieldObservation(name="business_name", label="Business name", visible=False))
        app, screen = setup(services, obs)
        add_rule(
            services,
            app,
            screen,
            RuleType.CONDITIONAL_VALIDATION,
            ["employment", "business_name"],
            "'Business name' is mandatory when 'employment' = 'Self-employed'.",
            when={"employment": "Self-employed"},
            then={"visible": True, "required": True},
        )
        rules = services.repo.list_rules(app)
        pairs = build_form_values(rules, screen, choice={"employment": "Self-employed"})
        names = [f.name for f, _ in pairs]
        assert values_of(pairs)["employment"] == "Self-employed"
        assert names.index("business_name") == names.index("employment") + 1  # filled right after its controller
        assert "business_name" not in values_of(build_form_values(rules, screen))  # hidden without the choice

    def test_login_form_uses_the_secret(self, services):
        obs = ScreenObservation(
            url=f"{BASE}/login",
            title="Login",
            fields=[
                FieldObservation(name="username", label="Username", required=True),
                FieldObservation(name="password", label="Password", type="password", required=True),
            ],
            controls=[ControlObservation(label="Sign in", kind="button")],
            source_tool="browser",
        )
        app, screen = setup(services, obs)
        v = values_of(build_form_values(services.repo.list_rules(app), screen))
        assert v["password"] == SECRET_PASSWORD


class TestSubmissionOracle:
    judge = staticmethod(BrowserAdapter._judge_submission)

    def test_navigation_without_errors(self):
        out = self.judge({"url": f"{BASE}/done?ref=1", "fields": [], "alerts": [], "headings": []}, f"{BASE}/apply")
        assert out["left_form"] and not out["field_errors"] and not out["page_errors"]

    def test_query_change_is_not_leaving(self):
        out = self.judge({"url": f"{BASE}/apply?x=1"}, f"{BASE}/apply#top")
        assert not out["left_form"]

    def test_field_and_page_errors(self):
        state = {
            "url": f"{BASE}/apply",
            "fields": [
                {"name": "phone", "label": "Phone", "errors": ["Phone number is required"]},
                {"name": "email", "label": "Email", "invalid": True, "validation_message": "Enter an email"},
                {"name": "ok", "label": "Ok"},
            ],
            "alerts": ["Please correct the errors below", "Saved draft"],
        }
        out = self.judge(state, f"{BASE}/apply")
        assert [e["field"] for e in out["field_errors"]] == ["phone", "email"]
        assert out["page_errors"] == ["Please correct the errors below"]
        assert out["success_text"] == ["Saved draft"]

    def test_success_text_on_the_same_page(self):
        state = {"url": f"{BASE}/apply", "headings": ["Thank you!"], "text": "Thank you! We will call you."}
        assert self.judge(state, f"{BASE}/apply")["success_text"] == ["Thank you!"]
        # ordinary page copy does not count as success
        plain = {"url": f"{BASE}/apply", "text": "Applications are saved for 30 days."}
        assert self.judge(plain, f"{BASE}/apply")["success_text"] == []


class TestSubmissionEngine:
    def test_cases_per_variant(self, services):
        app, screen = setup(services)
        out = services.submissions.generate_valid_submission_tests(app, screen.id)
        assert out["execution_state"] == "planned" and out["requires_approval"]  # "Submit application" is guarded
        variants = [s["variant"] for s in out["scenarios"]]
        assert variants[:2] == ["full", "minimal"] and "boundary" in variants
        full = services.repo.get_test_case(services.repo.get_plan(out["plan_id"]).test_case_ids[0])
        assert TAG in full.tags and full.origin == "valid_submission"
        assert full.steps[-2].action is StepAction.CLICK and full.steps[-2].target == "Submit application"
        last = full.steps[-1]
        assert last.assertion.kind is AssertionKind.FORM_ACCEPTED and last.assertion.value == screen.url

    def test_minimal_is_dropped_when_it_equals_full(self, services):
        obs = application_observation(
            fields=[FieldObservation(name="full_name", label="Full name", required=True)],
        )
        app, screen = setup(services, obs)
        out = services.submissions.generate_valid_submission_tests(app, screen.id, variants=["full", "minimal"])
        assert [s["variant"] for s in out["scenarios"]] == ["full"]

    def test_no_submit_button_and_bad_variant(self, services):
        app, screen = setup(
            services, application_observation(controls=[ControlObservation(label="Apply", kind="link")])
        )
        out = services.submissions.generate_valid_submission_tests(app, screen.id)
        assert out["execution_state"] == "analyzed" and out["scenarios"] == []
        with pytest.raises(SafetyError):
            services.submissions.generate_valid_submission_tests(app, screen.id, variants=["everything"])


def finished(tc, status, observed, level=VerificationLevel.INDEPENDENTLY_VERIFIED):
    return [
        StepResult(
            run_id="run_t",
            test_case_id=tc.id,
            step_id=tc.steps[-1].id,
            status=status,
            verification=level,
            provenance={"engine": "playwright"},
            assertion_result={"kind": "form_accepted", "passed": status is StepStatus.PASSED, "observed": observed},
        )
    ]


class TestLearning:
    def cases(self, services):
        app, screen = setup(services)
        out = services.submissions.generate_valid_submission_tests(app, screen.id, variants=["full", "minimal"])
        full, minimal = map(services.repo.get_test_case, services.repo.get_plan(out["plan_id"]).test_case_ids)
        return app, screen, full, minimal

    def test_accepted_submission_verifies_the_transition(self, services):
        _app, _screen, full, _ = self.cases(services)
        observed = {"verdict": "accepted", "url": f"{BASE}/success", "left_form": True, "success_text": []}
        (update,) = services.submissions.learn(full, finished(full, StepStatus.PASSED, observed), "run_t")
        rule = services.repo.get_rule(update["rule_id"])
        assert rule.rule_type is RuleType.WORKFLOW_TRANSITION and rule.status is RuleStatus.VERIFIED
        assert rule.condition["to_url"] == f"{BASE}/success" and "/success" in rule.statement

    def test_rejection_of_an_unfilled_field_teaches_a_mandatory_rule(self, services):
        _app, screen, _, minimal = self.cases(services)
        assert "start_date" not in minimal.context["filled"]
        observed = {
            "verdict": "rejected",
            "url": screen.url,
            "field_errors": [
                {"field": "start_date", "messages": ["Start date is required", "aria-invalid=true"]},
                {"field": "email", "messages": ["An account with this email already exists"]},
            ],
            "page_errors": [],
        }
        updates = services.submissions.learn(minimal, finished(minimal, StepStatus.FAILED, observed), "run_t")
        assert len(updates) == 2  # the aria-invalid echo is not a second rule
        mandatory = services.repo.get_rule(updates[0]["rule_id"])
        assert mandatory.rule_type is RuleType.MANDATORY and mandatory.status is RuleStatus.OBSERVED
        assert mandatory.fields == ["start_date"]
        assert mandatory.evidence[-1].kind is EvidenceKind.EXECUTION
        unique = services.repo.get_rule(updates[1]["rule_id"])
        assert unique.rule_type is RuleType.CUSTOM and unique.condition.get("constraint") == "unique"

    def test_mandatory_learned_rule_merges_with_the_marker_rule(self, services):
        app, _screen, _, minimal = self.cases(services)
        before = [r for r in services.repo.list_rules(app) if r.rule_type is RuleType.MANDATORY and r.fields == ["pan"]]
        observed = {"verdict": "rejected", "field_errors": [{"field": "pan", "messages": ["PAN is required"]}]}
        (update,) = services.submissions.learn(minimal, finished(minimal, StepStatus.FAILED, observed), "run_t")
        after = [r for r in services.repo.list_rules(app) if r.rule_type is RuleType.MANDATORY and r.fields == ["pan"]]
        assert len(before) == len(after) == 1 and update["rule_id"] == before[0].id

    def test_host_reported_and_unrelated_cases_teach_nothing(self, services):
        _app, _screen, full, _ = self.cases(services)
        observed = {"verdict": "accepted", "url": f"{BASE}/success", "left_form": True}
        res = finished(full, StepStatus.PASSED, observed, level=VerificationLevel.HOST_REPORTED)
        (update,) = services.submissions.learn(full, res, "run_t")
        assert "nothing learned" in update["verdict"]
        other = full.model_copy(update={"tags": ["negative"]})
        assert services.submissions.learn(other, res, "run_t") == []
