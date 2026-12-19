"""Reproduction planning, safety gates, approvals, outcomes and resumption (stage 4, host-mediated engine)."""

from __future__ import annotations

import pytest

from coded_autonomous_qa.config import PermissionMode
from coded_autonomous_qa.investigation.models import InvestigationState as S
from coded_autonomous_qa.investigation.models import RecordKind
from coded_autonomous_qa.investigation.orchestrator import InvestigationEngine
from coded_autonomous_qa.investigation.reproduction import classify_step, same_failure
from coded_autonomous_qa.knowledge.models import StepAction as A
from coded_autonomous_qa.knowledge.models import StepStatus as St
from coded_autonomous_qa.safety.guards import SafetyError
from coded_autonomous_qa.server import Services
from tests.unit.investigation_support import (
    ERROR,
    failed_defect,
    host_report,
    plan_of,
    reproduction_run,
    safe_steps,
    step,
)

P, F = St.PASSED, St.FAILED


def codes(fn, *a, **kw) -> str:
    with pytest.raises(SafetyError) as exc:
        fn(*a, **kw)
    return exc.value.code


def investigation(svc: Services, steps=None, error=ERROR):
    defect = failed_defect(svc, steps or safe_steps(), error)
    inv, _ = svc.investigator.start(defect["id"])
    svc.investigator.analyse(inv.id)
    return inv.id, defect


def risky_steps():
    return [*safe_steps()[:2], step(A.CLICK, "Submit")]


@pytest.mark.parametrize(
    ("s", "expected"),
    [
        (step(A.NAVIGATE, value="/login"), "read_only"),
        (step(A.FILL, "Username", "someone"), "read_only"),
        (step(A.ASSERT, expected="dashboard is shown"), "read_only"),
        (step(A.CLICK, "Sign in"), "read_only"),
        (step(A.CLICK, "Search"), "read_only"),
        (step(A.PRESS, value="Tab"), "read_only"),
        (step(A.CLICK, "Pay now"), "state_changing"),  # configured destructive keyword
        (step(A.CLICK, "Submit"), "state_changing"),
        (step(A.CLICK, "Approve request"), "state_changing"),
        (step(A.CLICK, "Continue"), "unknown"),  # cannot be shown to be read-only
        (step(A.PRESS, value="Enter"), "unknown"),
        (step(A.AI_ACTION, "do the next thing"), "unknown"),
        (step(A.FILL, "Note", "delete everything"), "state_changing"),
    ],
)
def test_step_classification_never_assumes_read_only(services, s, expected):
    assert classify_step(s, services.settings)[0] == expected


def test_failure_signature_comparison_ignores_numbers_and_case():
    assert same_failure("Timeout after 5000 ms", "timeout after 7000 MS")
    assert same_failure("Expected X", "Error: Expected X on page")
    assert not same_failure("Expected X", "Something else")
    assert not same_failure(None, "Expected X")


