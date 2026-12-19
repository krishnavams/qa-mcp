"""Root-cause analysis (stage 5): ranked hypotheses, honesty rules, untrusted host input, idempotency."""

from __future__ import annotations

import json

import pytest

from coded_autonomous_qa.investigation.models import (
    EvidenceRef,
    Hypothesis,
    HypothesisStatus,
    RecordKind,
)
from coded_autonomous_qa.investigation.models import InvestigationState as S
from coded_autonomous_qa.investigation.rootcause import RootCauseAnalyzer
from coded_autonomous_qa.knowledge.models import ArtifactSource, EvidenceKind
from coded_autonomous_qa.safety.guards import SafetyError
from tests.unit.test_investigation_analysis import BACKEND, CONSOLE, world  # noqa: F401

HAR = json.dumps(
    {
        "log": {
            "entries": [
                {
                    "startedDateTime": "2026-01-01T10:00:05Z",
                    "request": {"method": "POST", "url": "https://app.test/api/pay"},
                    "response": {"status": 500},
                }
            ]
        }
    }
)


def hyps(out) -> list[Hypothesis]:
    return [Hypothesis.model_validate(h) for h in out["record"].payload["hypotheses"]]


def by_rule(out, rule):
    return next((h for h in hyps(out) if h.rule == rule), None)


def server_artifacts(sc, run, defect, **files):
    """Evidence captured by the server itself (the only kind that can establish a fact)."""
    out = {}
    for _, (kind, data) in files.items():
        art = sc.svc.ctx.artifacts.add_bytes(
            data.encode(),
            suffix=".har" if kind == "har" else ".log",
            run_id=run["run_id"],
            test_case_id=run["case_id"],
            kind=EvidenceKind(kind),
            source=ArtifactSource.SERVER,
            capture_engine="playwright",
            redacted=False,
        )
        sc.svc.repo.link_defect_artifacts(defect["id"], [art.id])
        out[kind] = art.id
    return out


def started(world, **files):  # noqa: F811
    sc, run, defect, eng, ws = world
    server_artifacts(sc, run, defect, **files)
    inv, _ = eng.start(defect["id"])
    eng.analyse(inv.id)
    return inv, eng, sc, run, defect, ws


# ----------------------------------------------------------------------------- honesty
def test_no_causal_evidence_means_no_hypotheses_and_no_claimed_root_cause(world):  # noqa: F811
    inv, eng, *_ = started(world)
    out = eng.analyse_root_cause(inv.id)
    assert out["record"].payload["hypotheses"] == []
    assert out["record"].payload["root_cause_established"] is False
    assert "No root cause is established" in out["record"].payload["statement"]
    assert out["investigation"].state is S.DIAGNOSING


def test_console_errors_give_a_supported_but_not_confirmed_hypothesis(world):  # noqa: F811
    inv, eng, *_ = started(world, **{"c.log": ("console_log", CONSOLE)})
    out = eng.analyse_root_cause(inv.id)
    h = by_rule(out, "client_error_signal")
    assert h and h.origin == "server" and h.status is HypothesisStatus.SUPPORTED and h.confidence == "low"
    assert h.supporting and all(r.type == "artifact" for r in h.supporting)
    assert any("No reproduction was attempted" in m for m in h.missing_evidence)
    assert h.next_action and h.confidence_reason and h.score["total"] == 2
    assert not out["record"].payload["root_cause_established"]
    assert h.criteria["reproduced_in_isolated_run"] is False


def test_quoted_identifiers_in_server_hypotheses_come_from_the_evidence(world):  # noqa: F811
    inv, eng, *_ = started(world, **{"c.log": ("console_log", CONSOLE)})
    h = by_rule(eng.analyse_root_cause(inv.id), "client_error_signal")
    assert "/api/pay" in h.description  # only because it is literally in the console line


def test_hypothesis_model_refuses_unearned_status():
    base = dict(description="d", origin="server", confidence="low", confidence_reason="r", next_action="n")
    with pytest.raises(ValueError):
        Hypothesis(**base, status=HypothesisStatus.CONFIRMED, criteria={"a": True, "b": False})
    with pytest.raises(ValueError):
        Hypothesis(**base, status=HypothesisStatus.CONFIRMED)
    with pytest.raises(ValueError):
        Hypothesis(**base, status=HypothesisStatus.SUPPORTED)  # no supporting references
    with pytest.raises(ValueError):
        Hypothesis(**{**base, "origin": "model"})


