"""Evidence intelligence over a real Playwright failure, and the investigation tools over MCP."""

from __future__ import annotations

import http.server
import importlib.util
import threading

import pytest
from mcp import Client

from coded_autonomous_qa.investigation.models import FindingKind
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.server import create_server
from tests.conftest import make_settings
from tests.integration.evidence_support import SECRET, Handler, login_steps, make_services, run_cases
from tests.unit.test_defect_evidence import Scenario

DENIED = "verify 'Access denied' is shown"
needs_browser = pytest.mark.skipif(
    importlib.util.find_spec("playwright") is None, reason="playwright not installed (uv sync --extra playwright)"
)


@pytest.fixture
def site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_port}"
    srv.shutdown()


@needs_browser
def test_real_failure_is_analysed_from_server_captured_artifacts(tmp_path, workspace, site):
    svc = make_services(tmp_path, workspace)
    out = run_cases(svc, site, ("Login is denied", login_steps("pw-1234", DENIED)))
    defect = svc.bugs.create_defect_report(out["run_id"])["defect"]
    inv, _ = svc.investigator.start(defect["id"])
    res = svc.investigator.analyse(inv.id)
    payload = res["record"].payload
    fs = [f for f in payload["findings"]]
    facts = [f for f in fs if f["kind"] == FindingKind.OBSERVED_FACT]
    assert any("boom on load" in f["statement"] for f in facts)  # console error, server-captured => a fact
    assert any(f["rule"] == "failing_step" for f in facts)
    assert all(f["trust"] == "server_captured" for f in facts)
    kinds = {i["kind"] for i in payload["inventory"]}
    assert {"video", "playwright_trace", "har", "console_log", "network_log", "dom_snapshot", "screenshot"} <= kinds
    assert all(i["verification"] == "ok" for i in payload["inventory"])
    assert payload["completeness"]["complete"] is True
    times = [e["at"] for e in payload["timeline"]]
    assert times == sorted(times) and {"run", "step"} <= {e["source"] for e in payload["timeline"]}
    assert any(e["source"] == "console" for e in payload["untimed"])  # no time in a console log: not placed
    assert any("not interpreted" in f["statement"] for f in fs if f["kind"] == "unknown")
    assert res["investigation"].state.value == "analysing"


@needs_browser
def test_typed_secret_never_appears_in_the_analysis(tmp_path, workspace, site, monkeypatch):
    monkeypatch.setenv("CODED_QA_SECRET_UNIT_PW", SECRET)
    svc = make_services(tmp_path, workspace)
    out = run_cases(svc, site, ("Login with secret", login_steps("${secret:UNIT_PW}", DENIED)))
    defect = svc.bugs.create_defect_report(out["run_id"])["defect"]
    inv, _ = svc.investigator.start(defect["id"])
    res = svc.investigator.analyse(inv.id)
    assert SECRET not in str(res["record"].payload)
    assert res["record"].payload["completeness"]["kinds"]["video"]["status"] == "disabled_by_policy"
    assert any(m["kind"] == "video" and not m["affects_conclusions"] for m in res["record"].payload["missing_evidence"])


def data(result) -> dict:
    assert not result.is_error, result.content
    return result.structured_content


