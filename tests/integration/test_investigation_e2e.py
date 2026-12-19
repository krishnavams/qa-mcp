"""Stage 9: one synthetic investigation through every tool over MCP, plus recovery, discovery mode and inventory."""

from __future__ import annotations

import asyncio
import http.server
import importlib.util
import re
import threading
from pathlib import Path

import pytest
from mcp import Client

from coded_autonomous_qa.config import BrowserSettings, EvidenceSettings, PermissionMode
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import StepStatus
from coded_autonomous_qa.server import Services, create_server
from tests.conftest import make_settings
from tests.integration.evidence_support import BEARER, COOKIE, SECRET, _chromium, login_steps, run_cases
from tests.integration.test_investigation_evidence import DENIED, FixableSite
from tests.unit.investigation_support import ERROR, failed_defect, host_report, safe_steps

needs_browser = pytest.mark.skipif(
    importlib.util.find_spec("playwright") is None, reason="playwright not installed (uv sync --extra playwright)"
)
INVESTIGATION_TOOLS = (
    "start_bug_investigation",
    "get_investigation",
    "get_investigation_timeline",
    "plan_bug_reproduction",
    "run_bug_reproduction",
    "analyse_root_cause",
    "generate_regression_test",
    "verify_regression_test",
    "export_investigation_report",
)


def data(result) -> dict:
    assert not result.is_error, result.content
    return result.structured_content


def browser_settings(tmp_path, workspace):
    s = make_settings(
        tmp_path,
        workspace,
        automation_engine="playwright",
        browser=BrowserSettings(name="chromium", executable_path=_chromium(), action_timeout_ms=5000),
        evidence=EvidenceSettings(),
    )
    s.ensure_dirs()
    return s


def every_stored_byte(settings) -> bytes:
    """Database, audit log and every artifact (trace archives unpacked) as searchable bytes."""
    import zipfile

    chunks = []
    for path in Path(settings.data_dir).rglob("*"):
        if not path.is_file():
            continue
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                chunks += [z.read(n) for n in z.namelist()]
        elif path.suffix.lower() not in (".png", ".webm"):
            chunks.append(path.read_bytes())
    return b"\n".join(chunks)


@needs_browser
async def test_every_tool_end_to_end_with_a_real_browser_and_no_secret_left_behind(tmp_path, workspace, monkeypatch):
    monkeypatch.setenv("CODED_QA_SECRET_UNIT_PW", SECRET)

    class Site(FixableSite):
        fixed = False

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://localhost:{srv.server_port}"
    settings = browser_settings(tmp_path, workspace)
    mcp, svc = create_server(settings, SQLiteKnowledgeRepository(settings.db_path))
    try:
        # Playwright's sync API cannot run on the event loop: drive the original run from a worker thread.
        out = await asyncio.to_thread(
            run_cases, svc, base, ("Login is denied", login_steps("${secret:UNIT_PW}", DENIED))
        )
        defect = svc.bugs.create_defect_report(out["run_id"])["defect"]
        async with Client(mcp) as c:
            registered = {t.name for t in (await c.list_tools()).tools}
            assert set(INVESTIGATION_TOOLS) <= registered
            started = data(await c.call_tool("start_bug_investigation", {"defect_id": defect["id"]}))
            inv = started["investigation_id"]
            assert started["investigation_state"] == "analysing" and started["analysis_summary"]["findings"]
            assert data(await c.call_tool("get_investigation", {"investigation_id": inv}))["analysis"]["inventory"]
            timeline = data(await c.call_tool("get_investigation_timeline", {"investigation_id": inv}))
            assert timeline["total"] >= 2

            planned = data(await c.call_tool("plan_bug_reproduction", {"investigation_id": inv}))
            assert planned["execution_state"] == "planned" and SECRET not in str(planned)
            repro = data(await c.call_tool("run_bug_reproduction", {"investigation_id": inv}))
            assert repro["reproduction"]["outcome"] == "reproduced" and repro["investigation_state"] == "diagnosing"

            rc = data(await c.call_tool("analyse_root_cause", {"investigation_id": inv}))
            assert rc["root_cause_established"] is False  # a failing assertion alone never confirms a cause

            prop = data(await c.call_tool("generate_regression_test", {"investigation_id": inv}))
            assert prop["execution_state"] == "requires_approval"
            refused = data(
                await c.call_tool(
                    "verify_regression_test", {"investigation_id": inv, "approval_id": prop["approval_id"]}
                )
            )
            assert refused["error_code"] == "approval_not_granted"  # the model cannot approve its own proposal
            svc.execution.decide_approval(prop["approval_id"], True, "tester")  # the human, out of band

            args = {"investigation_id": inv, "approval_id": prop["approval_id"]}
            unfixed = data(await c.call_tool("verify_regression_test", args))
            assert unfixed["verification"]["verdict"] == "still_reproducible"
            Site.fixed = True  # the operator's change, outside QA-MCP
            fixed = data(await c.call_tool("verify_regression_test", {**args, "new_attempt": True}))
            assert fixed["verification"]["verdict"] == "not_reproducible_after_change"
            assert fixed["investigation_state"] == "completed"

            report = data(await c.call_tool("export_investigation_report", {"investigation_id": inv}))
            md = report["markdown"]
            assert report["report_version"] == 1 and "not_reproducible_after_change" in md
            assert "No root cause is established" in md  # the verification did not turn a candidate into a cause
            final = data(await c.call_tool("get_investigation", {"investigation_id": inv}))
            assert final["investigation_state"] == "completed"
            states = [e["to_state"] for e in final["events"] if e["kind"] == "transition"]
            assert states[0] == "analysing" and states[-1] == "completed" and "awaiting_test_approval" in states

        run_ids = {out["run_id"]} | {
            r["run_id"] for r in (repro["reproduction"], unfixed["verification"], fixed["verification"])
        }
        assert len(run_ids) == 4  # original + reproduction + two verification attempts, never reused
        audited = {a["tool"] for a in svc.repo.list_audit(500)}
        assert set(INVESTIGATION_TOOLS) <= audited
        stored = every_stored_byte(settings)
        for secret in (SECRET, BEARER, COOKIE):
            assert secret.encode() not in stored, secret
        assert svc.evidence.cleanup(dry_run=False)["removed"] == []
    finally:
        srv.shutdown()