# ----------------------------------------------------------------------------- confirmation criteria
def _analysis(sc, run, defect, har, backend, step_id):
    refs = lambda *r: [x.model_dump() for x in r]  # noqa: E731
    har_ref = EvidenceRef(type="artifact", id=har)
    back_ref = EvidenceRef(type="artifact", id=backend)
    step_ref = EvidenceRef(type="step", id=step_id)
    return {
        "target": {"defect_id": defect["id"], "run_id": run["run_id"], "test_case_id": run["case_id"]},
        "failing_error": "Expected dashboard but error banner shown",
        "inventory": [{"kind": "har", "verification": "ok"}, {"kind": "backend_log", "verification": "ok"}],
        "occurrence_comparison": [],
        "timeline": [],
        "untimed": [],
        "missing_evidence": [],
        "record_id": "rec_x",
        "findings": [
            {
                "kind": "inference",
                "statement": "POST /api/pay (HTTP 500) happened while the failing step ran",
                "refs": refs(har_ref, step_ref),
                "rule": "failed_request_in_failing_step_window",
                "trust": "derived",
            },
            {
                "kind": "inference",
                "statement": "Backend log lines carry the correlation id",
                "refs": refs(back_ref, step_ref),
                "rule": "backend_log_matches_correlation_id",
                "trust": "derived",
            },
        ],
    }


@pytest.fixture
def evidence(world):  # noqa: F811
    sc, run, defect, _eng, _ws = world
    arts = server_artifacts(sc, run, defect, **{"h.har": ("har", HAR), "b.log": ("backend_log", BACKEND)})
    step = sc.svc.repo.list_step_results(run["run_id"])[0].step_id
    return sc, run, defect, arts["har"], arts["backend_log"], step


def analyzer(sc):
    return RootCauseAnalyzer(sc.svc.investigator.ctx)


def test_confirmed_only_when_every_criterion_holds(evidence):
    sc, run, defect, har, backend, step = evidence
    inv, _ = sc.svc.investigator.start(defect["id"])
    analysis = _analysis(sc, run, defect, har, backend, step)
    repro = {"outcome": "reproduced", "run_id": run["run_id"]}
    out = analyzer(sc).analyse(inv, analysis, repro, [])
    h = next(Hypothesis.model_validate(x) for x in out["hypotheses"] if x["rule"] == "http_failure_near_failing_step")
    assert h.status is HypothesisStatus.CONFIRMED and all(h.criteria.values())
    assert {"har", "backend_log"} <= set(h.score["independent_kinds"]) and out["root_cause_established"]
    # each criterion on its own is necessary
    for outcome, expect in (
        ("not_reproduced", HypothesisStatus.UNVERIFIED),
        ("inconclusive", HypothesisStatus.SUPPORTED),
    ):
        out = analyzer(sc).analyse(inv, analysis, {"outcome": outcome, "run_id": run["run_id"]}, [])
        h = next(
            Hypothesis.model_validate(x) for x in out["hypotheses"] if x["rule"] == "http_failure_near_failing_step"
        )
        assert h.status is expect and not out["root_cause_established"]
    no_repro = analyzer(sc).analyse(inv, analysis, None, [])
    assert not no_repro["root_cause_established"]
    single = {**analysis, "findings": analysis["findings"][:1]}  # only one independent kind
    out = analyzer(sc).analyse(inv, single, repro, [])
    h = next(Hypothesis.model_validate(x) for x in out["hypotheses"] if x["rule"] == "http_failure_near_failing_step")
    assert h.status is HypothesisStatus.SUPPORTED and h.criteria["two_independent_evidence_kinds"] is False