async def test_investigation_tools_over_mcp(tmp_path, workspace):
    settings = make_settings(tmp_path, workspace)
    mcp, svc = create_server(settings, SQLiteKnowledgeRepository(settings.db_path))
    sc = Scenario(svc)
    run = sc.fail_run()
    defect = sc.defect(run)["defect"]
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert {"start_bug_investigation", "get_investigation", "get_investigation_timeline"} <= set(tools)
        assert tools["get_investigation"].annotations.read_only_hint is True
        assert tools["get_investigation_timeline"].annotations.read_only_hint is True
        assert tools["start_bug_investigation"].annotations.open_world_hint is False

        started = data(await c.call_tool("start_bug_investigation", {"defect_id": defect["id"]}))
        assert started["investigation_state"] == "analysing" and started["created"] is True
        assert started["analysis_summary"]["findings"]["observed_fact"] >= 1
        again = data(await c.call_tool("start_bug_investigation", {"defect_id": defect["id"]}))
        assert again["investigation_id"] == started["investigation_id"] and again["created"] is False

        got = data(await c.call_tool("get_investigation", {"investigation_id": started["investigation_id"]}))
        assert got["resume_point"]["next_stage"] == "reproduction_plan" and got["events"][0]["to_state"] == "pending"
        assert {f["kind"] for f in got["analysis"]["findings"]} >= {"observed_fact", "unknown"}
        page = data(
            await c.call_tool(
                "get_investigation_timeline", {"investigation_id": started["investigation_id"], "limit": 1}
            )
        )
        assert len(page["entries"]) == 1 and page["total"] >= 2

        for name, args, code in (
            ("start_bug_investigation", {"defect_id": "bug_nope"}, "not_found"),
            ("start_bug_investigation", {"defect_id": defect["id"], "run_id": "run_nope"}, "unknown_run"),
            ("get_investigation", {"investigation_id": "inv_nope"}, "not_found"),
            ("get_investigation_timeline", {"investigation_id": "inv_nope"}, "not_found"),
        ):
            out = data(await c.call_tool(name, args))
            assert out["execution_state"] == "blocked" and out["error_code"] == code, (name, out)
        bad = await c.call_tool(
            "get_investigation_timeline", {"investigation_id": started["investigation_id"], "limit": 9999}
        )
        assert bad.is_error  # schema bound
    audited = [a for a in svc.repo.list_audit(50) if a["tool"].endswith("investigation")]
    assert audited


# ----------------------------------------------------------------------------- stage 4: reproduction
@needs_browser
def test_real_reproduction_is_a_separate_execution_with_its_own_evidence(tmp_path, workspace, site):
    svc = make_services(tmp_path, workspace)
    out = run_cases(svc, site, ("Login is denied", login_steps("pw-1234", DENIED)))
    defect = svc.bugs.create_defect_report(out["run_id"])["defect"]
    original = {a.id: a.sha256 for a in svc.repo.list_artifacts(run_id=out["run_id"])}
    inv, _ = svc.investigator.start(defect["id"])
    plan = svc.investigator.plan_reproduction(inv.id)["record"].payload
    assert plan["requires_approval"] is False and plan["blockers"] == []

    done = svc.investigator.run_reproduction(inv.id)
    rec = done["record"].payload
    assert rec["outcome"] == "reproduced" and rec["same_failure"] is True
    assert rec["run_id"] not in (None, out["run_id"]) and rec["engine_mode"] == "direct"
    assert "independently_verified" in rec["verification_levels"]  # the server itself drove the browser
    assert {"video", "playwright_trace", "har", "console_log", "screenshot"} <= set(rec["evidence"]["kinds"])
    assert rec["evidence"]["complete"] is True
    assert done["investigation"].state.value == "diagnosing"

    repro_arts = svc.repo.list_artifacts(run_id=rec["run_id"])
    assert repro_arts and all(a.run_id == rec["run_id"] for a in repro_arts)
    linked = {a.id for a in svc.repo.list_defect_artifacts(defect["id"])}
    assert {a.id for a in repro_arts} <= linked  # protected like the defect's own evidence
    assert svc.evidence.cleanup(dry_run=False)["removed"] == []
    assert {a.id: a.sha256 for a in svc.repo.list_artifacts(run_id=out["run_id"])} == original  # history intact
    after = svc.repo.get_defect(defect["id"])
    assert len(after.occurrences) == 1 and after.run_ids == [out["run_id"]]
    runs = [r for r in svc.repo.list_runs(limit=50) if r.plan_id == plan["plan_id"]]
    assert len(runs) == 1  # never retried


