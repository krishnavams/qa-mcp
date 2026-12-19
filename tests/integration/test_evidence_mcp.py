"""The evidence tools over MCP: in-process client, structured errors, masking of results."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from mcp import Client

from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.server import create_server
from tests.conftest import make_settings
from tests.unit.test_defect_evidence import PNG, WEBM, Scenario, write

EVIDENCE_TOOLS = {
    "get_defect_evidence",
    "get_artifact_manifest",
    "export_defect_evidence_zip",
    "ingest_evidence",
    "check_evidence_completeness",
    "get_evidence_storage_report",
    "cleanup_evidence",
}


def data(result) -> dict:
    assert not result.is_error, result.content
    return result.structured_content


@pytest.fixture
def server(tmp_path, workspace):
    settings = make_settings(tmp_path, workspace)
    mcp, svc = create_server(settings, SQLiteKnowledgeRepository(settings.db_path))
    return mcp, svc


async def test_tools_are_registered_with_honest_annotations(server):
    mcp, _ = server
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert set(tools) >= EVIDENCE_TOOLS
    for name in ("get_defect_evidence", "get_artifact_manifest", "check_evidence_completeness"):
        assert tools[name].annotations.read_only_hint is True
    assert tools["cleanup_evidence"].annotations.destructive_hint is True
    assert tools["cleanup_evidence"].annotations.open_world_hint is False  # nothing leaves the machine
    assert tools["export_defect_evidence_zip"].annotations.open_world_hint is False


async def test_host_evidence_flow_over_mcp(server, workspace):
    mcp, svc = server
    sc = Scenario(svc)
    run = sc.fail_run()
    defect = sc.defect(run)["defect"]
    video = write(workspace, "rec.webm", WEBM)
    log = write(workspace, "console.log", "boom password=hunter22 contact qa@bank.test\n")
    async with Client(mcp) as c:
        ingested = data(
            await c.call_tool(
                "ingest_evidence",
                {
                    "run_id": run["run_id"],
                    "test_case_id": run["case_id"],
                    "defect_id": defect["id"],
                    "items": [
                        {"kind": "video", "path": str(video)},
                        {"kind": "console_log", "path": str(log)},
                        {"kind": "screenshot", "path": str(write(workspace, "s.png", PNG))},
                    ],
                },
            )
        )
        assert [i["stored"] for i in ingested["items"]] == [True, True, True]
        evidence = data(await c.call_tool("get_defect_evidence", {"defect_id": defect["id"], "include_text": True}))
        by_kind = {a["kind"]: a for a in evidence["artifacts"]}
        assert by_kind["video"]["sha256"] == hashlib.sha256(WEBM).hexdigest()
        assert "hunter22" not in by_kind["console_log"]["text"] and "qa@bank.test" not in by_kind["console_log"]["text"]
        assert data(await c.call_tool("check_evidence_completeness", {"defect_id": defect["id"]}))["complete"] is True
        manifest = data(await c.call_tool("get_artifact_manifest", {"run_id": run["run_id"]}))
        assert manifest["failed_verification"] == [] and manifest["manifest"]["totals"]["count"] == 5
        exported = data(await c.call_tool("export_defect_evidence_zip", {"defect_id": defect["id"]}))
        assert Path(exported["export_path"]).is_file() and exported["artifact_count"] == 5
        storage = data(await c.call_tool("get_evidence_storage_report", {}))
        assert storage["usage"]["artifacts"] == 5
        dry = data(await c.call_tool("cleanup_evidence", {}))
        assert dry["dry_run"] is True and dry["removed"] == []
        status = data(await c.call_tool("get_server_status", {}))
        assert status["evidence"]["artifacts"] == 5


async def test_refusals_are_structured_not_stack_traces(server, workspace, tmp_path):
    mcp, svc = server
    sc = Scenario(svc)
    run = sc.fail_run()
    outside = tmp_path / "outside.webm"
    outside.write_bytes(WEBM)
    async with Client(mcp) as c:
        unknown = data(await c.call_tool("get_defect_evidence", {"defect_id": "bug_nope"}))
        assert unknown["execution_state"] == "failed" and unknown["error_code"] == "not_found"
        bad_case = data(
            await c.call_tool(
                "ingest_evidence",
                {
                    "run_id": run["run_id"],
                    "test_case_id": "tc_nope",
                    "items": [{"kind": "video", "path": str(outside)}],
                },
            )
        )
        assert bad_case["execution_state"] == "blocked" and bad_case["error_code"] == "unknown_test_case"
        refused = data(
            await c.call_tool(
                "ingest_evidence",
                {
                    "run_id": run["run_id"],
                    "test_case_id": run["case_id"],
                    "items": [{"kind": "video", "path": str(outside)}],
                },
            )
        )
        assert refused["items"][0]["stored"] is False and refused["items"][0]["error_code"] == "path_not_allowed"
        no_target = data(await c.call_tool("check_evidence_completeness", {}))
        assert no_target["execution_state"] == "blocked" and no_target["error_code"] == "invalid_arguments"
        too_many = await c.call_tool(
            "ingest_evidence",
            {
                "run_id": run["run_id"],
                "test_case_id": run["case_id"],
                "items": [{"kind": "video", "path": str(outside)}] * 26,
            },
        )
        assert too_many.is_error  # input schema caps a call at 25 items
