"""Business Scenario Intelligence (phase 2): scenarios from a business process, the approval rule for flagged steps,
and dependencies between the cases of a plan."""

from __future__ import annotations

import pytest

from coded_autonomous_qa.business.models import (
    KnowledgeOrigin,
    RiskLevel,
    ScenarioKind,
)
from coded_autonomous_qa.knowledge.models import AssertionKind, StepAction, StepStatus, TestCase, TestStep
from coded_autonomous_qa.safety.guards import SafetyError
from tests.unit.business_support import (
    SCREENS,
    build_app,
    component,
    maker_checker_proposal,
    register_actors,
    single_step_process,
)

HUMAN = KnowledgeOrigin.HUMAN_DECLARED


@pytest.fixture
def loan(services):
    ids = build_app(services)
    register_actors(services, ids["app"])
    pid = services.processes.propose_process(ids["app"], maker_checker_proposal(services, ids), HUMAN, 0.8, "REQ")[
        "process"
    ]["id"]
    return services, ids, pid


def _generate(svc, pid, *kinds, **kw):
    return svc.scenarios.generate(pid, list(kinds) or None, **kw)


def _of(out, kind: ScenarioKind) -> list[dict]:
    return [s for s in out["scenarios"] if s["kind"] == kind.value]


def _cases(svc, scenario) -> list[TestCase]:
    return [svc.repo.get_test_case(c) for c in scenario["test_case_ids"]]


def _actor(svc, app, name):
    return next(a for a in svc.repo.list_actors(app) if a.name == name)


# ----------------------------------------------------------------------------- generation
class TestGeneration:
    def test_every_kind_is_planned_and_nothing_runs(self, loan):
        svc, ids, pid = loan
        out = _generate(svc, pid)
        assert out["execution_state"] == "planned", out["message"]
        assert out["not_generated"] == []
        assert {s["kind"] for s in out["scenarios"]} == {k.value for k in ScenarioKind}
        plan = svc.repo.get_plan(out["plan_id"])
        listed = {c for s in out["scenarios"] for c in s["test_case_ids"]}
        assert listed == set(plan.test_case_ids)
        assert svc.repo.list_runs(ids["app"]) == []
        assert "nothing was executed" in out["message"] and "not an acceptance" in out["message"]
        assert out["cleanup_procedure"].startswith("Ask the UAT administrator")
        assert "never runs cleanup" in out["cleanup_note"]

    def test_every_scenario_carries_the_required_fields(self, loan):
        svc, _ids, pid = loan
        out = _generate(svc, pid)
        for s in out["scenarios"]:
            assert s["objective"] and s["expected_outcomes"] and s["verification_points"], s["title"]
            assert s["required_evidence"] and s["risk"] in {r.value for r in RiskLevel} and s["risk_reasons"]
            assert any("non-production" in p for p in s["preconditions"])
            assert s["test_data_token"] and any(s["test_data_token"] in t for t in s["test_data"])
            assert s["process_id"] == pid and s["process_version"] == 1 and s["process_step_ids"]
            if s["kind"] != ScenarioKind.AUTHORIZATION.value:
                assert s["actor_ids"] and s["roles"]
            for tc in _cases(svc, s):
                ctx = tc.context
                shared = s["kind"] == "cross_module" and ctx["scenario_kind"] == "positive"  # reuses those cases
                assert tc.origin == "business_process" and ctx["process_id"] == pid and ctx["process_step_ids"]
                assert ctx["test_data_token"] == s["test_data_token"]
                assert shared or (ctx["scenario_id"] == s["id"] and tc.kind == ctx["scenario_kind"] == s["kind"])
            if s["state_changing"] or s["expects_refusal"]:
                assert any("outcome checks" in e for e in s["required_evidence"])

    def test_secrets_appear_by_name_only(self, loan):
        svc, _ids, pid = loan
        out = _generate(svc, pid, ScenarioKind.POSITIVE)
        s = out["scenarios"][0]
        assert any("MAKER_USERNAME and MAKER_PASSWORD" in t for t in s["test_data"])
        maker, checker = _cases(svc, s)
        assert [st.value for st in maker.steps[:2]] == ["${secret:MAKER_USERNAME}", "${secret:MAKER_PASSWORD}"]
        assert [st.value for st in checker.steps[:2]] == ["${secret:CHECKER_USERNAME}", "${secret:CHECKER_PASSWORD}"]
        secret_steps = [st for tc in (maker, checker) for st in tc.steps if "${secret:" in (st.value or "")]
        assert all(st.action is StepAction.FILL and st.target in ("Username", "Password") for st in secret_steps)

    def test_steps_use_only_observed_elements_and_no_pom_names(self, loan):
        svc, _ids, pid = loan
        out = _generate(svc, pid)
        labels = {c.label for o in SCREENS.values() for c in o.controls}
        fields = {f.label for o in SCREENS.values() for f in o.fields}
        urls = {o.url for o in SCREENS.values()}
        for s in out["scenarios"]:
            for tc in _cases(svc, s):
                for st in tc.steps:
                    assert st.pom_ref is None
                    if st.action is StepAction.CLICK:
                        assert st.target in labels, st.target
                    elif st.action is StepAction.FILL:
                        assert st.target in fields, st.target
                    elif st.action is StepAction.NAVIGATE:
                        assert st.value in urls
                assert tc.start_url in urls

    def test_kinds_filter_and_limit(self, loan):
        svc, _ids, pid = loan
        out = _generate(svc, pid, ScenarioKind.NEGATIVE, ScenarioKind.BOUNDARY, max_per_kind=2)
        assert {s["kind"] for s in out["scenarios"]} == {"negative", "boundary"}
        assert len(_of(out, ScenarioKind.NEGATIVE)) == 2 and len(_of(out, ScenarioKind.BOUNDARY)) == 2

    def test_unknown_process_is_not_found(self, services):
        with pytest.raises(KeyError):
            services.scenarios.generate("proc_missing")


