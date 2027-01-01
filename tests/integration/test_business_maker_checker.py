# ruff: noqa: E501  (embedded HTML fixtures)
"""End to end: a business scenario run by the direct Playwright engine against a small synthetic maker-checker
web application with its own SQLite database. The server decides the business outcome itself from that database
(read-only) and the HAR it captured, so the verdicts here are independently verified.

The application is reference data for this test only. It has two switchable bugs: the approval is acknowledged
without writing to the database, or the account is opened for the wrong amount. Both look like a passing UI run."""

from __future__ import annotations

import html
import http.server
import importlib.util
import sqlite3
import threading
import urllib.parse
from pathlib import Path

import pytest

from coded_autonomous_qa.business.models import (
    AcceptanceVerdict,
    Condition,
    Expectation,
    HarMatch,
    KnowledgeOrigin,
    OutcomeCheck,
    ScenarioKind,
)
from coded_autonomous_qa.config import EvidenceSettings
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import (
    ControlObservation,
    EvidenceKind,
    FieldObservation,
    RuleStatus,
    ScreenObservation,
)
from coded_autonomous_qa.server import Services
from tests.conftest import make_settings
from tests.integration.test_direct_engines import browser_settings
from tests.unit.business_support import SCREENS, maker_checker_proposal, register_actors

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("playwright") is None, reason="playwright not installed (uv sync --extra playwright)"
)

USERS = {"maker1": ("Maker", "m-pass"), "checker1": ("Checker", "c-pass")}


def _page(title: str, body: str) -> bytes:
    return (
        f"<!doctype html><html><head><title>{title}</title></head><body><h1>{title}</h1>{body}</body></html>".encode()
    )


