"""Business process tools over MCP: registration, schemas, annotations, audit and masking."""

from __future__ import annotations

import re

import pytest
from mcp import Client

from coded_autonomous_qa.business.models import Condition, KnowledgeOrigin, OutcomeCheck, ScenarioKind
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import StepStatus
from coded_autonomous_qa.server import create_server
from tests.conftest import make_settings
from tests.unit.business_support import build_app, maker_checker_proposal, register_actors

BUSINESS_TOOLS = {
    "register_business_actor": True,  # name -> may write (not read-only)
    "list_business_actors": False,
    "propose_business_process": True,
    "derive_business_process": True,
    "get_business_process": False,
    "list_business_processes": False,
    "generate_business_scenarios": True,
    "verify_business_outcome": True,
    "record_business_check_result": True,
    "get_business_acceptance": False,
    "export_business_report": True,
}

BUSINESS_PROMPTS = {
    "business_process_discovery": {"app_id": "app_x"},
    "business_scenario_testing": {"process_id": "proc_x"},
    "business_failure_investigation": {"run_id": "run_x"},
}
BUSINESS_RESOURCES = {
    "qa://processes/{process_id}",
    "qa://runs/{run_id}/acceptance",
    "qa://applications/{app_id}/business-report",
}


OUTCOME_TOOLS = {"verify_business_outcome", "record_business_check_result", "get_business_acceptance"}


def data(result) -> dict:
    assert not result.is_error, result.content
    return result.structured_content


@pytest.fixture
def server(tmp_path, workspace):
    settings = make_settings(tmp_path, workspace)
    return create_server(settings, SQLiteKnowledgeRepository(settings.db_path))


async def test_business_tools_are_registered_with_schemas_and_annotations(server):
    mcp, _ = server
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        templates = {t.uri_template for t in (await c.list_resource_templates()).resource_templates}
    for name, writes in BUSINESS_TOOLS.items():
        t = tools[name]
        assert t.annotations.read_only_hint is (not writes), name
        assert t.annotations.destructive_hint is False and t.annotations.open_world_hint is False, name
        assert t.description
    proposal = tools["propose_business_process"].input_schema
    assert {"app_id", "process", "origin", "confidence", "rationale"} <= set(proposal["required"])
    assert set(proposal["properties"]["origin"]["enum"]) == {"host_inferred", "human_declared"}
    actor = tools["register_business_actor"].input_schema["properties"]
    assert "login_ref" in actor and "permissions" in actor and "forbidden" in actor
    assert "qa://applications/{app_id}/processes" in templates


async def test_process_lifecycle_over_mcp_is_audited_and_never_verified(server):
    mcp, svc = server
    ids = build_app(svc)
    async with Client(mcp) as c:
        for name, role in (("Maker", "Loan officer"), ("Checker", "Credit manager")):
            actor = data(
                await c.call_tool(
                    "register_business_actor",
                    {
                        "app_id": "Loans QA",
                        "name": name,
                        "role": role,
                        "origin": "human_declared",
                        "confidence": 0.7,
                        "login_ref": name.upper(),
                    },
                )
            )
            assert actor["execution_state"] == "recorded" and actor["actor"]["login_ref"] == name.upper()
        proposal = maker_checker_proposal(svc, ids).model_dump()
        stored = data(
            await c.call_tool(
                "propose_business_process",
                {
                    "app_id": ids["app"],
                    "process": proposal,
                    "origin": "human_declared",
                    "confidence": 0.7,
                    "rationale": "REQ-LOAN-7",
                },
            )
        )
        pid = stored["process"]["id"]
        assert stored["process"]["status"] == "inferred"
        got = data(await c.call_tool("get_business_process", {"process_id": pid}))
        assert got["knowledge"]["claims_verified"] == 0 and got["mermaid_states"]
        wf = svc.repo.list_workflows(ids["app"])[0]
        derived = data(await c.call_tool("derive_business_process", {"app_id": ids["app"], "workflow_id": wf.id}))
        assert derived["process"]["origin"] == "discovered" and derived["unknowns"]
        listed = data(await c.call_tool("list_business_processes", {"app_id": ids["app"]}))
        assert len(listed["processes"]) == 2
        actors = data(await c.call_tool("list_business_actors", {"app_id": ids["app"]}))
        assert {a["name"] for a in actors["actors"]} == {"Maker", "Checker"}

        bad = data(
            await c.call_tool(
                "propose_business_process",
                {
                    "app_id": ids["app"],
                    "process": {**proposal, "steps": [{**proposal["steps"][0], "screen_id": "scr_nope"}]},
                    "origin": "host_inferred",
                    "confidence": 0.5,
                    "rationale": "guess",
                },
            )
        )
        assert bad["execution_state"] == "blocked" and bad["error_code"] == "invalid_reference"
        missing = data(await c.call_tool("get_business_process", {"process_id": "proc_nope"}))
        assert missing["error_code"] == "not_found"
        resources = await c.read_resource(f"qa://applications/{ids['app']}/processes")
        assert "Loan application approval" in resources.contents[0].text
    audited = {e["tool"] for e in svc.repo.list_audit(100)}
    assert (
        set(BUSINESS_TOOLS) - {"generate_business_scenarios", "export_business_report", *OUTCOME_TOOLS} <= audited
    )  # audited elsewhere