class TestPlanning:
    def test_read_only_plan_has_the_required_content_and_needs_no_approval(self, services):
        inv_id, _ = investigation(services)
        out = services.investigator.plan_reproduction(inv_id)
        plan = plan_of(services, inv_id)
        assert out["created"] and not plan.requires_approval and plan.approval_id is None
        assert (
            plan.test_data_requirements["secret_names"] == ["PW"] and plan.test_data_requirements["literal_inputs"] == 1
        )
        assert [a["action"] for a in plan.actions] == ["fill", "fill", "click"] and plan.failing_index == 2
        assert ERROR in plan.failure_indicators[1] and "step 3 fails" in plan.failure_indicators[0]
        assert plan.expected_result and plan.evidence_to_collect and plan.environment == "qa"
        assert any("test environment" in r for r in plan.environment_requirements)
        assert services.investigator.get(inv_id).state is S.ANALYSING

    def test_plan_never_shows_literal_typed_values(self, services):
        inv_id, _ = investigation(services)
        services.investigator.plan_reproduction(inv_id)
        blob = str(plan_of(services, inv_id).model_dump())
        assert "qa@bank.test" not in blob and "<literal, 12 chars>" in blob

    def test_plan_is_a_new_case_and_plan_with_its_own_identity(self, services):
        inv_id, _ = investigation(services)
        inv = services.investigator.get(inv_id)
        services.investigator.plan_reproduction(inv_id)
        plan = plan_of(services, inv_id)
        assert plan.test_case_id != inv.test_case_id and plan.plan_id
        case = services.repo.get_test_case(plan.test_case_id)
        assert case.title.startswith("Reproduce:") and case.tags == ["investigation", inv_id]
        original = services.repo.get_test_case(inv.test_case_id)
        assert {s.id for s in case.steps}.isdisjoint({s.id for s in original.steps})

    def test_planning_is_idempotent_and_new_attempt_makes_a_new_plan(self, services):
        inv_id, _ = investigation(services)
        first = services.investigator.plan_reproduction(inv_id)
        again = services.investigator.plan_reproduction(inv_id)
        assert not again["created"] and again["record"].id == first["record"].id
        second = services.investigator.plan_reproduction(inv_id, new_attempt=True)
        assert second["created"] and plan_of(services, inv_id).plan_id != first["record"].payload["plan_id"]
        assert len(services.repo.list_investigation_records(inv_id, RecordKind.REPRODUCTION_PLAN)) == 2

    def test_state_changing_plan_requests_approval_bound_to_the_plan(self, services):
        inv_id, _ = investigation(services, risky_steps())
        services.investigator.plan_reproduction(inv_id)
        plan = plan_of(services, inv_id)
        assert plan.requires_approval and "Submit" in plan.approval_reason
        assert [a.classification for a in plan.assessments] == ["read_only", "read_only", "state_changing"]
        approval = services.repo.get_approval(plan.approval_id)
        assert (approval.subject_type, approval.subject_id, approval.content_hash) == (
            "plan",
            plan.plan_id,
            plan.content_hash,
        )
        assert services.investigator.get(inv_id).state is S.AWAITING_APPROVAL
        assert services.repo.get_test_case(plan.test_case_id).steps[-1].destructive  # visible in `coded-qa approve`

    def test_unclassifiable_step_is_treated_as_state_changing(self, services):
        steps = [*safe_steps()[:2], step(A.CLICK, "Continue")]
        inv_id, _ = investigation(services, steps)
        services.investigator.plan_reproduction(inv_id)
        plan = plan_of(services, inv_id)
        assert plan.requires_approval and plan.assessments[-1].classification == "unknown"


