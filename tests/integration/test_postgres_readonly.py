# ruff: noqa: F811  (fixtures are imported from support modules)
"""Read-only PostgreSQL: configuration, safety checks, the read-only guarantees, and business outcome checks."""

from __future__ import annotations

import time

import pytest
from mcp import Client

from coded_autonomous_qa.adapters.database import resolve_database, run_readonly_postgres
from coded_autonomous_qa.adapters.framework import ReadOnlyQueryError
from coded_autonomous_qa.business.models import Expectation, OutcomeCheck, ScenarioKind
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.server import Services, create_server
from tests.conftest import make_settings
from tests.integration.postgres_support import pg  # noqa: F401
from tests.unit.business_outcome_support import (
    HUMAN,
    _case_outcome,
    _cases,
    _filled,
    _plan,
    _report_all,
    _scenario,
    _start,
    _with_checks,
)
from tests.unit.business_support import build_app, maker_checker_proposal, register_actors


@pytest.fixture
def db(pg):
    pg.reset()
    return pg


def _settings(tmp_path, workspace, pg, **databases):
    s = make_settings(
        tmp_path, workspace, app_databases=databases or {"loans": pg.dsn(), "writer": pg.dsn(user="qa_writer")}
    )
    s.ensure_dirs()
    return s


def _query(settings, name, sql, *params, max_rows=50):
    return run_readonly_postgres(resolve_database(name, settings), sql, list(params), max_rows)


# ----------------------------------------------------------------------------- read-only guarantees
class TestReadOnly:
    def test_select_returns_plain_values(self, tmp_path, workspace, db):
        db.execute("INSERT INTO applications VALUES ('Asha', 'Approved', '2026-12-01')")
        db.execute("INSERT INTO accounts VALUES ('Asha', 250000.50)")
        s = _settings(tmp_path, workspace, db)
        out = _query(
            s,
            "loans",
            "SELECT a.status, a.decided_on, c.amount FROM applications a JOIN accounts c "
            "USING (customer) WHERE customer = %s",
            "Asha",
        )
        assert out == {
            "columns": ["status", "decided_on", "amount"],
            "rows": [["Approved", "2026-12-01", "250000.50"]],
            "truncated": False,
        }

    def test_rows_are_capped(self, tmp_path, workspace, db):
        for i in range(5):
            db.execute("INSERT INTO applications VALUES (%s, 'Draft', NULL)", f"c{i}")
        out = _query(_settings(tmp_path, workspace, db), "loans", "SELECT customer FROM applications", max_rows=3)
        assert len(out["rows"]) == 3 and out["truncated"] is True

    @pytest.mark.parametrize(
        "sql",
        [
            "UPDATE applications SET status = 'x'",
            "DELETE FROM applications",
            "SELECT 1; DELETE FROM applications",
            "INSERT INTO applications VALUES ('x', 'y', NULL)",
        ],
    )
    def test_non_select_statements_are_refused_before_connecting(self, tmp_path, workspace, db, sql):
        s = _settings(tmp_path, workspace, db)
        with pytest.raises(ReadOnlyQueryError, match="single SELECT"):
            _query(s, "writer", sql)

    @pytest.mark.parametrize(
        "sql",
        [
            "WITH gone AS (DELETE FROM applications RETURNING *) SELECT count(*) FROM gone",
            "WITH changed AS (UPDATE applications SET status = 'Approved' RETURNING *) SELECT 1",
            "SELECT nextval('ids')",
            "SELECT set_config('transaction_read_only', 'off', true)",
        ],
    )
    def test_writes_hidden_in_a_select_fail_even_for_a_role_that_may_write(self, tmp_path, workspace, db, sql):
        db.execute("INSERT INTO applications VALUES ('Asha', 'Pending Approval', NULL)")
        s = _settings(tmp_path, workspace, db)
        with pytest.raises(ReadOnlyQueryError):
            _query(s, "writer", sql)
        assert db.rows("SELECT customer, status FROM applications") == [("Asha", "Pending Approval")]
        assert db.rows("SELECT last_value, is_called FROM ids") == [(1, False)]

    def test_long_queries_time_out(self, tmp_path, workspace, db):
        s = _settings(tmp_path, workspace, db)
        started = time.monotonic()
        with pytest.raises(ReadOnlyQueryError, match="statement timeout"):
            _query(s, "loans", "SELECT pg_sleep(30)")
        assert time.monotonic() - started < 20

    def test_a_role_without_rights_gets_an_error_not_data(self, tmp_path, workspace, db):
        db.execute("CREATE TABLE IF NOT EXISTS secrets (v text)")
        with pytest.raises(ReadOnlyQueryError, match="permission denied"):
            _query(_settings(tmp_path, workspace, db), "loans", "SELECT v FROM secrets")

    def test_unreachable_server_is_a_query_error(self, tmp_path, workspace, db):
        s = _settings(
            tmp_path, workspace, db, gone=f"postgresql://qa_reader@127.0.0.1:{db.port + 1}/loans?connect_timeout=2"
        )
        with pytest.raises(ReadOnlyQueryError, match="could not connect to database 'gone'"):
            _query(s, "gone", "SELECT 1")


# ----------------------------------------------------------------------------- business outcome checks
def _pg_check(description: str, query: str, expect: Expectation) -> OutcomeCheck:
    return OutcomeCheck(
        description=description,
        source="database",
        database="loans",
        query=query,
        params=["{field:customer}"],
        expect=expect,
    )


