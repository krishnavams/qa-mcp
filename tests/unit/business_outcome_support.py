"""Shared helpers for the business outcome, report and investigation tests: a synthetic application database, the
maker-checker loan process with database checks, and host-mediated runs driven step by step.

The fixtures ``app_db`` and ``loan`` are registered for every test in ``tests/conftest.py``."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from coded_autonomous_qa.business.models import (
    BusinessOutcome,
    Condition,
    Expectation,
    KnowledgeOrigin,
    OutcomeCheck,
    ScenarioKind,
)
from coded_autonomous_qa.knowledge.models import (
    ArtifactSource,
    EvidenceKind,
    StepAction,
    StepStatus,
    TestCase,
    TestStep,
)
from tests.unit.business_support import SCREENS, build_app, maker_checker_proposal, register_actors

HUMAN = KnowledgeOrigin.HUMAN_DECLARED
P = StepStatus.PASSED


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


# ----------------------------------------------------------------------------- investigation
def _defect(svc, rid: str) -> dict:
    out = svc.bugs.create_defect_report(rid)
    assert out["defect"] is not None, out["message"]
    return out


def _investigate(svc, defect_id: str, host: list[dict] | None = None):
    inv, _ = svc.investigator.start(defect_id)
    analysis = svc.investigator.analyse(inv.id)["record"].payload
    rc = svc.investigator.analyse_root_cause(inv.id, host)["record"].payload
    return inv, analysis, rc


def _rule(rc: dict, rule: str) -> dict | None:
    return next((h for h in rc["hypotheses"] if h["rule"] == rule), None)


def _rejected_business_run(svc, pid, db):
    """Every step passes; the approval was never written (the record stays Pending Approval)."""
    return _positive_run(svc, pid, db, status="Pending Approval", account=False)


def failed_case(svc, error: str, har: list[int] | None = None) -> dict:
    """A one-step case failed with ``error`` (and HAR entries with these statuses), investigated: the root cause."""
    ids = build_app(svc)
    tc = TestCase(
        app_id=ids["app"],
        title="Open the queue",
        start_url=SCREENS["queue"].url,
        steps=[TestStep(action=StepAction.CLICK, target="Open")],
    )
    plan = svc.execution.create_plan(ids["app"], "open", [tc])
    rid = _start(svc, plan.id)
    svc.execution.record_step_result(rid, tc.steps[0].id, StepStatus.FAILED, "browser", error=error)
    if har:
        entries = [
            {"request": {"method": "GET", "url": f"http://localhost:8080/api/{n}"}, "response": {"status": st}}
            for n, st in enumerate(har)
        ]
        svc.ctx.artifacts.add_bytes(
            json.dumps({"log": {"entries": entries}}).encode(),
            suffix=".har",
            run_id=rid,
            test_case_id=tc.id,
            kind=EvidenceKind.HAR,
            source=ArtifactSource.SERVER,
            capture_engine="test",
        )
    return _investigate(svc, _defect(svc, rid)["defect"]["id"])[2]
