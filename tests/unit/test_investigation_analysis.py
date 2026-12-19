"""Evidence intelligence (stage 3): inventory, timeline, classified findings, gaps, trust, idempotency."""

from __future__ import annotations

import json

import pytest

from coded_autonomous_qa.engines.evidence import HostEvidenceItem
from coded_autonomous_qa.investigation.models import (
    EvidenceRef,
    Finding,
    FindingKind,
    RecordKind,
)
from coded_autonomous_qa.investigation.models import InvestigationState as S
from coded_autonomous_qa.investigation.orchestrator import InvestigationEngine
from coded_autonomous_qa.knowledge.models import ArtifactSource, Defect, EvidenceKind
from coded_autonomous_qa.server import Services
from tests.unit.test_defect_evidence import PNG, WEBM, Scenario, write

CONSOLE = "log: started\nerror: Failed to load resource: 500 on /api/pay\nuncaught: TypeError at app.js:3\n"
BACKEND = (
    "2026-01-01T10:00:09Z INFO  req-77 later in file but earlier in time\n"
    "2026-01-01T10:00:12Z ERROR req-77 payment service timeout\n"
    "2026-01-01T10:00:05Z ERROR req-77 earliest event\n"
)


def item(path, kind, **kw):
    return HostEvidenceItem(kind=EvidenceKind(kind), path=str(path), **kw)


@pytest.fixture
def world(services: Services, workspace):
    sc = Scenario(services)
    run = sc.fail_run()
    defect = sc.defect(run)["defect"]
    return sc, run, defect, services.investigator, workspace


def analyse(eng: InvestigationEngine, defect_id: str, **kw):
    inv, _ = eng.start(defect_id, **kw)
    return eng.analyse(inv.id)


def findings(out) -> list[Finding]:
    return [Finding.model_validate(f) for f in out["record"].payload["findings"]]


def ingest(svc, run, workspace, defect, **files):
    items = [item(write(workspace, name, data), kind) for name, (kind, data) in files.items()]
    return svc.evidence.ingest(run["run_id"], run["case_id"], items, defect_id=defect["id"])


def test_failing_step_is_an_observed_fact_with_a_step_reference(world):
    _, _, defect, eng, _ = world
    out = analyse(eng, defect["id"])
    facts = [f for f in findings(out) if f.kind is FindingKind.OBSERVED_FACT]
    step_fact = next(f for f in facts if f.rule == "failing_step")
    assert "Expected dashboard but error banner shown" in step_fact.statement
    assert step_fact.refs[0].type == "step"
    assert out["investigation"].state is S.ANALYSING
    assert out["record"].payload["failing_error"].startswith("Expected dashboard")


def test_every_finding_obeys_the_classification_rules_and_refs_resolve(world, workspace):
    sc, run, defect, eng, ws = world
    ingest(sc.svc, run, ws, defect, **{"c.log": ("console_log", CONSOLE), "b.log": ("backend_log", BACKEND)})
    out = analyse(eng, defect["id"])
    steps = {r.step_id for r in sc.svc.repo.list_step_results(run["run_id"])}
    for f in findings(out):
        if f.kind in (FindingKind.OBSERVED_FACT, FindingKind.INFERENCE):
            assert f.refs, f
        if f.kind is FindingKind.UNKNOWN:
            assert f.impact
        for ref in f.refs:
            if ref.type == "artifact":
                sc.svc.repo.get_artifact(ref.id)  # exists
            if ref.type == "step":
                assert ref.id in steps
    assert not [f for f in findings(out) if f.kind is FindingKind.HYPOTHESIS]  # none until root-cause analysis


def test_model_rejects_unsupported_claims():
    with pytest.raises(ValueError):
        Finding(kind=FindingKind.OBSERVED_FACT, statement="no evidence")
    with pytest.raises(ValueError):
        Finding(kind=FindingKind.INFERENCE, statement="x", refs=[EvidenceRef(type="run", id="r")])  # no rule
    with pytest.raises(ValueError):
        Finding(kind=FindingKind.UNKNOWN, statement="gap")  # no impact
    with pytest.raises(ValueError):
        Finding(
            kind=FindingKind.OBSERVED_FACT,
            statement="x",
            refs=[EvidenceRef(type="run", id="r")],
            trust="host_supplied",
        )


def test_host_supplied_content_is_never_an_observed_fact(world):
    sc, run, defect, eng, ws = world
    ingest(sc.svc, run, ws, defect, **{"c.log": ("console_log", CONSOLE), "b.log": ("backend_log", BACKEND)})
    fs = findings(analyse(eng, defect["id"]))
    from_host = [f for f in fs if f.trust == "host_supplied"]
    assert from_host and all(f.kind is FindingKind.INFERENCE and f.rule == "host_supplied_content" for f in from_host)
    assert any("TypeError at app.js:3" in f.statement for f in from_host)
    assert not any(f.kind is FindingKind.OBSERVED_FACT and "TypeError" in f.statement for f in fs)


def test_timeline_is_chronological_and_untimed_entries_are_kept_apart(world):
    sc, run, defect, eng, ws = world
    ingest(sc.svc, run, ws, defect, **{"c.log": ("console_log", CONSOLE), "b.log": ("backend_log", BACKEND)})
    payload = analyse(eng, defect["id"])["record"].payload
    times = [e["at"] for e in payload["timeline"]]
    assert times == sorted(times) and all(times)
    backend = [e["summary"] for e in payload["timeline"] if e["source"] == "backend_log"]
    assert backend[0].endswith("earliest event") and backend[-1].endswith("payment service timeout")
    assert {e["source"] for e in payload["untimed"]} == {"console"}  # console lines carry no time: not guessed
    assert all(e["at"] is None for e in payload["untimed"])
    assert payload["timeline"][0]["source"] in ("run", "backend_log", "step")