def test_a_not_reproduced_failure_ranks_intermittent_and_contradicts_the_rest(evidence):
    sc, run, defect, har, backend, step = evidence
    inv, _ = sc.svc.investigator.start(defect["id"])
    out = analyzer(sc).analyse(
        inv, _analysis(sc, run, defect, har, backend, step), {"outcome": "not_reproduced", "run_id": run["run_id"]}, []
    )
    hs = [Hypothesis.model_validate(x) for x in out["hypotheses"]]
    inter = next(h for h in hs if h.rule == "intermittent_or_environment")
    assert inter.status is HypothesisStatus.SUPPORTED and inter.criteria["claim_derived_by_rule"] is False
    assert hs[0].id == inter.id  # supported outranks rejected
    assert all(h.status is HypothesisStatus.UNVERIFIED for h in hs if h.rule != "intermittent_or_environment")
    assert all(h.contradicting for h in hs if h.rule != "intermittent_or_environment")


# ----------------------------------------------------------------------------- host input is untrusted
def host(description, supporting=(), **kw):
    return {"description": description, "supporting_refs": list(supporting), **kw}


def test_host_hypothesis_is_validated_unverified_and_capped_at_supported(world):  # noqa: F811
    inv, eng, sc, _run, defect, _ws = started(world, **{"c.log": ("console_log", CONSOLE)})
    art = next(a for a in sc.svc.repo.list_defect_artifacts(defect["id"]) if a.kind.value == "console_log")
    good = host("The page raised a TypeError after the 500 on `/api/pay`", [{"type": "artifact", "id": art.id}])
    out = eng.analyse_root_cause(inv.id, [good])
    mine = next(h for h in hyps(out) if h.origin == "host")
    assert mine.status is HypothesisStatus.SUPPORTED and mine.rule is None
    assert mine.criteria["claim_derived_by_rule"] is False
    assert out["record"].payload["rejected_host_input"] == []


@pytest.mark.parametrize(
    ("item", "needle"),
    [
        (host("Caused by `/api/refund` failing", []), "not found in the cited evidence"),
        (host("A NullPointerException was thrown", []), "not found in the cited evidence"),
        (host("x", [{"type": "artifact", "id": "art_does_not_exist"}]), "does not exist"),
        (host("x", [{"type": "step", "id": "stp_unknown"}]), "no result in this investigation"),
        (host("x", [{"type": "run", "id": "run_other"}]), "does not belong"),
        ({**host("x"), "status": "confirmed"}, "fields not accepted from the host"),
        ({**host("x"), "confidence": "high"}, "fields not accepted from the host"),
        ({"description": ""}, "description must be"),
        ({"nodescription": 1}, "malformed"),
    ],
)
def test_bad_host_input_is_rejected_with_a_reason_and_never_ranked(world, item, needle):  # noqa: F811
    inv, eng, *_ = started(world, **{"c.log": ("console_log", CONSOLE)})
    out = eng.analyse_root_cause(inv.id, [item])
    payload = out["record"].payload
    assert not [h for h in hyps(out) if h.origin == "host"]
    assert len(payload["rejected_host_input"]) == 1 and needle in payload["rejected_host_input"][0]["reason"]
    assert payload["host_inputs"] == []


def test_identifiers_cannot_be_vouched_for_by_host_supplied_evidence(world):  # noqa: F811
    from coded_autonomous_qa.engines.evidence import HostEvidenceItem
    from coded_autonomous_qa.knowledge.models import EvidenceKind
    from tests.unit.test_defect_evidence import write

    sc, run, defect, eng, ws = world
    inv, _ = eng.start(defect["id"])
    eng.analyse(inv.id)
    # host-supplied console log that contains a fabricated endpoint
    path = write(ws, "h.log", "error: /api/invented exploded\n")
    sc.svc.evidence.ingest(
        run["run_id"],
        run["case_id"],
        [HostEvidenceItem(kind=EvidenceKind.CONSOLE_LOG, path=str(path))],
        defect_id=defect["id"],
    )
    arts = [a for a in sc.svc.repo.list_defect_artifacts(defect["id"]) if a.kind.value == "console_log"]
    assert arts
    claim = host("The `/api/invented` endpoint is the cause", [{"type": "artifact", "id": arts[0].id}])
    out = eng.analyse_root_cause(inv.id, [claim])
    assert out["record"].payload["rejected_host_input"] or not [h for h in hyps(out) if h.origin == "host"]


