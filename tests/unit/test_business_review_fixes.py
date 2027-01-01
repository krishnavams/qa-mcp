"""Problems found by reviewing the business-process, scenario and root-cause modules: a verdict, classification or
report must never claim more than the evidence shows."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from coded_autonomous_qa.business import api_checks
from coded_autonomous_qa.business.models import (
    AcceptanceVerdict,
    ApiCheck,
    Expectation,
    OutcomeCheck,
    ProposedTransition,
    ScenarioKind,
)
from coded_autonomous_qa.investigation.models import HypothesisStatus, RecordKind, ReproductionPlan
from coded_autonomous_qa.investigation.reproduction import classify_step, evaluate_outcome, same_failure
from coded_autonomous_qa.investigation.rootcause import RootCauseAnalyzer
from coded_autonomous_qa.knowledge.models import (
    ArtifactSource,
    Assertion,
    AssertionKind,
    ElementTarget,
    EvidenceKind,
    RuleStatus,
    StepAction,
    StepResult,
    StepStatus,
    TestStep,
)
from tests.unit import business_outcome_support as bos
from tests.unit import test_investigation_verification as ver
from tests.unit.business_support import build_app, maker_checker_proposal, register_actors
from tests.unit.investigation_support import ERROR, failed_defect, risky_steps_for_tests, safe_steps
from tests.unit.test_investigation_analysis import analyse, findings, world  # noqa: F401
from tests.unit.test_investigation_rootcause import _analysis, evidence, server_artifacts  # noqa: F401
from tests.unit.test_investigation_testgen import framework  # noqa: F401

A = AcceptanceVerdict
CUSTOMER_QUERY = "SELECT status FROM applications WHERE customer = ?"


def _stored_check(db, op: str = "exists", value: str | None = None, **kw) -> OutcomeCheck:
    return bos._db_check(db, "Application is stored", CUSTOMER_QUERY, Expectation(op=op, value=value), **kw)


def _refusal_checks(db):
    return {
        "approve": [
            bos._db_check(db, "Application is Approved", CUSTOMER_QUERY, Expectation(op="equals", value="Approved"))
        ]
    }


# ----------------------------------------------------------------------------- business verdicts
def test_an_attempt_that_never_ran_is_not_a_refusal(services, app_db):
    _ids, pid = bos._process(services, _refusal_checks(app_db))
    out = bos._plan(services, pid, ScenarioKind.MAKER_CHECKER)
    maker, attempt = bos._cases(services, bos._scenario(out, ScenarioKind.MAKER_CHECKER))
    customer = next(st.value for st in maker.steps if st.target == "Customer")
    bos._write(app_db, "INSERT INTO applications VALUES (?, ?)", customer, "Pending Approval")
    rid = bos._start(services, out["plan_id"])

    blocked = set(attempt.context["attempt_step_ids"])
    bos._report_all(services, rid, lambda tc, st: StepStatus.BLOCKED if st.id in blocked else None)

    assert bos._case_outcome(services, rid, attempt).verdict is A.BLOCKED


def test_an_input_probe_carries_no_check_meant_for_a_successful_submission(services, app_db):
    _ids, pid = bos._process(services, {"create": [_stored_check(app_db)], "submit": [_stored_check(app_db)]})
    for kind in (ScenarioKind.NEGATIVE, ScenarioKind.BOUNDARY):
        out = bos._plan(services, pid, kind)
        for scenario in out["scenarios"]:
            assert all(tc.context["outcome_checks"] == [] for tc in bos._cases(services, scenario))
            assert any("input probe" in x for x in scenario["limitations"]), scenario["limitations"]


@pytest.mark.parametrize("kind", [ScenarioKind.DUPLICATE_SUBMISSION, ScenarioKind.FAILURE_RECOVERY])
def test_a_check_that_cannot_count_items_cannot_rule_out_a_duplicate(services, app_db, kind):
    _ids, pid = bos._process(services, {"submit": [_stored_check(app_db)]})
    out = bos._plan(services, pid, kind)
    (case,) = bos._cases(services, bos._scenario(out, kind))
    customer = next(st.value for st in case.steps if st.target == "Customer")
    for _ in range(2):  # the duplicate the scenario exists to catch
        bos._write(app_db, "INSERT INTO applications VALUES (?, ?)", customer, "Pending Approval")
    rid = bos._start(services, out["plan_id"])
    bos._report_all(services, rid)

    outcome = bos._case_outcome(services, rid, case)

    assert outcome.verdict is A.UNVERIFIED and "duplicate" in outcome.reason


def test_a_run_of_part_of_a_scenario_does_not_verify_the_process(services, app_db):
    _ids, pid = bos._process(services, {"submit": [_stored_check(app_db)]})
    out = bos._plan(services, pid, ScenarioKind.POSITIVE)
    maker, _checker = bos._cases(services, bos._scenario(out, ScenarioKind.POSITIVE))
    customer = next(st.value for st in maker.steps if st.target == "Customer")
    bos._write(app_db, "INSERT INTO applications VALUES (?, ?)", customer, "Pending Approval")
    rid = bos._start(services, out["plan_id"], case_ids=[maker.id])
    bos._report_all(services, rid)

    assert bos._case_outcome(services, rid, maker).verdict is A.ACCEPTED
    assert services.repo.get_process(pid).status is RuleStatus.INFERRED


def test_a_host_report_does_not_read_the_database_again(services, app_db):
    host = OutcomeCheck(description="An email was sent", source="host")
    _ids, pid = bos._process(services, {"submit": [_stored_check(app_db), host]})
    _out, _s, maker, _checker, rid, _last = bos._positive_run(services, pid, app_db, seed=False)
    assert bos._case_outcome(services, rid, maker).verdict is A.REJECTED  # nothing was stored by this run

    bos._write(app_db, "INSERT INTO applications VALUES (?, ?)", bos._filled(maker, "Application is stored")
               ["params"][0], "Pending Approval")  # written afterwards, by something else  # fmt: skip
    check_id = next(c["id"] for c in maker.context["outcome_checks"] if c["source"] == "host")
    services.outcomes.record_host_check(rid, maker.id, check_id, A.ACCEPTED)

    assert bos._case_outcome(services, rid, maker).verdict is A.REJECTED


def test_a_step_that_starts_from_two_states_is_not_expected_to_be_refused_from_either(services, app_db):
    ids = build_app(services)
    register_actors(services, ids["app"])
    proposal = maker_checker_proposal(services, ids)
    express = ProposedTransition(from_state="Draft", to_state="Approved", action="express approval", step="approve")
    proposal = proposal.model_copy(update={"transitions": [*proposal.transitions, express]})
    pid = services.processes.propose_process(ids["app"], proposal, bos.HUMAN, 0.8, "REQ")["process"]["id"]

    out = services.scenarios.generate(pid, [ScenarioKind.STATE_TRANSITION])

    titles = [s["title"] for s in out.get("scenarios", [])]
    assert "'Approve application' while the item is 'Draft'" not in titles
    assert "'Approve application' while the item is 'Pending Approval'" not in titles


def test_an_actor_allowed_by_another_transition_of_the_step_is_not_expected_to_be_refused(services, app_db):
    ids = build_app(services)
    register_actors(services, ids["app"])
    proposal = maker_checker_proposal(services, ids)
    resubmit = ProposedTransition(
        from_state="Rejected",
        to_state="Pending Approval",
        action="resubmit",
        allowed_actors=["Checker"],
        step="submit",
    )
    proposal = proposal.model_copy(update={"transitions": [*proposal.transitions, resubmit]})
    pid = services.processes.propose_process(ids["app"], proposal, bos.HUMAN, 0.8, "REQ")["process"]["id"]

    out = services.scenarios.generate(pid, [ScenarioKind.ROLE_BASED])

    assert "Checker attempts 'Submit for approval'" not in [s["title"] for s in out.get("scenarios", [])]


@pytest.mark.parametrize(("status", "expected_status"), [(401, None), (403, None), (401, 200), (403, 200), (400, None)])
def test_an_api_check_that_could_not_read_the_resource_decides_nothing(services, monkeypatch, status, expected_status):
    monkeypatch.setattr(api_checks, "_fetch_once", lambda *a: (status, b'{"error": "no"}'))
    api = ApiCheck(url="http://localhost:8080/api/loans/1", json_path="account", expected_status=expected_status)

    got = api_checks.run_api_check(api, Expectation(op="absent"), services.settings)

    assert got["verdict"] is A.UNVERIFIED


# ----------------------------------------------------------------------------- failure analysis
def _metadata(sc, run, defect, data: dict) -> None:
    art = sc.svc.ctx.artifacts.add_bytes(
        json.dumps(data).encode(),
        suffix=".json",
        run_id=run["run_id"],
        test_case_id=run["case_id"],
        kind=EvidenceKind.ENVIRONMENT_METADATA,
        source=ArtifactSource.SERVER,
        capture_engine="playwright",
    )
    sc.svc.repo.link_defect_artifacts(defect["id"], [art.id])


def test_the_failed_request_of_the_failing_step_is_kept_however_many_failed_earlier(world):  # noqa: F811
    sc, run, defect, eng, _ = world
    entry = lambda at, url, status: {  # noqa: E731
        "startedDateTime": at,
        "request": {"method": "GET", "url": url},
        "response": {"status": status},
    }
    old = [entry("2000-01-01T00:00:00Z", f"http://localhost:8080/icon{n}", 404) for n in range(12)]
    now = datetime.now(UTC).isoformat()
    har = json.dumps({"log": {"entries": [*old, entry(now, "http://localhost:8080/api/save", 500)]}})
    server_artifacts(sc, run, defect, h=("har", har))

    out = analyse(eng, defect["id"])

    assert any(f.rule == "failed_request_in_failing_step_window" and "/api/save" in f.statement for f in findings(out))


def test_a_correlated_backend_line_is_kept_however_many_warnings_precede_it(world):  # noqa: F811
    sc, run, defect, eng, _ = world
    lines = [f"WARN pool slow {n}" for n in range(12)] + ["INFO request corr-123 rolled back"]
    server_artifacts(sc, run, defect, b=("backend_log", "\n".join(lines)))
    _metadata(sc, run, defect, {"correlation_ids": ["corr-123"]})

    out = analyse(eng, defect["id"])

    assert any(f.rule == "backend_log_matches_correlation_id" for f in findings(out))


@pytest.mark.parametrize("status", [503, 403])
def test_a_failure_the_environment_or_permissions_explain_is_not_a_confirmed_defect(evidence, status):  # noqa: F811
    sc, run, defect, har, backend, step = evidence
    inv, _ = sc.svc.investigator.start(defect["id"])
    analysis = _analysis(sc, run, defect, har, backend, step)
    analysis["findings"].insert(
        0,
        {
            "kind": "observed_fact",
            "statement": f"HAR entry 1: POST /api/pay returned HTTP {status}",
            "refs": [{"type": "artifact", "id": har}],
            "http_status": status,
        },
    )
    analysis["findings"][1]["http_status"] = status
    analysis["findings"][1]["statement"] = f"POST /api/pay (HTTP {status}) happened while the failing step ran"
    repro = {"outcome": "reproduced", "run_id": run["run_id"]}

    out = RootCauseAnalyzer(sc.svc.investigator.ctx).analyse(inv, analysis, repro, [])

    h = next(x for x in out["hypotheses"] if x["rule"] == "http_failure_near_failing_step")
    assert h["status"] == HypothesisStatus.SUPPORTED.value
    assert out["classification"] != "confirmed_defect"


def test_a_different_http_status_is_a_different_failure():
    assert not same_failure("Request failed with HTTP 500", "Request failed with HTTP 404")
    assert same_failure("Timeout after 30000 ms on row 17", "Timeout after 45000 ms on row 2")


def _plan_of(steps) -> ReproductionPlan:
    return ReproductionPlan(
        investigation_id="inv",
        defect_id="d",
        source_run_id="r",
        source_test_case_id="t",
        source_failing_error=ERROR,
        app_id="a",
        environment="qa",
        engine="browser",
        base_url="http://localhost:8080",
        failing_index=len(steps) - 1,
    )


@pytest.mark.parametrize("last", [StepStatus.SKIPPED, None])
def test_a_failing_step_that_did_not_run_has_not_stopped_failing(last):
    steps = ["s1", "s2"]
    results = [StepResult(run_id="r", test_case_id="t", step_id="s1", status=StepStatus.PASSED)]
    if last:
        results.append(StepResult(run_id="r", test_case_id="t", step_id="s2", status=last))

    got = evaluate_outcome(_plan_of(steps), results, steps, "executed")

    assert got["outcome"] == "inconclusive"


@pytest.mark.parametrize(
    ("target", "read_only"),
    [
        ("Open account", False),
        ("Close ticket", False),
        ("Cancel subscription", False),
        ("Open", True),
        ("Open menu", True),
        ("Close dialog", True),
        ("View details", True),
        ("Sign in", True),
    ],
)
def test_open_close_and_cancel_of_a_business_record_need_approval(services, target, read_only):
    cls, _why = classify_step(TestStep(action=StepAction.CLICK, target=target), services.settings)
    assert (cls == "read_only") is read_only


def test_a_host_run_verification_finishes_after_its_approved_run(services):
    inv, approval_id = ver.proposed(services, risky_steps_for_tests())
    first = ver.start_verification(services, inv, approval_id)
    assert first["awaiting_approval"], first
    ver.decide(services, first["approval_id"])

    out = ver.run_host_verification(services, inv, approval_id, error=None, run_approval_id=first["approval_id"])

    assert out["finished"], out
    assert out["record"].payload["run_id"]  # the host only reported it, so the verdict itself stays undecided
    assert out["record"].payload["verdict"] == "inconclusive"


# ----------------------------------------------------------------------------- reports and proposals
def test_a_prose_expectation_is_not_generated_as_a_text_assertion(services, framework):  # noqa: F811
    from tests.unit import test_investigation_testgen as gen

    gen.configure(services, framework)
    check = TestStep(
        action=StepAction.ASSERT,
        target="Username",
        expected="The value is rejected with a clear, field-specific message",
        assertion=Assertion(kind=AssertionKind.INPUT_REJECTED, target=ElementTarget(name="Username")),
    )
    inv = gen.diagnosed(services, [*safe_steps(), check])

    code = gen.proposal_of(services.investigator.generate_regression_test(inv.id)).code or ""

    assert "field-specific message" not in "".join(x for x in code.splitlines() if "expect(" in x)


def test_the_investigation_report_shows_the_environment_metadata(world):  # noqa: F811
    sc, run, defect, eng, _ = world
    _metadata(sc, run, defect, {"engine": "playwright", "browser": "chromium"})
    out = analyse(eng, defect["id"])

    report = eng.export_report(out["investigation"].id)["report"]

    assert report["sections"]["environment"]["metadata"].get("browser") == "chromium"


def test_the_fix_brief_names_the_proposed_test(services):
    defect = failed_defect(services, safe_steps())
    inv, _ = services.investigator.start(defect["id"])
    services.investigator.analyse(inv.id)
    services.investigator.analyse_root_cause(inv.id)
    services.investigator.generate_regression_test(inv.id)
    proposal = services.investigator.last_record(inv.id, RecordKind.TEST_PROPOSAL).payload

    brief = services.fix_brief.export(services.investigator.get(inv.id))["brief"]

    assert brief["regression_test_proposal"]["test_name"] == proposal["title"]


# ----------------------------------------------------------------------------- follow-ups to the review
def _count_check(db) -> OutcomeCheck:
    return bos._db_check(
        db,
        "Exactly one approved application",
        "SELECT COUNT(*) FROM applications WHERE customer = ? AND status = 'Approved'",
        Expectation(op="equals_number", value="1"),
    )


def _titled(out, text: str) -> dict:
    return next(s for s in out["scenarios"] if text in s["title"])


def _cannot_count(scenario: dict) -> bool:
    return any("tell one item from two" in x for x in scenario["limitations"])


def test_only_the_case_that_sends_the_step_twice_needs_a_check_that_counts(services, app_db):
    _ids, pid = bos._process(services, {"submit": [_stored_check(app_db)], "approve": [_count_check(app_db)]})
    out = bos._plan(services, pid, ScenarioKind.DUPLICATE_SUBMISSION)
    scenario = _titled(out, "Approve application")
    maker, checker = bos._cases(services, scenario)
    customer = next(st.value for st in maker.steps if st.target == "Customer")
    bos._write(app_db, "INSERT INTO applications VALUES (?, ?)", customer, "Approved")
    rid = bos._start(services, out["plan_id"], case_ids=[maker.id, checker.id])
    bos._report_all(services, rid)

    assert bos._case_outcome(services, rid, checker).verdict is A.ACCEPTED
    assert bos._case_outcome(services, rid, maker).verdict is A.ACCEPTED  # it only sets the item up
    assert not _cannot_count(scenario)


@pytest.mark.parametrize("kind", [ScenarioKind.DUPLICATE_SUBMISSION, ScenarioKind.FAILURE_RECOVERY])
def test_planning_says_up_front_that_no_check_can_rule_out_a_duplicate(services, app_db, kind):
    _ids, pid = bos._process(services, {"submit": [_stored_check(app_db)]})

    out = bos._plan(services, pid, kind)

    assert _cannot_count(_titled(out, "Submit for approval"))


def test_a_host_is_told_how_to_report_a_refused_action(services, app_db):
    _ids, pid = bos._process(services, _refusal_checks(app_db))
    out = bos._plan(services, pid, ScenarioKind.MAKER_CHECKER)
    _maker, attempt = bos._cases(services, bos._scenario(out, ScenarioKind.MAKER_CHECKER))
    first = services.execution.start_run(out["plan_id"])
    services.execution.decide_approval(first["approval_id"], True, "tester")

    started = services.execution.start_run(out["plan_id"], approval_id=first["approval_id"])

    told = [json.dumps(r) for r in started["action_requests"] if "report that step failed" in json.dumps(r)]
    assert told and all(attempt.id in r for r in told)  # the maker's own requests do not name this case