class TestGates:
    def test_discovery_mode_plans_but_never_runs(self, services):
        inv_id, _ = investigation(services)
        services.investigator.plan_reproduction(inv_id)
        services.settings.permission_mode = PermissionMode.DISCOVERY
        assert codes(services.investigator.run_reproduction, inv_id) == "discovery_only"
        inv = services.investigator.get(inv_id)
        assert inv.state is S.BLOCKED and inv.error_code == "discovery_only"
        assert reproduction_run(services, plan_of(services, inv_id).plan_id) is None  # nothing was created
        last = services.investigator.last_record(inv_id, RecordKind.REPRODUCTION)
        assert last.payload["outcome"] == "blocked" and last.payload["run_id"] is None

    def test_a_blocked_reproduction_resumes_once_the_gate_is_cleared(self, services):
        inv_id, _ = investigation(services)
        services.investigator.plan_reproduction(inv_id)
        services.settings.permission_mode = PermissionMode.DISCOVERY
        codes(services.investigator.run_reproduction, inv_id)
        services.settings.permission_mode = PermissionMode.EXECUTION
        out = services.investigator.run_reproduction(inv_id)
        assert out["awaiting_host"] and out["investigation"].state is S.REPRODUCING

    def test_state_changing_run_without_approval_executes_nothing(self, services):
        inv_id, _ = investigation(services, risky_steps())
        services.investigator.plan_reproduction(inv_id)
        out = services.investigator.run_reproduction(inv_id)
        assert out["awaiting_approval"] and out["approval_id"] == plan_of(services, inv_id).approval_id
        assert reproduction_run(services, plan_of(services, inv_id).plan_id) is None
        assert services.investigator.get(inv_id).state is S.AWAITING_APPROVAL

    def test_pending_approval_does_not_unlock_execution(self, services):
        inv_id, _ = investigation(services, risky_steps())
        services.investigator.plan_reproduction(inv_id)
        pending = plan_of(services, inv_id).approval_id
        out = services.investigator.run_reproduction(inv_id, pending)
        assert out["awaiting_approval"] and reproduction_run(services, plan_of(services, inv_id).plan_id) is None

    def test_rejected_approval_blocks_with_a_recorded_outcome(self, services):
        inv_id, _ = investigation(services, risky_steps())
        services.investigator.plan_reproduction(inv_id)
        approval = plan_of(services, inv_id).approval_id
        services.execution.decide_approval(approval, False, "tester")
        assert codes(services.investigator.run_reproduction, inv_id, approval) == "approval_not_granted"
        assert services.investigator.get(inv_id).state is S.BLOCKED
        assert reproduction_run(services, plan_of(services, inv_id).plan_id) is None

    def test_approval_for_another_plan_is_refused(self, services):
        inv_id, _ = investigation(services, risky_steps())
        services.investigator.plan_reproduction(inv_id)
        other_inv, _ = investigation(services, risky_steps())
        services.investigator.plan_reproduction(other_inv)
        foreign = plan_of(services, other_inv).approval_id
        services.execution.decide_approval(foreign, True, "tester")
        assert codes(services.investigator.run_reproduction, inv_id, foreign) == "approval_mismatch"

    def test_approved_state_changing_run_is_executed_through_the_existing_engine(self, services):
        inv_id, _ = investigation(services, risky_steps())
        services.investigator.plan_reproduction(inv_id)
        approval = plan_of(services, inv_id).approval_id
        services.execution.decide_approval(approval, True, "tester")
        out = services.investigator.run_reproduction(inv_id, approval)
        run = reproduction_run(services, plan_of(services, inv_id).plan_id)
        assert out["awaiting_host"] and run and run.approval_id == approval
        assert services.investigator.get(inv_id).state is S.REPRODUCING

    def test_unknown_approval_id_is_not_found(self, services):
        inv_id, _ = investigation(services, risky_steps())
        services.investigator.plan_reproduction(inv_id)
        assert codes(services.investigator.run_reproduction, inv_id, "apr_nope") == "not_found"

    def test_run_requires_a_plan(self, services):
        inv_id, _ = investigation(services)
        assert codes(services.investigator.run_reproduction, inv_id) == "no_reproduction_plan"

    def test_production_environment_is_refused(self, services):
        inv_id, _ = investigation(services)
        services.investigator.plan_reproduction(inv_id)
        services.settings.environment = "production"
        assert codes(services.investigator.run_reproduction, inv_id) == "non_test_environment"
        assert reproduction_run(services, plan_of(services, inv_id).plan_id) is None


class TestOutcomes:
    def go(self, svc, outcomes, error=ERROR):
        inv_id, _ = investigation(svc, error=error)
        svc.investigator.plan_reproduction(inv_id)
        out = svc.investigator.run_reproduction(inv_id)
        assert out["awaiting_host"]
        host_report(svc, plan_of(svc, inv_id).plan_id, outcomes)
        done = svc.investigator.run_reproduction(inv_id)
        return inv_id, done["record"].payload, done["investigation"]

    def test_reproduced_when_the_same_step_fails_with_the_same_message(self, services):
        _, payload, inv = self.go(services, [(P, None), (P, None), (F, ERROR)])
        assert payload["outcome"] == "reproduced" and payload["same_failure"] is True
        assert payload["verification_levels"] == ["host_reported"]  # never claimed as independently verified
        assert inv.state is S.DIAGNOSING and inv.summary["reproduction"]["outcome"] == "reproduced"
        assert payload["run_id"] and payload["original"]["failing_step_id"]

    def test_not_reproduced_when_everything_passes(self, services):
        _, payload, _ = self.go(services, [(P, None)] * 3)
        assert payload["outcome"] == "not_reproduced"

    def test_setup_failed_when_an_earlier_step_fails(self, services):
        _, payload, inv = self.go(services, [(F, "login page did not load"), (St.SKIPPED, None), (St.SKIPPED, None)])
        assert payload["outcome"] == "setup_failed" and payload["failed_at_index"] == 0
        assert inv.state is S.DIAGNOSING  # the result is kept, not turned into a success or a crash

    def test_inconclusive_when_it_fails_differently(self, services):
        _, payload, _ = self.go(services, [(P, None), (P, None), (F, "Timeout waiting for selector")])
        assert payload["outcome"] == "inconclusive" and payload["same_failure"] is False

    def test_blocked_step_marks_the_investigation_blocked(self, services):
        _, payload, inv = self.go(
            services, [(P, None), (P, None), (St.BLOCKED, "navigation blocked: host not allowed")]
        )
        assert payload["outcome"] == "blocked" and inv.state is S.BLOCKED


