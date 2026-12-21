# ruff: noqa: F811  (the loan and app_db fixtures are imported from test_business_outcomes)
"""Failure signals that depend less on wording: HTTP status codes read from the HAR as numbers, and phrases or error
codes a person declared for one application. A signal only lets the server's rule fire; it never outranks a defect."""

from __future__ import annotations

import pytest

from coded_autonomous_qa.investigation.models import Classification, FailureSignal, RecordKind
from coded_autonomous_qa.investigation.signals import SignalMatcher, http_status
from coded_autonomous_qa.safety.guards import SafetyError
from tests.unit.business_support import BASE, build_app
from tests.unit.test_business_investigation import TestSignals, _defect, _investigate, _rejected_business_run, _rule
from tests.unit.test_business_outcomes import app_db, loan  # noqa: F401  (fixtures)

C = Classification
SIGNAL_RULES = {"permission_signal", "test_data_signal", "environment_signal"}
_failed = TestSignals._failed


def _fact(statement: str, status: int | None = None) -> dict:
    return {"statement": statement, "http_status": status, "kind": "observed_fact", "refs": []}


# ----------------------------------------------------------------------------- status codes as data
class TestStatusCodes:
    @pytest.mark.parametrize(
        ("statuses", "rule", "expected"),
        [
            ([401], "permission_signal", C.PERMISSION),
            ([409], "test_data_signal", C.TEST_DATA),
            ([422], "test_data_signal", C.TEST_DATA),
            ([429], "environment_signal", C.ENVIRONMENTAL),
            ([0], "environment_signal", C.ENVIRONMENTAL),
        ],
    )
    def test_status_codes_classify_without_any_wording(self, services, statuses, rule, expected):
        rc = _failed(None, services, "Element not found: Open", statuses)
        h = _rule(rc, rule)
        assert h is not None and h["status"] == "supported" and h["classification"] == expected.value
        assert f"[{'no response' if statuses == [0] else f'HTTP {statuses[0]}'}]" in h["description"]
        assert rc["classification"] == expected.value

    def test_other_client_errors_are_no_signal(self, services):
        rc = _failed(None, services, "Element not found: Open", [400, 404])
        assert {h["rule"] for h in rc["hypotheses"]}.isdisjoint(SIGNAL_RULES)

    def test_the_status_is_stored_on_the_har_finding(self, services):
        _failed(None, services, "Element not found: Open", [409])
        inv = services.repo.list_investigations()[0]
        [analysis] = services.repo.list_investigation_records(inv.id, RecordKind.ANALYSIS)
        har = [f for f in analysis.payload["findings"] if f["statement"].startswith("HAR entry")]
        assert [f["http_status"] for f in har] == [409]

    def test_findings_stored_before_the_field_existed_still_count(self):
        assert http_status({"statement": "HAR entry 1: GET /x returned HTTP 403"}) == 403
        assert http_status({"statement": "HAR entry 1: GET /x returned HTTP 403", "http_status": 409}) == 409
        assert http_status({"statement": "it returned 403"}) is None


# ----------------------------------------------------------------------------- matching
class TestMatcher:
    def _sig(self, value, match="phrase", classification="test_data"):
        return FailureSignal(app_id="app_x", classification=classification, match=match, value=value)

    def test_phrases_ignore_case_and_spacing_and_match_whole_words(self):
        m = SignalMatcher([self._sig("Kunde existiert bereits")])
        assert m.match([_fact("Fehler: KUNDE  existiert\nbereits")], "test_data")
        assert not m.match([_fact("Kunde existiert bereitstellung")], "test_data")

    def test_codes_are_exact_tokens(self):
        m = SignalMatcher([self._sig("ERR_DUP_APP", match="code")])
        sig = m.declared[0][0]
        assert m.match([_fact("rejected (ERR_DUP_APP)")], "test_data")[0].why == [
            f"declared code 'ERR_DUP_APP' ({sig.id})"
        ]
        assert not m.match([_fact("rejected (err_dup_app)")], "test_data")
        assert not m.match([_fact("rejected (ERR_DUP_APP_2)")], "test_data")

    def test_a_signal_counts_only_for_its_own_class(self):
        m = SignalMatcher([self._sig("Zugriff verweigert", classification="permission")])
        assert m.match([_fact("Zugriff verweigert")], "permission")
        assert not m.match([_fact("Zugriff verweigert")], "test_data")

    def test_regex_characters_are_literal(self):
        m = SignalMatcher([self._sig("E-42 (dup)", match="code")])
        assert m.match([_fact("code E-42 (dup) returned")], "test_data")
        assert not m.match([_fact("code E-42 dup returned")], "test_data")


