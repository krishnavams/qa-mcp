"""Evidence-driven investigation of business defects (phase 4): business defects from rejected outcomes, business
facts in the analysis, business-aware reproduction, and classifications derived from evidence only."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from pydantic import ValidationError

from coded_autonomous_qa.business.models import AcceptanceVerdict, Expectation, HarMatch, OutcomeCheck, ScenarioKind
from coded_autonomous_qa.investigation.models import Classification, Hypothesis
from coded_autonomous_qa.investigation.orchestrator import _business_replay_context
from coded_autonomous_qa.investigation.report import render_markdown
from coded_autonomous_qa.investigation.reproduction import business_evaluation
from coded_autonomous_qa.knowledge.models import (
    ArtifactSource,
    EvidenceKind,
    RuleStatus,
    StepAction,
    StepStatus,
    TestCase,
    TestStep,
)
from tests.unit.business_outcome_support import (
    _cases,
    _defect,
    _filled,
    _investigate,
    _plan,
    _positive_run,
    _process,
    _rejected_business_run,
    _report_all,
    _rule,
    _scenario,
    _standard_checks,
    _start,
    _write,
    failed_case,
)

C = Classification


# ----------------------------------------------------------------------------- defects
class TestBusinessDefects:
    def test_rejected_outcome_with_passing_steps_becomes_a_business_defect(self, loan):
        svc, _ids, pid, db = loan
        _out, s, _maker, checker, rid, last = _rejected_business_run(svc, pid, db)
        assert last["outcome"] == "passed"
        out = _defect(svc, rid)
        d = out["defect"]
        assert d["category"] == "business" and d["severity"] == "high" and d["status"] == "suspected"
        assert "Application is Approved: equals 'Approved'" in d["expected"]
        assert "observed Pending Approval" in d["actual"] and "independently_verified" in d["actual"]
        assert d["process_id"] == pid and d["scenario_id"] == s["id"]
        assert d["business_outcome_id"] == out["business_outcome_id"]
        assert d["process_step_id"] == s["process_step_ids"][-1]
        assert d["occurrences"][0]["test_case_id"] == checker.id
        assert "independently verified by the server" in out["message"]
        report = Path(d["report_path"]).read_text(encoding="utf-8")
        assert f"**Business process:** {pid}" in report

    def test_same_business_failure_again_is_the_same_defect(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _m, _c, rid, _last = _rejected_business_run(svc, pid, db)
        first = _defect(svc, rid)["defect"]
        _out, _s, _m, _c, rid2, _last = _rejected_business_run(svc, pid, db)
        second = _defect(svc, rid2)["defect"]
        assert second["id"] == first["id"] and second["status"] == "reproduced"
        assert second["business_outcome_id"] != first["business_outcome_id"]  # the latest execution's context

    def test_unverified_outcome_reports_nothing(self, loan):
        svc, _ids, pid, db = loan
        svc.settings.app_db_paths = []
        _out, _s, _m, _c, rid, last = _positive_run(svc, pid, db)
        assert last["business_acceptance"]["verdict"] == "unverified"
        out = svc.bugs.create_defect_report(rid)
        assert out["defect"] is None and "no rejected business outcome" in out["message"]

    def test_failed_step_defect_keeps_its_category_and_gains_business_context(self, loan):
        svc, _ids, pid, _db = loan
        out = _plan(svc, pid, ScenarioKind.POSITIVE)
        s = _scenario(out, ScenarioKind.POSITIVE)
        _maker, checker = _cases(svc, s)
        last_step = checker.steps[-1].id
        rid = _start(svc, out["plan_id"])
        _report_all(svc, rid, lambda tc, st: StepStatus.FAILED if st.id == last_step else None)
        d = _defect(svc, rid)["defect"]
        assert d["category"] != "business"
        assert d["process_id"] == pid and d["scenario_id"] == s["id"] and d["business_outcome_id"]

    def test_host_only_rejection_is_a_lower_severity_suspicion(self, services, app_db):
        host = OutcomeCheck(description="The customer receives an approval letter", source="host")
        _ids, pid = _process(services, {"approve": [host]})
        out = _plan(services, pid, ScenarioKind.POSITIVE)
        _maker, checker = _cases(services, _scenario(out, ScenarioKind.POSITIVE))
        rid = _start(services, out["plan_id"])
        _report_all(services, rid)
        chk = checker.context["outcome_checks"][0]["id"]
        services.outcomes.record_host_check(rid, checker.id, chk, AcceptanceVerdict.REJECTED, "no letter")
        res = _defect(services, rid)
        assert res["defect"]["severity"] == "medium" and "reported by the host only" in res["message"]


# ----------------------------------------------------------------------------- analysis and root cause
class TestBusinessInvestigation:
    def test_analysis_states_the_business_outcome_as_evidence(self, loan):
        svc, _ids, pid, db = loan
        _out, s, _maker, checker, rid, _last = _rejected_business_run(svc, pid, db)
        d = _defect(svc, rid)["defect"]
        _inv, analysis, _rc = _investigate(svc, d["id"])
        b = analysis["business"]
        assert b["verdict"] == "rejected" and b["execution_outcome"] == "passed"
        assert b["process_name"] == "Loan application approval" and b["actor"] == "Checker"
        assert b["process_steps"] == ["Approve application"] and b["scenario_id"] == s["id"]
        assert b["independently_rejected"] and len(b["rejected_check_ids"]) == 2
        assert b["anchor_step_id"] == checker.steps[-1].id
        facts = [f for f in analysis["findings"] if f.get("rule") == "business_check_failed"]
        assert len(facts) == 2 and all(f["kind"] == "observed_fact" for f in facts)
        assert all(f["refs"][0]["type"] == "outcome" and f["refs"][0]["id"] == b["outcome_id"] for f in facts)
        assert any(t["source"] == "business" for t in analysis["timeline"] + analysis["untimed"])
        assert analysis["summary"]["usable_evidence"] >= 2  # a passing run still has evidence to analyse

    def test_business_mismatch_is_probable_not_confirmed_without_reproduction(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _m, _c, rid, _last = _rejected_business_run(svc, pid, db)
        _inv, _analysis, rc = _investigate(svc, _defect(svc, rid)["defect"]["id"])
        h = _rule(rc, "business_outcome_mismatch")
        assert h["status"] == "supported" and h["classification"] == "probable_defect"
        assert h["criteria"]["reproduced_in_isolated_run"] is False
        assert rc["classification"] == "probable_defect" and rc["classification_basis"] == [h["id"]]
        assert rc["root_cause_established"] is False

    def test_host_reported_rejection_is_not_a_server_finding(self, services, app_db):
        host = OutcomeCheck(description="The customer receives an approval letter", source="host")
        _ids, pid = _process(services, {"approve": [host]})
        out = _plan(services, pid, ScenarioKind.POSITIVE)
        _maker, checker = _cases(services, _scenario(out, ScenarioKind.POSITIVE))
        rid = _start(services, out["plan_id"])
        _report_all(services, rid)
        chk = checker.context["outcome_checks"][0]["id"]
        services.outcomes.record_host_check(rid, checker.id, chk, AcceptanceVerdict.REJECTED, "no letter")
        _inv, analysis, rc = _investigate(services, _defect(services, rid)["defect"]["id"])
        (f,) = [f for f in analysis["findings"] if f.get("rule") == "host_reported_business_check"]
        assert f["kind"] == "inference" and f["trust"] == "host_supplied"
        assert _rule(rc, "business_outcome_mismatch") is None
        assert rc["classification"] == "unverified_hypothesis"

    def test_host_hypothesis_cannot_raise_the_classification(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _m, _c, rid, _last = _rejected_business_run(svc, pid, db)
        d = _defect(svc, rid)["defect"]
        _inv, analysis, before = _investigate(svc, d["id"])
        outcome_ref = {"type": "outcome", "id": analysis["business"]["outcome_id"]}
        host = [
            {"description": "The approval handler never commits the transaction.", "supporting_refs": [outcome_ref]},
            {"description": "Someone else's outcome.", "supporting_refs": [{"type": "outcome", "id": "bout_nope"}]},
        ]
        inv, _ = svc.investigator.start(d["id"])
        after = svc.investigator.analyse_root_cause(inv.id, host)["record"].payload
        mine = [h for h in after["hypotheses"] if h["origin"] == "host"]
        assert len(mine) == 1 and mine[0]["classification"] == "unverified_hypothesis"
        assert mine[0]["status"] in ("supported", "unverified")
        assert after["rejected_host_input"][0]["reason"].startswith("outcome bout_nope")
        assert after["classification"] == before["classification"] == "probable_defect"

    def test_report_shows_business_context_and_classification(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _m, _c, rid, _last = _rejected_business_run(svc, pid, db)
        inv, _analysis, _rc = _investigate(svc, _defect(svc, rid)["defect"]["id"])
        report = svc.investigator.export_report(inv.id)
        md = report.get("markdown") or render_markdown(report["report"])
        assert "### Business context" in md and "business outcome: **rejected**" in md
        assert "Actor: Checker" in md and "observed Pending Approval -> rejected" in md
        assert "Classification: **probable_defect**" in md


# ----------------------------------------------------------------------------- signals
class TestSignals:
    @pytest.mark.parametrize(
        ("error", "har", "rule", "expected"),
        [
            ("403 Forbidden: you cannot open this queue", None, "permission_signal", C.PERMISSION),
            ("Customer already exists", None, "test_data_signal", C.TEST_DATA),
            ("could not open start URL: net::ERR_CONNECTION_REFUSED", None, "environment_signal", C.ENVIRONMENTAL),
            ("Element not found: Open", [500, 500], "environment_signal", C.ENVIRONMENTAL),
            ("Element not found: Open", [503], "environment_signal", C.ENVIRONMENTAL),
        ],
    )
    def test_signal_rules_classify(self, services, error, har, rule, expected):
        rc = failed_case(services, error, har)
        h = _rule(rc, rule)
        assert h is not None and h["status"] == "supported" and h["classification"] == expected.value
        assert rc["classification"] == expected.value
        assert rc["root_cause_established"] is False

    def test_no_signal_stays_an_unverified_hypothesis(self, services):
        rc = failed_case(services, "Element not found: Open")
        assert {h["rule"] for h in rc["hypotheses"]}.isdisjoint(
            {"permission_signal", "test_data_signal", "environment_signal", "business_outcome_mismatch"}
        )
        assert rc["classification"] == "unverified_hypothesis"

    def test_a_single_server_error_is_not_an_environment_signal(self, services):
        rc = failed_case(services, "Element not found: Open", [500])
        assert _rule(rc, "environment_signal") is None

    def test_an_expected_refusal_is_not_a_permission_signal(self, loan):
        svc, _ids, pid, db = loan
        out = _plan(svc, pid, ScenarioKind.MAKER_CHECKER)
        _setup, attempt = _cases(svc, _scenario(out, ScenarioKind.MAKER_CHECKER))
        customer = _filled(attempt, "Not: Application is Approved")["params"][0]
        _write(db, "INSERT INTO applications VALUES (?, ?)", customer, "Approved")  # the refusal did not happen
        rid = _start(svc, out["plan_id"])
        tried = set(attempt.context["attempt_step_ids"])
        _report_all(svc, rid, lambda tc, st: StepStatus.FAILED if st.id in tried else None)
        svc.outcomes.verify(rid)
        out = svc.bugs.create_defect_report(rid)  # the failed attempt step is reported, with business context
        inv, _ = svc.investigator.start(out["defect"]["id"])
        svc.investigator.analyse(inv.id)
        rc = svc.investigator.analyse_root_cause(inv.id)["record"].payload
        assert _rule(rc, "permission_signal") is None


# ----------------------------------------------------------------------------- models
class TestClassificationModel:
    BASE = {"description": "d", "confidence": "low", "confidence_reason": "r", "next_action": "n"}
    REF = [{"type": "run", "id": "run_x"}]

    def test_confirmed_defect_needs_a_confirmed_hypothesis(self):
        with pytest.raises(ValidationError):
            Hypothesis(**self.BASE, origin="server", rule="r", supporting=self.REF, status="supported",
                       classification="confirmed_defect")  # fmt: skip

    def test_host_hypotheses_are_never_classified(self):
        with pytest.raises(ValidationError):
            Hypothesis(**self.BASE, origin="host", supporting=self.REF, status="supported",
                       classification="probable_defect")  # fmt: skip

    def test_signal_classes_come_from_their_own_rule(self):
        with pytest.raises(ValidationError):
            Hypothesis(**self.BASE, origin="server", rule="business_outcome_mismatch", supporting=self.REF,
                       status="supported", classification="environmental")  # fmt: skip
        with pytest.raises(ValidationError):
            Hypothesis(**self.BASE, origin="server", rule="environment_signal", status="unverified",
                       classification="environmental")  # fmt: skip
        ok = Hypothesis(**self.BASE, origin="server", rule="environment_signal", supporting=self.REF,
                        status="supported", classification="environmental")  # fmt: skip
        assert ok.classification is C.ENVIRONMENTAL


# ----------------------------------------------------------------------------- reproduction
class TestBusinessReproduction:
    def _reproduce(self, svc, inv_id: str) -> dict:
        plan = svc.investigator.plan_reproduction(inv_id)["record"].payload
        assert plan["requires_approval"] and plan["business_outcome_id"]
        assert plan["expected_result"] == "every step passes and the business outcome is accepted"
        svc.execution.decide_approval(plan["approval_id"], True, "tester")
        started = svc.investigator.run_reproduction(inv_id, plan["approval_id"])
        assert started.get("awaiting_host"), started
        replay = svc.repo.get_test_case(plan["test_case_id"])
        assert "process_id" not in replay.context and "depends_on_case_ids" not in replay.context
        assert replay.context["replay_of"]["investigation_id"] == inv_id
        assert {c["id"] for c in replay.context["outcome_checks"]} == set(plan["business_rejected_check_ids"])
        _report_all(svc, started["run_id"])
        return svc.investigator.run_reproduction(inv_id)["record"].payload

    def test_rejected_again_is_reproduced(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _m, _c, rid, _last = _rejected_business_run(svc, pid, db)
        d = _defect(svc, rid)["defect"]
        inv, _analysis, _rc = _investigate(svc, d["id"])
        status_before = svc.repo.get_process(pid).status
        repro = self._reproduce(svc, inv.id)
        assert repro["outcome"] == "reproduced" and repro["business_verdict"] == "rejected"
        assert repro["business_independently_verified"] is True
        assert svc.repo.get_process(pid).status is status_before  # a replay never moves process statuses
        rc = svc.investigator.analyse_root_cause(inv.id)["record"].payload
        h = _rule(rc, "business_outcome_mismatch")
        assert h["criteria"]["reproduced_in_isolated_run"] is True
        assert h["criteria"]["two_independent_evidence_kinds"] is False  # one source: the database
        assert h["classification"] == "probable_defect" and rc["root_cause_established"] is False

    def test_accepted_in_the_replay_is_not_reproduced(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _m, checker, rid, _last = _rejected_business_run(svc, pid, db)
        d = _defect(svc, rid)["defect"]
        inv, _analysis, _rc = _investigate(svc, d["id"])
        customer = _filled(checker, "Application is Approved")["params"][0]
        amount = _filled(checker, "Loan account opened for the amount")["expect"]["value"]
        _write(db, "UPDATE applications SET status = 'Approved' WHERE customer = ?", customer)  # fixed
        _write(db, "INSERT INTO accounts VALUES (?, ?)", customer, amount)
        repro = self._reproduce(svc, inv.id)
        assert repro["outcome"] == "not_reproduced" and repro["business_verdict"] == "accepted"

    def test_two_independent_sources_and_a_reproduction_confirm_the_defect(self, services, app_db):
        checks = _standard_checks(app_db)
        posted = OutcomeCheck(
            description="The approval was accepted by the server",
            source="api_har",
            har=HarMatch(url_contains="/approvals/approve", method="POST", status=303),
            expect=Expectation(op="exists"),
        )
        _ids, pid = _process(services, {"submit": checks["submit"], "approve": [checks["approve"][0], posted]})
        _out, _s, _maker, checker, rid, _last = _positive_run(services, pid, app_db, seed=False)
        customer = _filled(checker, "Application is Approved")["params"][0]
        _write(app_db, "INSERT INTO applications VALUES (?, ?)", customer, "Pending Approval")
        har = {
            "log": {
                "entries": [
                    {
                        "request": {"method": "POST", "url": "http://localhost:8080/approvals/approve"},
                        "response": {"status": 500},
                    }
                ]
            }
        }
        services.ctx.artifacts.add_bytes(
            json.dumps(har).encode(),
            suffix=".har",
            run_id=rid,
            test_case_id=checker.id,
            kind=EvidenceKind.HAR,
            source=ArtifactSource.SERVER,
            capture_engine="test",
        )
        assert services.outcomes.verify(rid)["business_acceptance"]["verdict"] == "rejected"
        d = _defect(services, rid)["defect"]
        inv, analysis, _rc = _investigate(services, d["id"])
        assert len(analysis["business"]["rejected_check_ids"]) == 2
        repro = self._reproduce(services, inv.id)
        assert repro["outcome"] == "reproduced"
        rc = services.investigator.analyse_root_cause(inv.id)["record"].payload
        h = _rule(rc, "business_outcome_mismatch")
        assert h["status"] == "confirmed" and h["classification"] == "confirmed_defect", h["confidence_reason"]
        assert rc["classification"] == "confirmed_defect" and rc["root_cause_established"] is True
        assert services.repo.get_process(pid).status is RuleStatus.REFUTED  # from the original, verified run


# ----------------------------------------------------------------------------- partial replays
class TestPartialReplay:
    """A replay that does not carry a check (its assertion step was not replayed) says so, and cannot show that a
    failure that check found is gone."""

    @staticmethod
    def _case(checks):
        return TestCase(
            app_id="app_x",
            title="Approve",
            steps=[TestStep(id="s1", action=StepAction.CLICK, target="Approve")],
            context={"outcome_checks": checks},
        )

    def test_a_check_on_a_step_not_replayed_is_listed_as_dropped(self):
        tc = self._case(
            [
                {"id": "chk_db", "description": "Application is Approved", "source": "database"},
                {"id": "chk_ui", "description": "Banner shows Approved", "source": "ui", "step_id": "s_later"},
                {"id": "chk_s1", "description": "Button clicked", "source": "ui", "step_id": "s1"},
            ]
        )
        ctx = _business_replay_context(tc, {"s1": "s1_copy"}, "inv_x")
        assert [c["id"] for c in ctx["outcome_checks"]] == ["chk_db", "chk_s1"]
        assert ctx["outcome_checks"][1]["step_id"] == "s1_copy"
        assert ctx["dropped_outcome_checks"] == [{"check_id": "chk_ui", "description": "Banner shows Approved"}]

    def test_nothing_dropped_adds_no_key(self):
        ctx = _business_replay_context(self._case([{"id": "c", "description": "x", "source": "database"}]), {}, "i")
        assert "dropped_outcome_checks" not in ctx

    @staticmethod
    def _eval(verdict, rejected_again, dropped):
        plan = NS(business_outcome_id="bout_orig", business_rejected_check_ids=["chk_ui", "chk_db"])
        checks = [
            NS(check_id=c, required=True, verdict=NS(value="rejected"), verification=NS(value="independently_verified"))
            for c in rejected_again
        ]
        outcome = NS(id="bout_new", verdict=NS(value=verdict), checks=checks, reason="checked")
        steps = {"outcome": "not_reproduced", "reason": "steps passed", "same_failure": False}
        return business_evaluation(plan, steps, outcome, dropped)

    DROPPED = [{"check_id": "chk_ui", "description": "Banner shows Approved"}]

    def test_accepted_without_the_rejected_check_is_inconclusive(self):
        out = self._eval("accepted", [], self.DROPPED)
        assert out["outcome"] == "inconclusive" and out["dropped_checks"] == self.DROPPED
        assert "did not include the originally rejected check(s) chk_ui (Banner shows Approved)" in out["reason"]

    def test_accepted_with_every_check_carried_is_not_reproduced(self):
        out = self._eval("accepted", [], [])
        assert out["outcome"] == "not_reproduced" and out["dropped_checks"] == []

    def test_a_dropped_check_that_was_not_rejected_does_not_block_not_reproduced(self):
        out = self._eval("accepted", [], [{"check_id": "chk_other", "description": "Other"}])
        assert out["outcome"] == "not_reproduced" and out["dropped_checks"][0]["check_id"] == "chk_other"

    def test_reproduced_by_a_carried_check_still_names_the_dropped_one(self):
        out = self._eval("rejected", ["chk_db"], self.DROPPED)
        assert out["outcome"] == "reproduced" and "chk_db" in out["reason"] and "chk_ui" in out["reason"]


class TestInvestigationReviewFixes:
    def test_reproduction_plan_preserves_secret_names_for_business_defects(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _maker, _checker, rid, _last = _rejected_business_run(svc, pid, db)
        d = _defect(svc, rid)["defect"]
        inv, _analysis, _rc = _investigate(svc, d["id"])
        plan = svc.investigator.plan_reproduction(inv.id)["record"].payload
        assert plan["test_data_requirements"]["secret_names"] == ["CHECKER_PASSWORD", "CHECKER_USERNAME"]

    def test_har_and_backend_log_outcome_checks_share_artifact_evidence_kind(self, loan):
        from coded_autonomous_qa.business.models import BusinessOutcome, CheckResult, OutcomeSource
        from coded_autonomous_qa.investigation.models import EvidenceRef
        from coded_autonomous_qa.investigation.rootcause import RootCauseAnalyzer
        from coded_autonomous_qa.knowledge.models import VerificationLevel

        svc, _ids, _pid, _db = loan
        outcome = BusinessOutcome(
            run_id="run_1",
            test_case_id="tc_1",
            execution_outcome="passed",
            verdict=AcceptanceVerdict.REJECTED,
            reason="failed",
            checks=[
                CheckResult(
                    check_id="c_har",
                    description="HAR check",
                    source=OutcomeSource.API_HAR,
                    verdict=AcceptanceVerdict.REJECTED,
                    verification=VerificationLevel.INDEPENDENTLY_VERIFIED,
                ),
                CheckResult(
                    check_id="c_log",
                    description="Log check",
                    source=OutcomeSource.BACKEND_LOG,
                    verdict=AcceptanceVerdict.REJECTED,
                    verification=VerificationLevel.INDEPENDENTLY_VERIFIED,
                ),
            ],
        )
        svc.repo.save_business_outcome(outcome)
        rca = RootCauseAnalyzer(svc.ctx)
        assert rca._kind(EvidenceRef(type="outcome", id=outcome.id, locator="check c_har")) == ("har", True)
        assert rca._kind(EvidenceRef(type="outcome", id=outcome.id, locator="check c_log")) == ("backend_log", True)
