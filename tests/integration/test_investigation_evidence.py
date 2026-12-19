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