def test_an_interrupted_investigation_resumes_in_a_new_process(tmp_path, workspace):
    settings = make_settings(tmp_path, workspace)
    settings.ensure_dirs()
    first = Services(settings, SQLiteKnowledgeRepository(settings.db_path))
    defect = failed_defect(first, safe_steps())
    eng = first.investigator
    inv, _ = eng.start(defect["id"])
    plan = eng.plan_reproduction(inv.id)["record"].payload
    assert eng.run_reproduction(inv.id)["awaiting_host"]  # the run exists and waits for the host
    first.repo.close()

    second = Services(settings, SQLiteKnowledgeRepository(settings.db_path))  # a new process, same database
    again = second.investigator
    assert again.get(inv.id).state.value == "reproducing"
    point = again.resume_point(inv.id)
    assert point["next_stage"] != "analysis" and "analysis" in point["completed_stages"]
    runs = len(second.repo.list_runs(limit=200))
    assert again.run_reproduction(inv.id)["awaiting_host"]  # resumes the same run, starts no second one
    assert len(second.repo.list_runs(limit=200)) == runs
    host_report(
        second, plan["plan_id"], [*[(StepStatus.PASSED, None)] * (len(plan["actions"]) - 1), (StepStatus.FAILED, ERROR)]
    )
    done = again.run_reproduction(inv.id)
    assert done["record"].payload["outcome"] == "reproduced" and done["investigation"].state.value == "diagnosing"
    assert [e.seq for e in again.events(inv.id)] == sorted(e.seq for e in again.events(inv.id))


async def test_discovery_mode_runs_analysis_but_never_execution(tmp_path, workspace):
    settings = make_settings(tmp_path, workspace, PermissionMode.DISCOVERY)
    mcp, svc = create_server(settings, SQLiteKnowledgeRepository(settings.db_path))
    settings.permission_mode = PermissionMode.EXECUTION
    defect = failed_defect(svc, safe_steps())  # the failing run is recorded before the server drops to discovery
    settings.permission_mode = PermissionMode.DISCOVERY
    runs = len(svc.repo.list_runs(limit=200))
    async with Client(mcp) as c:
        inv = data(await c.call_tool("start_bug_investigation", {"defect_id": defect["id"]}))["investigation_id"]
        assert (
            data(await c.call_tool("analyse_root_cause", {"investigation_id": inv}))["root_cause_established"] is False
        )
        assert data(await c.call_tool("plan_bug_reproduction", {"investigation_id": inv}))["reproduction_plan"]
        assert data(await c.call_tool("export_investigation_report", {"investigation_id": inv}))["report_version"] == 1
        for name, args in (
            ("run_bug_reproduction", {"investigation_id": inv}),
            ("verify_regression_test", {"investigation_id": inv, "approval_id": "apr_x"}),
        ):
            out = data(await c.call_tool(name, args))
            assert out["execution_state"] == "blocked", (name, out)
    assert len(svc.repo.list_runs(limit=200)) == runs  # nothing executed


def test_tool_documentation_lists_every_investigation_tool_with_its_tier():
    docs = (Path(__file__).parents[2] / "docs" / "tools.md").read_text()
    for name in INVESTIGATION_TOOLS:
        assert re.search(rf"`{name}`", docs), name
    tiers = dict(re.findall(r"`(\w+_(?:reproduction|regression_test))`.*?\b(discovery|execution)\b", docs))
    assert tiers.get("run_bug_reproduction") == "execution" and tiers.get("verify_regression_test") == "execution"
    assert tiers.get("plan_bug_reproduction") == "discovery" and tiers.get("generate_regression_test") == "discovery"