async def test_business_scenarios_over_mcp_are_planned_audited_and_gated(server):
    mcp, svc = server
    ids = build_app(svc)
    register_actors(svc, ids["app"])
    pid = svc.processes.propose_process(
        ids["app"], maker_checker_proposal(svc, ids), KnowledgeOrigin.HUMAN_DECLARED, 0.8, "REQ-LOAN-7"
    )["process"]["id"]
    async with Client(mcp) as c:
        tool = next(t for t in (await c.list_tools()).tools if t.name == "generate_business_scenarios")
        assert tool.annotations.read_only_hint is False and tool.annotations.destructive_hint is False
        schema = tool.input_schema
        assert schema["required"] == ["process_id"]
        kinds = schema["properties"]["kinds"]["anyOf"][0]["items"]
        enum = kinds.get("enum") or schema["$defs"][kinds["$ref"].split("/")[-1]]["enum"]
        assert set(enum) == {k.value for k in ScenarioKind}
        out = data(
            await c.call_tool(
                "generate_business_scenarios",
                {"process_id": pid, "kinds": ["positive", "maker_checker"], "max_per_kind": 2},
            )
        )
        assert out["execution_state"] == "planned" and out["requires_approval"] is True
        assert {s["kind"] for s in out["scenarios"]} == {"positive", "maker_checker"}
        positive = next(s for s in out["scenarios"] if s["kind"] == "positive")
        # secret NAMES survive output masking; no value is ever part of a scenario
        assert any("MAKER_USERNAME" in t for t in positive["test_data"])
        run = data(await c.call_tool("execute_test_plan", {"plan_id": out["plan_id"]}))
        assert run["execution_state"] == "requires_approval" and run["flagged_steps"]
        missing = data(await c.call_tool("generate_business_scenarios", {"process_id": "proc_nope"}))
        assert missing["error_code"] == "not_found"
        bad = await c.call_tool("generate_business_scenarios", {"process_id": pid, "kinds": ["lottery"]})
        assert bad.is_error or bad.structured_content.get("error_code") == "validation_error"
    assert svc.repo.list_runs(ids["app"]) == []
    assert "generate_business_scenarios" in {e["tool"] for e in svc.repo.list_audit(100)}