@needs_browser
def test_real_state_changing_reproduction_needs_the_approval_before_any_browser_starts(tmp_path, workspace, site):
    from coded_autonomous_qa.knowledge.models import StepAction as A
    from tests.integration.evidence_support import step

    svc = make_services(tmp_path, workspace)
    steps = [step(A.FILL, "Username", "qa@bank.test"), step(A.CLICK, "Submit")]  # no such control: fails the same way
    out = run_cases(svc, site, ("Submit fails", steps))
    defect = svc.bugs.create_defect_report(out["run_id"])["defect"]
    inv, _ = svc.investigator.start(defect["id"])
    plan = svc.investigator.plan_reproduction(inv.id)["record"].payload
    assert plan["requires_approval"] and plan["assessments"][-1]["classification"] == "state_changing"
    waiting = svc.investigator.run_reproduction(inv.id)
    assert waiting["awaiting_approval"] and not [
        r for r in svc.repo.list_runs(limit=50) if r.plan_id == plan["plan_id"]
    ]
    svc.execution.decide_approval(plan["approval_id"], True, "tester")
    done = svc.investigator.run_reproduction(inv.id, plan["approval_id"])
    assert done["record"].payload["outcome"] in ("reproduced", "inconclusive")
    assert done["record"].payload["run_id"] != out["run_id"]


async def test_reproduction_tools_over_mcp(tmp_path, workspace):
    from coded_autonomous_qa.config import PermissionMode
    from tests.unit.investigation_support import failed_defect, host_report, risky_steps_for_tests

    settings = make_settings(tmp_path, workspace)
    mcp, svc = create_server(settings, SQLiteKnowledgeRepository(settings.db_path))
    defect = failed_defect(svc, risky_steps_for_tests())
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert tools["plan_bug_reproduction"].annotations.read_only_hint is False
        assert tools["run_bug_reproduction"].annotations.destructive_hint is True
        started = data(await c.call_tool("start_bug_investigation", {"defect_id": defect["id"]}))
        inv_id = started["investigation_id"]
        planned = data(await c.call_tool("plan_bug_reproduction", {"investigation_id": inv_id}))
        assert planned["execution_state"] == "requires_approval" and planned["approval_id"]
        assert planned["reproduction_plan"]["requires_approval"] is True
        assert "qa@bank.test" not in str(planned)  # literal inputs are never echoed

        gated = data(await c.call_tool("run_bug_reproduction", {"investigation_id": inv_id}))
        assert gated["execution_state"] == "requires_approval" and gated["approval_id"] == planned["approval_id"]
        assert "approve" in gated["message"]
        pending = data(await c.call_tool("list_pending_approvals", {}))
        assert any(a["id"] == planned["approval_id"] for a in pending["approvals"])

        svc.execution.decide_approval(planned["approval_id"], True, "tester")  # the human, out of band
        running = data(
            await c.call_tool(
                "run_bug_reproduction", {"investigation_id": inv_id, "approval_id": planned["approval_id"]}
            )
        )
        assert (
            running["execution_state"] == "awaiting_host_execution" and running["investigation_state"] == "reproducing"
        )

        host_report(svc, planned["reproduction_plan"]["plan_id"], _errors(planned))
        finished = data(
            await c.call_tool(
                "run_bug_reproduction", {"investigation_id": inv_id, "approval_id": planned["approval_id"]}
            )
        )
        assert finished["reproduction"]["outcome"] == "reproduced" and finished["investigation_state"] == "diagnosing"

        other = failed_defect(svc, risky_steps_for_tests())
        started2 = data(await c.call_tool("start_bug_investigation", {"defect_id": other["id"]}))
        data(await c.call_tool("plan_bug_reproduction", {"investigation_id": started2["investigation_id"]}))
        svc.settings.permission_mode = PermissionMode.DISCOVERY
        blocked = data(await c.call_tool("run_bug_reproduction", {"investigation_id": started2["investigation_id"]}))
        assert blocked["execution_state"] == "blocked" and blocked["error_code"] == "discovery_only"
        assert (
            data(await c.call_tool("run_bug_reproduction", {"investigation_id": "inv_nope"}))["error_code"]
            == "not_found"
        )
        none = data(await c.call_tool("run_bug_reproduction", {"investigation_id": inv_id}))
        assert none["execution_state"] != "failed"  # finished result is returned idempotently, even in discovery
    assert [a for a in svc.repo.list_audit(100) if a["tool"] == "run_bug_reproduction"]


