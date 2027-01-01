"""``coded-qa reset-verified``: statuses recorded as verified go back to inferred, so that new runs have to earn them
again. It is a person's decision at the command line: nothing changes without ``--apply`` and a typed word."""

from __future__ import annotations

from coded_autonomous_qa import cli
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import RuleStatus
from tests.unit import business_outcome_support as bos
from tests.unit.business_support import maker_checker_proposal
from tests.unit.test_cli import env


def _statuses(process) -> set[RuleStatus]:
    return {process.status, *(s.status for s in process.steps), *(t.status for t in process.transitions)}


def _verified(loan):
    services, ids, pid, db = loan
    bos._positive_run(services, pid, db)
    process = services.repo.get_process(pid)
    assert process.status is RuleStatus.VERIFIED
    return services, ids, pid, db


def test_the_preview_lists_the_verified_statuses_and_changes_nothing(loan):
    services, _ids, pid, _db = _verified(loan)
    before = services.repo.get_process(pid)

    out = services.outcomes.reset_verified()

    assert {i["kind"] for i in out["items"]} == {"process", "step", "transition"}
    assert services.repo.get_process(pid) == before


def test_applying_sets_them_to_inferred_and_says_why(loan):
    services, _ids, pid, _db = _verified(loan)

    services.outcomes.reset_verified(apply=True)

    after = services.repo.get_process(pid)
    assert after.status is RuleStatus.INFERRED and RuleStatus.VERIFIED not in _statuses(after)
    assert "reset" in after.evidence[-1].summary.lower()
    assert services.outcomes.reset_verified()["items"] == []


def test_a_refuted_status_is_left_alone(loan):
    services, _ids, pid, db = loan
    bos._rejected_business_run(services, pid, db)
    before = services.repo.get_process(pid)
    assert before.status is RuleStatus.REFUTED

    services.outcomes.reset_verified(apply=True)

    after = services.repo.get_process(pid)
    assert after.status is RuleStatus.REFUTED
    assert [s.status for s in after.steps if s.status is RuleStatus.REFUTED] == [
        s.status for s in before.steps if s.status is RuleStatus.REFUTED
    ]


def test_every_stored_version_is_reset(loan):
    services, ids, pid, db = _verified(loan)
    proposal = maker_checker_proposal(services, ids)
    for key, checks in bos._standard_checks(db).items():
        proposal = bos._with_checks(proposal, key, checks)
    changed = proposal.model_copy(update={"objective": "Approval by a second person, then an account."})
    second = services.processes.propose_process(ids["app"], changed, bos.HUMAN, 0.8, "REQ-LOAN-7")["process"]
    assert second["version"] == 2

    services.outcomes.reset_verified(apply=True)

    for version in services.repo.list_process_versions(pid):
        assert RuleStatus.VERIFIED not in _statuses(version), version.version


def test_a_new_run_can_earn_the_status_again(loan):
    services, _ids, pid, db = _verified(loan)
    services.outcomes.reset_verified(apply=True)

    bos._positive_run(services, pid, db)

    assert services.repo.get_process(pid).status is RuleStatus.VERIFIED


def test_the_command_only_previews_unless_told_to_apply(loan, settings, monkeypatch, capsys):
    services, _ids, pid, _db = _verified(loan)
    env(monkeypatch, settings)

    assert cli.main(["reset-verified"]) == 0

    out = capsys.readouterr().out
    assert "Loan application approval" in out and "Nothing was changed" in out and str(settings.db_path) in out
    assert services.repo.get_process(pid).status is RuleStatus.VERIFIED


def test_applying_from_the_command_needs_a_person_and_keeps_a_copy(loan, settings, monkeypatch, capsys):
    services, _ids, pid, _db = _verified(loan)
    env(monkeypatch, settings)

    assert cli.main(["reset-verified", "--apply"]) == 2  # no terminal
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    assert cli.main(["reset-verified", "--apply"]) == 1
    assert services.repo.get_process(pid).status is RuleStatus.VERIFIED
    assert not list(settings.data_dir.glob("knowledge.db.before-reset-*"))

    monkeypatch.setattr("builtins.input", lambda prompt: "reset")
    assert cli.main(["reset-verified", "--apply"]) == 0

    assert services.repo.get_process(pid).status is RuleStatus.INFERRED
    (copy,) = settings.data_dir.glob("knowledge.db.before-reset-*")
    assert SQLiteKnowledgeRepository(copy).get_process(pid).status is RuleStatus.VERIFIED
    assert str(copy) in capsys.readouterr().out
