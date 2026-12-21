"""Business Outcome Validation (phase 3): the business verdict of a run, kept apart from its execution outcome.

Host-mediated runs are driven step by step here; the server itself reads the (synthetic) application database,
the captured HAR and backend log, so those checks are independently verified."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError

from coded_autonomous_qa.business.models import (
    AcceptanceVerdict,
    BusinessOutcome,
    Condition,
    Expectation,
    HarMatch,
    KnowledgeOrigin,
    LogMatch,
    OutcomeCheck,
    ScenarioKind,
)
from coded_autonomous_qa.knowledge.models import (
    ArtifactSource,
    Assertion,
    AssertionKind,
    EvidenceKind,
    RuleStatus,
    StepAction,
    StepStatus,
    TestCase,
    TestStep,
)
from coded_autonomous_qa.safety.guards import SafetyError
from tests.unit.business_support import SCREENS, build_app, maker_checker_proposal, register_actors

HUMAN = KnowledgeOrigin.HUMAN_DECLARED
P = StepStatus.PASSED


# ----------------------------------------------------------------------------- fixtures and helpers
def _db(path: Path) -> Path:
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE applications (customer TEXT, status TEXT)")
        con.execute("CREATE TABLE accounts (customer TEXT, amount NUMERIC)")
    return path


def _write(db: Path, sql: str, *params) -> None:
    with sqlite3.connect(db) as con:
        con.execute(sql, params)


def _db_check(db: Path, description: str, query: str, expect: Expectation, **kw) -> OutcomeCheck:
    return OutcomeCheck(
        description=description,
        source="database",
        db_path=str(db),
        query=query,
        params=["{field:customer}"],
        expect=expect,
        **kw,
    )


def _with_checks(proposal, step_key: str, checks: list[OutcomeCheck]):
    steps = []
    for st in proposal.steps:
        if st.key == step_key:
            extra = [Condition(description=c.description, kind="record", check=c) for c in checks]
            st = st.model_copy(update={"postconditions": [*st.postconditions, *extra]})
        steps.append(st)
    return proposal.model_copy(update={"steps": steps})


def _standard_checks(db: Path) -> dict[str, list[OutcomeCheck]]:
    return {
        "submit": [
            _db_check(
                db,
                "Application is stored",
                "SELECT status FROM applications WHERE customer = ?",
                Expectation(op="exists"),
            )
        ],
        "approve": [
            _db_check(
                db,
                "Application is Approved",
                "SELECT status FROM applications WHERE customer = ?",
                Expectation(op="equals", value="Approved"),
            ),
            _db_check(
                db,
                "Loan account opened for the amount",
                "SELECT amount FROM accounts WHERE customer = ?",
                Expectation(op="equals_number", value="{field:amount}", tolerance="0.01"),
            ),
        ],
    }


@pytest.fixture
def app_db(services, workspace) -> Path:
    db = _db(workspace / "app.db")
    services.settings.app_db_paths = [db]
    return db


def _process(svc, checks: dict[str, list[OutcomeCheck]] | None):
    ids = build_app(svc)
    register_actors(svc, ids["app"])
    proposal = maker_checker_proposal(svc, ids)
    for key, cs in (checks or {}).items():
        proposal = _with_checks(proposal, key, cs)
    pid = svc.processes.propose_process(ids["app"], proposal, HUMAN, 0.8, "REQ-LOAN-7")["process"]["id"]
    return ids, pid


@pytest.fixture
def loan(services, app_db):
    ids, pid = _process(services, _standard_checks(app_db))
    return services, ids, pid, app_db


def _plan(svc, pid, kind: ScenarioKind):
    out = svc.scenarios.generate(pid, [kind])
    assert out["execution_state"] == "planned", out["message"]
    return out


def _start(svc, plan_id: str, case_ids: list[str] | None = None) -> str:
    first = svc.execution.start_run(plan_id, test_case_ids=case_ids)
    if first["execution_state"] == "requires_approval":
        svc.execution.decide_approval(first["approval_id"], True, "tester")
        first = svc.execution.start_run(plan_id, test_case_ids=case_ids, approval_id=first["approval_id"])
    assert first["execution_state"] == "awaiting_host_execution", first["message"]
    return first["run_id"]


def _report_all(svc, run_id: str, status_of=None, actual: str = "done") -> dict:
    """Report every step in case order; ``status_of(tc, step)`` may return another status (default passed)."""
    last: dict = {}
    for _ in range(200):
        pending = [r for r in svc.repo.list_step_results(run_id) if r.status is StepStatus.PENDING]
        if not pending:
            return last
        r = pending[0]
        tc = svc.repo.get_test_case(r.test_case_id)
        step = next(s for s in tc.steps if s.id == r.step_id)
        status = (status_of(tc, step) if status_of else None) or P
        last = svc.execution.record_step_result(run_id, r.step_id, status, "browser", actual=actual)
    raise AssertionError("run did not finish")


def _scenario(out, kind: ScenarioKind) -> dict:
    return next(s for s in out["scenarios"] if s["kind"] == kind.value)


def _cases(svc, scenario) -> list[TestCase]:
    return [svc.repo.get_test_case(c) for c in scenario["test_case_ids"]]


def _filled(tc: TestCase, description: str) -> dict:
    return next(c for c in tc.context["outcome_checks"] if c["description"] == description)


def _seed_approved(db: Path, tc_checker: TestCase, *, status="Approved", amount=None, account=True) -> None:
    customer = _filled(tc_checker, "Application is Approved")["params"][0]
    want = _filled(tc_checker, "Loan account opened for the amount")["expect"]["value"]
    _write(db, "INSERT INTO applications VALUES (?, ?)", customer, status)
    if account:
        _write(db, "INSERT INTO accounts VALUES (?, ?)", customer, amount if amount is not None else want)


def _positive_run(svc, pid, db, **seed):
    out = _plan(svc, pid, ScenarioKind.POSITIVE)
    s = _scenario(out, ScenarioKind.POSITIVE)
    maker, checker = _cases(svc, s)
    if seed.pop("seed", True):
        _seed_approved(db, checker, **seed)
    rid = _start(svc, out["plan_id"])
    last = _report_all(svc, rid)
    return out, s, maker, checker, rid, last


def _case_outcome(svc, rid: str, tc: TestCase) -> BusinessOutcome:
    return next(o for o in svc.repo.list_business_outcomes(rid) if o.test_case_id == tc.id)


# ----------------------------------------------------------------------------- models
class TestModels:
    def test_value_ops_need_a_value(self):
        with pytest.raises(ValidationError):
            Expectation(op="equals")
        with pytest.raises(ValidationError):
            Expectation(op="exists", value="x")

    def test_numbers_patterns_and_tolerance_are_validated(self):
        with pytest.raises(ValidationError):
            Expectation(op="equals_number", value="ten")
        assert Expectation(op="equals_number", value="{field:amount}", tolerance="0.5").tolerance == "0.5"
        with pytest.raises(ValidationError):
            Expectation(op="matches", value="([")
        with pytest.raises(ValidationError):
            Expectation(op="equals", value="a", tolerance="1")
        with pytest.raises(ValidationError):
            Expectation(op="equals_number", value="1", tolerance="-1")
        with pytest.raises(ValidationError):
            Expectation(op="count_equals", value="two")

    def test_check_shape_per_source(self, tmp_path):
        with pytest.raises(ValidationError):  # database needs a SELECT
            OutcomeCheck(description="x", source="database", query="DELETE FROM t", expect=Expectation(op="exists"))
        with pytest.raises(ValidationError):  # HAR checks count requests
            OutcomeCheck(
                description="x",
                source="api_har",
                har=HarMatch(url_contains="/a"),
                expect=Expectation(op="equals", value="1"),
            )
        with pytest.raises(ValidationError):  # a query belongs to database checks only
            OutcomeCheck(
                description="x",
                source="backend_log",
                log=LogMatch(contains="ok"),
                query="SELECT 1",
                expect=Expectation(op="exists"),
            )
        with pytest.raises(ValidationError):  # every server-decided check needs an expectation
            OutcomeCheck(description="x", source="database", query="SELECT 1")
        assert OutcomeCheck(description="Customer was emailed", source="host").expect is None

    def test_accepted_outcome_needs_independently_verified_checks(self):
        base = {
            "run_id": "run_x",
            "test_case_id": "tc_x",
            "execution_outcome": "passed",
            "verdict": AcceptanceVerdict.ACCEPTED,
            "reason": "r",
        }
        check = {
            "check_id": "chk_x",
            "description": "d",
            "source": "host",
            "verdict": AcceptanceVerdict.ACCEPTED,
            "verification": "host_reported",
        }
        with pytest.raises(ValidationError):
            BusinessOutcome(**base, checks=[check])
        with pytest.raises(ValidationError):
            BusinessOutcome(**base, checks=[])


# ----------------------------------------------------------------------------- scenario wiring
class TestScenarioChecks:
    def test_placeholders_are_filled_from_the_scenario_data(self, loan):
        svc, _ids, pid, _db_path = loan
        s = _scenario(_plan(svc, pid, ScenarioKind.POSITIVE), ScenarioKind.POSITIVE)
        maker, checker = _cases(svc, s)
        assert s["outcome_check_count"] == 3
        typed = {st.value for st in maker.steps if st.action is StepAction.FILL}
        approved = _filled(checker, "Application is Approved")
        assert approved["params"][0] in typed and approved["process_step_id"] == s["process_step_ids"][-1]
        assert _filled(checker, "Loan account opened for the amount")["expect"]["value"] in typed
        assert "{field:" not in json.dumps(checker.context["outcome_checks"])
        assert set(checker.context["outcome_evidence_kinds"]) <= {"har", "backend_log"}

    def test_refusal_inverts_what_the_attempt_would_have_done(self, loan):
        svc, _ids, pid, _db_path = loan
        s = _scenario(_plan(svc, pid, ScenarioKind.MAKER_CHECKER), ScenarioKind.MAKER_CHECKER)
        _setup, attempt = _cases(svc, s)
        assert attempt.context["expects_refusal"] and attempt.context["attempt_step_ids"]
        (check,) = attempt.context["outcome_checks"]
        assert check["description"] == "Not: Application is Approved"
        assert check["expect"] == {"op": "not_equals", "value": "Approved", "tolerance": None}
        assert any("'equals_number' has no opposite" in lim for lim in s["limitations"])

    def test_a_check_an_earlier_case_established_is_not_inverted(self, loan):
        svc, _ids, pid, _db_path = loan
        out = _plan(svc, pid, ScenarioKind.STATE_TRANSITION)
        s = next(x for x in out["scenarios"] if "'Submit for approval' while" in x["title"])
        refusal = _cases(svc, s)[-1]
        assert all(c["expect"]["op"] != "absent" for c in refusal.context["outcome_checks"])
        assert any("already establishes it" in lim for lim in s["limitations"])

    def test_scenario_without_checks_says_it_will_be_unverified(self, services, app_db):
        _ids, pid = _process(services, None)
        s = _scenario(_plan(services, pid, ScenarioKind.POSITIVE), ScenarioKind.POSITIVE)
        assert s["outcome_check_count"] == 0
        assert any("will be 'unverified'" in lim for lim in s["limitations"])

    def test_unresolvable_placeholder_drops_the_check_with_a_limitation(self, services, app_db):
        bad = _db_check(
            app_db, "Uses an unknown field", "SELECT 1 FROM accounts WHERE customer = ?", Expectation(op="exists")
        )
        bad = bad.model_copy(update={"params": ["{field:nope}"]})
        _ids, pid = _process(services, {"approve": [bad]})
        s = _scenario(_plan(services, pid, ScenarioKind.POSITIVE), ScenarioKind.POSITIVE)
        assert s["outcome_check_count"] == 0
        assert any("{field:nope}" in lim for lim in s["limitations"])


# ----------------------------------------------------------------------------- verdicts
class TestVerdicts:
    def test_all_checks_hold_is_accepted_and_kept_apart_from_execution(self, loan):
        svc, _ids, pid, db = loan
        _out, s, _maker, checker, rid, last = _positive_run(svc, pid, db)
        assert last["execution_state"] == "executed" and last["outcome"] == "passed"
        acc = last["business_acceptance"]
        assert acc["verdict"] == "accepted", acc
        assert acc["counts"]["accepted"] == 2 and acc["scenarios"][0]["scenario_id"] == s["id"]
        assert "Business acceptance: accepted" in last["message"]
        assert "execution outcome alone is not an acceptance" in last["message"]
        o = _case_outcome(svc, rid, checker)
        assert o.verdict is AcceptanceVerdict.ACCEPTED and o.execution_outcome == "passed"
        assert all(c.verification.value == "independently_verified" for c in o.checks)

    def test_steps_passed_but_record_missing_is_rejected(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _maker, checker, rid, last = _positive_run(svc, pid, db, seed=False)
        assert last["outcome"] == "passed"  # every step reported as passed ...
        assert last["business_acceptance"]["verdict"] == "rejected"  # ... but the business outcome is not there
        o = _case_outcome(svc, rid, checker)
        assert o.verdict is AcceptanceVerdict.REJECTED
        assert "the expected record is missing" in o.reason

    def test_wrong_status_is_rejected(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _maker, checker, rid, _last = _positive_run(svc, pid, db, status="Pending Approval")
        o = _case_outcome(svc, rid, checker)
        assert o.verdict is AcceptanceVerdict.REJECTED
        bad = next(c for c in o.checks if c.description == "Application is Approved")
        assert bad.observed == "Pending Approval" and bad.verdict is AcceptanceVerdict.REJECTED

    def test_amount_beyond_tolerance_is_rejected(self, loan):
        svc, _ids, pid, db = loan
        out = _plan(svc, pid, ScenarioKind.POSITIVE)
        _maker, checker = _cases(svc, _scenario(out, ScenarioKind.POSITIVE))
        want = float(_filled(checker, "Loan account opened for the amount")["expect"]["value"])
        _seed_approved(db, checker, amount=want + 1)
        rid = _start(svc, out["plan_id"])
        _report_all(svc, rid)
        o = _case_outcome(svc, rid, checker)
        assert o.verdict is AcceptanceVerdict.REJECTED
        assert "differs by" in next(c.reason for c in o.checks if c.description.startswith("Loan account"))

    def test_amount_within_tolerance_is_accepted(self, loan):
        svc, _ids, pid, db = loan
        out = _plan(svc, pid, ScenarioKind.POSITIVE)
        _maker, checker = _cases(svc, _scenario(out, ScenarioKind.POSITIVE))
        want = float(_filled(checker, "Loan account opened for the amount")["expect"]["value"])
        _seed_approved(db, checker, amount=want + 0.005)
        rid = _start(svc, out["plan_id"])
        assert _report_all(svc, rid)["business_acceptance"]["verdict"] == "accepted"

    def test_case_without_checks_is_unverified(self, services, app_db):
        _ids, pid = _process(services, None)
        out = _plan(services, pid, ScenarioKind.POSITIVE)
        rid = _start(services, out["plan_id"])
        last = _report_all(services, rid)
        assert last["outcome"] == "passed"
        assert last["business_acceptance"]["verdict"] == "unverified"
        o = services.repo.list_business_outcomes(rid)[0]
        assert o.reason.startswith("No business assertion")

    def test_database_not_configured_is_unverified_until_it_is(self, loan):
        svc, _ids, pid, db = loan
        svc.settings.app_db_paths = []
        _out, _s, _maker, checker, rid, last = _positive_run(svc, pid, db)
        assert last["business_acceptance"]["verdict"] == "unverified"
        o = _case_outcome(svc, rid, checker)
        assert {c.reason_code for c in o.checks} == {"source_not_configured"}
        assert svc.repo.get_process(pid).status is not RuleStatus.VERIFIED
        svc.settings.app_db_paths = [db]  # configured later: decide again
        again = svc.outcomes.verify(rid)
        assert again["business_acceptance"]["verdict"] == "accepted"
        assert _case_outcome(svc, rid, checker).id == o.id  # the same record, re-decided

    def test_verify_refuses_an_unfinished_run(self, loan):
        svc, _ids, pid, _db_path = loan
        rid = _start(svc, _plan(svc, pid, ScenarioKind.POSITIVE)["plan_id"])
        with pytest.raises(SafetyError) as exc:
            svc.outcomes.verify(rid)
        assert exc.value.code == "run_not_finished"
        assert svc.outcomes.acceptance(rid)["business_acceptance"] is None

    def test_refusal_not_reached_is_blocked(self, loan):
        svc, _ids, pid, _db_path = loan
        out = _plan(svc, pid, ScenarioKind.MAKER_CHECKER)
        setup, attempt = _cases(svc, _scenario(out, ScenarioKind.MAKER_CHECKER))
        rid = _start(svc, out["plan_id"])
        first = setup.steps[0].id
        _report_all(svc, rid, lambda tc, st: StepStatus.FAILED if st.id == first else None)
        o = _case_outcome(svc, rid, attempt)
        assert o.verdict is AcceptanceVerdict.BLOCKED and "before the attempt" in o.reason

    def test_maker_cannot_approve_own_item_is_accepted_when_refused(self, loan):
        svc, _ids, pid, db = loan
        out = _plan(svc, pid, ScenarioKind.MAKER_CHECKER)
        _setup, attempt = _cases(svc, _scenario(out, ScenarioKind.MAKER_CHECKER))
        customer = _filled(attempt, "Not: Application is Approved")["params"][0]
        _write(db, "INSERT INTO applications VALUES (?, ?)", customer, "Pending Approval")
        rid = _start(svc, out["plan_id"])
        tried = set(attempt.context["attempt_step_ids"])
        _report_all(svc, rid, lambda tc, st: StepStatus.FAILED if st.id in tried else None)  # the click is refused
        o = _case_outcome(svc, rid, attempt)
        assert o.verdict is AcceptanceVerdict.ACCEPTED and "refusal the business expects happened" in o.reason
        assert o.expects_refusal and o.attempted_step_id

    def test_maker_approving_own_item_is_rejected(self, loan):
        svc, _ids, pid, db = loan
        out = _plan(svc, pid, ScenarioKind.MAKER_CHECKER)
        _setup, attempt = _cases(svc, _scenario(out, ScenarioKind.MAKER_CHECKER))
        customer = _filled(attempt, "Not: Application is Approved")["params"][0]
        _write(db, "INSERT INTO applications VALUES (?, ?)", customer, "Approved")
        rid = _start(svc, out["plan_id"])
        _report_all(svc, rid)
        assert _case_outcome(svc, rid, attempt).verdict is AcceptanceVerdict.REJECTED
        proc = svc.repo.get_process(pid)
        approve = next(t for t in proc.transitions if t.to_state == "Approved")
        assert approve.status is RuleStatus.REFUTED
        assert approve.evidence[-1].verification.value == "independently_verified"


# ----------------------------------------------------------------------------- knowledge updates
class TestKnowledge:
    def test_accepted_end_to_end_verifies_process_and_steps(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _maker, _checker, rid, last = _positive_run(svc, pid, db)
        proc = svc.repo.get_process(pid)
        assert proc.status is RuleStatus.VERIFIED
        approve = next(s for s in proc.steps if s.name == "Approve application")
        assert approve.status is RuleStatus.VERIFIED
        ev = approve.evidence[-1]
        assert ev.kind is EvidenceKind.EXECUTION and ev.run_id == rid
        assert ev.verification.value == "independently_verified" and ev.provenance["business_outcome_ids"]
        assert proc.confidence <= 0.8  # the human_declared cap still holds
        kinds = {u["kind"] for u in last["business_acceptance"]["knowledge_updates"]}
        assert {"process", "step"} <= kinds
        assert svc.repo.get_process(pid, 1).version == 1  # no new version: status only

    def test_independent_rejection_refutes(self, loan):
        svc, _ids, pid, db = loan
        _positive_run(svc, pid, db, status="Rejected")
        proc = svc.repo.get_process(pid)
        assert proc.status is RuleStatus.REFUTED
        assert next(s for s in proc.steps if s.name == "Approve application").status is RuleStatus.REFUTED

    def test_host_only_evidence_changes_nothing(self, services, app_db):
        host = OutcomeCheck(description="The customer receives an approval letter", source="host")
        _ids, pid = _process(services, {"approve": [host]})
        out = _plan(services, pid, ScenarioKind.POSITIVE)
        _maker, checker = _cases(services, _scenario(out, ScenarioKind.POSITIVE))
        rid = _start(services, out["plan_id"])
        last = _report_all(services, rid)
        assert last["business_acceptance"]["verdict"] == "unverified"
        (chk,) = checker.context["outcome_checks"]
        res = services.outcomes.record_host_check(rid, checker.id, chk["id"], AcceptanceVerdict.ACCEPTED, "sent")
        assert res["business_acceptance"]["verdict"] == "unverified"  # a host report never accepts
        assert services.repo.get_process(pid).status is RuleStatus.INFERRED
        res = services.outcomes.record_host_check(rid, checker.id, chk["id"], AcceptanceVerdict.REJECTED, "none")
        assert res["business_acceptance"]["verdict"] == "rejected"  # ... but it can reject
        assert services.repo.get_process(pid).status is RuleStatus.INFERRED  # not independently: no refutation


# ----------------------------------------------------------------------------- host checks
class TestHostChecks:
    @pytest.fixture
    def run(self, services, app_db):
        host = OutcomeCheck(description="The customer receives an approval letter", source="host")
        db_check = _standard_checks(app_db)["approve"][0]
        _ids, pid = _process(services, {"approve": [host, db_check]})
        out = _plan(services, pid, ScenarioKind.POSITIVE)
        maker, checker = _cases(services, _scenario(out, ScenarioKind.POSITIVE))
        rid = _start(services, out["plan_id"])
        return services, rid, maker, checker

    def _ids(self, tc, source):
        return next(c["id"] for c in tc.context["outcome_checks"] if c["source"] == source)

    def test_errors(self, run):
        svc, rid, maker, checker = run
        host_id, db_id = self._ids(checker, "host"), self._ids(checker, "database")
        cases = [
            ((rid, checker.id, host_id, AcceptanceVerdict.UNVERIFIED), "invalid_verdict"),
            ((rid, checker.id, db_id, AcceptanceVerdict.ACCEPTED), "check_not_host"),
            ((rid, checker.id, "chk_missing", AcceptanceVerdict.ACCEPTED), "not_found"),
        ]
        for args, code in cases:
            with pytest.raises(SafetyError) as exc:
                svc.outcomes.record_host_check(*args)
            assert exc.value.code == code
        other = TestCase(app_id=maker.app_id, title="other", steps=[TestStep(action=StepAction.CLICK, target="x")])
        svc.repo.save_test_case(other)
        with pytest.raises(SafetyError) as exc:
            svc.outcomes.record_host_check(rid, other.id, host_id, AcceptanceVerdict.ACCEPTED)
        assert exc.value.code == "case_not_in_run"

    def test_report_before_the_run_finishes_is_kept(self, run):
        svc, rid, _maker, checker = run
        out = svc.outcomes.record_host_check(rid, checker.id, self._ids(checker, "host"), AcceptanceVerdict.REJECTED)
        assert out["execution_state"] == "recorded" and "when the run finishes" in out["message"]
        last = _report_all(svc, rid)
        o = _case_outcome(svc, rid, checker)
        assert last["business_acceptance"]["verdict"] == "rejected" and o.verdict is AcceptanceVerdict.REJECTED


# ----------------------------------------------------------------------------- HAR and backend log
class TestArtifacts:
    def _har(self, url="http://localhost:8080/approvals/approve", method="POST", status=303) -> bytes:
        return json.dumps(
            {"log": {"entries": [{"request": {"method": method, "url": url}, "response": {"status": status}}]}}
        ).encode()

    @pytest.fixture
    def har_run(self, services, app_db):
        har = OutcomeCheck(
            description="Approval was posted",
            source="api_har",
            har=HarMatch(url_contains="/approvals/approve", method="POST", status=303),
            expect=Expectation(op="exists"),
        )
        log = OutcomeCheck(
            description="Backend logged the approval",
            source="backend_log",
            log=LogMatch(contains="approved application"),
            expect=Expectation(op="count_equals", value="1"),
        )
        _ids, pid = _process(services, {"approve": [har, log]})
        out = _plan(services, pid, ScenarioKind.POSITIVE)
        _maker, checker = _cases(services, _scenario(out, ScenarioKind.POSITIVE))
        assert set(checker.context["outcome_evidence_kinds"]) == {"har", "backend_log"}
        rid = _start(services, out["plan_id"])
        last = _report_all(services, rid)
        return services, rid, checker, last

    def _add(self, svc, rid, tc, kind, data: bytes, source=ArtifactSource.SERVER):
        suffix = ".har" if kind is EvidenceKind.HAR else ".log"
        return svc.ctx.artifacts.add_bytes(
            data, suffix=suffix, run_id=rid, test_case_id=tc.id, kind=kind, source=source, capture_engine="test"
        )

    def test_missing_artifacts_are_unverified(self, har_run):
        svc, rid, checker, last = har_run
        assert last["business_acceptance"]["verdict"] == "unverified"
        assert {c.reason_code for c in _case_outcome(svc, rid, checker).checks} == {"artifact_missing"}

    def test_server_captured_artifacts_decide(self, har_run):
        svc, rid, checker, _last = har_run
        self._add(svc, rid, checker, EvidenceKind.HAR, self._har())
        self._add(svc, rid, checker, EvidenceKind.BACKEND_LOG, b"INFO approved application 7\nINFO done\n")
        assert svc.outcomes.verify(rid)["business_acceptance"]["cases"][1]["verdict"] == "accepted"

    def test_wrong_status_in_har_is_rejected(self, har_run):
        svc, rid, checker, _last = har_run
        self._add(svc, rid, checker, EvidenceKind.HAR, self._har(status=500))
        self._add(svc, rid, checker, EvidenceKind.BACKEND_LOG, b"approved application 7\n")
        svc.outcomes.verify(rid)
        o = _case_outcome(svc, rid, checker)
        assert o.verdict is AcceptanceVerdict.REJECTED and "0 match(es)" in o.reason

    def test_host_supplied_har_is_never_accepted(self, har_run):
        svc, rid, checker, _last = har_run
        self._add(svc, rid, checker, EvidenceKind.HAR, self._har(), source=ArtifactSource.HOST)
        self._add(svc, rid, checker, EvidenceKind.BACKEND_LOG, b"approved application 7\n")
        svc.outcomes.verify(rid)
        har = next(c for c in _case_outcome(svc, rid, checker).checks if c.source.value == "api_har")
        assert har.verdict is AcceptanceVerdict.UNVERIFIED and har.verification.value == "host_reported"

    def test_tampered_artifact_is_unverified(self, har_run):
        svc, rid, checker, _last = har_run
        art = self._add(svc, rid, checker, EvidenceKind.HAR, self._har())
        svc.ctx.artifacts.resolve(art).write_bytes(b"{}")
        svc.outcomes.verify(rid)
        har = next(c for c in _case_outcome(svc, rid, checker).checks if c.source.value == "api_har")
        assert har.reason_code == "artifact_corrupt"


# ----------------------------------------------------------------------------- UI checks
class TestUiChecks:
    def test_host_reported_ui_pass_is_not_an_acceptance(self, services, app_db):
        ui = OutcomeCheck(
            description="Status shows Approved",
            source="ui",
            ui=Assertion(kind=AssertionKind.TEXT_VISIBLE, value="Approved"),
        )
        _ids, pid = _process(services, {"approve": [ui]})
        out = _plan(services, pid, ScenarioKind.POSITIVE)
        _maker, checker = _cases(services, _scenario(out, ScenarioKind.POSITIVE))
        (chk,) = checker.context["outcome_checks"]
        assert checker.steps[-1].id == chk["step_id"] and checker.steps[-1].action is StepAction.ASSERT
        rid = _start(services, out["plan_id"])
        _report_all(services, rid, actual="Status: Approved")
        (res,) = _case_outcome(services, rid, checker).checks
        assert res.verdict is AcceptanceVerdict.UNVERIFIED and res.reason_code == "not_independently_verified"

    def test_failed_ui_assertion_rejects(self, services, app_db):
        ui = OutcomeCheck(
            description="Status shows Approved",
            source="ui",
            ui=Assertion(kind=AssertionKind.TEXT_VISIBLE, value="Approved"),
        )
        _ids, pid = _process(services, {"approve": [ui]})
        out = _plan(services, pid, ScenarioKind.POSITIVE)
        _maker, checker = _cases(services, _scenario(out, ScenarioKind.POSITIVE))
        step_id = checker.context["outcome_checks"][0]["step_id"]
        rid = _start(services, out["plan_id"])
        _report_all(services, rid, lambda tc, st: StepStatus.FAILED if st.id == step_id else None)
        o = _case_outcome(services, rid, checker)
        assert o.verdict is AcceptanceVerdict.REJECTED  # the UI check's own step may fail; the case was reached


# ----------------------------------------------------------------------------- unchanged behaviour
class TestUnchanged:
    def test_run_without_business_cases_is_reported_as_before(self, services):
        ids = build_app(services)
        tc = TestCase(
            app_id=ids["app"],
            title="Open the queue",
            start_url=SCREENS["queue"].url,
            steps=[TestStep(action=StepAction.CLICK, target="Open")],
        )
        plan = services.execution.create_plan(ids["app"], "open", [tc])
        rid = _start(services, plan.id)
        last = _report_all(services, rid)
        assert "business_acceptance" not in last and "Business acceptance" not in last["message"]
        assert "business_acceptance" not in services.repo.get_run(rid).summary
        assert services.repo.list_business_outcomes(rid) == []
        report = services.nl.generate_execution_report(rid)
        text = Path(report["report_path"]).read_text(encoding="utf-8")
        assert "Business acceptance" not in text and "## Execution outcome" not in text

    def test_report_shows_both_outcomes(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _maker, _checker, rid, _last = _positive_run(svc, pid, db, status="Pending Approval")
        report = svc.nl.generate_execution_report(rid)
        text = Path(report["report_path"]).read_text(encoding="utf-8")
        assert "## Execution outcome" in text and "## Business acceptance" in text
        assert "Verdict: **rejected**" in text and "Pending Approval" in text
        data = json.loads(Path(report["json_path"]).read_text(encoding="utf-8"))
        assert len(data["business_outcomes"]) == 2

    def test_outcomes_are_stored_once_per_case(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _maker, _checker, rid, _last = _positive_run(svc, pid, db)
        svc.outcomes.verify(rid)
        svc.outcomes.verify(rid)
        assert len(svc.repo.list_business_outcomes(rid)) == 2
        assert svc.repo.stats()["business_outcomes"] == 2
        acc = svc.outcomes.acceptance(rid)
        assert acc["execution_outcome"] == "passed" and acc["business_acceptance"]["verdict"] == "accepted"