def _errors(planned: dict) -> list:
    from coded_autonomous_qa.knowledge.models import StepStatus
    from tests.unit.investigation_support import ERROR

    n = len(planned["reproduction_plan"]["actions"])
    return [*([(StepStatus.PASSED, None)] * (n - 1)), (StepStatus.FAILED, ERROR)]


async def test_root_cause_tool_over_mcp(tmp_path, workspace):
    from tests.unit.investigation_support import failed_defect, safe_steps

    settings = make_settings(tmp_path, workspace)
    mcp, svc = create_server(settings, SQLiteKnowledgeRepository(settings.db_path))
    defect = failed_defect(svc, safe_steps())
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert tools["analyse_root_cause"].annotations.destructive_hint is False
        assert tools["analyse_root_cause"].annotations.open_world_hint is False
        inv_id = data(await c.call_tool("start_bug_investigation", {"defect_id": defect["id"]}))["investigation_id"]
        out = data(await c.call_tool("analyse_root_cause", {"investigation_id": inv_id}))
        assert (
            out["root_cause_established"] is False
            and "No root cause is established" in out["status_message"] + out["message"]
        )
        assert out["investigation_state"] == "diagnosing"
        again = data(await c.call_tool("analyse_root_cause", {"investigation_id": inv_id}))
        assert again["created"] is False and again["hypotheses_record_id"] == out["hypotheses_record_id"]
        bad = data(
            await c.call_tool(
                "analyse_root_cause",
                {"investigation_id": inv_id, "host_hypotheses": [{"description": "x", "status": "confirmed"}]},
            )
        )
        assert bad["rejected_host_input"] and bad["root_cause_established"] is False
        too_many = data(
            await c.call_tool(
                "analyse_root_cause", {"investigation_id": inv_id, "host_hypotheses": [{"description": "x"}] * 11}
            )
        )
        assert too_many["error_code"] == "too_many_hypotheses"
        assert (
            data(await c.call_tool("analyse_root_cause", {"investigation_id": "inv_nope"}))["error_code"] == "not_found"
        )
    assert [a for a in svc.repo.list_audit(100) if a["tool"] == "analyse_root_cause"]


async def test_regression_test_tool_over_mcp(tmp_path, workspace, capsys):
    from coded_autonomous_qa import cli
    from tests.unit.investigation_support import failed_defect, safe_steps

    pages = workspace / "pages"
    pages.mkdir()
    (pages / "login_page.py").write_text(
        'class LoginPage:\n    def __init__(self, page):\n        self.sign_in = "#signin"\n'
    )
    settings = make_settings(tmp_path, workspace, pom_dirs=[pages], test_dirs=[workspace])
    mcp, svc = create_server(settings, SQLiteKnowledgeRepository(settings.db_path))
    svc.explorer.index_existing_poms([str(pages)])
    defect = failed_defect(svc, safe_steps())
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert tools["generate_regression_test"].annotations.destructive_hint is False
        assert tools["generate_regression_test"].annotations.open_world_hint is False
        inv_id = data(await c.call_tool("start_bug_investigation", {"defect_id": defect["id"]}))["investigation_id"]
        early = data(await c.call_tool("generate_regression_test", {"investigation_id": inv_id}))
        assert early["error_code"] == "diagnosis_required"
        data(await c.call_tool("analyse_root_cause", {"investigation_id": inv_id}))
        out = data(await c.call_tool("generate_regression_test", {"investigation_id": inv_id}))
        assert (
            out["execution_state"] == "requires_approval"
            and out["approval_id"]
            and "coded-qa approve" in out["message"]
        )
        assert out["investigation_state"] == "awaiting_test_approval"
        assert (
            out["proposal"]["origin"] == "server"
            and "page.locator(loginpage.sign_in).click()" in out["proposal"]["code"]
        )
        pending = data(await c.call_tool("list_pending_approvals", {}))
        assert any(a["id"] == out["approval_id"] and a["subject_type"] == "test_proposal" for a in pending["approvals"])
        bad = data(
            await c.call_tool(
                "generate_regression_test",
                {"investigation_id": inv_id, "host_test": {"code": "import os\n\n\ndef test_x():\n    pass\n"}},
            )
        )
        assert bad["error_code"] == "invalid_host_test"
        # the human reviews exactly what would be approved
        cli._show_proposal(svc, svc.repo.get_approval(out["approval_id"]))
        shown = capsys.readouterr().out
        assert "proposed code" in shown and "nothing is written" in shown and "LoginPage" in shown
        svc.execution.decide_approval(out["approval_id"], True, "tester")
        approved = data(await c.call_tool("generate_regression_test", {"investigation_id": inv_id}))
        assert approved["approval_status"] == "approved" and approved["created"] is False
    assert not (workspace / "test_regression_login_flow.py").exists()
    assert [a for a in svc.repo.list_audit(100) if a["tool"] == "generate_regression_test"]