# ----------------------------------------------------------------------------- kinds
class TestKinds:
    def test_positive_orders_actors_and_chains_dependencies(self, loan):
        svc, ids, pid = loan
        s = _of(_generate(svc, pid, ScenarioKind.POSITIVE), ScenarioKind.POSITIVE)[0]
        maker, checker = _cases(svc, s)
        app = ids["app"]
        assert s["actor_ids"] == [_actor(svc, app, "Maker").id, _actor(svc, app, "Checker").id]
        assert maker.context["actor_id"] == s["actor_ids"][0] and maker.context["depends_on_case_ids"] == []
        assert checker.context["depends_on_case_ids"] == [maker.id]
        # the maker fills the form and submits; the checker finds the maker's item, then approves it
        assert [st.action for st in maker.steps[3:]] == [StepAction.FILL, StepAction.FILL, StepAction.CLICK]
        assert maker.steps[-1].target == "Submit application" and maker.steps[-1].destructive
        locate = next(st for st in checker.steps if st.action is StepAction.AI_ACTION)
        customer = next(st.value for st in maker.steps if st.target == "Customer")
        assert customer in locate.target  # unique per-scenario data identifies the item
        assert checker.steps[-1].target == "Approve" and checker.steps[-1].destructive
        assert any("free-form step" in lim for lim in s["limitations"])
        assert "The item ends in business state 'Approved'." in s["expected_outcomes"]

    def test_negative_and_boundary_keep_structured_assertions(self, loan):
        svc, _ids, pid = loan
        out = _generate(svc, pid, ScenarioKind.NEGATIVE, ScenarioKind.BOUNDARY, max_per_kind=20)
        for s in _of(out, ScenarioKind.NEGATIVE) + _of(out, ScenarioKind.BOUNDARY):
            (tc,) = _cases(svc, s)
            assert tc.steps[0].value == "${secret:MAKER_USERNAME}"  # signed in as the step's own actor
            check = tc.steps[-1]
            assert check.action is StepAction.ASSERT and check.assertion is not None
            expected = AssertionKind.INPUT_ACCEPTED if s["kind"] == "boundary" else AssertionKind.INPUT_REJECTED
            assert check.assertion.kind is expected
            assert s["expects_refusal"] is (expected is AssertionKind.INPUT_REJECTED)
            # the form's submit belongs to a state-changing step, so the probe needs approval to run
            assert next(st for st in tc.steps if st.action is StepAction.CLICK and st.target != "Sign in").destructive

    def test_maker_checker_has_the_maker_attempt_the_approval(self, loan):
        svc, ids, pid = loan
        (s,) = _of(_generate(svc, pid, ScenarioKind.MAKER_CHECKER), ScenarioKind.MAKER_CHECKER)
        maker = _actor(svc, ids["app"], "Maker")
        assert s["risk"] == "critical" and s["expects_refusal"] and s["actor_ids"] == [maker.id]
        prefix, attempt = _cases(svc, s)
        assert prefix.context["actor_id"] == attempt.context["actor_id"] == maker.id
        assert attempt.context["expects_refusal"] and attempt.title.startswith("[expects refusal]")
        assert attempt.steps[0].value == "${secret:MAKER_USERNAME}"
        assert attempt.steps[-1].target == "Approve" and attempt.steps[-1].destructive
        assert attempt.context["depends_on_case_ids"] == [prefix.id]
        assert any("stays in 'Pending Approval'" in o for o in s["expected_outcomes"])

    def test_role_based_covers_other_forbidden_actors_without_repeating_maker_checker(self, loan):
        svc, _ids, pid = loan
        out = _generate(svc, pid, ScenarioKind.ROLE_BASED)
        titles = {s["title"] for s in _of(out, ScenarioKind.ROLE_BASED)}
        assert titles == {"Checker attempts 'Create loan application'", "Checker attempts 'Submit for approval'"}
        create = next(s for s in _of(out, ScenarioKind.ROLE_BASED) if "Create" in s["title"])
        # the attempted step changes nothing by itself, and the scenario says what that means
        assert any("no state-changing control" in lim for lim in create["limitations"])

    def test_state_transitions_are_invalid_moves_and_unexecutable_ones_are_reported(self, loan):
        svc, _ids, pid = loan
        out = _generate(svc, pid, ScenarioKind.STATE_TRANSITION)
        titles = [s["title"] for s in _of(out, ScenarioKind.STATE_TRANSITION)]
        assert titles == [
            "'Submit for approval' while the item is 'Approved'",
            "'Approve application' while the item is 'Draft'",
        ]
        draft = _of(out, ScenarioKind.STATE_TRANSITION)[1]
        prefix, attempt = _cases(svc, draft)
        assert [st.target for st in prefix.steps if st.action is StepAction.FILL][-2:] == ["Customer", "Loan amount"]
        assert attempt.context["expects_refusal"] and attempt.steps[-1].target == "Approve"
        for s in _of(out, ScenarioKind.STATE_TRANSITION):
            assert any(
                "Pending Approval -> Rejected (reject): no process step performs it" in x for x in s["limitations"]
            )

    def test_cross_module_shares_the_end_to_end_cases(self, loan):
        svc, _ids, pid = loan
        out = _generate(svc, pid, ScenarioKind.POSITIVE, ScenarioKind.CROSS_MODULE)
        (pos,), (cross,) = _of(out, ScenarioKind.POSITIVE), _of(out, ScenarioKind.CROSS_MODULE)
        assert cross["test_case_ids"] == pos["test_case_ids"] and cross["id"] != pos["id"]
        assert "loans" in cross["title"] and "approvals" in cross["title"]
        alone = _generate(svc, pid, ScenarioKind.CROSS_MODULE)
        assert len(_of(alone, ScenarioKind.CROSS_MODULE)[0]["test_case_ids"]) == 2

    def test_duplicate_submission_repeats_with_the_same_data(self, loan):
        svc, _ids, pid = loan
        dup = _of(_generate(svc, pid, ScenarioKind.DUPLICATE_SUBMISSION), ScenarioKind.DUPLICATE_SUBMISSION)
        submit = next(s for s in dup if "Submit" in s["title"])
        (tc,) = _cases(svc, submit)
        clicks = [st for st in tc.steps if st.target == "Submit application"]
        customers = [st.value for st in tc.steps if st.target == "Customer"]
        assert len(clicks) == 2 and all(c.destructive for c in clicks)
        assert len(customers) == 2 and customers[0] == customers[1]
        assert submit["expects_refusal"] and submit["risk"] == "high"
        approve = next(s for s in dup if "Approve" in s["title"])
        checker = _cases(svc, approve)[-1]
        assert sum(st.target == "Approve" for st in checker.steps) == 2
        assert sum(st.action is StepAction.AI_ACTION for st in checker.steps) == 2  # finds the same item again

    def test_failure_recovery_abandons_then_completes(self, loan):
        svc, _ids, pid = loan
        (s,) = _of(_generate(svc, pid, ScenarioKind.FAILURE_RECOVERY), ScenarioKind.FAILURE_RECOVERY)
        (tc,) = _cases(svc, s)
        actions = [(st.action, st.target) for st in tc.steps[3:]]
        leave = actions.index((StepAction.NAVIGATE, SCREENS["queue"].url))
        assert (StepAction.CLICK, "Submit application") not in actions[:leave]  # nothing is sent before leaving
        assert actions[-1] == (StepAction.CLICK, "Submit application")
        customers = [st.value for st in tc.steps if st.target == "Customer"]
        assert len(set(customers)) == 1 and len(customers) >= 2

    def test_authorization_attempts_without_signing_in(self, loan):
        svc, _ids, pid = loan
        out = _generate(svc, pid, ScenarioKind.AUTHORIZATION)
        assert {s["title"] for s in out["scenarios"]} == {
            "'Submit for approval' without signing in",
            "'Approve application' without signing in",
        }
        for s in out["scenarios"]:
            (tc,) = _cases(svc, s)
            assert s["actor_ids"] == [] and tc.context["actor_id"] is None and s["expects_refusal"]
            assert not any("${secret:" in (st.value or "") for st in tc.steps)
            assert tc.steps[0].action is StepAction.NAVIGATE and tc.steps[-1].destructive


