"""Business QA reports (phase 5): the process view, a run's business acceptance and the application report. They
restate stored decisions only: planned is not tested, executed is not accepted, and nothing is re-evaluated."""

from __future__ import annotations

import json
from pathlib import Path

from coded_autonomous_qa.business.models import ScenarioKind, ScenarioPlanning
from coded_autonomous_qa.business.report import (
    BusinessReporter,
    acceptance_lines,
    cell,
    change_lines,
    changes_since,
    render_html,
    render_markdown,
    why_text,
)
from coded_autonomous_qa.knowledge.models import Defect
from tests.unit.business_outcome_support import (
    HUMAN,
    _plan,
    _positive_run,
    _report_all,
    _start,
    _write,
)
from tests.unit.business_support import build_app, maker_checker_proposal, register_actors, single_step_process

KINDS = {k.value for k in ScenarioKind}


def _proc(report: dict, pid: str) -> dict:
    return next(p for p in report["processes"] if p["id"] == pid)


def _rejected(svc, pid, db):
    """Every step passes; the approval was never written (the record stays Pending Approval)."""
    return _positive_run(svc, pid, db, status="Pending Approval", account=False)


# ----------------------------------------------------------------------------- process view
class TestProcessView:
    def test_process_markdown_shows_steps_diagrams_and_claims(self, loan):
        svc, _ids, pid, _db = loan
        md = svc.reports.process_markdown(pid)
        assert md.startswith("# Business process — Loan application approval (v1)")
        assert "- Status: **inferred** (origin human_declared, confidence 0.80)" in md
        assert "It is a hypothesis until an executed scenario verifies its business outcome" in md
        assert "## Actors" in md and "- Maker (Loan officer)" in md and "- Checker (Credit manager)" in md
        assert "| # | Step | Actor | Screen | Changes business data | Outcome checks | Status |" in md
        assert "```mermaid\nflowchart LR" in md and "```mermaid\nstateDiagram-v2" in md
        assert "| Draft | Pending Approval |" in md
        assert "## Facts and claims" in md and "0 verified" in md

    def test_process_markdown_after_verification_says_verified(self, loan):
        svc, _ids, pid, db = loan
        _positive_run(svc, pid, db)
        md = svc.reports.process_markdown(pid)
        assert "- Status: **verified**" in md
        assert "Its business outcome was verified by an executed scenario." in md


