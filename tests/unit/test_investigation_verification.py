"""Verification (stage 7): approval gates, three-way comparison, honest verdicts, never retried."""

from __future__ import annotations

import pytest

from coded_autonomous_qa.config import PermissionMode
from coded_autonomous_qa.investigation.models import InvestigationState as S
from coded_autonomous_qa.investigation.models import RecordKind
from coded_autonomous_qa.investigation.verification import compare
from coded_autonomous_qa.knowledge.models import StepStatus
from coded_autonomous_qa.safety.guards import SafetyError
from tests.unit.investigation_support import ERROR, failed_defect, host_report, risky_steps_for_tests, safe_steps

PASS, FAIL = StepStatus.PASSED, StepStatus.FAILED


def outcomes(n: int, error: str | None = ERROR) -> list[tuple[StepStatus, str | None]]:
    """The first n-1 steps pass; the last one fails with `error` (or passes when error is None)."""
    return [*[(PASS, None)] * (n - 1), (FAIL, error) if error else (PASS, None)]


def decide(svc, approval_id, ok=True):
    svc.execution.decide_approval(approval_id, ok, "tester")


def reproduce(svc, inv, error: str | None = ERROR) -> None:
    """Plan and run the reproduction as the host would, then diagnose."""
    eng = svc.investigator
    plan = eng.plan_reproduction(inv.id)["record"].payload
    if plan["requires_approval"]:
        decide(svc, plan["approval_id"])
    eng.run_reproduction(inv.id, plan["approval_id"])
    host_report(svc, plan["plan_id"], outcomes(len(plan["actions"]), error))
    eng.run_reproduction(inv.id, plan["approval_id"])


def proposed(svc, steps=None, repro_error: str | None = ERROR, do_reproduce: bool = True):
    """An investigation at AWAITING_TEST_APPROVAL with an approved proposal."""
    defect = failed_defect(svc, steps or safe_steps())
    inv, _ = svc.investigator.start(defect["id"])
    svc.investigator.analyse(inv.id)
    if do_reproduce:
        reproduce(svc, inv, repro_error)
    svc.investigator.analyse_root_cause(inv.id)
    out = svc.investigator.generate_regression_test(inv.id)
    assert out["approval"].status.value == "pending"
    decide(svc, out["approval"].id)
    return inv, out["approval"].id


def start_verification(svc, inv, approval_id, **kw):
    return svc.investigator.verify_regression_test(inv.id, approval_id, **kw)


def verification_plan(svc, inv):
    recs = svc.repo.list_investigation_records(inv.id, RecordKind.VERIFICATION)
    return [r for r in recs if r.payload.get("stage") == "planned"][-1].payload["plan"]


def run_host_verification(svc, inv, approval_id, error: str | None, run_approval_id=None):
    first = start_verification(svc, inv, approval_id, run_approval_id=run_approval_id)
    assert first.get("awaiting_host"), first
    plan = verification_plan(svc, inv)
    host_report(svc, plan["plan_id"], outcomes(len(plan["actions"]), error))
    return start_verification(svc, inv, approval_id, run_approval_id=run_approval_id)