class LoanApp:
    """Synthetic maker-checker application: who may approve is decided by the server, not by the UI."""

    def __init__(self, db: Path) -> None:
        self.db = db
        self.skip_db_write = False
        self.wrong_amount = False
        self.no_validation = False
        with self._con() as con:
            con.execute(
                "CREATE TABLE applications (id INTEGER PRIMARY KEY, customer TEXT, amount NUMERIC, status TEXT, maker TEXT)"
            )
            con.execute(
                "CREATE TABLE accounts (id INTEGER PRIMARY KEY, application_id INTEGER, customer TEXT, amount NUMERIC)"
            )

    def _con(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db)

    def handler(self):
        app = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a, **k):
                pass

            def _user(self) -> str | None:
                for part in (self.headers.get("Cookie") or "").split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == "user" and v in USERS:
                        return v
                return None

            def _send(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _redirect(self, to: str, cookie: str | None = None) -> None:
                headers = {"Location": to}
                if cookie:
                    headers["Set-Cookie"] = cookie
                self._send(303, b"", headers)

            def _form(self) -> dict[str, str]:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}

            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                if url.path == "/login":
                    return self._send(
                        200,
                        _page(
                            "Login",
                            '<form method="post" action="/login"><label for="username">Username</label>'
                            '<input id="username" name="username" required>'
                            '<label for="password">Password</label><input id="password" name="password" type="password" required>'
                            '<button type="submit">Sign in</button></form>',
                        ),
                    )
                user = self._user()
                if user is None:
                    return self._redirect("/login")
                if url.path == "/loans/new":
                    limits = "" if app.no_validation else ' min="10000" max="5000000" required'
                    return self._send(
                        200,
                        _page(
                            "New loan application",
                            '<form method="post" action="/loans"><label for="customer">Customer</label>'
                            '<input id="customer" name="customer" required>'
                            '<label for="amount">Loan amount</label>'
                            f'<input id="amount" name="amount" type="number"{limits}>'
                            '<button type="submit">Submit application</button></form>',
                        ),
                    )
                if url.path == "/approvals/queue":
                    q = query.get("q", "")
                    with app._con() as con:
                        rows = con.execute(
                            "SELECT id, customer FROM applications WHERE status = 'Pending Approval' AND customer = ?",
                            (q,),
                        ).fetchall()
                    items = "".join(
                        f'<li>{html.escape(c)} <a href="/approvals/review?id={i}">Open</a></li>' for i, c in rows
                    )
                    return self._send(
                        200,
                        _page(
                            "Approval queue",
                            '<form method="get" action="/approvals/queue"><label for="q">Search</label>'
                            f'<input id="q" name="q" type="search" value="{html.escape(q)}">'
                            f'<button type="submit">Search</button></form><ul>{items}</ul>',
                        ),
                    )
                if url.path == "/approvals/review":
                    with app._con() as con:
                        row = con.execute(
                            "SELECT id, customer, amount, status FROM applications WHERE id = ?", (query.get("id"),)
                        ).fetchone()
                    if row is None:
                        return self._send(404, _page("Not found", ""))
                    i, customer, amount, status = row
                    return self._send(
                        200,
                        _page(
                            "Review application",
                            f"<p>{html.escape(customer)}: {amount}</p><p id='status'>Status: {status}</p>"
                            f'<form method="post" action="/approvals/approve"><input type="hidden" name="id" value="{i}">'
                            '<button type="submit">Approve</button></form>'
                            f'<form method="post" action="/approvals/reject"><input type="hidden" name="id" value="{i}">'
                            '<button type="submit">Reject</button></form>',
                        ),
                    )
                return self._send(404, _page("Not found", ""))

            def do_POST(self):
                url = urllib.parse.urlparse(self.path)
                form = self._form()
                if url.path == "/login":
                    name = form.get("username", "")
                    if USERS.get(name, (None, None))[1] != form.get("password"):
                        return self._send(401, _page("Login", "<p>Wrong credentials</p>"))
                    home = "/loans/new" if USERS[name][0] == "Maker" else "/approvals/queue"
                    return self._redirect(home, cookie=f"user={name}; Path=/")
                user = self._user()
                if user is None:
                    return self._redirect("/login")
                if url.path == "/loans":
                    if USERS[user][0] != "Maker":
                        return self._send(403, _page("Forbidden", "<p>Only makers create applications</p>"))
                    with app._con() as con:
                        con.execute(
                            "INSERT INTO applications (customer, amount, status, maker) VALUES (?, ?, 'Pending Approval', ?)",
                            (form.get("customer"), form.get("amount"), user),
                        )
                    return self._redirect("/approvals/queue")
                if url.path == "/approvals/approve":
                    with app._con() as con:
                        row = con.execute(
                            "SELECT id, customer, amount, maker FROM applications WHERE id = ?", (form.get("id"),)
                        ).fetchone()
                        if row is None:
                            return self._send(404, _page("Not found", ""))
                        i, customer, amount, maker = row
                        if maker == user or USERS[user][0] != "Checker":
                            return self._send(403, _page("Forbidden", "<p>You cannot approve this application</p>"))
                        if not app.skip_db_write:
                            con.execute("UPDATE applications SET status = 'Approved' WHERE id = ?", (i,))
                            opened = float(amount) + (1000 if app.wrong_amount else 0)
                            con.execute(
                                "INSERT INTO accounts (application_id, customer, amount) VALUES (?, ?, ?)",
                                (i, customer, opened),
                            )
                    return self._redirect(f"/approvals/review?id={i}")
                return self._send(404, _page("Not found", ""))

        return Handler


@pytest.fixture
def loan_app(workspace: Path):
    app = LoanApp(workspace / "loans.db")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.handler())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    app.base = f"http://localhost:{srv.server_port}"  # type: ignore[attr-defined]
    yield app
    srv.shutdown()


@pytest.fixture
def svc(tmp_path, workspace, loan_app, monkeypatch):
    for name, (role, password) in USERS.items():
        monkeypatch.setenv(f"CODED_QA_SECRET_{role.upper()}_USERNAME", name)
        monkeypatch.setenv(f"CODED_QA_SECRET_{role.upper()}_PASSWORD", password)
    s = make_settings(
        tmp_path,
        workspace,
        automation_engine="playwright",
        browser=browser_settings("playwright"),
        app_db_paths=[loan_app.db],
        evidence=EvidenceSettings(video=False, trace=False),
    )
    s.ensure_dirs()
    services = Services(s, SQLiteKnowledgeRepository(s.db_path))
    adapter = services.ctx.direct_adapter("probe")
    try:
        adapter.start()
    except Exception as exc:
        pytest.skip(f"playwright browser cannot start here: {str(exc).splitlines()[0]}")
    adapter.stop()
    return services