def test_missing_evidence_is_listed_with_its_impact(world):
    _, _, defect, eng, _ = world
    out = analyse(eng, defect["id"])
    payload = out["record"].payload
    missing = {m["kind"]: m for m in payload["missing_evidence"]}
    assert missing["screenshot"]["affects_conclusions"] is True and "image" in missing["screenshot"]["impact"]
    assert missing["video"]["status"] == "not_supplied"
    unknowns = [f for f in findings(out) if f.kind is FindingKind.UNKNOWN]
    assert any("cause of the failure is not established" in f.statement for f in unknowns)
    assert payload["summary"]["missing_kinds"]


def test_pixels_are_inventoried_but_flagged_as_not_interpreted(world):
    sc, run, defect, eng, ws = world
    ingest(sc.svc, run, ws, defect, **{"s.png": ("screenshot", PNG), "v.webm": ("video", WEBM)})
    out = analyse(eng, defect["id"])
    inv = {i["kind"]: i for i in out["record"].payload["inventory"]}
    assert inv["video"]["interpreted"] is False and inv["screenshot"]["verification"] == "ok"
    assert any("not interpreted" in f.statement for f in findings(out) if f.kind is FindingKind.UNKNOWN)


def test_secrets_in_stored_text_never_reach_findings_or_timeline(world):
    sc, run, defect, eng, _ = world
    raw = b"error: call failed Authorization: Bearer abc123tokenvalue user qa@bank.test password=hunter22\n"
    art = sc.svc.ctx.artifacts.add_bytes(
        raw,
        suffix=".log",
        run_id=run["run_id"],
        test_case_id=run["case_id"],
        kind=EvidenceKind.CONSOLE_LOG,
        source=ArtifactSource.SERVER,
        capture_engine="coded-browser",
        redacted=False,
    )
    sc.svc.repo.link_defect_artifacts(defect["id"], [art.id])
    blob = json.dumps(analyse(eng, defect["id"])["record"].payload)
    for secret in ("abc123tokenvalue", "hunter22", "qa@bank.test"):
        assert secret not in blob
    assert "call failed" in blob  # the useful part survives


def test_corrupt_artifact_is_reported_and_not_used(world):
    sc, run, defect, eng, ws = world
    ingest(sc.svc, run, ws, defect, **{"c.log": ("console_log", CONSOLE)})
    art = next(a for a in sc.svc.repo.list_artifacts(run_id=run["run_id"]) if a.kind is EvidenceKind.CONSOLE_LOG)
    sc.svc.ctx.artifacts.resolve(art).write_text("error: tampered\n")
    out = analyse(eng, defect["id"])
    blob = json.dumps(out["record"].payload["findings"])
    assert "tampered" not in blob and "TypeError" not in blob
    assert any("failed integrity verification" in f.statement for f in findings(out) if f.kind is FindingKind.UNKNOWN)
    assert next(i for i in out["record"].payload["inventory"] if i["artifact_id"] == art.id)["verification"] != "ok"


def test_analysis_is_idempotent_and_new_evidence_appends_history(world):
    sc, run, defect, eng, ws = world
    inv, _ = eng.start(defect["id"])
    first = eng.analyse(inv.id)
    again = eng.analyse(inv.id)
    assert first["created"] and not again["created"] and again["record"].id == first["record"].id
    ingest(sc.svc, run, ws, defect, **{"c.log": ("console_log", CONSOLE)})
    changed = eng.analyse(inv.id)
    assert changed["created"] and changed["record"].id != first["record"].id
    ids = [r.id for r in sc.svc.repo.list_investigation_records(inv.id, RecordKind.ANALYSIS)]
    assert ids == [first["record"].id, changed["record"].id]  # history preserved
    assert eng.get(inv.id).summary["analysis_record_id"] == changed["record"].id


def test_no_execution_evidence_ends_inconclusive_not_completed(services: Services):
    d = services.repo.save_defect(Defect(title="Analysis-only defect", environment="qa", signature="sig-none"))
    inv, _ = services.investigator.start(d.id)
    out = services.investigator.analyse(inv.id)
    assert out["investigation"].state is S.INCONCLUSIVE and out["investigation"].error_code == "no_usable_evidence"
    assert any("no recorded execution" in f.statement for f in findings(out))


def test_duplicate_occurrences_are_compared(services: Services):
    sc = Scenario(services)
    first, second = sc.fail_run(), sc.fail_run()
    services.bugs.create_defect_report(first["run_id"])
    defect = services.bugs.create_defect_report(second["run_id"])["defect"]
    out = analyse(services.investigator, defect["id"])
    comp = out["record"].payload["occurrence_comparison"]
    assert len(comp) == 2 and sum(c["is_target"] for c in comp) == 1 and all(c["same_error_as_target"] for c in comp)
    rule = [f for f in findings(out) if f.rule == "recurring_identical_failure"]
    assert rule and len(rule[0].refs) == 2


def test_later_states_return_the_recorded_analysis_without_rerunning(world):
    _, _, defect, eng, _ = world
    inv, _ = eng.start(defect["id"])
    first = eng.analyse(inv.id)
    eng.transition(inv.id, S.DIAGNOSING)
    after = eng.analyse(inv.id)
    assert after["record"].id == first["record"].id and after["investigation"].state is S.DIAGNOSING


def test_timeline_pagination(world):
    _, _, defect, eng, _ = world
    inv, _ = eng.start(defect["id"])
    eng.analyse(inv.id)
    page = eng.timeline(inv.id, 0, 1)
    rest = eng.timeline(inv.id, 1, 100)
    assert len(page["entries"]) == 1 and page["total"] == len(page["entries"]) + len(rest["entries"])
    assert rest["untimed"] == []