def test_too_many_host_hypotheses_are_refused(world):  # noqa: F811
    inv, eng, *_ = started(world)
    with pytest.raises(SafetyError) as exc:
        eng.analyse_root_cause(inv.id, [host("x")] * 11)
    assert exc.value.code == "too_many_hypotheses"


# ----------------------------------------------------------------------------- lifecycle and idempotency
def test_idempotent_for_unchanged_input_and_host_input_is_carried_forward(world):  # noqa: F811
    inv, eng, sc, *_ = started(world, **{"c.log": ("console_log", CONSOLE)})
    first = eng.analyse_root_cause(inv.id)
    again = eng.analyse_root_cause(inv.id)
    assert first["created"] and not again["created"] and again["record"].id == first["record"].id
    art = next(a for a in sc.svc.repo.list_defect_artifacts(inv.defect_id) if a.kind.value == "console_log")
    note = host("TypeError seen in console", [{"type": "artifact", "id": art.id}])
    withhost = eng.analyse_root_cause(inv.id, [note])
    assert withhost["created"] and withhost["record"].id != first["record"].id
    later = eng.analyse_root_cause(inv.id)  # host input from earlier calls is re-evaluated, not dropped
    assert [h.origin for h in hyps(later)].count("host") == 1
    records = eng.repo.list_investigation_records(inv.id, RecordKind.HYPOTHESES)
    assert len(records) == len({r.id for r in records}) >= 2  # append-only history


def test_requires_analysis_and_refuses_while_reproducing(world):  # noqa: F811
    _sc, _run, defect, eng, _ws = world
    inv, _ = eng.start(defect["id"])
    with pytest.raises(SafetyError) as exc:
        eng.analyse_root_cause(inv.id)
    assert exc.value.code == "analysis_required"
    eng.analyse(inv.id)
    eng.transition(inv.id, S.REPRODUCING, tool="t")
    with pytest.raises(SafetyError) as exc:
        eng.analyse_root_cause(inv.id)
    assert exc.value.code == "reproduction_in_progress"


def test_summary_is_recorded_and_later_states_return_the_stored_record(world):  # noqa: F811
    inv, eng, *_ = started(world, **{"c.log": ("console_log", CONSOLE)})
    out = eng.analyse_root_cause(inv.id)
    assert out["investigation"].summary["root_cause_established"] is False
    eng.transition(inv.id, S.GENERATING_TEST, tool="t")
    again = eng.analyse_root_cause(inv.id)
    assert again["record"].id == out["record"].id and not again["created"]


def test_host_supplied_logs_never_become_server_hypotheses(world):  # noqa: F811
    from tests.unit.test_investigation_analysis import ingest

    sc, run, defect, eng, ws = world
    ingest(sc.svc, run, ws, defect, **{"c.log": ("console_log", CONSOLE)})
    inv, _ = eng.start(defect["id"])
    eng.analyse(inv.id)
    out = eng.analyse_root_cause(inv.id)
    assert by_rule(out, "client_error_signal") is None  # only inferences exist for host content
    art = next(a for a in sc.svc.repo.list_defect_artifacts(defect["id"]) if a.kind.value == "console_log")
    claim = host("TypeError in console", [{"type": "artifact", "id": art.id}])
    mine = next(h for h in hyps(eng.analyse_root_cause(inv.id, [claim])) if h.origin == "host")
    assert mine.status is HypothesisStatus.UNVERIFIED  # host evidence cannot support a host claim


def test_rejected_means_the_evidence_contradicts_it_more_than_it_supports_it(world):  # noqa: F811
    inv, eng, sc, *_ = started(world, **{"c.log": ("console_log", CONSOLE)})
    art = next(a for a in sc.svc.repo.list_defect_artifacts(inv.defect_id) if a.kind.value == "console_log")
    claim = host("The page crashed on load", [], contradicting_refs=[{"type": "artifact", "id": art.id}])
    mine = next(h for h in hyps(eng.analyse_root_cause(inv.id, [claim])) if h.origin == "host")
    assert mine.status is HypothesisStatus.REJECTED and mine.contradicting and not mine.supporting
    assert mine.missing_evidence  # says why it is weak