def _knowledge(svc, base: str) -> dict[str, str]:
    """What exploration would have recorded: the screens (at this server's address) and the observed navigation."""
    screens = {
        k: o.model_copy(update={"url": o.url.replace("http://localhost:8080", base)}) for k, o in SCREENS.items()
    }
    screens["queue"] = ScreenObservation(
        url=f"{base}/approvals/queue",
        title="Approval queue",
        screen_name="Approval queue",
        fields=[FieldObservation(name="q", label="Search", type="search")],
        controls=[ControlObservation(label="Search"), ControlObservation(label="Open", kind="link")],
        source_tool="browser+view_image",
    )
    app = svc.explorer.register_application("Loans QA", f"{base}/login")["application"]["id"]
    ids = {k: svc.explorer.record_screen_observation(app, o)["screen"]["id"] for k, o in screens.items()}
    svc.explorer.record_navigation(app, ids["login"], ids["new"], "click 'Sign in'", "browser")
    svc.explorer.record_navigation(app, ids["new"], ids["queue"], "click 'Submit application'", "browser")
    svc.explorer.record_navigation(app, ids["queue"], ids["review"], "click 'Open'", "browser")
    return {"app": app, **ids}


def _process(svc, db: Path, base: str, pending_when: str | None = None) -> str:
    ids = _knowledge(svc, base)
    register_actors(svc, ids["app"])
    proposal = maker_checker_proposal(svc, ids)

    def check(description, query, expect):
        return OutcomeCheck(
            description=description,
            source="database",
            db_path=str(db),
            query=query,
            params=["{field:customer}"],
            expect=expect,
        )

    approve_checks = [
        check(
            "Application is Approved",
            "SELECT status FROM applications WHERE customer = ?",
            Expectation(op="equals", value="Approved"),
        ),
        check(
            "Loan account opened for the requested amount",
            "SELECT amount FROM accounts WHERE customer = ?",
            Expectation(op="equals_number", value="{field:amount}", tolerance="0.01"),
        ),
        OutcomeCheck(
            description="The approval was posted and redirected",
            source="api_har",
            har=HarMatch(url_contains="/approvals/approve", method="POST", status=303),
            expect=Expectation(op="exists"),
        ),
    ]
    stored = check("Application is stored", "SELECT id FROM applications WHERE customer = ?", Expectation(op="exists"))
    submit_checks = [stored]
    if pending_when:  # an intermediate state: the checker approves it later in the same run
        pending = check(
            "Application awaits approval",
            "SELECT status FROM applications WHERE customer = ?",
            Expectation(op="equals", value="Pending Approval"),
        )
        submit_checks.append(pending.model_copy(update={"when": pending_when}))
    steps = []
    for st in proposal.steps:
        extra = {"submit": submit_checks, "approve": approve_checks}.get(st.key, [])
        conds = [Condition(description=c.description, kind="record", check=c) for c in extra]
        steps.append(st.model_copy(update={"postconditions": [*st.postconditions, *conds]}))
    proposal = proposal.model_copy(update={"steps": steps})
    return svc.processes.propose_process(ids["app"], proposal, KnowledgeOrigin.HUMAN_DECLARED, 0.8, "REQ-LOAN-7")[
        "process"
    ]["id"]


def _run(svc, pid: str, kind: ScenarioKind) -> tuple[dict, dict]:
    out = svc.scenarios.generate(pid, [kind])
    assert out["execution_state"] == "planned", out["message"]
    scenario = next(s for s in out["scenarios"] if s["kind"] == kind.value)
    assert not any("free-form step" in lim for lim in scenario["limitations"]), scenario["limitations"]
    first = svc.execution.start_run(out["plan_id"], test_case_ids=scenario["test_case_ids"])
    assert first["execution_state"] == "requires_approval"  # state-changing steps: a person approves the run
    svc.execution.decide_approval(first["approval_id"], True, "tester")
    done = svc.execution.start_run(
        out["plan_id"], test_case_ids=scenario["test_case_ids"], approval_id=first["approval_id"]
    )
    assert done["execution_state"] == "executed", done["message"]
    return scenario, done