# ----------------------------------------------------------------------------- gaps are reported, never hidden
class TestGaps:
    def test_kinds_that_cannot_be_built_are_reported_with_reasons(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        pid = single_step_process(
            services,
            ids,
            actor="Maker",
            screen_id=ids["new"],
            component_ids=[component(services, ids["app"], ids["new"], "amount")],
            changes_business_state=False,
        )
        out = _generate(services, pid)
        reasons = {g["kind"]: g["reason"] for g in out["not_generated"]}
        assert set(reasons) == {
            "role_based",
            "maker_checker",
            "state_transition",
            "cross_module",
            "duplicate_submission",
            "failure_recovery",
            "authorization",
        }
        assert "no state transitions" in reasons["state_transition"]
        assert "fewer than two modules" in reasons["cross_module"]
        assert "not generated" in out["message"]
        assert {s["kind"] for s in out["scenarios"]} == {"positive", "negative", "boundary"}

    def test_nothing_buildable_is_blocked(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        pid = single_step_process(services, ids, actor="Maker", screen_id=ids["new"])
        out = _generate(services, pid, ScenarioKind.CROSS_MODULE)
        assert out["execution_state"] == "blocked" and out["error_code"] == "no_scenarios"
        assert out["not_generated"][0]["kind"] == "cross_module"

    def test_step_without_components_becomes_a_flagged_free_form_step(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        pid = single_step_process(services, ids, actor="Maker")
        s = _generate(services, pid, ScenarioKind.POSITIVE)["scenarios"][0]
        (tc,) = _cases(services, s)
        assert tc.steps[-1].action is StepAction.AI_ACTION and tc.steps[-1].destructive  # unknown => may change
        assert any("references no observed component" in lim for lim in s["limitations"])
        assert s["state_changing"]

    def test_actor_without_login_reference_is_a_limitation(self, services):
        ids = build_app(services)
        services.processes.register_actor(ids["app"], "Clerk", "Clerk", origin=HUMAN, confidence=0.7)
        pid = single_step_process(services, ids, actor="Clerk", screen_id=ids["new"])
        s = _generate(services, pid, ScenarioKind.POSITIVE)["scenarios"][0]
        (tc,) = _cases(services, s)
        assert not any("${secret:" in (st.value or "") for st in tc.steps)
        assert any("Clerk has no login reference" in lim for lim in s["limitations"])


# ----------------------------------------------------------------------------- approval of flagged steps
class TestApprovalOfFlaggedSteps:
    def _plan(self, svc, app, *, destructive: bool):
        tc = TestCase(
            app_id=app,
            title="Checker approves",
            start_url=SCREENS["review"].url,
            steps=[TestStep(action=StepAction.CLICK, target="Approve", destructive=destructive)],
        )
        return svc.execution.create_plan(app, "approve it", [tc])

    def test_keyword_free_flagged_step_needs_approval(self, loan):
        svc, ids, _ = loan
        plan = self._plan(svc, ids["app"], destructive=True)
        assert plan.destructive and plan.destructive_terms == []  # "Approve" matches no destructive keyword
        out = svc.execution.start_run(plan.id)
        assert out["execution_state"] == "requires_approval"
        assert out["flagged_steps"] == ["Checker approves: click Approve"] and out["destructive_terms"] == []
        assert "1 step(s) flagged as state-changing" in out["message"]
        assert svc.repo.list_runs(ids["app"]) == []

    def test_unflagged_keyword_free_step_needs_no_approval(self, loan):
        svc, ids, _ = loan
        plan = self._plan(svc, ids["app"], destructive=False)
        assert not plan.destructive
        assert svc.execution.start_run(plan.id)["execution_state"] == "awaiting_host_execution"

    def test_generated_business_plan_needs_approval_then_runs(self, loan):
        svc, _ids, pid = loan
        out = _generate(svc, pid, ScenarioKind.POSITIVE)
        assert out["requires_approval"]
        first = svc.execution.start_run(out["plan_id"])
        assert first["execution_state"] == "requires_approval"
        assert any("click Approve" in f for f in first["flagged_steps"])
        svc.execution.decide_approval(first["approval_id"], True, "tester")
        started = svc.execution.start_run(out["plan_id"], approval_id=first["approval_id"])
        assert started["execution_state"] == "awaiting_host_execution"


# ----------------------------------------------------------------------------- dependencies between cases
class TestCaseDependencies:
    @pytest.fixture
    def run(self, loan):
        svc, _ids, pid = loan
        # an independent case keeps the run open after the end-to-end cases are decided
        out = _generate(svc, pid, ScenarioKind.POSITIVE, ScenarioKind.AUTHORIZATION, max_per_kind=1)
        first = svc.execution.start_run(out["plan_id"])
        svc.execution.decide_approval(first["approval_id"], True, "tester")
        started = svc.execution.start_run(out["plan_id"], approval_id=first["approval_id"])
        maker_id, checker_id = out["scenarios"][0]["test_case_ids"]
        results = svc.repo.list_step_results(started["run_id"])
        maker = [r for r in results if r.test_case_id == maker_id]
        checker = [r for r in results if r.test_case_id == checker_id]
        return svc, started, maker, checker, out

    def test_host_hint_names_the_dependencies(self, run):
        _svc, started, maker, checker, _ = run
        hints = [a.get("hint") or a for a in started["action_requests"]]
        assert any(checker[0].test_case_id in str(h) and maker[0].test_case_id in str(h) for h in hints)

    def test_dependent_cannot_pass_before_its_dependency(self, run):
        svc, started, _maker, checker, _ = run
        with pytest.raises(SafetyError) as e:
            svc.execution.record_step_result(started["run_id"], checker[0].step_id, StepStatus.PASSED, "browser")
        assert e.value.code == "dependency_pending"

    def test_failed_dependency_blocks_dependents(self, run):
        svc, started, maker, checker, _ = run
        rid = started["run_id"]
        svc.execution.record_step_result(rid, maker[0].step_id, StepStatus.PASSED, "browser", actual="typed")
        last = None
        for r in maker[1:]:
            last = svc.execution.record_step_result(rid, r.step_id, StepStatus.FAILED, "browser", actual="error")
        blocked = [r for r in svc.repo.list_step_results(rid) if r.test_case_id == checker[0].test_case_id]
        assert all(r.status is StepStatus.BLOCKED for r in blocked)
        assert all(r.provenance == {"reporter": "server", "reason": "dependency_not_met"} for r in blocked)
        assert all("did not pass" in (r.error or "") for r in blocked)
        assert last["execution_state"] == "in_progress"  # the independent case is still pending
        with pytest.raises(SafetyError) as e:
            svc.execution.record_step_result(rid, checker[0].step_id, StepStatus.PASSED, "browser")
        assert e.value.code == "dependency_not_met"
        rest = [r for r in svc.repo.list_step_results(rid) if r.status is StepStatus.PENDING]
        assert rest and all(r.test_case_id not in (maker[0].test_case_id, checker[0].test_case_id) for r in rest)
        for r in rest:
            last = svc.execution.record_step_result(rid, r.step_id, StepStatus.PASSED, "browser", actual="ok")
        assert last["execution_state"] == "executed" and last["outcome"] != "passed"

    def test_dependency_must_be_selected(self, run):
        svc, _started, _maker, checker, out = run
        approval = svc.execution.request_approval(
            "plan", out["plan_id"], svc.repo.get_plan(out["plan_id"]).content_hash, "x"
        )
        svc.execution.decide_approval(approval.id, True, "tester")
        with pytest.raises(SafetyError) as e:
            svc.execution.start_run(out["plan_id"], approval_id=approval.id, test_case_ids=[checker[0].test_case_id])
        assert e.value.code == "dependency_not_selected"


class TestPlanningRecord:
    """Every planning is stored with the planner's reasons, also when nothing could be built (there is no plan)."""

    def test_skip_reasons_are_stored_with_the_plan(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        pid = single_step_process(services, ids, actor="Maker", screen_id=ids["new"])
        out = _generate(services, pid)
        [planning] = services.repo.list_scenario_plannings(pid)
        assert planning.id == out["planning_id"] and planning.plan_id == out["plan_id"]
        assert planning.app_id == ids["app"] and planning.process_version == 1
        assert planning.requested_kinds == [k.value for k in ScenarioKind]
        assert planning.not_generated == out["not_generated"]
        assert planning.generated == {
            kind: [s["id"] for s in out["scenarios"] if s["kind"] == kind]
            for kind in dict.fromkeys(s["kind"] for s in out["scenarios"])
        }

    def test_a_blocked_planning_is_stored_without_a_plan(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        pid = single_step_process(services, ids, actor="Maker", screen_id=ids["new"])
        out = _generate(services, pid, ScenarioKind.CROSS_MODULE)
        assert out["error_code"] == "no_scenarios"
        [planning] = services.repo.list_scenario_plannings(pid)
        assert planning.id == out["planning_id"] and planning.plan_id is None
        assert planning.requested_kinds == ["cross_module"] and planning.generated == {}
        assert planning.not_generated == out["not_generated"]
        assert services.repo.stats()["scenario_plannings"] == 1

    def test_plannings_are_kept_oldest_first(self, loan):
        svc, _ids, pid = loan
        first = _generate(svc, pid, ScenarioKind.POSITIVE)
        second = _generate(svc, pid, ScenarioKind.NEGATIVE)
        assert [p.id for p in svc.repo.list_scenario_plannings(pid)] == [first["planning_id"], second["planning_id"]]
        assert svc.repo.list_scenario_plannings("proc_unknown") == []


class TestScenarioReviewFixes:
    def test_duplicate_submission_marks_repeat_as_expects_refusal(self, loan):
        svc, _ids, pid = loan
        dup = _of(_generate(svc, pid, ScenarioKind.DUPLICATE_SUBMISSION), ScenarioKind.DUPLICATE_SUBMISSION)
        submit = next(s for s in dup if "Submit" in s["title"])
        (tc,) = _cases(svc, submit)
        assert tc.context["expects_refusal"] is True
        assert tc.context["attempt_step_ids"]
        assert tc.context["attempt_process_step_id"] == submit["process_step_ids"][-1]
        clicks = [st for st in tc.steps if st.target == "Submit application"]
        assert clicks[0].id not in tc.context["attempt_step_ids"]
        assert clicks[1].id in tc.context["attempt_step_ids"]

    def test_module_of_strips_query_string(self):
        from coded_autonomous_qa.business.scenarios import _Knowledge
        from coded_autonomous_qa.knowledge.models import ScreenObservation

        class _FakeRefs:
            def __init__(self):
                self.screens = {
                    "scr_1": type(
                        "S",
                        (),
                        {
                            "url": "http://localhost:3000/loans?tab=open",
                            "last_observation": ScreenObservation(
                                url="http://localhost:3000/loans?tab=open", source_tool="browser"
                            ),
                        },
                    )()
                }
                self.rules = {}

        k = _Knowledge(_FakeRefs())
        step = type("PS", (), {"screen_id": "scr_1"})()
        assert k.module_of(step) == "loans"

    def test_regex_placeholder_value_is_escaped(self, loan):
        import re

        from coded_autonomous_qa.business.models import Expectation, OutcomeCheck
        from coded_autonomous_qa.business.process import _AppRefs
        from coded_autonomous_qa.business.scenarios import _CaseBuilder, _Knowledge

        svc, ids, pid = loan
        app = svc.repo.get_application(ids["app"])
        process = svc.repo.get_process(pid)
        b = _CaseBuilder(svc.scenarios, process, _Knowledge(_AppRefs(svc.ctx, app)), ScenarioKind.POSITIVE)
        b.marker = "ACME (test)+1.0[a]"
        chk = OutcomeCheck(
            description="Contains marker",
            source="database",
            db_path="/tmp/x.db",
            query="SELECT name FROM t",
            expect=Expectation(op="matches", value="^{marker}$"),
        )
        filled = b._fill(chk, process.steps[0])
        assert filled is not None
        assert re.search(filled.expect.value, b.marker) is not None
        assert re.search(filled.expect.value, "ACME test10a") is None
