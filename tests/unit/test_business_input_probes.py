"""Negative and boundary scenarios: the server reads the application's state to decide whether a rejected input was
stored, and whether a valid edge value was kept."""

from __future__ import annotations

import pytest

from coded_autonomous_qa.business.models import (
    AcceptanceVerdict,
    ApiCheck,
    Expectation,
    HarMatch,
    OutcomeCheck,
    ScenarioKind,
)
from coded_autonomous_qa.knowledge.models import RuleStatus, StepAction, StepStatus
from tests.unit import business_outcome_support as bos
from tests.unit.business_support import build_app, maker_checker_proposal, register_actors

A = AcceptanceVerdict
BY_CUSTOMER = "SELECT status FROM applications WHERE customer = ?"
AMOUNT_BY_CUSTOMER = "SELECT amount FROM accounts WHERE customer = ?"
ABOVE = "Loan amount: above maximum"
EMPTY_CUSTOMER = "Customer: required field left empty"


def _check(db, query: str = BY_CUSTOMER, op: str = "exists", value: str | None = None) -> OutcomeCheck:
    return bos._db_check(db, "Application is stored", query, Expectation(op=op, value=value))


def _planned(services, check: OutcomeCheck, kind: ScenarioKind = ScenarioKind.NEGATIVE):
    _ids, pid = bos._process(services, {"submit": [check]})
    return pid, bos._plan(services, pid, kind)


def _probe(services, out, title: str):
    scenario = next(s for s in out["scenarios"] if title in s["title"])
    (case,) = bos._cases(services, scenario)
    return scenario, case


def _typed(case, label: str) -> str:
    return next(st.value for st in case.steps if st.target == label)


def _run(services, out, case, status_of=None):
    rid = bos._start(services, out["plan_id"], [case.id])
    bos._report_all(services, rid, status_of)
    return bos._case_outcome(services, rid, case)


def _field_check_fails(tc, step):
    return StepStatus.FAILED if step.action is StepAction.ASSERT else None


def test_each_probe_types_data_no_other_case_uses(services, app_db):
    _pid, out = _planned(services, _check(app_db))
    cases = [c for s in out["scenarios"] if "Customer:" not in s["title"] for c in bos._cases(services, s)]

    typed = [_typed(c, "Customer") for c in cases]

    assert len(cases) > 1 and len(set(typed)) == len(typed)


def test_a_rejected_input_is_checked_for_being_stored(services, app_db):
    _pid, out = _planned(services, _check(app_db))

    scenario, case = _probe(services, out, ABOVE)

    (check,) = case.context["outcome_checks"]
    assert check["expect"]["op"] == "absent" and check["params"] == [_typed(case, "Customer")]
    assert scenario["outcome_check_count"] == 1


@pytest.mark.parametrize("stored, verdict", [(False, A.ACCEPTED), (True, A.REJECTED)])
def test_the_server_decides_whether_a_rejected_input_was_stored(services, app_db, stored, verdict):
    _pid, out = _planned(services, _check(app_db))
    _scenario, case = _probe(services, out, ABOVE)
    if stored:
        bos._write(app_db, "INSERT INTO applications VALUES (?, ?)", _typed(case, "Customer"), "Pending Approval")

    # an application that takes bad input also fails the field-level check: that must not hide what it stored
    outcome = _run(services, out, case, _field_check_fails if stored else None)

    assert outcome.verdict is verdict, outcome.reason


def test_an_input_that_was_never_submitted_proves_nothing(services, app_db):
    _pid, out = _planned(services, _check(app_db))
    _scenario, case = _probe(services, out, ABOVE)

    outcome = _run(services, out, case, lambda tc, st: StepStatus.FAILED if st.target == "Submit application" else None)

    assert outcome.verdict is A.BLOCKED, outcome.reason


def test_a_check_that_looks_up_the_value_under_test_is_not_used(services, app_db):
    _pid, out = _planned(services, _check(app_db))

    scenario, case = _probe(services, out, EMPTY_CUSTOMER)

    assert case.context["outcome_checks"] == []
    assert any("value under test" in x for x in scenario["limitations"]), scenario["limitations"]


@pytest.mark.parametrize(
    "query",
    [
        "SELECT status FROM applications WHERE customer = ? AND status = 'Pending Approval'",
        "SELECT a.status FROM applications a JOIN accounts b ON a.customer = b.customer WHERE a.customer = ?",
        "SELECT MAX(status) FROM applications WHERE customer = ?",
    ],
)
def test_a_query_that_could_miss_a_stored_record_does_not_show_nothing_was_stored(services, app_db, query):
    _pid, out = _planned(services, _check(app_db, query))

    scenario, case = _probe(services, out, ABOVE)

    assert case.context["outcome_checks"] == []
    assert any("is not used" in x for x in scenario["limitations"]), scenario["limitations"]


def test_a_count_check_must_count_zero_for_a_rejected_input(services, app_db):
    query = "SELECT COUNT(*) FROM applications WHERE customer = ?"
    _pid, out = _planned(services, _check(app_db, query, "equals_number", "1"))
    _scenario, case = _probe(services, out, ABOVE)

    outcome = _run(services, out, case)

    (check,) = case.context["outcome_checks"]
    assert (check["expect"]["op"], check["expect"]["value"]) == ("equals_number", "0")
    assert outcome.verdict is A.ACCEPTED, outcome.reason