# ----------------------------------------------------------------------------- gates
class TestGates:
    def test_needs_the_approved_proposal(self, services):
        defect = failed_defect(services, safe_steps())
        inv, _ = services.investigator.start(defect["id"])
        with pytest.raises(SafetyError) as exc:
            services.investigator.verify_regression_test(inv.id, "apr_x")
        assert exc.value.code == "proposal_required"  # nothing proposed yet

    def test_missing_pending_rejected_and_stale_approvals_are_refused(self, services):
        inv, _approval = proposed(services)
        runs_before = len(services.repo.list_runs(limit=200))
        with pytest.raises(SafetyError) as exc:
            services.investigator.verify_regression_test(inv.id)
        assert exc.value.code == "approval_required"
        with pytest.raises(SafetyError) as exc:
            services.investigator.verify_regression_test(inv.id, "apr_missing")
        assert exc.value.code == "not_found"
        # an approval that is not the proposal's (a plan approval bound to other content)
        other = services.execution.request_approval("plan", "plan_x", "hash", "other")
        with pytest.raises(SafetyError) as exc:
            services.investigator.verify_regression_test(inv.id, other.id)
        assert exc.value.code == "approval_mismatch"
        decide(services, other.id, True)
        with pytest.raises(SafetyError) as exc:
            services.investigator.verify_regression_test(inv.id, other.id)
        assert exc.value.code == "approval_mismatch"
        assert len(services.repo.list_runs(limit=200)) == runs_before  # nothing ran

    def test_pending_and_rejected_proposal_approvals_block(self, services):
        defect = failed_defect(services, safe_steps())
        inv, _ = services.investigator.start(defect["id"])
        services.investigator.analyse(inv.id)
        services.investigator.analyse_root_cause(inv.id)
        out = services.investigator.generate_regression_test(inv.id)
        with pytest.raises(SafetyError) as exc:
            services.investigator.verify_regression_test(inv.id, out["approval"].id)
        assert exc.value.code == "approval_not_granted"
        decide(services, out["approval"].id, False)
        with pytest.raises(SafetyError) as exc:
            services.investigator.verify_regression_test(inv.id, out["approval"].id)
        assert exc.value.code == "approval_not_granted"

    def test_a_revised_proposal_voids_the_old_approval(self, services):
        inv, old = proposed(services)
        services.investigator.generate_regression_test(inv.id, {"code": "def test_x(tmp_path):\n    pass\n"})
        with pytest.raises(SafetyError) as exc:
            services.investigator.verify_regression_test(inv.id, old)
        assert exc.value.code == "approval_mismatch"

    def test_discovery_mode_blocks_then_resumes_once_cleared_without_a_retry_loop(self, services):
        inv, approval = proposed(services)
        services.settings.permission_mode = PermissionMode.DISCOVERY
        with pytest.raises(SafetyError) as exc:
            start_verification(services, inv, approval)
        assert exc.value.code == "discovery_only"
        assert services.investigator.get(inv.id).state is S.BLOCKED
        services.settings.permission_mode = PermissionMode.EXECUTION
        out = start_verification(services, inv, approval)  # explicit second call resumes, runs once
        assert out["awaiting_host"] and services.investigator.get(inv.id).state is S.VERIFYING

    def test_state_changing_replay_needs_its_own_run_approval(self, services):
        inv, approval = proposed(services, risky_steps_for_tests())
        before = len(services.repo.list_runs(limit=200))
        first = start_verification(services, inv, approval)
        assert first["awaiting_approval"] and first["approval_id"]
        assert len(services.repo.list_runs(limit=200)) == before
        again = start_verification(services, inv, approval, run_approval_id=first["approval_id"])
        assert again["awaiting_approval"]  # still pending: nothing ran
        decide(services, first["approval_id"])
        done = start_verification(services, inv, approval, run_approval_id=first["approval_id"])
        assert done["awaiting_host"] and len(services.repo.list_runs(limit=200)) == before + 1