# ----------------------------------------------------------------------------- acceptance view
class TestAcceptanceView:
    def test_unfinished_run_has_no_outcome(self, loan):
        svc, _ids, pid, _db = loan
        out = _plan(svc, pid, ScenarioKind.POSITIVE)
        rid = _start(svc, out["plan_id"])
        md = svc.reports.acceptance_markdown(rid)
        assert md.startswith(f"# Business acceptance — {rid}")
        assert "No business outcome recorded: the run is not finished." in md

    def test_accepted_run_shows_both_outcomes_and_every_check(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _maker, checker, rid, _last = _positive_run(svc, pid, db)
        md = svc.reports.acceptance_markdown(rid)
        assert "## Execution outcome" in md and "- Steps: **passed**" in md
        assert "- Verdict: **accepted**" in md
        assert f"### {checker.title}: **accepted** (steps: passed)" in md
        assert "| Application is Approved | database |" in md and "independently_verified" in md

    def test_execution_report_keeps_the_same_business_section(self, loan):
        svc, _ids, pid, db = loan
        rid = _rejected(svc, pid, db)[4]
        run = svc.repo.get_run(rid)
        lines = acceptance_lines(svc.repo, rid, run.outcome, run.summary["business_acceptance"])
        report = svc.nl.generate_execution_report(rid)["markdown"]
        assert "\n".join(lines) in report and "- Verdict: **rejected**" in report


# ----------------------------------------------------------------------------- application report
class TestApplicationReport:
    def test_application_without_processes(self, services):
        ids = build_app(services)
        out = services.reports.report(ids["app"])
        s = out["data"]["summary"]
        assert s["processes"] == 0 and s["scenarios_planned"] == 0 and s["defects"] == 0
        assert "No defect linked to a business process or outcome." in out["markdown"]

    def test_planned_is_not_evaluated(self, loan):
        svc, ids, pid, _db = loan
        _plan(svc, pid, ScenarioKind.POSITIVE)
        p = _proc(svc.reports.application_report(ids["app"]), pid)
        assert p["status"] == "inferred" and p["claims_verified"] == 0
        positive = p["scenario_kinds"]["positive"]
        assert positive == {
            "planned": 1,
            "evaluated": 0,
            "verdicts": {},
            "latest_run_ids": [],
            "evaluated_on_older_version": 0,
        }
        assert p["never_evaluated"] == ["positive"]
        assert set(p["not_planned"]) == KINDS - {"positive"}

    def test_accepted_scenario_and_verified_process(self, loan):
        svc, ids, pid, db = loan
        rid = _positive_run(svc, pid, db)[4]
        report = svc.reports.application_report(ids["app"])
        p = _proc(report, pid)
        assert p["status"] == "verified" and p["claims_verified"] >= 1
        assert p["scenario_kinds"]["positive"]["verdicts"] == {"accepted": 1}
        assert p["scenario_kinds"]["positive"]["latest_run_ids"] == [rid]
        assert p["never_evaluated"] == []
        assert report["summary"]["scenario_verdicts"] == {"accepted": 1}
        assert report["summary"]["processes_verified"] == 1

    def test_only_the_latest_evaluation_of_a_scenario_counts(self, loan):
        svc, ids, pid, db = loan
        out, _s, _maker, _checker, first, _last = _positive_run(svc, pid, db)
        _write(db, "DELETE FROM applications")
        _write(db, "DELETE FROM accounts")
        second = _start(svc, out["plan_id"])
        _report_all(svc, second)
        positive = _proc(svc.reports.application_report(ids["app"]), pid)["scenario_kinds"]["positive"]
        assert positive["evaluated"] == 1 and positive["verdicts"] == {"rejected": 1}
        assert positive["latest_run_ids"] == [second] and second != first

    def test_verdict_on_an_older_process_version_is_flagged(self, loan):
        svc, ids, pid, db = loan
        _positive_run(svc, pid, db)
        proposal = maker_checker_proposal(svc, ids)
        proposal.objective = "Changed objective"
        assert svc.processes.propose_process(ids["app"], proposal, HUMAN, 0.8, "v2")["process"]["version"] == 2
        p = _proc(svc.reports.application_report(ids["app"]), pid)
        assert p["version"] == 2 and p["scenario_kinds"]["positive"]["evaluated_on_older_version"] == 1

    def test_business_defects_carry_their_classification(self, loan):
        svc, ids, pid, db = loan
        rid = _rejected(svc, pid, db)[4]
        defect = svc.bugs.create_defect_report(rid)["defect"]
        report = svc.reports.application_report(ids["app"])
        (entry,) = report["defects"]
        assert entry["id"] == defect["id"] and entry["classification"] is None and entry["investigation_id"] is None
        assert report["summary"]["defects_by_classification"] == {"not analysed": 1}
        inv, _ = svc.investigator.start(defect["id"])
        svc.investigator.analyse(inv.id)
        svc.investigator.analyse_root_cause(inv.id)
        out = svc.reports.report(ids["app"])
        (entry,) = out["data"]["defects"]
        assert entry["investigation_id"] == inv.id and entry["classification"] == "probable_defect"
        assert entry["root_cause_established"] is False
        assert out["data"]["summary"]["defects_by_classification"] == {"probable_defect": 1}
        assert f"| {defect['id']} |" in out["markdown"] and "| probable_defect | no |" in out["markdown"]
        assert out["data"]["processes"][0]["scenario_kinds"]["positive"]["verdicts"] == {"rejected": 1}

    def test_a_defect_without_business_context_is_not_listed(self, loan):
        svc, ids, _pid, _db = loan
        svc.repo.save_defect(Defect(app_id=ids["app"], title="Button misaligned", environment="uat", signature="s1"))
        assert len(svc.repo.list_defects(ids["app"])) == 1
        assert svc.reports.application_report(ids["app"])["defects"] == []

    def test_report_reads_only(self, loan):
        svc, ids, pid, db = loan
        rid = _positive_run(svc, pid, db)[4]
        before = (svc.repo.stats(), svc.repo.get_run(rid).model_dump(), svc.repo.get_process(pid).model_dump())
        svc.reports.report(ids["app"])
        svc.reports.process_markdown(pid)
        svc.reports.acceptance_markdown(rid)
        assert before == (svc.repo.stats(), svc.repo.get_run(rid).model_dump(), svc.repo.get_process(pid).model_dump())


# ----------------------------------------------------------------------------- export and rendering
class TestExport:
    def test_export_writes_markdown_and_json_into_the_data_dir(self, loan):
        svc, ids, pid, db = loan
        _positive_run(svc, pid, db)
        out = svc.reports.export(ids["app"])
        assert out["execution_state"] == "analyzed" and "html_path" not in out
        md, js = Path(out["report_path"]), Path(out["json_path"])
        assert md.parent == svc.settings.data_dir / "reports" and md.name == f"business-{ids['app']}.md"
        assert md.read_text(encoding="utf-8") == out["markdown"]
        assert json.loads(js.read_text(encoding="utf-8"))["summary"] == out["summary"]
        assert "1 process(es), 1 verified; 1 scenario(s) planned, 1 evaluated; 0 business defect(s)" in out["message"]

    def test_html_is_static_and_escaped(self, loan):
        svc, ids, pid, db = loan
        _positive_run(svc, pid, db)
        out = svc.reports.export(ids["app"], html_report=True)
        page = Path(out["html_path"]).read_text(encoding="utf-8")
        assert page.startswith("<!DOCTYPE html>") and "Content-Security-Policy" in page
        assert "<script" not in page and "src=" not in page and "href=" not in page
        assert '<span class="v-accepted">accepted 1</span>' in page

    def test_hostile_text_is_escaped_in_html_and_markdown(self, services):
        build = services.reports.report(build_app(services)["app"])["data"]
        build["app_name"] = "<script>alert(1)</script>"
        build["defects"] = [
            {
                "id": "bug_1",
                "title": "a | b <img src=x onerror=alert(1)>",
                "severity": "high",
                "status": "suspected",
                "investigation_id": None,
                "investigation_state": None,
                "classification": None,
                "root_cause_established": None,
            }
        ]
        page = render_html(build)
        assert "<script>" not in page and "<img" not in page and "&lt;script&gt;" in page
        md = render_markdown(build)
        assert "a / b" in md and "| a | b" not in md

    def test_cells_are_masked(self):
        assert "hunter2" not in cell("password=hunter2")


# ----------------------------------------------------------------------------- why a kind is not planned
class TestWhyNotPlanned:
    def _single(self, svc):
        ids = build_app(svc)
        register_actors(svc, ids["app"])
        return ids, single_step_process(svc, ids, actor="Maker", screen_id=ids["new"])

    def test_skip_reason_is_shown_and_unrequested_kinds_are_labelled(self, services):
        ids, pid = self._single(services)
        out = services.scenarios.generate(pid, [ScenarioKind.POSITIVE, ScenarioKind.CROSS_MODULE])
        skipped = next(g["reason"] for g in out["not_generated"] if g["kind"] == "cross_module")
        report = services.reports.report(ids["app"])
        p = _proc(report["data"], pid)
        why = p["not_planned_reasons"]
        assert set(why) == set(p["not_planned"]) == KINDS - {"positive"}
        assert why["cross_module"]["status"] == "skipped" and why["cross_module"]["reason"] == skipped
        assert why["cross_module"]["planning_id"] == out["planning_id"]
        assert why["cross_module"]["on_older_version"] is False
        assert why["negative"] == {
            "status": "never_requested",
            "reason": "the scenario planner was never asked for this kind",
        }
        md = report["markdown"]
        assert f"- cross_module: skipped by the planner on v1: {skipped}" in md
        assert "- negative: never requested from the scenario planner" in md
        assert "may have found them not applicable" not in md

    def test_a_blocked_planning_still_explains_the_kind(self, services):
        ids, pid = self._single(services)
        out = services.scenarios.generate(pid, [ScenarioKind.CROSS_MODULE])
        assert out["error_code"] == "no_scenarios"
        p = _proc(services.reports.application_report(ids["app"]), pid)
        assert p["not_planned_reasons"]["cross_module"]["status"] == "skipped"
        assert p["not_planned_reasons"]["cross_module"]["reason"] == out["not_generated"][0]["reason"]

    def test_the_latest_planning_that_asked_for_the_kind_decides(self, services):
        ids, pid = self._single(services)
        first = services.scenarios.generate(pid, [ScenarioKind.CROSS_MODULE])
        services.scenarios.generate(pid, [ScenarioKind.POSITIVE])
        why = _proc(services.reports.application_report(ids["app"]), pid)["not_planned_reasons"]["cross_module"]
        assert why["planning_id"] == first["planning_id"]

    def test_reason_from_an_older_version_and_missing_cases(self, loan):
        svc, _ids, pid, _db = loan
        p = svc.repo.get_process(pid).model_copy(update={"version": 3})
        old = ScenarioPlanning(
            app_id=p.app_id,
            process_id=pid,
            process_version=2,
            requested_kinds=["boundary", "negative"],
            generated={"negative": ["scn_x"]},
            not_generated=[{"kind": "boundary", "reason": "no form field"}],
        )
        skipped = BusinessReporter._why_not_planned("boundary", p, [old])
        assert skipped["on_older_version"] is True
        assert why_text(skipped) == "skipped by the planner on v2 (an older process version): no form field"
        missing = BusinessReporter._why_not_planned("negative", p, [old])
        assert missing["status"] == "cases_missing"
        assert why_text(missing) == (
            "built by the planner on v2 (an older process version), but its test cases are no longer stored"
        )

    def test_html_lists_the_reasons_escaped(self, services):
        ids, pid = self._single(services)
        services.scenarios.generate(pid, [ScenarioKind.CROSS_MODULE])
        data = services.reports.application_report(ids["app"])
        _proc(data, pid)["not_planned_reasons"]["cross_module"]["reason"] = "<b>two</b> modules"
        page = render_html(data)
        assert "<li>cross_module: skipped by the planner on v1: &lt;b&gt;two&lt;/b&gt; modules</li>" in page


# ----------------------------------------------------------------------------- export history
class TestHistory:
    def test_first_export_has_nothing_to_compare_with(self, loan):
        svc, ids, _pid, _db = loan
        out = svc.reports.export(ids["app"])
        assert "## Since the previous export\n\n- No earlier export of this report to compare with." in out["markdown"]
        snap = json.loads(Path(out["history_path"]).read_text(encoding="utf-8"))
        assert snap["summary"] == out["summary"] and snap["processes"][0]["status"] == "inferred"
        assert (
            Path(out["history_path"]).parent == svc.settings.data_dir / "reports" / "history" / f"business-{ids['app']}"
        )

    def test_second_export_shows_what_changed(self, loan):
        svc, ids, pid, db = loan
        first = svc.reports.export(ids["app"])
        _positive_run(svc, pid, db)
        second = svc.reports.export(ids["app"])
        ch = svc.reports.application_report(ids["app"])["since_previous_export"]
        assert ch["previous_export_at"] == json.loads(Path(second["history_path"]).read_text())["generated_at"]
        md = second["markdown"]
        prev_at = json.loads(Path(first["history_path"]).read_text())["generated_at"]
        assert f"## Since the previous export ({prev_at})" in md
        assert "- processes verified: +1" in md and "- scenarios planned: +1" in md
        assert "- latest accepted verdicts: +1" in md
        assert "- Loan application approval: inferred -> verified" in md

    def test_nothing_changed_says_so_and_reading_writes_nothing(self, loan):
        svc, ids, _pid, _db = loan
        svc.reports.export(ids["app"])
        folder = svc.settings.data_dir / "reports" / "history" / f"business-{ids['app']}"
        before = sorted(folder.iterdir())
        assert change_lines(svc.reports.application_report(ids["app"])["since_previous_export"]) == ["No change."]
        assert sorted(folder.iterdir()) == before  # building the report (or reading the resource) stores nothing

    def test_unreadable_snapshots_are_skipped(self, loan):
        svc, ids, _pid, _db = loan
        first = svc.reports.export(ids["app"])
        folder = Path(first["history_path"]).parent
        (folder / "00000003-broken.json").write_text("{not json", encoding="utf-8")
        (folder / "00000002-odd.json").write_text('{"summary": {"processes": "x"}}', encoding="utf-8")
        (folder / "notes.json").write_text('{"generated_at": "x", "summary": {}}', encoding="utf-8")  # not ours
        ch = svc.reports.application_report(ids["app"])["since_previous_export"]
        assert ch["previous_export_at"] == json.loads(Path(first["history_path"]).read_text())["generated_at"]

    def test_odd_values_in_a_snapshot_count_as_zero(self):
        prev = {"generated_at": "t0", "summary": {"processes": "x", "scenario_verdicts": []}, "processes": "nope"}
        now = {
            "summary": {k: 1 for k in ("processes", "processes_verified", "processes_refuted",
                                       "scenarios_planned", "scenarios_evaluated", "defects")}
            | {"scenario_verdicts": {"accepted": 1}},
            "processes": [{"id": "proc_1", "name": "P", "status": "verified"}],
        }  # fmt: skip
        ch = changes_since(prev, now)
        assert ch["counts"]["processes"] == 1 and ch["scenario_verdicts"] == {"accepted": 1}
        assert ch["new_processes"] == ["P"] and ch["process_status_changes"] == []

    def test_only_the_newest_snapshots_are_kept(self, loan, monkeypatch):
        svc, ids, _pid, _db = loan
        monkeypatch.setattr("coded_autonomous_qa.business.report.HISTORY_KEEP", 2)
        paths = [Path(svc.reports.export(ids["app"])["history_path"]) for _ in range(3)]
        assert sorted(paths[0].parent.iterdir()) == sorted(paths[1:])
        assert [p.name[:8] for p in paths] == ["00000001", "00000002", "00000003"]

    def test_html_shows_the_changes(self, loan):
        svc, ids, pid, db = loan
        svc.reports.export(ids["app"])
        _positive_run(svc, pid, db)
        page = Path(svc.reports.export(ids["app"], html_report=True)["html_path"]).read_text(encoding="utf-8")
        assert "<h2>Since the previous export (" in page and "<li>processes verified: +1</li>" in page


class TestReportReviewFixes:
    def test_shared_cross_module_scenario_is_tracked_in_report(self, loan):
        svc, ids, pid, db = loan
        out = svc.scenarios.generate(pid, [ScenarioKind.POSITIVE, ScenarioKind.CROSS_MODULE])
        checker = [svc.repo.get_test_case(c) for c in out["scenarios"][0]["test_case_ids"]][-1]
        from tests.unit.business_outcome_support import _seed_approved

        _seed_approved(db, checker)
        rid = _start(svc, out["plan_id"])
        _report_all(svc, rid)
        p = _proc(svc.reports.application_report(ids["app"]), pid)
        assert p["scenario_kinds"]["cross_module"]["planned"] == 1
        assert p["scenario_kinds"]["cross_module"]["evaluated"] == 1
        assert p["scenario_kinds"]["cross_module"]["verdicts"] == {"accepted": 1}
        assert "cross_module" not in p["not_planned"]

    def test_mermaid_label_sanitizes_newlines_and_delimiters(self):
        from coded_autonomous_qa.business.process import BusinessProcessEngine

        assert BusinessProcessEngine._label('A\nB;C:D"[]') == "A B C D"
