"""Engine honesty: Selenium never claims video/trace/HAR; backend logs reach failed Playwright cases, redacted."""

from __future__ import annotations

import http.server
import threading

import pytest

from coded_autonomous_qa.config import EvidenceSettings
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import EvidenceKind
from coded_autonomous_qa.server import Services
from tests.conftest import make_settings
from tests.integration.evidence_support import (
    SECRET,
    Handler,
    login_steps,
    make_services,
    run_cases,
)
from tests.integration.test_direct_engines import browser_settings

DENIED = "verify 'Access denied' is shown"


@pytest.fixture
def site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
def selenium_svc(tmp_path, workspace):
    pytest.importorskip("selenium")
    s = make_settings(
        tmp_path,
        workspace,
        automation_engine="selenium",
        browser=browser_settings("selenium"),
        evidence=EvidenceSettings(),
    )
    s.ensure_dirs()
    svc = Services(s, SQLiteKnowledgeRepository(s.db_path))
    probe = svc.ctx.direct_adapter("probe")
    try:
        probe.start()
    except Exception as exc:
        pytest.skip(f"selenium browser cannot start here: {str(exc).splitlines()[0]}")
    probe.stop()
    return svc


def test_selenium_captures_what_it_can_and_never_claims_the_rest(selenium_svc, site):
    svc = selenium_svc
    out = run_cases(svc, site, ("Login is denied", login_steps("pw-1234", DENIED)))
    assert out["outcome"] == "failed"
    case = out["case_ids"][0]
    stored = {a.kind.value for a in svc.repo.list_artifacts(run_id=out["run_id"], test_case_id=case)}
    assert {"screenshot", "dom_snapshot", "console_log", "environment_metadata", "reproduction_steps"} <= stored
    assert not stored & {"video", "playwright_trace", "har"}  # never fabricated
    comp = svc.evidence.completeness(run_id=out["run_id"])["cases"][0]
    for kind in ("video", "playwright_trace", "har"):
        assert comp["kinds"][kind]["status"] == "unsupported_by_engine", kind
    assert comp["kinds"]["console_log"]["status"] == "captured"
    gaps = {k: v for k, v in comp["kinds"].items() if v["status"] in ("missing", "corrupt")}
    assert comp["complete"] is True, gaps


def test_failed_case_gets_matching_redacted_backend_log(tmp_path, workspace, site):
    pytest.importorskip("playwright")
    log = workspace / "backend.log"
    svc = make_services(tmp_path, workspace, backend_log_file=log, backend_log_window_s=60)
    log.write_text(
        "2026-01-01T00:00:00Z INFO ancient\n"
        "2099-01-01T00:00:00Z INFO far future\n"
        f"req-abc-123 ERROR upstream failed password={SECRET} Authorization: Bearer abc123tokenvalue\n"
    )
    out = run_cases(svc, site, ("Login is denied", login_steps("pw-1234", DENIED)))
    case = out["case_ids"][0]
    arts = [
        a
        for a in svc.repo.list_artifacts(run_id=out["run_id"], test_case_id=case)
        if a.kind is EvidenceKind.BACKEND_LOG
    ]
    assert len(arts) == 1 and "by correlation id" in arts[0].summary
    text = svc.ctx.artifacts.resolve(arts[0]).read_text()
    assert "upstream failed" in text and "ancient" not in text and "far future" not in text
    assert SECRET not in text and "abc123tokenvalue" not in text
    comp = svc.evidence.completeness(run_id=out["run_id"])["cases"][0]
    assert comp["kinds"]["backend_log"]["status"] == "captured"


def test_unmatched_backend_log_is_reported_as_not_found_and_passing_cases_skip_it(tmp_path, workspace, site):
    pytest.importorskip("playwright")
    log = workspace / "backend.log"
    log.write_text("2001-01-01T00:00:00Z INFO nothing relevant\n")
    svc = make_services(tmp_path, workspace, backend_log_file=log)
    out = run_cases(svc, site, ("Login is denied", login_steps("pw-1234", DENIED)), ("Login works", login_steps()))
    failed, passed = out["case_ids"]
    cases = {c["test_case_id"]: c for c in svc.evidence.completeness(run_id=out["run_id"])["cases"]}
    assert cases[failed]["kinds"]["backend_log"]["status"] == "not_found"
    assert cases[passed]["kinds"]["backend_log"]["status"] == "not_applicable"
    assert cases[failed]["complete"] is True


def test_unconfigured_backend_logs_are_never_read(tmp_path, workspace, site):
    pytest.importorskip("playwright")
    svc = make_services(tmp_path, workspace)
    out = run_cases(svc, site, ("Login is denied", login_steps("pw-1234", DENIED)))
    comp = svc.evidence.completeness(run_id=out["run_id"])["cases"][0]
    assert comp["kinds"]["backend_log"]["status"] == "not_configured"


def test_log_outside_allowed_roots_is_a_capture_issue_not_a_failure(tmp_path, workspace, site):
    pytest.importorskip("playwright")
    outside = tmp_path / "outside.log"
    outside.write_text("req-abc-123 secret stuff\n")
    svc = make_services(tmp_path, workspace, backend_log_file=outside)
    out = run_cases(svc, site, ("Login is denied", login_steps("pw-1234", DENIED)))
    assert out["outcome"] == "failed"  # the real outcome is untouched
    issues = svc.repo.list_capture_issues(out["run_id"])
    assert any(i.stage == "backend_logs" and "outside the allowed roots" in i.message for i in issues)
    assert not [a for a in svc.repo.list_artifacts(run_id=out["run_id"]) if a.kind is EvidenceKind.BACKEND_LOG]