def _outcomes(svc, run_id: str, scenario: dict):
    by_case = {o.test_case_id: o for o in svc.repo.list_business_outcomes(run_id)}
    return [by_case[c] for c in scenario["test_case_ids"]]


def test_happy_path_is_accepted_and_verifies_the_process(svc, loan_app):
    pid = _process(svc, loan_app.db, loan_app.base)
    scenario, done = _run(svc, pid, ScenarioKind.POSITIVE)
    assert done["outcome"] == "passed", done
    maker, checker = _outcomes(svc, done["run_id"], scenario)
    assert maker.verdict is AcceptanceVerdict.ACCEPTED, maker.reason
    assert checker.verdict is AcceptanceVerdict.ACCEPTED, checker.reason
    assert {c.verification.value for c in checker.checks} == {"independently_verified"}
    har = next(c for c in checker.checks if c.source.value == "api_har")
    assert har.evidence_refs and har.observed == "1 match(es)"
    kept = svc.repo.list_artifacts(
        run_id=done["run_id"], test_case_id=checker.test_case_id, kind=EvidenceKind.HAR.value
    )
    assert kept  # kept for a passing case because a check needs it
    assert done["business_acceptance"]["verdict"] == "accepted"
    assert svc.repo.get_process(pid).status is RuleStatus.VERIFIED


def test_maker_cannot_approve_own_application(svc, loan_app):
    pid = _process(svc, loan_app.db, loan_app.base)
    scenario, done = _run(svc, pid, ScenarioKind.MAKER_CHECKER)
    _setup, attempt = _outcomes(svc, done["run_id"], scenario)
    assert attempt.expects_refusal
    assert attempt.verdict is AcceptanceVerdict.ACCEPTED, attempt.reason
    with sqlite3.connect(loan_app.db) as con:
        assert con.execute("SELECT status FROM applications").fetchone()[0] == "Pending Approval"


def test_approval_acknowledged_without_db_write_is_rejected(svc, loan_app):
    loan_app.skip_db_write = True
    pid = _process(svc, loan_app.db, loan_app.base)
    scenario, done = _run(svc, pid, ScenarioKind.POSITIVE)
    assert done["outcome"] == "passed"  # the UI run looks fine ...
    _maker, checker = _outcomes(svc, done["run_id"], scenario)
    assert checker.verdict is AcceptanceVerdict.REJECTED, checker.reason  # ... the business outcome is not there
    assert done["business_acceptance"]["verdict"] == "rejected"
    proc = svc.repo.get_process(pid)
    assert proc.status is RuleStatus.REFUTED
    assert next(s for s in proc.steps if s.name == "Approve application").status is RuleStatus.REFUTED


def test_account_opened_for_the_wrong_amount_is_rejected(svc, loan_app):
    loan_app.wrong_amount = True
    pid = _process(svc, loan_app.db, loan_app.base)
    scenario, done = _run(svc, pid, ScenarioKind.POSITIVE)
    _maker, checker = _outcomes(svc, done["run_id"], scenario)
    assert checker.verdict is AcceptanceVerdict.REJECTED
    amount = next(c for c in checker.checks if c.description.startswith("Loan account"))
    assert amount.verdict is AcceptanceVerdict.REJECTED and "differs by 1000" in amount.reason
    status = next(c for c in checker.checks if c.description == "Application is Approved")
    assert status.verdict is AcceptanceVerdict.ACCEPTED