# ----------------------------------------------------------------------------- stage 7: verification
class FixableSite(Handler):
    """The operator's change: once `fixed` is set (outside QA-MCP) the page shows the expected message."""

    fixed = False

    def do_GET(self):
        if self.path.startswith("/api/ping") or not type(self).fixed:
            return super().do_GET()
        from tests.integration import evidence_support as es

        body = es.LOGIN.replace("'Welcome ' + document.getElementById('username').value", "'Access denied'").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@needs_browser
def test_full_lifecycle_with_a_real_browser_and_an_operator_fix(tmp_path, workspace):
    class Site(FixableSite):
        fixed = False

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://localhost:{srv.server_port}"
    try:
        svc = make_services(tmp_path, workspace)
        out = run_cases(svc, base, ("Login is denied", login_steps("pw-1234", DENIED)))
        defect = svc.bugs.create_defect_report(out["run_id"])["defect"]
        eng = svc.investigator
        inv, _ = eng.start(defect["id"])
        assert eng.plan_reproduction(inv.id)["record"].payload["requires_approval"] is False
        repro = eng.run_reproduction(inv.id)["record"].payload
        assert repro["outcome"] == "reproduced"
        eng.analyse_root_cause(inv.id)
        proposal = eng.generate_regression_test(inv.id)
        assert proposal["investigation"].state.value == "awaiting_test_approval"
        with pytest.raises(Exception) as exc:  # no approval, no verification
            eng.verify_regression_test(inv.id, proposal["approval"].id)
        assert getattr(exc.value, "code", "") == "approval_not_granted"
        svc.execution.decide_approval(proposal["approval"].id, True, "tester")
        original = {a.id: a.sha256 for a in svc.repo.list_artifacts(run_id=out["run_id"])}

        before = eng.verify_regression_test(inv.id, proposal["approval"].id)["record"].payload  # not fixed yet
        assert before["verdict"] == "still_reproducible" and before["engine_mode"] == "direct"

        Site.fixed = True  # the operator changes the system under test, outside QA-MCP
        after = eng.verify_regression_test(inv.id, proposal["approval"].id, new_attempt=True)
        p = after["record"].payload
        assert p["verdict"] == "not_reproducible_after_change" and after["investigation"].state.value == "completed"
        assert p["baseline_reproduced"] is True and p["evidence"]["complete"] is True
        roles = {e["role"]: e["run_id"] for e in p["executions"]}
        assert len({out["run_id"], roles["reproduction"], roles["verification"], before["run_id"]}) == 4
        # a passing case keeps only what the retention policy keeps; the comparison says what is no longer there
        assert "screenshot" in p["executions"][2]["evidence_kinds"]
        assert any("missing from the verification" in n for n in p["notes"])
        assert {a.id: a.sha256 for a in svc.repo.list_artifacts(run_id=out["run_id"])} == original
        assert len(svc.repo.get_defect(defect["id"]).occurrences) == 1
        assert svc.evidence.cleanup(dry_run=False)["removed"] == []  # every run's evidence is protected
        again = eng.verify_regression_test(inv.id, proposal["approval"].id)
        assert again["record"].id == after["record"].id and again["created"] is False
    finally:
        srv.shutdown()