@pytest.mark.parametrize("kept, verdict", [("10000", A.ACCEPTED), ("0", A.REJECTED), (None, A.REJECTED)])
def test_a_valid_edge_value_must_be_kept_as_typed(services, app_db, kept, verdict):
    check = _check(app_db, AMOUNT_BY_CUSTOMER, "equals_number", "{field:amount}")
    _pid, out = _planned(services, check, ScenarioKind.BOUNDARY)
    _scenario, case = _probe(services, out, "Loan amount: minimum")
    if kept is not None:
        bos._write(app_db, "INSERT INTO accounts VALUES (?, ?)", _typed(case, "Customer"), kept)

    outcome = _run(services, out, case)

    assert outcome.verdict is verdict, outcome.reason


@pytest.mark.parametrize("stored", [False, True])
def test_input_probes_neither_verify_nor_refute_the_process(services, app_db, stored):
    pid, out = _planned(services, _check(app_db))
    _scenario, case = _probe(services, out, ABOVE)
    if stored:
        bos._write(app_db, "INSERT INTO applications VALUES (?, ?)", _typed(case, "Customer"), "Pending Approval")

    outcome = _run(services, out, case)

    assert outcome.verdict is (A.REJECTED if stored else A.ACCEPTED), outcome.reason
    process = services.repo.get_process(pid)
    statuses = {process.status, *(s.status for s in process.steps), *(t.status for t in process.transitions)}
    assert not statuses & {RuleStatus.VERIFIED, RuleStatus.REFUTED}


def _api_check(json_path: str, op: str, value: str) -> OutcomeCheck:
    url = "http://localhost:8080/api/applications/{field:customer}"
    return OutcomeCheck(
        description="Application is returned",
        source="api_get",
        api=ApiCheck(url=url, json_path=json_path),
        expect=Expectation(op=op, value=value),
    )


def test_an_api_check_expects_no_record_for_a_rejected_input(services, app_db):
    _pid, out = _planned(services, _api_check("status", "equals", "Pending Approval"))

    _scenario, case = _probe(services, out, ABOVE)

    (check,) = case.context["outcome_checks"]
    assert check["expect"]["op"] == "absent"
    assert check["api"]["not_found_as_absent"] and check["api"]["expected_status"] is None


def test_a_check_of_a_number_the_server_cannot_invert_is_left_out(services, app_db):
    _pid, out = _planned(services, _api_check("count", "equals_number", "1"))  # 0 here is a value, not an absence

    _scenario, case = _probe(services, out, ABOVE)

    assert case.context["outcome_checks"] == []


def test_a_request_being_sent_does_not_show_what_was_stored(services, app_db):
    har = OutcomeCheck(
        description="The application was posted",
        source="api_har",
        har=HarMatch(url_contains="/loans", method="POST"),
        expect=Expectation(op="exists"),
    )
    _pid, out = _planned(services, har)

    scenario, case = _probe(services, out, ABOVE)

    assert case.context["outcome_checks"] == []
    assert any("is not used" in x for x in scenario["limitations"]), scenario["limitations"]


def test_a_replay_of_a_probe_is_still_judged_by_what_was_stored(services, app_db):
    _pid, out = _planned(services, _check(app_db))
    _scenario, case = _probe(services, out, ABOVE)
    bos._write(app_db, "INSERT INTO applications VALUES (?, ?)", _typed(case, "Customer"), "Pending Approval")
    rid = bos._start(services, out["plan_id"], [case.id])
    bos._report_all(services, rid)  # every step passes, yet the input was stored
    inv, _analysis, _rc = bos._investigate(services, bos._defect(services, rid)["defect"]["id"])
    plan = services.investigator.plan_reproduction(inv.id)["record"].payload
    services.execution.decide_approval(plan["approval_id"], True, "tester")
    started = services.investigator.run_reproduction(inv.id, plan["approval_id"])
    bos._report_all(services, started["run_id"], _field_check_fails)

    repro = services.investigator.run_reproduction(inv.id)["record"].payload

    assert repro["business_verdict"] == "rejected", repro


def test_the_limitation_says_which_control_no_step_accounts_for(services, app_db):
    ids = build_app(services)
    register_actors(services, ids["app"])
    proposal = maker_checker_proposal(services, ids)
    steps = [st.model_copy(update={"component_ids": []}) if st.key == "submit" else st for st in proposal.steps]
    proposal = proposal.model_copy(update={"steps": steps})
    pid = services.processes.propose_process(ids["app"], proposal, bos.HUMAN, 0.8, "REQ-LOAN-7")["process"]["id"]
    out = bos._plan(services, pid, ScenarioKind.NEGATIVE)

    scenario, _case = _probe(services, out, ABOVE)

    said = [x for x in scenario["limitations"] if "Submit application" in x]
    assert said and "references" in said[0], scenario["limitations"]
