"""Retention and cleanup reporting: failed evidence is kept, defect-referenced evidence is never removed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from coded_autonomous_qa.config import EvidenceSettings
from coded_autonomous_qa.evidence import ArtifactStore
from coded_autonomous_qa.evidence.retention import cleanup
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import ArtifactSource, Defect, EvidenceKind, TestRun
from tests.conftest import make_settings

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64
RUN = "run_ret000001"


def build(tmp_path, workspace, **evidence):
    s = make_settings(tmp_path, workspace, evidence=EvidenceSettings(**evidence))
    s.ensure_dirs()
    repo = SQLiteKnowledgeRepository(s.db_path)
    store = ArtifactStore(s, repo)
    repo.save_run(
        TestRun(
            id=RUN,
            summary={"evidence": {"tc_pass": {"outcome": "passed"}, "tc_fail": {"outcome": "failed"}}},
        )
    )
    return s, repo, store


def put(store, s, case, kind, data, name, **kw):
    p = s.data_dir / "tmp" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return store.add_file(
        p, run_id=RUN, test_case_id=case, kind=kind, source=ArtifactSource.SERVER, capture_engine="playwright", **kw
    )


@pytest.fixture
def world(tmp_path, workspace):
    s, repo, store = build(tmp_path, workspace)
    arts = {
        "pass_shot": put(store, s, "tc_pass", EvidenceKind.SCREENSHOT, PNG, "a.png"),
        "pass_video": put(store, s, "tc_pass", EvidenceKind.VIDEO, WEBM, "a.webm"),
        "fail_shot": put(store, s, "tc_fail", EvidenceKind.SCREENSHOT, PNG + b"1", "b.png"),
        "fail_video": put(store, s, "tc_fail", EvidenceKind.VIDEO, WEBM + b"1", "b.webm"),
    }
    return s, repo, store, arts


def test_dry_run_reports_without_deleting(world):
    _s, repo, store, arts = world
    report = cleanup(store, repo)
    assert report["dry_run"] is True
    assert [e["id"] for e in report["removed"]] == [arts["pass_video"].id]
    assert report["freed_bytes"] == arts["pass_video"].size_bytes
    assert store.resolve(arts["pass_video"]).exists() and repo.get_artifact(arts["pass_video"].id)


def test_cleanup_removes_only_heavy_artifacts_of_passing_cases(world):
    s, repo, store, arts = world
    report = cleanup(store, repo, dry_run=False)
    assert [e["kind"] for e in report["removed"]] == ["video"] and report["freed_bytes"] == len(WEBM)
    assert not store.resolve(arts["pass_video"]).exists()
    for keep in ("pass_shot", "fail_shot", "fail_video"):  # screenshots and everything of failed cases stay
        assert store.resolve(arts[keep]).exists() and repo.get_artifact(arts[keep].id)
    assert report["usage_after"]["indexed_bytes"] == report["usage_before"]["indexed_bytes"] - len(WEBM)
    import json

    manifest = json.loads((s.evidence_dir / RUN / "tc_pass" / "manifest.json").read_text())
    assert [a["kind"] for a in manifest["artifacts"]] == ["screenshot"]


def test_defect_referenced_artifacts_are_never_removed(world):
    _s, repo, store, arts = world
    repo.save_defect(
        Defect(title="d", environment="qa", signature="s", evidence=[store.evidence_for(arts["pass_video"])])
    )
    report = cleanup(store, repo, dry_run=False)
    assert report["removed"] == [] and report["freed_bytes"] == 0
    assert report["protected_by_defects"][0]["id"] == arts["pass_video"].id
    assert store.resolve(arts["pass_video"]).exists()


def test_keep_passed_all_keeps_heavy_artifacts(tmp_path, workspace):
    s, repo, store = build(tmp_path, workspace, keep_passed="all")
    put(store, s, "tc_pass", EvidenceKind.VIDEO, WEBM, "a.webm")
    assert cleanup(store, repo, dry_run=False)["removed"] == []


def test_failed_retention_days_is_opt_in_and_still_respects_defects(tmp_path, workspace):
    s, repo, store = build(tmp_path, workspace, failed_retention_days=7)
    old = put(store, s, "tc_fail", EvidenceKind.SCREENSHOT, PNG, "a.png")
    kept = put(store, s, "tc_fail", EvidenceKind.SCREENSHOT, PNG + b"2", "b.png")
    repo.save_defect(Defect(title="d", environment="qa", signature="s", evidence=[store.evidence_for(kept)]))
    future = datetime.now(UTC) + timedelta(days=30)
    report = cleanup(store, repo, dry_run=False, now=future)
    assert [e["id"] for e in report["removed"]] == [old.id]
    assert [e["id"] for e in report["protected_by_defects"]] == [kept.id]
    assert cleanup(store, repo, dry_run=False)["removed"] == []  # nothing is old enough today


def test_failed_cases_are_kept_by_default_whatever_their_age(world):
    _s, repo, store, arts = world
    far = datetime.now(UTC) + timedelta(days=3650)
    removed = {e["id"] for e in cleanup(store, repo, dry_run=False, now=far)["removed"]}
    assert arts["fail_shot"].id not in removed and arts["fail_video"].id not in removed


def test_unindexed_files_are_reported_but_not_deleted(world):
    s, repo, store, _arts = world
    legacy = s.evidence_dir / RUN / "tc_old_00_click.png"
    legacy.write_bytes(PNG)
    report = cleanup(store, repo, dry_run=False)
    assert report["unindexed_files"] == [f"{RUN}/tc_old_00_click.png"] and legacy.exists()