async def test_verify_regression_test_over_mcp(tmp_path, workspace):
    from coded_autonomous_qa.knowledge.models import StepStatus
    from tests.unit.investigation_support import ERROR, failed_defect, host_report, safe_steps

    settings = make_settings(tmp_path, workspace)
    mcp, svc = create_server(settings, SQLiteKnowledgeRepository(settings.db_path))
    defect = failed_defect(svc, safe_steps())
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert tools["verify_regression_test"].annotations.destructive_hint is True
        assert tools["verify_regression_test"].annotations.read_only_hint is False
        inv_id = data(await c.call_tool("start_bug_investigation", {"defect_id": defect["id"]}))["investigation_id"]
        early = data(await c.call_tool("verify_regression_test", {"investigation_id": inv_id, "approval_id": "apr_x"}))
        assert early["execution_state"] == "blocked" and early["error_code"] == "proposal_required"
        data(await c.call_tool("analyse_root_cause", {"investigation_id": inv_id}))
        prop = data(await c.call_tool("generate_regression_test", {"investigation_id": inv_id}))
        pending = data(
            await c.call_tool(
                "verify_regression_test", {"investigation_id": inv_id, "approval_id": prop["approval_id"]}
            )
        )
        assert pending["error_code"] == "approval_not_granted"
        svc.execution.decide_approval(prop["approval_id"], True, "tester")
        started = data(
            await c.call_tool(
                "verify_regression_test", {"investigation_id": inv_id, "approval_id": prop["approval_id"]}
            )
        )
        assert started["execution_state"] == "awaiting_host_execution" and started["verification_run_id"]
        plan_id = svc.repo.get_run(started["verification_run_id"]).plan_id
        n = len(svc.repo.get_test_case(svc.repo.get_plan(plan_id).test_case_ids[0]).steps)
        host_report(svc, plan_id, [(StepStatus.PASSED, None)] * (n - 1) + [(StepStatus.FAILED, ERROR)])
        done = data(
            await c.call_tool(
                "verify_regression_test", {"investigation_id": inv_id, "approval_id": prop["approval_id"]}
            )
        )
        assert done["verification"]["verdict"] == "still_reproducible"  # same failure; no baseline is needed to say so
        assert done["verification"]["executions"][1]["outcome"] == "not_performed"
        assert [e["role"] for e in done["verification"]["executions"]] == ["original", "reproduction", "verification"]
    assert [a for a in svc.repo.list_audit(100) if a["tool"] == "verify_regression_test"]


async def test_export_report_tool_over_mcp(tmp_path, workspace):
    from tests.unit.investigation_support import failed_defect, safe_steps

    settings = make_settings(tmp_path, workspace)
    mcp, svc = create_server(settings, SQLiteKnowledgeRepository(settings.db_path))
    defect = failed_defect(svc, safe_steps())
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert tools["export_investigation_report"].annotations.destructive_hint is False
        assert tools["export_investigation_report"].annotations.open_world_hint is False
        inv_id = data(await c.call_tool("start_bug_investigation", {"defect_id": defect["id"]}))["investigation_id"]
        out = data(await c.call_tool("export_investigation_report", {"investigation_id": inv_id}))
        assert out["report_version"] == 1 and out["created"] is True and len(out["artifacts"]) == 2
        assert {a["format"] for a in out["artifacts"]} == {"markdown", "json"}
        assert len(out["sections"]) == 12 and "## 12. Remaining risks and unanswered questions" in out["markdown"]
        assert all(len(a["sha256"]) == 64 for a in out["artifacts"])
        again = data(await c.call_tool("export_investigation_report", {"investigation_id": inv_id}))
        assert again["created"] is False and again["content_hash"] == out["content_hash"]
        missing = data(await c.call_tool("export_investigation_report", {"investigation_id": "inv_nope"}))
        assert missing["error_code"] == "not_found"
    assert [a for a in svc.repo.list_audit(100) if a["tool"] == "export_investigation_report"]