class TestIdempotencyAndResume:
    def test_no_automatic_retry_and_one_run_per_plan(self, services):
        inv_id, _ = investigation(services)
        services.investigator.plan_reproduction(inv_id)
        services.investigator.run_reproduction(inv_id)
        plan = plan_of(services, inv_id)
        host_report(services, plan.plan_id, [(P, None), (P, None), (F, ERROR)])
        first = services.investigator.run_reproduction(inv_id)
        again = services.investigator.run_reproduction(inv_id)
        assert again["record"].id == first["record"].id
        assert len([r for r in services.repo.list_runs(limit=200) if r.plan_id == plan.plan_id]) == 1

    def test_interrupted_reproduction_resumes_from_persisted_state(self, services):
        inv_id, _ = investigation(services)
        services.investigator.plan_reproduction(inv_id)
        services.investigator.run_reproduction(inv_id)  # run created, host has not reported yet
        plan = plan_of(services, inv_id)
        host_report(services, plan.plan_id, [(P, None), (P, None), (F, ERROR)])
        restarted = InvestigationEngine(services.ctx, services.execution)  # a fresh process: no in-memory state
        out = restarted.run_reproduction(inv_id)
        assert out["record"].payload["outcome"] == "reproduced" and out["investigation"].state is S.DIAGNOSING

    def test_a_second_attempt_is_explicit_and_gets_its_own_run(self, services):
        inv_id, _ = investigation(services)
        services.investigator.plan_reproduction(inv_id)
        services.investigator.run_reproduction(inv_id)
        first = plan_of(services, inv_id)
        host_report(services, first.plan_id, [(P, None), (P, None), (F, ERROR)])
        services.investigator.run_reproduction(inv_id)
        services.investigator.plan_reproduction(inv_id, new_attempt=True)
        second = plan_of(services, inv_id)
        services.investigator.run_reproduction(inv_id)
        run1, run2 = reproduction_run(services, first.plan_id), reproduction_run(services, second.plan_id)
        assert run1.id != run2.id and second.plan_id != first.plan_id

    def test_a_running_reproduction_cannot_be_replaced(self, services):
        inv_id, _ = investigation(services)
        services.investigator.plan_reproduction(inv_id)
        services.investigator.run_reproduction(inv_id)
        assert codes(services.investigator.plan_reproduction, inv_id, new_attempt=True) in (
            "reproduction_in_progress",
            "invalid_state",
        )

    def test_original_defect_and_evidence_are_untouched(self, services):
        inv_id, defect = investigation(services)
        before = services.repo.get_defect(defect["id"])
        services.investigator.plan_reproduction(inv_id)
        services.investigator.run_reproduction(inv_id)
        host_report(services, plan_of(services, inv_id).plan_id, [(P, None), (P, None), (F, ERROR)])
        services.investigator.run_reproduction(inv_id)
        after = services.repo.get_defect(defect["id"])
        assert (after.status, after.occurrences, after.run_ids) == (before.status, before.occurrences, before.run_ids)
