"""Investigation models, state machine, persistence, idempotency, concurrency and migration (stage 2)."""

from __future__ import annotations

import sqlite3

import pytest

from coded_autonomous_qa.investigation.models import InvestigationState as S
from coded_autonomous_qa.investigation.models import RecordKind
from coded_autonomous_qa.investigation.orchestrator import InvestigationEngine
from coded_autonomous_qa.investigation.states import TERMINAL, TRANSITIONS
from coded_autonomous_qa.knowledge import KnowledgeRepository, SQLiteKnowledgeRepository, StaleInvestigation
from coded_autonomous_qa.safety.guards import SafetyError
from coded_autonomous_qa.server import Services
from tests.unit.test_defect_evidence import Scenario


@pytest.fixture
def setup(services: Services):
    sc = Scenario(services)
    run = sc.fail_run()
    defect = sc.defect(run)["defect"]
    return InvestigationEngine(services.ctx), services, run, defect


def codes(fn, *a, **kw) -> str:
    with pytest.raises(SafetyError) as exc:
        fn(*a, **kw)
    return exc.value.code


def test_repository_satisfies_the_protocol(tmp_path):
    assert isinstance(SQLiteKnowledgeRepository(tmp_path / "k.db"), KnowledgeRepository)


class TestStateMachine:
    def test_terminal_states_have_no_exits(self):
        assert all(TRANSITIONS[t] == frozenset() for t in TERMINAL)

    def test_every_non_terminal_state_can_end_honestly(self):
        for state in set(S) - TERMINAL:
            assert {S.FAILED, S.BLOCKED, S.INCONCLUSIVE} <= TRANSITIONS[state], state

    def test_happy_path_is_ordered_and_skipping_is_refused(self, setup):
        eng, _, run, defect = setup
        inv, created = eng.start(defect["id"])
        assert created and inv.state is S.PENDING and inv.run_id == run["run_id"] and inv.version == 1
        assert codes(eng.transition, inv.id, S.VERIFYING) == "invalid_transition"
        for to in (S.ANALYSING, S.REPRODUCING, S.DIAGNOSING, S.GENERATING_TEST, S.AWAITING_TEST_APPROVAL, S.VERIFYING):
            inv = eng.transition(inv.id, to, tool="t")
        inv = eng.transition(inv.id, S.COMPLETED)
        assert inv.state is S.COMPLETED
        assert codes(eng.transition, inv.id, S.ANALYSING) == "invalid_transition"  # completed is final

    def test_events_record_every_transition_in_order(self, setup):
        eng, _, _, defect = setup
        inv, _ = eng.start(defect["id"])
        eng.transition(inv.id, S.ANALYSING, tool="start_bug_investigation", outcome="analysis started")
        eng.transition(inv.id, S.INCONCLUSIVE, error_code="no_evidence", message="nothing to analyse")
        events = eng.events(inv.id)
        assert [e.seq for e in events] == [1, 2, 3]
        assert [(e.from_state, e.to_state) for e in events[1:]] == [
            (S.PENDING, S.ANALYSING),
            (S.ANALYSING, S.INCONCLUSIVE),
        ]
        assert events[-1].error_code == "no_evidence" and events[1].tool == "start_bug_investigation"
        assert eng.get(inv.id).state is S.INCONCLUSIVE  # never rewritten to a success

    def test_stale_expectation_is_a_conflict_not_an_overwrite(self, setup):
        eng, _, _, defect = setup
        inv, _ = eng.start(defect["id"])
        eng.transition(inv.id, S.ANALYSING)
        assert codes(eng.transition, inv.id, S.REPRODUCING, expected_state=S.PENDING) == "investigation_conflict"
        assert eng.get(inv.id).state is S.ANALYSING

    def test_concurrent_writer_loses_cleanly(self, setup):
        eng, svc, _, defect = setup
        inv, _ = eng.start(defect["id"])
        a = svc.repo.get_investigation(inv.id)
        eng.transition(inv.id, S.ANALYSING)  # someone else advanced it
        with pytest.raises(StaleInvestigation):
            svc.repo.save_investigation(a.model_copy(update={"state": S.BLOCKED}), expected_version=a.version)
        assert eng.get(inv.id).state is S.ANALYSING
        assert len(eng.events(inv.id)) == 2  # the lost write left no event behind


class TestStartAndTargets:
    def test_start_is_idempotent_for_an_open_investigation(self, setup):
        eng, svc, _, defect = setup
        first, created = eng.start(defect["id"])
        again, created_again = eng.start(defect["id"])
        assert created and not created_again and again.id == first.id
        assert len(svc.repo.list_investigations(defect_id=defect["id"])) == 1

    def test_finished_investigation_is_preserved_and_a_new_one_starts(self, setup):
        eng, svc, _, defect = setup
        first, _ = eng.start(defect["id"])
        eng.transition(first.id, S.INCONCLUSIVE)
        second, created = eng.start(defect["id"])
        assert created and second.id != first.id
        assert {i.id for i in svc.repo.list_investigations(defect_id=defect["id"])} == {first.id, second.id}

    def test_unknown_defect_run_and_test_case_are_refused(self, setup):
        eng, _, _, defect = setup
        assert codes(eng.start, "bug_nope") == "not_found"
        assert codes(eng.start, defect["id"], "run_nope") == "unknown_run"
        assert codes(eng.start, defect["id"], defect["run_ids"][0], "tc_nope") == "unknown_test_case"
        assert codes(eng.get, "inv_nope") == "not_found"

    def test_duplicate_defect_investigates_the_latest_occurrence_or_a_chosen_one(self, services):
        sc = Scenario(services)
        first, second = sc.fail_run(), sc.fail_run()
        services.bugs.create_defect_report(first["run_id"])
        defect = services.bugs.create_defect_report(second["run_id"])["defect"]
        assert len(defect["occurrences"]) == 2
        eng = InvestigationEngine(services.ctx)
        latest, _ = eng.start(defect["id"])
        earlier, created = eng.start(defect["id"], first["run_id"])
        assert created and latest.run_id == second["run_id"] and earlier.run_id == first["run_id"]