# ----------------------------------------------------------------------------- verdicts (host-mediated engine)
class TestVerdicts:
    def test_same_failure_after_the_change_is_still_reproducible_and_can_be_retried_explicitly(self, services):
        inv, approval = proposed(services)
        out = run_host_verification(services, inv, approval, ERROR)
        p = out["record"].payload
        assert p["verdict"] == "still_reproducible" and out["investigation"].state is S.AWAITING_TEST_APPROVAL
        assert [e["role"] for e in p["executions"]] == ["original", "reproduction", "verification"]
        assert len({e["run_id"] for e in p["executions"]}) == 3
        again = start_verification(services, inv, approval)  # idempotent: the finished result, no new run
        assert again["record"].id == out["record"].id and not again["created"]
        runs = len(services.repo.list_runs(limit=200))
        second = start_verification(services, inv, approval, new_attempt=True)  # explicit new attempt only
        assert second["awaiting_host"] and len(services.repo.list_runs(limit=200)) == runs + 1

    def test_a_host_reported_pass_is_not_taken_as_a_fix(self, services):
        inv, approval = proposed(services)
        p = run_host_verification(services, inv, approval, None)["record"].payload
        assert p["verdict"] == "inconclusive" and p["baseline_reproduced"] is True
        assert "host" in p["reason"]
        assert services.investigator.get(inv.id).state is S.AWAITING_TEST_APPROVAL

    def test_a_pass_without_a_reproduced_baseline_proves_nothing(self, services):
        inv, approval = proposed(services, do_reproduce=False)
        p = run_host_verification(services, inv, approval, None)["record"].payload
        assert p["verdict"] == "inconclusive" and p["baseline_reproduced"] is False
        assert "never shown to fail" in p["reason"]
        assert p["executions"][1]["outcome"] == "not_performed"

    def test_a_different_failure_is_inconclusive_not_a_fix(self, services):
        inv, approval = proposed(services)
        p = run_host_verification(services, inv, approval, "Timeout waiting for ledger")["record"].payload
        assert p["verdict"] == "inconclusive" and any("different failure" in n for n in p["notes"])

    def test_a_failure_before_the_original_step_is_setup_not_a_verdict_on_the_fix(self, services):
        inv, approval = proposed(services)
        assert start_verification(services, inv, approval)["awaiting_host"]
        plan = verification_plan(services, inv)
        bad = [(FAIL, "Page crashed on load")] + [(StepStatus.SKIPPED, None)] * (len(plan["actions"]) - 1)
        host_report(services, plan["plan_id"], bad)
        p = start_verification(services, inv, approval)["record"].payload
        assert p["verdict"] == "inconclusive" and p["evaluation"]["outcome"] == "setup_failed"

    def test_a_run_waiting_for_the_host_is_resumed_not_restarted(self, services):
        inv, approval = proposed(services)
        assert start_verification(services, inv, approval)["awaiting_host"]
        runs = len(services.repo.list_runs(limit=200))
        assert start_verification(services, inv, approval)["awaiting_host"]  # still waiting: same run
        assert len(services.repo.list_runs(limit=200)) == runs

    def test_the_original_and_reproduction_evidence_stay_untouched(self, services):
        inv, approval = proposed(services)
        before = {a.id: a.sha256 for a in services.repo.list_artifacts(run_id=inv.run_id)}
        run_host_verification(services, inv, approval, ERROR)
        assert {a.id: a.sha256 for a in services.repo.list_artifacts(run_id=inv.run_id)} == before
        defect = services.repo.get_defect(inv.defect_id)
        assert len(defect.occurrences) == 1 and defect.run_ids == [inv.run_id]


# ----------------------------------------------------------------------------- the pure comparison
def analysis():
    return {
        "target": {"run_id": "run_o"},
        "failing_step_id": "stp_1",
        "failing_error": "Expected dashboard",
        "inventory": [{"kind": "har", "verification": "ok"}],
    }


REPRODUCED = {"outcome": "reproduced", "run_id": "run_r", "evidence": {"kinds": ["har", "video"]}}
PASSED = {"outcome": "not_reproduced", "run_id": "run_v", "verification_levels": ["independently_verified"]}


class TestCompare:
    def test_only_a_server_established_pass_after_a_reproduced_baseline_counts_as_fixed(self):
        out = compare(analysis(), REPRODUCED, PASSED, ["har"])
        assert out["verdict"] == "not_reproducible_after_change" and out["baseline_reproduced"]
        assert "not that the cause is understood" in out["reason"]
        assert any("missing from the verification" in n for n in out["notes"])  # video was not captured again

    @pytest.mark.parametrize(
        ("repro", "levels", "why"),
        [
            (None, ["independently_verified"], "never shown to fail"),
            ({**REPRODUCED, "outcome": "not_reproduced"}, ["independently_verified"], "never shown to fail"),
            ({**REPRODUCED, "outcome": "inconclusive"}, ["independently_verified"], "never shown to fail"),
            (REPRODUCED, ["host_reported"], "reported by the host"),
            (REPRODUCED, [], "reported by the host"),
            (REPRODUCED, ["independently_verified", "host_reported"], "reported by the host"),
        ],
    )
    def test_every_other_pass_is_inconclusive(self, repro, levels, why):
        out = compare(analysis(), repro, {**PASSED, "verification_levels": levels}, ["har"])
        assert out["verdict"] == "inconclusive" and why in out["reason"]

    def test_failures_and_blocks(self):
        failed = compare(analysis(), REPRODUCED, {"outcome": "reproduced", "run_id": "run_v"}, [])
        assert failed["verdict"] == "still_reproducible"
        blocked = compare(analysis(), REPRODUCED, {"outcome": "blocked", "run_id": "run_v", "reason": "denied"}, [])
        assert blocked["verdict"] == "blocked" and blocked["reason"] == "denied"
        other = compare(analysis(), REPRODUCED, {"outcome": "setup_failed", "run_id": "run_v", "reason": "x"}, [])
        assert other["verdict"] == "inconclusive"
