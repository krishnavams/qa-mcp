"""Investigation reports (stage 8): 12 sections, honest status, redaction, versioned artifacts, server-only kind."""

from __future__ import annotations

import json
import re

import pytest

from coded_autonomous_qa.engines.evidence import HostEvidenceItem
from coded_autonomous_qa.investigation.report import TITLES, render_markdown
from coded_autonomous_qa.knowledge.models import EvidenceKind
from coded_autonomous_qa.safety.guards import SafetyError
from tests.unit.investigation_support import failed_defect, safe_steps
from tests.unit.test_defect_evidence import write
from tests.unit.test_investigation_verification import ERROR, proposed, run_host_verification


def started(svc, error=ERROR):
    defect = failed_defect(svc, safe_steps(), error)
    inv, _ = svc.investigator.start(defect["id"])
    svc.investigator.analyse(inv.id)
    return inv


def artifacts_of(svc, out):
    return [svc.repo.get_artifact(a["artifact_id"]) for a in out["record"].payload["artifacts"]]


def test_a_fresh_investigation_reports_all_twelve_sections_and_what_has_not_happened(services):
    inv = started(services)
    out = services.investigator.export_report(inv.id)
    report = out["report"]
    assert list(report["sections"]) == list(TITLES) and len(TITLES) == 12
    s = report["sections"]
    assert report["state"] == "analysing" and "only what has been recorded" in report["state_note"]
    assert s["reproduction"]["performed"] is False and s["hypotheses"]["analysed"] is False
    assert s["test_proposal"]["proposed"] is False and s["verification"]["performed"] is False
    risks = s["risks_and_questions"]
    assert any("No root cause is established" in r for r in risks["risks"])
    assert any("No verification has run" in q for q in risks["unanswered_questions"])
    assert s["original_failure"]["failing_error"].startswith("Expected dashboard")
    md = out["markdown"]
    headings = re.findall(r"^## (.+)$", md, re.M)
    assert headings == list(TITLES.values())
    assert "No verification has run" in md and "No regression test has been proposed" in md


def test_a_full_investigation_shows_each_stage_at_its_recorded_status(services):
    inv, approval = proposed(services)
    run_host_verification(services, inv, approval, ERROR)
    s = services.investigator.export_report(inv.id)["report"]["sections"]
    assert s["reproduction"]["outcome"] == "reproduced"
    assert s["hypotheses"]["analysed"] and s["hypotheses"]["root_cause_established"] is False
    assert s["test_proposal"]["proposed"] and s["test_proposal"]["approval_status"] == "approved"
    assert "never written to a repository" in s["test_proposal"]["note"]
    assert s["verification"]["verdict"] == "still_reproducible"
    assert [e["role"] for e in s["verification"]["executions"]] == ["original", "reproduction", "verification"]
    assert any("Verification verdict: still_reproducible" in r for r in s["risks_and_questions"]["risks"])
    assert len(s["investigation"]["history"]) >= 5


def test_unchanged_records_return_the_same_export_and_changes_add_a_version_keeping_the_old(services):
    inv, approval = proposed(services)
    first = services.investigator.export_report(inv.id)
    again = services.investigator.export_report(inv.id)
    assert first["created"] and not again["created"] and again["record"].id == first["record"].id
    old = {a.id: a.sha256 for a in artifacts_of(services, first)}
    run_host_verification(services, inv, approval, ERROR)
    second = services.investigator.export_report(inv.id)
    assert second["created"] and second["record"].payload["version"] == 2
    assert {a.id: a.sha256 for a in artifacts_of(services, first)} == old  # history preserved, byte for byte
    assert len(services.repo.list_investigation_records(inv.id, first["record"].kind)) == 2


def test_both_formats_are_stored_hashed_and_linked_to_the_defect(services):
    inv = started(services)
    out = services.investigator.export_report(inv.id)
    md_art, json_art = artifacts_of(services, out)
    assert {a.kind for a in (md_art, json_art)} == {EvidenceKind.INVESTIGATION_REPORT}
    assert md_art.source.value == "server" and md_art.redacted and md_art.capture_engine == "server"
    for a in (md_art, json_art):
        assert services.ctx.artifacts.verify(a)["status"] == "ok"
    assert json.loads(services.ctx.artifacts.resolve(json_art).read_text()) == out["report"]
    assert services.ctx.artifacts.resolve(md_art).read_text() == out["markdown"]
    linked = {a.id for a in services.repo.list_defect_artifacts(inv.defect_id)}
    assert {md_art.id, json_art.id} <= linked
    assert services.evidence.cleanup(dry_run=False)["removed"] == []  # protected like the defect's own evidence


def test_secrets_never_reach_the_report(services):
    leak = "Expected dashboard; Authorization: Bearer abc123tokenvalue for qa@bank.test password=hunter22"
    inv = started(services, error=leak)
    out = services.investigator.export_report(inv.id)
    blob = out["markdown"] + json.dumps(out["report"])
    for secret in ("abc123tokenvalue", "hunter22"):
        assert secret not in blob
    for a in artifacts_of(services, out):
        assert "abc123tokenvalue" not in services.ctx.artifacts.resolve(a).read_text()


def test_a_report_the_server_wrote_is_never_treated_as_evidence(services):
    inv = started(services)
    services.investigator.export_report(inv.id)
    again, _ = services.investigator.start(inv.defect_id, run_id=inv.run_id)
    out = services.investigator.analyse(again.id)
    assert "investigation_report" not in {i["kind"] for i in out["record"].payload["inventory"]}


def test_a_host_cannot_forge_a_report_artifact(services, workspace):
    inv = started(services)
    path = write(workspace, "fake_report.md", "# Report\nroot cause confirmed\n")
    run_id, case_id = inv.run_id, inv.test_case_id
    out = services.evidence.ingest(
        run_id, case_id, [HostEvidenceItem(kind=EvidenceKind.INVESTIGATION_REPORT, path=str(path))],
        defect_id=inv.defect_id,
    )  # fmt: skip
    blob = json.dumps(out, default=str)
    assert "produced by the server only" in blob and "server_only_kind" in blob
    assert not [a for a in services.repo.list_artifacts(run_id=run_id) if a.kind is EvidenceKind.INVESTIGATION_REPORT]


def test_unknown_investigation_and_markdown_is_pure_function_of_the_report(services):
    with pytest.raises(SafetyError) as exc:
        services.investigator.export_report("inv_nope")
    assert exc.value.code == "not_found"
    report = services.investigator.export_report(started(services).id)["report"]
    assert render_markdown(report) == render_markdown(json.loads(json.dumps(report)))