async def test_business_outcome_tools_over_mcp(server):
    mcp, svc = server
    ids = build_app(svc)
    register_actors(svc, ids["app"])
    proposal = maker_checker_proposal(svc, ids)
    letter = OutcomeCheck(description="The customer is sent an approval letter", source="host")
    steps = [
        st.model_copy(
            update={"postconditions": [*st.postconditions, Condition(description=letter.description, check=letter)]}
        )
        if st.key == "approve"
        else st
        for st in proposal.steps
    ]
    pid = svc.processes.propose_process(
        ids["app"], proposal.model_copy(update={"steps": steps}), KnowledgeOrigin.HUMAN_DECLARED, 0.8, "REQ"
    )["process"]["id"]
    out = svc.scenarios.generate(pid, [ScenarioKind.POSITIVE])
    first = svc.execution.start_run(out["plan_id"])
    svc.execution.decide_approval(first["approval_id"], True, "tester")
    rid = svc.execution.start_run(out["plan_id"], approval_id=first["approval_id"])["run_id"]
    checker = svc.repo.get_test_case(out["scenarios"][0]["test_case_ids"][-1])
    check_id = checker.context["outcome_checks"][0]["id"]
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        record = tools["record_business_check_result"].input_schema
        assert set(record["required"]) == {"run_id", "test_case_id", "check_id", "verdict"}
        assert set(record["properties"]["verdict"]["enum"]) == {"accepted", "rejected"}
        early = data(await c.call_tool("verify_business_outcome", {"run_id": rid}))
        assert early["execution_state"] == "blocked" and early["error_code"] == "run_not_finished"
        for r in svc.repo.list_step_results(rid):
            svc.execution.record_step_result(rid, r.step_id, StepStatus.PASSED, "browser", actual="ok")
        acc = data(await c.call_tool("get_business_acceptance", {"run_id": rid}))
        assert acc["execution_outcome"] == "passed" and acc["business_acceptance"]["verdict"] == "unverified"
        args = {"run_id": rid, "test_case_id": checker.id, "check_id": check_id}
        held = data(await c.call_tool("record_business_check_result", {**args, "verdict": "accepted", "note": "seen"}))
        assert held["business_acceptance"]["verdict"] == "unverified"  # the host's word never accepts
        no = data(await c.call_tool("record_business_check_result", {**args, "verdict": "rejected"}))
        assert no["business_acceptance"]["verdict"] == "rejected"
        bad = await c.call_tool("record_business_check_result", {**args, "verdict": "blocked"})
        assert bad.is_error or bad.structured_content.get("error_code") == "validation_error"
        again = data(await c.call_tool("verify_business_outcome", {"run_id": rid}))
        assert again["business_acceptance"]["verdict"] == "rejected"
        missing = data(await c.call_tool("get_business_acceptance", {"run_id": "run_nope"}))
        assert missing["error_code"] == "not_found"
        defect = data(await c.call_tool("create_defect_report", {"run_id": rid}))["defect"]
        assert defect["category"] == "business" and defect["business_outcome_id"]
        started = data(await c.call_tool("start_bug_investigation", {"defect_id": defect["id"]}))
        assert started["business_context"]["verdict"] == "rejected"
        assert started["business_context"]["independently_rejected"] is False  # only the host said so
        rc = data(await c.call_tool("analyse_root_cause", {"investigation_id": started["investigation_id"]}))
        assert rc["classification"] == "unverified_hypothesis" and rc["root_cause_established"] is False
        assert all(h["classification"] == "unverified_hypothesis" for h in rc["hypotheses"])
    assert {e["tool"] for e in svc.repo.list_audit(200)} >= OUTCOME_TOOLS


async def test_business_prompts_and_resources_are_registered_and_name_only_real_tools(server):
    mcp, _ = server
    async with Client(mcp) as c:
        tools = {t.name for t in (await c.list_tools()).tools}
        prompts = {p.name for p in (await c.list_prompts()).prompts}
        templates = {t.uri_template for t in (await c.list_resource_templates()).resource_templates}
        texts = {
            name: (await c.get_prompt(name, args)).messages[0].content.text for name, args in BUSINESS_PROMPTS.items()
        }
    assert set(BUSINESS_PROMPTS) <= prompts and templates >= BUSINESS_RESOURCES
    for name, text in texts.items():
        named = {
            w for w in re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", text) if w in tools or w.startswith(("get_", "list_"))
        }
        assert named and named <= tools, (name, named - tools)
        assert "approve" in text or name == "business_process_discovery"
    assert "never approve on their behalf" in texts["business_scenario_testing"]
    assert "Never retry a submission, payment or approval step" in texts["business_scenario_testing"]


async def test_business_reports_over_mcp(server, workspace):
    mcp, svc = server
    ids = build_app(svc)
    register_actors(svc, ids["app"])
    pid = svc.processes.propose_process(
        ids["app"], maker_checker_proposal(svc, ids), KnowledgeOrigin.HUMAN_DECLARED, 0.8, "REQ-LOAN-7"
    )["process"]["id"]
    svc.scenarios.generate(pid, [ScenarioKind.POSITIVE])
    async with Client(mcp) as c:
        process = (await c.read_resource(f"qa://processes/{pid}")).contents[0]
        report = (await c.read_resource(f"qa://applications/{ids['app']}/business-report")).contents[0]
        out = data(await c.call_tool("export_business_report", {"app_id": ids["app"], "html": True}))
    assert process.mime_type == "text/markdown" and "flowchart LR" in process.text
    assert "Loan application approval (v1)" in report.text and "| positive | 1 | 0 | - | 0 |" in report.text
    assert out["summary"]["scenarios_planned"] == 1 and out["summary"]["scenarios_evaluated"] == 0
    assert out["html_path"].endswith(".html") and out["html_path"].startswith(str(svc.settings.data_dir))
    assert svc.repo.list_audit(tool="export_business_report")