def test_business_defect_is_investigated_and_reproduced(svc, loan_app):
    loan_app.skip_db_write = True
    pid = _process(svc, loan_app.db, loan_app.base)
    scenario, done = _run(svc, pid, ScenarioKind.POSITIVE)
    assert done["outcome"] == "passed" and done["business_acceptance"]["verdict"] == "rejected"
    report = svc.bugs.create_defect_report(done["run_id"])
    defect = report["defect"]
    assert defect["category"] == "business" and defect["scenario_id"] == scenario["id"]
    inv, _ = svc.investigator.start(defect["id"])
    analysis = svc.investigator.analyse(inv.id)["record"].payload
    assert analysis["business"]["verdict"] == "rejected" and analysis["business"]["actor"] == "Checker"
    plan = svc.investigator.plan_reproduction(inv.id)["record"].payload
    assert plan["requires_approval"]  # the replay approves again: a person decides
    svc.execution.decide_approval(plan["approval_id"], True, "tester")
    repro = svc.investigator.run_reproduction(inv.id, plan["approval_id"])["record"].payload
    assert repro["outcome"] == "reproduced", repro["reason"]
    assert repro["engine_mode"] == "direct" and repro["business_verdict"] == "rejected"
    rc = svc.investigator.analyse_root_cause(inv.id)["record"].payload
    assert rc["classification"] == "probable_defect", rc["hypotheses"]
    assert rc["root_cause_established"] is False  # one independent source (the database) is not a confirmation


def test_intermediate_state_is_checked_right_after_the_case(svc, loan_app):
    pid = _process(svc, loan_app.db, loan_app.base, pending_when="after_case")
    scenario, done = _run(svc, pid, ScenarioKind.POSITIVE)
    maker, checker = _outcomes(svc, done["run_id"], scenario)
    pending = next(c for c in maker.checks if c.description == "Application awaits approval")
    assert pending.verdict is AcceptanceVerdict.ACCEPTED and pending.observed == "Pending Approval"
    assert pending.verification.value == "independently_verified"
    assert "read right after the case, before any later case ran" in pending.reason
    assert maker.verdict is checker.verdict is AcceptanceVerdict.ACCEPTED
    with sqlite3.connect(loan_app.db) as con:  # the checker did approve it afterwards
        assert con.execute("SELECT status FROM applications").fetchone()[0] == "Approved"
    again = svc.outcomes.verify(done["run_id"])  # deciding again uses the reading; it does not read the DB again
    assert again["business_acceptance"]["verdict"] == "accepted"


def test_the_same_intermediate_check_at_end_of_run_is_rejected(svc, loan_app):
    """Why 'after_case' exists: read at the end, the state the checker changed no longer holds."""
    pid = _process(svc, loan_app.db, loan_app.base, pending_when="end_of_run")
    scenario, done = _run(svc, pid, ScenarioKind.POSITIVE)
    maker, _checker = _outcomes(svc, done["run_id"], scenario)
    pending = next(c for c in maker.checks if c.description == "Application awaits approval")
    assert pending.verdict is AcceptanceVerdict.REJECTED and pending.observed == "Approved"


def _probe_verdicts(svc, pid: str, kind: ScenarioKind) -> dict[str, tuple[str, str]]:
    """Run every probe of this kind that has a check: title of the input -> (verdict, reason)."""
    out = svc.scenarios.generate(pid, [kind])
    titles = {s["test_case_ids"][0]: s["title"] for s in out["scenarios"] if s["outcome_check_count"]}
    first = svc.execution.start_run(out["plan_id"], test_case_ids=list(titles))
    svc.execution.decide_approval(first["approval_id"], True, "tester")
    done = svc.execution.start_run(out["plan_id"], test_case_ids=list(titles), approval_id=first["approval_id"])
    assert done["execution_state"] == "executed", done["message"]
    return {
        titles[o.test_case_id].split(": ", 1)[1]: (o.verdict.value, o.reason)
        for o in svc.repo.list_business_outcomes(done["run_id"])
    }


@pytest.mark.parametrize("no_validation, verdict", [(False, "accepted"), (True, "rejected")])
def test_rejected_amounts_are_judged_by_what_the_application_stored(svc, loan_app, no_validation, verdict):
    loan_app.no_validation = no_validation
    pid = _process(svc, loan_app.db, loan_app.base)

    found = _probe_verdicts(svc, pid, ScenarioKind.NEGATIVE)

    assert len(found) == 3, found  # empty, below minimum, above maximum
    assert {v for v, _ in found.values()} == {verdict}, found


def test_valid_edge_amounts_are_kept(svc, loan_app):
    pid = _process(svc, loan_app.db, loan_app.base)

    found = _probe_verdicts(svc, pid, ScenarioKind.BOUNDARY)

    assert len(found) == 2, found
    assert {v for v, _ in found.values()} == {"accepted"}, found