def _pg_checks() -> dict[str, list[OutcomeCheck]]:
    return {
        "submit": [
            _pg_check(
                "Application is stored", "SELECT status FROM applications WHERE customer = %s", Expectation(op="exists")
            )
        ],
        "approve": [
            _pg_check(
                "Application is Approved",
                "SELECT status FROM applications WHERE customer = %s",
                Expectation(op="equals", value="Approved"),
            ),
            _pg_check(
                "Loan account opened for the amount",
                "SELECT amount FROM accounts WHERE customer = %s",
                Expectation(op="equals_number", value="{field:amount}", tolerance="0.01"),
            ),
        ],
    }


@pytest.fixture
def pg_loan(tmp_path, workspace, db):
    svc = Services(_settings(tmp_path, workspace, db, loans=db.dsn()), SQLiteKnowledgeRepository(tmp_path / "kb.db"))
    ids = build_app(svc)
    register_actors(svc, ids["app"])
    proposal = maker_checker_proposal(svc, ids)
    for key, cs in _pg_checks().items():
        proposal = _with_checks(proposal, key, cs)
    pid = svc.processes.propose_process(ids["app"], proposal, HUMAN, 0.8, "REQ-LOAN-7")["process"]["id"]
    return svc, pid, db


def _run(svc, pid, db, *, status="Approved", amount=None):
    out = _plan(svc, pid, ScenarioKind.POSITIVE)
    s = _scenario(out, ScenarioKind.POSITIVE)
    _maker, checker = _cases(svc, s)
    customer = _filled(checker, "Application is Approved")["params"][0]
    want = _filled(checker, "Loan account opened for the amount")["expect"]["value"]
    if status:
        db.execute("INSERT INTO applications VALUES (%s, %s, NULL)", customer, status)
        db.execute("INSERT INTO accounts VALUES (%s, %s)", customer, amount if amount is not None else want)
    rid = _start(svc, out["plan_id"])
    last = _report_all(svc, rid)
    return rid, checker, last


class TestOutcomeChecks:
    def test_every_postgres_check_holds_so_the_case_is_accepted(self, pg_loan):
        svc, pid, db = pg_loan
        rid, checker, last = _run(svc, pid, db)
        assert last["business_acceptance"]["verdict"] == "accepted"
        o = _case_outcome(svc, rid, checker)
        assert {c.verification.value for c in o.checks} == {"independently_verified"}
        assert all("read-only query run by the server" in c.reason for c in o.checks)
        assert svc.repo.get_process(pid).status.value == "verified"

    def test_wrong_amount_in_postgres_is_rejected(self, pg_loan):
        svc, pid, db = pg_loan
        rid, checker, last = _run(svc, pid, db, amount="1.00")
        assert last["business_acceptance"]["verdict"] == "rejected"
        bad = next(c for c in _case_outcome(svc, rid, checker).checks if c.verdict.value == "rejected")
        assert bad.description == "Loan account opened for the amount" and bad.observed == "1.00"

    def test_missing_record_in_postgres_is_rejected(self, pg_loan):
        svc, pid, db = pg_loan
        _rid, _checker, last = _run(svc, pid, db, status=None)
        assert last["business_acceptance"]["verdict"] == "rejected"

    def test_unconfigured_database_is_unverified_never_accepted(self, pg_loan):
        svc, pid, db = pg_loan
        svc.settings.app_databases = {}
        rid, checker, last = _run(svc, pid, db)
        assert last["business_acceptance"]["verdict"] == "unverified"
        codes = {c.reason_code for c in _case_outcome(svc, rid, checker).checks}
        assert codes == {"source_not_configured"}

    def test_unreachable_database_is_unverified_never_accepted(self, pg_loan):
        svc, pid, db = pg_loan
        svc.settings.app_databases = {
            "loans": f"postgresql://qa_reader@127.0.0.1:{db.port + 1}/loans?connect_timeout=2"
        }
        rid, checker, last = _run(svc, pid, db)
        assert last["business_acceptance"]["verdict"] == "unverified"
        assert {c.reason_code for c in _case_outcome(svc, rid, checker).checks} == {"query_failed"}


# ----------------------------------------------------------------------------- MCP surface
async def test_query_tool_and_status_over_mcp(tmp_path, workspace, db):
    db.execute("INSERT INTO applications VALUES ('Asha', 'Approved', NULL)")
    settings = _settings(tmp_path, workspace, db, loans=db.dsn())
    mcp, _svc = create_server(settings, SQLiteKnowledgeRepository(settings.db_path))
    async with Client(mcp) as c:
        ok = (
            await c.call_tool(
                "query_application_data",
                {"database": "loans", "sql": "SELECT status FROM applications WHERE customer = %s", "params": ["Asha"]},
            )
        ).structured_content
        both = (
            await c.call_tool("query_application_data", {"database": "loans", "db_path": "x.db", "sql": "SELECT 1"})
        ).structured_content
        unknown = (
            await c.call_tool("query_application_data", {"database": "other", "sql": "SELECT 1"})
        ).structured_content
        write = (
            await c.call_tool(
                "query_application_data",
                {"database": "loans", "sql": "WITH d AS (DELETE FROM applications RETURNING 1) SELECT 1"},
            )
        ).structured_content
        status = (await c.call_tool("get_server_status", {})).structured_content
    assert ok["rows"] == [["Approved"]] and ok["execution_state"] == "analyzed"
    assert both["execution_state"] == "blocked" and both["error_code"] == "invalid_input"
    assert unknown["error_code"] == "db_not_allowed"
    assert write["error_code"] == "query_refused" and db.rows("SELECT count(*) FROM applications") == [(1,)]
    (entry,) = status["integrations"]["read_only_postgres"]
    assert entry == {
        "name": "loans",
        "kind": "postgresql",
        "host": "127.0.0.1",
        "port": db.port,
        "database": "loans",
        "usable": True,
    }
