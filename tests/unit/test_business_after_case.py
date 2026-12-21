# ruff: noqa: F811  (the app_db fixture is imported from test_business_outcomes)
"""'after_case' outcome checks: an intermediate state is read when its case finishes, before a later case changes it.
Decided only when the server ran the case itself; a host-reported run can't establish when actions happened."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from coded_autonomous_qa.business.models import Expectation, HarMatch, OutcomeCheck, ScenarioKind
from coded_autonomous_qa.knowledge.models import StepStatus
from tests.unit.test_business_outcomes import (  # noqa: F401  (fixtures)
    P,
    _case_outcome,
    _cases,
    _db_check,
    _filled,
    _plan,
    _process,
    _scenario,
    _standard_checks,
    _start,
    _write,
    app_db,
)

PENDING = "Application awaits approval"


def _checks(db):
    checks = _standard_checks(db)
    pending = _db_check(
        db,
        PENDING,
        "SELECT status FROM applications WHERE customer = ?",
        Expectation(op="equals", value="Pending Approval"),
    )
    checks["submit"].append(pending.model_copy(update={"when": "after_case"}))
    return checks


@pytest.fixture
def loan(services, app_db):
    _ids, pid = _process(services, _checks(app_db))
    return services, pid, app_db


def _report_case(svc, run_id: str, tc) -> dict:
    last: dict = {}
    for step in tc.steps:
        last = svc.execution.record_step_result(run_id, step.id, P, "browser", actual="done")
    return last


def _host_run(svc, pid, db, *, status_at_maker_end="Pending Approval"):
    """Host-reported run: the maker's state is in place when its last step is reported, then the checker approves."""
    out = _plan(svc, pid, ScenarioKind.POSITIVE)
    maker, checker = _cases(svc, _scenario(out, ScenarioKind.POSITIVE))
    customer = _filled(checker, "Application is Approved")["params"][0]
    amount = _filled(checker, "Loan account opened for the amount")["expect"]["value"]
    rid = _start(svc, out["plan_id"])
    _write(db, "INSERT INTO applications VALUES (?, ?)", customer, status_at_maker_end)
    _report_case(svc, rid, maker)
    _write(db, "UPDATE applications SET status = 'Approved' WHERE customer = ?", customer)
    _write(db, "INSERT INTO accounts VALUES (?, ?)", customer, amount)
    last = _report_case(svc, rid, checker)
    return rid, maker, checker, last


def _pending(svc, rid, maker):
    return next(c for c in _case_outcome(svc, rid, maker).checks if c.description == PENDING)


class TestModel:
    def test_default_is_end_of_run(self, app_db):
        assert _db_check(app_db, "Stored", "SELECT 1", Expectation(op="exists")).when == "end_of_run"

    def test_only_database_checks_take_after_case(self):
        with pytest.raises(ValidationError, match="after_case"):
            OutcomeCheck(
                description="Posted",
                source="api_har",
                har=HarMatch(url_contains="/approve"),
                expect=Expectation(op="exists"),
                when="after_case",
            )

    def test_after_case_is_part_of_the_process_definition(self, services, app_db):
        _ids, pid = _process(services, _checks(app_db))
        content = services.processes._content(services.repo.get_process(pid))
        whens = [c["check"].get("when") for st in content["steps"] for c in st["postconditions"] if c["check"]]
        assert whens.count("after_case") == 1 and whens.count(None) == 3  # the default is not hashed


class TestHostReportedRuns:
    def test_reading_is_kept_but_not_decided(self, loan):
        svc, pid, db = loan
        rid, maker, checker, last = _host_run(svc, pid, db)
        reading = svc.repo.get_run(rid).summary["business_case_checks"][maker.id]
        (entry,) = reading.values()
        assert entry["server_timed"] is False and entry["result"]["verdict"] == "accepted"
        c = _pending(svc, rid, maker)
        assert c.verdict.value == "unverified" and c.reason_code == "timing_not_established"
        assert c.observed == "Pending Approval" and "it would have been accepted" in c.reason
        assert _case_outcome(svc, rid, maker).verdict.value == "unverified"  # never accepted on host timing
        assert _case_outcome(svc, rid, checker).verdict.value == "accepted"  # end-of-run checks unaffected
        assert last["business_acceptance"]["verdict"] == "unverified"

    def test_a_wrong_intermediate_state_is_not_rejected_on_host_timing_either(self, loan):
        svc, pid, db = loan
        rid, maker, _checker, _last = _host_run(svc, pid, db, status_at_maker_end="Draft")
        c = _pending(svc, rid, maker)
        assert c.verdict.value == "unverified" and c.observed == "Draft"
        assert "it would have been rejected" in c.reason

    def test_deciding_again_uses_the_reading_not_the_database_now(self, loan):
        svc, pid, db = loan
        rid, maker, _checker, _last = _host_run(svc, pid, db)
        _write(db, "DELETE FROM applications")
        svc.outcomes.verify(rid)
        assert _pending(svc, rid, maker).observed == "Pending Approval"

    def test_missing_reading_is_unverified(self, loan):
        svc, pid, db = loan
        rid, maker, _checker, _last = _host_run(svc, pid, db)
        run = svc.repo.get_run(rid)
        svc.repo.save_run(run.model_copy(update={"summary": {**run.summary, "business_case_checks": {}}}))
        svc.outcomes.verify(rid)
        c = _pending(svc, rid, maker)
        assert c.verdict.value == "unverified" and c.reason_code == "not_read_after_case"

    def test_a_failing_reading_never_breaks_the_run(self, loan, monkeypatch):
        svc, pid, _db = loan

        def boom(_check):
            raise RuntimeError("database driver crashed")

        monkeypatch.setattr(svc.outcomes, "_database", boom)
        out = _plan(svc, pid, ScenarioKind.POSITIVE)
        maker, checker = _cases(svc, _scenario(out, ScenarioKind.POSITIVE))
        rid = _start(svc, out["plan_id"])
        _report_case(svc, rid, maker)
        last = _report_case(svc, rid, checker)
        assert last["execution_state"] == "executed" and last["outcome"] == "passed"
        assert _pending(svc, rid, maker).reason_code == "not_read_after_case"

    def test_reading_happens_once_when_the_case_completes(self, loan):
        svc, pid, _db = loan
        out = _plan(svc, pid, ScenarioKind.POSITIVE)
        maker, _checker = _cases(svc, _scenario(out, ScenarioKind.POSITIVE))
        rid = _start(svc, out["plan_id"])
        *first, last_step = maker.steps
        for step in first:
            svc.execution.record_step_result(rid, step.id, P, "browser", actual="done")
        assert "business_case_checks" not in svc.repo.get_run(rid).summary  # not complete yet
        svc.execution.record_step_result(rid, last_step.id, StepStatus.FAILED, "browser", actual="error page")
        readings = svc.repo.get_run(rid).summary["business_case_checks"][maker.id]
        assert len(readings) == 1