# ----------------------------------------------------------------------------- declaring
class TestDeclare:
    def test_declare_list_dedupe_and_remove(self, services):
        ids = build_app(services)
        out = services.signals.declare(ids["app"], "test_data", ["Kunde existiert bereits"], ["ERR_DUP_APP"], "spec")
        assert out["execution_state"] == "analyzed" and len(out["added"]) == 2 and len(out["signals"]) == 2
        again = services.signals.declare(ids["app"], "test_data", ["Kunde  existiert bereits"])
        assert again["added"] == [] and "1 already declared" in again["message"]
        gone = out["added"][0]["id"]
        rm = services.signals.declare(ids["app"], "test_data", remove_ids=[gone, "fsig_nope"])
        assert rm["removed_ids"] == [gone] and rm["unknown_ids"] == ["fsig_nope"]
        assert [s.value for s in services.repo.list_failure_signals(ids["app"])] == ["ERR_DUP_APP"]
        assert services.repo.stats()["failure_signals"] == 1

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"classification": "defect", "phrases": ["abc"]}, "classification must be one of"),
            ({"classification": "test_data"}, "Give phrases, codes or remove_ids"),
            ({"classification": "test_data", "phrases": ["ab"]}, "3-200 printable"),
            ({"classification": "test_data", "codes": ["x" * 201]}, "3-200 printable"),
            ({"classification": "test_data", "codes": ["ERR\x07X"]}, "3-200 printable"),
            ({"classification": "test_data", "phrases": ["ops@example.com"]}, "look like a secret"),
        ],
    )
    def test_invalid_declarations_are_refused(self, services, kwargs, message):
        ids = build_app(services)
        with pytest.raises(SafetyError, match=message) as e:
            services.signals.declare(ids["app"], **kwargs)
        assert e.value.code == "invalid_signal"
        assert services.repo.list_failure_signals(ids["app"]) == []


# ----------------------------------------------------------------------------- in root-cause analysis
class TestDeclaredSignalsInRootCause:
    def test_declared_phrase_raises_the_signal_rule(self, services):
        rc = _failed(None, services, "Fehler: Kunde existiert bereits")
        assert _rule(rc, "test_data_signal") is None  # the built-in wording does not know German
        app = services.repo.list_applications()[0].id
        services.signals.declare(app, "test_data", ["Kunde existiert bereits"])
        inv = services.repo.list_investigations()[0]
        after = services.investigator.analyse_root_cause(inv.id)
        assert after["created"] is True  # the declared signals are part of the analysis input
        h = _rule(after["record"].payload, "test_data_signal")
        assert h is not None and h["classification"] == "test_data" and "declared phrase" in h["description"]

    def test_unchanged_signals_reuse_the_stored_analysis(self, services):
        _failed(None, services, "Fehler: Kunde existiert bereits")
        app = services.repo.list_applications()[0].id
        services.signals.declare(app, "test_data", ["Kunde existiert bereits"])
        inv = services.repo.list_investigations()[0]
        assert services.investigator.analyse_root_cause(inv.id)["created"] is True
        assert services.investigator.analyse_root_cause(inv.id)["created"] is False

    def test_signals_of_another_application_do_not_apply(self, services):
        other = services.explorer.register_application("Other app", BASE + "/login")["application"]["id"]
        services.signals.declare(other, "test_data", ["Kunde existiert bereits"])
        rc = _failed(None, services, "Fehler: Kunde existiert bereits")
        assert _rule(rc, "test_data_signal") is None

    def test_a_declared_signal_never_outranks_a_defect(self, loan):
        svc, ids, pid, db = loan
        _out, _s, _m, _c, rid, _last = _rejected_business_run(svc, pid, db)
        svc.signals.declare(ids["app"], "environmental", ["Approved"])  # appears in the rejected check's statement
        _inv, _analysis, rc = _investigate(svc, _defect(svc, rid)["defect"]["id"])
        assert rc["classification"] == "probable_defect"
        env = _rule(rc, "environment_signal")
        assert env is not None and env["classification"] == "environmental"
        assert "environmental" in rc["competing_classifications"]