class TestBlockedAndResume:
    def test_blocked_remembers_where_it_stopped_and_resumes_there(self, setup):
        eng, _, _, defect = setup
        inv, _ = eng.start(defect["id"])
        eng.transition(inv.id, S.ANALYSING)
        eng.transition(inv.id, S.AWAITING_APPROVAL)
        blocked = eng.transition(inv.id, S.BLOCKED, error_code="approval_denied", message="denied")
        assert blocked.resume_state is S.AWAITING_APPROVAL and blocked.error_code == "approval_denied"
        resumed = eng.resume(inv.id)
        assert resumed.state is S.AWAITING_APPROVAL and resumed.error_code is None
        assert [e.outcome for e in eng.events(inv.id)][-1] == "resumed"

    def test_only_blocked_or_failed_can_resume(self, setup):
        eng, _, _, defect = setup
        inv, _ = eng.start(defect["id"])
        assert codes(eng.resume, inv.id) == "not_resumable"
        eng.transition(inv.id, S.INCONCLUSIVE)
        assert codes(eng.resume, inv.id) == "not_resumable"  # an inconclusive result is a result, not a fault

    def test_blocked_from_pending_resumes_into_analysis(self, setup):
        eng, _, _, defect = setup
        inv, _ = eng.start(defect["id"])
        eng.transition(inv.id, S.BLOCKED, error_code="environment_not_allowed")
        assert eng.resume(inv.id).state is S.ANALYSING

    def test_tool_errors_are_logged_without_changing_state(self, setup):
        eng, _, _, defect = setup
        inv, _ = eng.start(defect["id"])
        eng.note_error(inv.id, "run_bug_reproduction", "path_not_allowed", "refused")
        assert eng.get(inv.id).state is S.PENDING
        assert eng.events(inv.id)[-1].kind == "error"


class TestRecords:
    def test_records_are_idempotent_by_input_hash_and_history_is_kept(self, setup):
        eng, svc, _, defect = setup
        inv, _ = eng.start(defect["id"])
        first, created = eng.add_record(inv.id, RecordKind.ANALYSIS, {"findings": 1}, input_hash={"art": ["a"]})
        same, created_again = eng.add_record(inv.id, RecordKind.ANALYSIS, {"findings": 99}, input_hash={"art": ["a"]})
        changed, created_changed = eng.add_record(
            inv.id, RecordKind.ANALYSIS, {"findings": 2}, input_hash={"art": ["a", "b"]}
        )
        assert (created, created_again, created_changed) == (True, False, True)
        assert same.id == first.id and same.payload == {"findings": 1}  # the original is never rewritten
        assert [r.id for r in svc.repo.list_investigation_records(inv.id, RecordKind.ANALYSIS)] == [
            first.id,
            changed.id,
        ]

    def test_records_without_a_hash_always_append(self, setup):
        eng, svc, _, defect = setup
        inv, _ = eng.start(defect["id"])
        eng.add_record(inv.id, RecordKind.REPORT, {"v": 1})
        eng.add_record(inv.id, RecordKind.REPORT, {"v": 1})
        assert len(svc.repo.list_investigation_records(inv.id, RecordKind.REPORT)) == 2

    def test_record_for_a_missing_investigation_is_refused(self, setup):
        eng, _, _, _ = setup
        assert codes(eng.add_record, "inv_nope", RecordKind.ANALYSIS, {}) == "not_found"

    def test_resume_point_comes_from_persisted_records(self, setup):
        eng, _, _, defect = setup
        inv, _ = eng.start(defect["id"])
        assert eng.resume_point(inv.id)["next_stage"] == "analysis"
        eng.add_record(inv.id, RecordKind.ANALYSIS, {})
        eng.add_record(inv.id, RecordKind.REPRODUCTION_PLAN, {})
        point = eng.resume_point(inv.id)
        assert point["completed_stages"] == ["analysis", "reproduction_plan"] and point["next_stage"] == "reproduction"


def test_investigations_survive_a_restart(tmp_path):
    from coded_autonomous_qa.investigation.models import Investigation

    path = tmp_path / "k.db"
    repo = SQLiteKnowledgeRepository(path)
    inv = repo.save_investigation(Investigation(defect_id="bug_x"))
    repo.save_investigation(inv.model_copy(update={"state": S.ANALYSING}), expected_version=inv.version)
    repo.close()
    reopened = SQLiteKnowledgeRepository(path)
    got = reopened.get_investigation(inv.id)
    assert got.state is S.ANALYSING and got.version == 2
    assert reopened.stats()["investigations"] == 1


def test_v2_database_migrates_in_place(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta VALUES('schema_version','2');"
        "CREATE TABLE defects (id TEXT PRIMARY KEY, app_id TEXT, signature TEXT, data TEXT NOT NULL);"
    )
    conn.close()
    repo = SQLiteKnowledgeRepository(path)
    names = {r["name"] for r in repo._rows("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"investigations", "investigation_events", "investigation_records"} <= names
    assert repo._rows("SELECT value FROM meta WHERE key='schema_version'")[0]["value"] == "4"
    assert repo.stats()["investigations"] == 0
