"""PostgreSQL configuration and safety rules that need no database: names, connection strings, hosts, the check
model, and process versions that stay stable after the new field."""

from __future__ import annotations

import sys

import pytest
from pydantic import ValidationError

from coded_autonomous_qa.adapters import database
from coded_autonomous_qa.adapters.database import parse_database, resolve_database, run_readonly_postgres
from coded_autonomous_qa.adapters.framework import ReadOnlyQueryError
from coded_autonomous_qa.business.models import Expectation, OutcomeCheck
from coded_autonomous_qa.business.process import BusinessProcessEngine
from coded_autonomous_qa.config import _databases, load_settings
from coded_autonomous_qa.safety.guards import SafetyError
from tests.conftest import make_settings
from tests.unit.business_outcome_support import (
    HUMAN,
    _standard_checks,
    _with_checks,
)
from tests.unit.business_support import build_app, maker_checker_proposal, register_actors


class TestParse:
    def test_valid_url(self):
        t = parse_database("loans", "postgresql://qa_reader@uat-db.qa.example.test:6432/loans?sslmode=require")
        assert (t.host, t.port, t.dbname, t.user, t.params) == (
            "uat-db.qa.example.test",
            6432,
            "loans",
            "qa_reader",
            {"sslmode": "require"},
        )
        assert t.describe() == {
            "name": "loans",
            "kind": "postgresql",
            "host": "uat-db.qa.example.test",
            "port": 6432,
            "database": "loans",
        }

    @pytest.mark.parametrize(
        ("name", "dsn", "why"),
        [
            ("loans", "postgresql://reader:hunter2@db/loans", "must not contain a password"),
            ("loans", "postgresql://reader@db/loans?options=-c%20default_transaction_read_only%3Doff", "options"),
            ("loans", "postgresql://reader@db/loans?host=prod-db", "host"),
            ("loans", "postgresql://reader@db/loans?service=prod", "service"),
            ("loans", "postgresql://reader@db1,db2/loans", "exactly one host"),
            ("loans", "postgresql://reader@db/", "name the database"),
            ("loans", "mysql://reader@db/loans", "postgresql://"),
            ("Loans", "postgresql://reader@db/loans", "lowercase"),
            ("loans", "postgresql://reader@db:99999/loans", "not a valid"),
            ("loans", "postgresql://reader@db:0/loans", "between 1 and 65535"),
            ("loans", "postgresql://reader@db/loans?connect_timeout=abc", "positive integer"),
            ("loans", "postgresql://reader@db/loans?connect_timeout=0", "positive integer"),
        ],
    )
    def test_unsafe_or_malformed_configuration_is_refused(self, name, dsn, why):
        with pytest.raises(SafetyError, match=why) as err:
            parse_database(name, dsn)
        assert err.value.code == "invalid_database"
        assert "hunter2" not in str(err.value)

    def test_environment_format(self, monkeypatch):
        assert _databases(["loans=postgresql://r@h/loans", " crm = postgresql://r@h/crm "]) == {
            "loans": "postgresql://r@h/loans",
            "crm": "postgresql://r@h/crm",
        }
        with pytest.raises(ValueError, match="name=postgresql"):
            _databases(["postgresql://r@h/loans"])
        monkeypatch.setenv("CODED_QA_APP_DATABASES", "loans=postgresql://r@localhost/loans")
        assert load_settings().app_databases == {"loans": "postgresql://r@localhost/loans"}


class TestResolve:
    def test_unknown_name(self, settings):
        with pytest.raises(SafetyError) as err:
            resolve_database("loans", settings)
        assert err.value.code == "db_not_allowed"

    @pytest.mark.parametrize(
        ("dsn", "code"),
        [
            ("postgresql://r@db.prod.example.com/loans", "production_host"),
            ("postgresql://r@unlisted.example.org/loans", "host_not_allowed"),
        ],
    )
    def test_host_rules_match_application_urls(self, tmp_path, workspace, dsn, code):
        s = make_settings(tmp_path, workspace, app_databases={"loans": dsn})
        with pytest.raises(SafetyError) as err:
            resolve_database("loans", s)
        assert err.value.code == code

    def test_allowed_host(self, tmp_path, workspace):
        s = make_settings(tmp_path, workspace, app_databases={"loans": "postgresql://r@uat.qa.example.test/loans"})
        assert resolve_database("loans", s).host == "uat.qa.example.test"

    def test_missing_driver_is_reported_not_raised(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "psycopg", None)
        target = parse_database("loans", "postgresql://r@localhost/loans")
        with pytest.raises(ReadOnlyQueryError, match="uv sync --extra postgres"):
            run_readonly_postgres(target, "SELECT 1")

    def test_statement_rule_applies_before_any_connection(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "psycopg", None)  # would fail if a connection were attempted
        target = parse_database("loans", "postgresql://r@localhost/loans")
        with pytest.raises(ReadOnlyQueryError, match="single SELECT"):
            run_readonly_postgres(target, "DELETE FROM accounts")
        assert database.STATEMENT_TIMEOUT_MS == 5000


class TestCheckModel:
    def _check(self, **kw):
        return OutcomeCheck(
            description="Application is stored",
            source="database",
            query="SELECT 1 FROM applications WHERE customer = %s",
            expect=Expectation(op="exists"),
            **kw,
        )

    def test_names_exactly_one_database(self):
        assert self._check(database="loans").database == "loans"
        assert self._check(db_path="/x/app.db").db_path == "/x/app.db"
        with pytest.raises(ValidationError, match="exactly one"):
            self._check()
        with pytest.raises(ValidationError, match="exactly one"):
            self._check(database="loans", db_path="/x/app.db")

    def test_database_name_pattern(self):
        with pytest.raises(ValidationError):
            self._check(database="Loans; DROP")

    def test_other_sources_take_no_database(self):
        with pytest.raises(ValidationError, match="takes no 'database'"):
            OutcomeCheck(description="Seen", source="host", database="loans")


class TestStableVersions:
    def test_existing_sqlite_checks_hash_as_before(self, services, workspace):
        ids = build_app(services)
        register_actors(services, ids["app"])
        proposal = maker_checker_proposal(services, ids)
        for key, cs in _standard_checks(workspace / "app.db").items():
            proposal = _with_checks(proposal, key, cs)
        first = services.processes.propose_process(ids["app"], proposal, HUMAN, 0.8, "r")
        process = services.repo.get_process(first["process"]["id"])
        content = BusinessProcessEngine._content(process)
        checks = [c["check"] for st in content["steps"] for c in st["postconditions"] if c["check"]]
        assert len(checks) == 3 and all("db_path" in c and "database" not in c and "when" not in c for c in checks)
        again = services.processes.propose_process(ids["app"], proposal, HUMAN, 0.8, "r")
        assert again["created"] is False and again["process"]["version"] == 1
