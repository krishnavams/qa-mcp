"""Artifact store, evidence index migration and storage limits (phase 1)."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

from coded_autonomous_qa.config import EvidenceSettings, Settings, load_settings
from coded_autonomous_qa.evidence import ArtifactStore, EvidenceError
from coded_autonomous_qa.knowledge import ArtifactInUse, NotFound, SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import ArtifactSource, CaptureIssue, Defect, Evidence, EvidenceKind
from tests.conftest import make_settings

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
RUN, CASE = "run_abc123", "tc_def456"


@pytest.fixture
def repo(settings: Settings) -> SQLiteKnowledgeRepository:
    return SQLiteKnowledgeRepository(settings.db_path)


@pytest.fixture
def store(settings: Settings, repo: SQLiteKnowledgeRepository) -> ArtifactStore:
    return ArtifactStore(settings, repo)


def add(store: ArtifactStore, path: Path, kind=EvidenceKind.SCREENSHOT, **kw):
    kw.setdefault("source", ArtifactSource.SERVER)
    kw.setdefault("capture_engine", "playwright")
    return store.add_file(path, run_id=RUN, test_case_id=CASE, kind=kind, **kw)


def write(settings: Settings, name: str, data: bytes) -> Path:
    p = settings.data_dir / "tmp" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


class TestModels:
    def test_new_kinds_and_optional_fields_keep_old_records_loadable(self):
        legacy = '{"kind":"screenshot","summary":"s","ref":"/x.png","captured_at":"2025-01-01T00:00:00+00:00"}'
        ev = Evidence.model_validate_json(legacy)
        assert ev.artifact_id is None and ev.redacted is False and ev.size_bytes is None
        for kind in ("video", "playwright_trace", "console_log", "network_log", "har", "backend_log"):
            assert EvidenceKind(kind)
        for kind in ("dom_snapshot", "environment_metadata", "reproduction_steps"):
            assert EvidenceKind(kind)


class TestConfig:
    def test_defaults_match_the_approved_policy(self):
        e = EvidenceSettings()
        assert e.video and e.trace and e.har
        assert e.keep_passed == "screenshots" and e.failed_retention_days == 0
        assert e.video_when_secrets is False

    def test_environment_overrides(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CODED_QA_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("CODED_QA_EVIDENCE_VIDEO", "false")
        monkeypatch.setenv("CODED_QA_EVIDENCE_KEEP_PASSED", "ALL")
        monkeypatch.setenv("CODED_QA_EVIDENCE_MAX_TOTAL_MB", "10")
        e = load_settings().evidence
        assert e.video is False and e.keep_passed == "all" and e.max_total_bytes == 10 * 1024**2

    def test_invalid_keep_passed_is_rejected(self):
        with pytest.raises(ValueError):
            EvidenceSettings(keep_passed="everything")


class TestMigration:
    def test_version1_database_is_upgraded_in_place(self, tmp_path):
        db = tmp_path / "old.db"
        con = sqlite3.connect(db)
        con.executescript(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "INSERT INTO meta VALUES('schema_version','1');"
            "CREATE TABLE evidence_index (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_type TEXT NOT NULL, "
            "owner_id TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT, sha256 TEXT, summary TEXT NOT NULL, "
            "captured_at TEXT NOT NULL);"
            "INSERT INTO evidence_index(owner_type, owner_id, kind, ref, sha256, summary, captured_at) "
            "VALUES('defect','bug_1','screenshot','/a.png','abc','legacy','2025-01-01');"
        )
        con.commit()
        con.close()
        repo = SQLiteKnowledgeRepository(db)
        assert repo.list_evidence("defect", "bug_1")[0]["summary"] == "legacy"  # old row untouched
        assert repo._rows("SELECT value FROM meta WHERE key='schema_version'")[0]["value"] == "4"
        repo.close()
        SQLiteKnowledgeRepository(db).close()  # re-opening an upgraded database is a no-op


class TestStore:
    def test_add_file_hashes_stores_and_indexes(self, settings, store, repo):
        src = write(settings, "shot.png", PNG)
        art = add(store, src, step_id="step_1", summary="after click")
        assert art.sha256 == hashlib.sha256(PNG).hexdigest() and art.size_bytes == len(PNG)
        assert art.mime_type == "image/png"
        stored = store.resolve(art)
        assert stored.read_bytes() == PNG
        assert stored.parent == settings.evidence_dir / RUN / CASE  # per-run, per-test-case layout
        assert repo.get_artifact(art.id) == art
        assert store.verify(art) == {"status": "ok"}
        assert src.exists()  # copy by default

    def test_move_removes_the_source(self, settings, store):
        src = write(settings, "shot.png", PNG)
        add(store, src, move=True)
        assert not src.exists()

    def test_tampering_is_detected_and_not_served(self, settings, store):
        art = add(store, write(settings, "a.png", PNG))
        store.resolve(art).write_bytes(PNG + b"x")
        assert store.verify(art)["status"] == "size_mismatch"
        store.resolve(art).write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x01" * 64)
        assert store.verify(art)["status"] == "hash_mismatch"
        with pytest.raises(EvidenceError) as exc:
            store.open_path(art.id)
        assert exc.value.code == "artifact_corrupt"
        store.resolve(art).unlink()
        assert store.verify(art)["status"] == "missing"

    def test_oversized_file_is_refused_and_leaves_nothing_behind(self, tmp_path, workspace):
        s = make_settings(tmp_path, workspace, evidence=EvidenceSettings(max_artifact_bytes=100))
        s.ensure_dirs()
        repo = SQLiteKnowledgeRepository(s.db_path)
        store = ArtifactStore(s, repo)
        with pytest.raises(EvidenceError) as exc:
            add(store, write(s, "big.png", PNG + b"\x00" * 200))
        assert exc.value.code == "artifact_too_large"
        assert repo.list_artifacts() == []
        assert not any(p.is_file() for p in (s.evidence_dir).rglob("*"))

    def test_quota_is_enforced(self, tmp_path, workspace):
        s = make_settings(tmp_path, workspace, evidence=EvidenceSettings(max_total_bytes=len(PNG) + 10))
        s.ensure_dirs()
        store = ArtifactStore(s, SQLiteKnowledgeRepository(s.db_path))
        add(store, write(s, "a.png", PNG))
        with pytest.raises(EvidenceError) as exc:
            add(store, write(s, "b.png", PNG))
        assert exc.value.code == "storage_quota_exceeded"

    @pytest.mark.parametrize(
        ("name", "data", "kind"),
        [
            ("fake.png", b"<html>not a png</html>", EvidenceKind.SCREENSHOT),
            ("page.html", b"<html></html>", EvidenceKind.SCREENSHOT),  # extension not allowed for the kind
            ("trace.zip", b"not a zip", EvidenceKind.PLAYWRIGHT_TRACE),
            ("run.exe", b"MZ\x90\x00", EvidenceKind.VIDEO),
            ("bin.log", b"abc\x00def", EvidenceKind.CONSOLE_LOG),
            ("x.har", b"plain text", EvidenceKind.HAR),
        ],
    )
    def test_wrong_content_or_extension_is_refused(self, settings, store, name, data, kind):
        with pytest.raises(EvidenceError) as exc:
            add(store, write(settings, name, data), kind=kind)
        assert exc.value.code == "invalid_artifact_type"

    def test_non_file_kinds_are_refused(self, settings, store):
        with pytest.raises(EvidenceError) as exc:
            add(store, write(settings, "a.png", PNG), kind=EvidenceKind.OBSERVATION)
        assert exc.value.code == "unsupported_kind"

    def test_paths_outside_allowed_roots_are_refused(self, tmp_path, store):
        outside = tmp_path / "elsewhere" / "secret.png"
        outside.parent.mkdir()
        outside.write_bytes(PNG)
        with pytest.raises(Exception) as exc:  # SafetyError from the shared path guard
            add(store, outside)
        assert getattr(exc.value, "code", None) == "path_not_allowed"

    def test_symlink_escaping_the_roots_is_refused(self, tmp_path, settings, store):
        target = tmp_path / "outside.png"
        target.write_bytes(PNG)
        link = settings.data_dir / "tmp" / "link.png"
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, link)
        with pytest.raises(Exception) as exc:
            add(store, link)
        assert getattr(exc.value, "code", None) == "path_not_allowed"

    @pytest.mark.parametrize("bad", ["../escape", "a/b", "..", "x y"])
    def test_ids_cannot_traverse(self, settings, store, bad):
        with pytest.raises(Exception) as exc:
            store.add_file(
                write(settings, "a.png", PNG),
                run_id=bad,
                test_case_id=CASE,
                kind=EvidenceKind.SCREENSHOT,
                source=ArtifactSource.SERVER,
                capture_engine="x",
            )
        assert getattr(exc.value, "code", None) == "invalid_name"

    def test_stored_path_cannot_escape_the_evidence_dir(self, settings, store):
        art = add(store, write(settings, "a.png", PNG))
        evil = art.model_copy(update={"relpath": "../knowledge.db"})
        with pytest.raises(EvidenceError):
            store.resolve(evil)
        assert store.verify(evil)["status"] == "outside_store"

    def test_add_bytes_and_summary_masking(self, settings, store):
        art = store.add_bytes(
            b"line one\n",
            suffix=".log",
            run_id=RUN,
            test_case_id=CASE,
            kind=EvidenceKind.CONSOLE_LOG,
            source=ArtifactSource.SERVER,
            capture_engine="playwright",
            summary="contact jane.doe@example.com password=hunter22",
        )
        assert "hunter22" not in art.summary and "jane.doe" not in art.summary
        assert not list(store.case_dir(RUN, CASE).glob(".pending-*"))

    def test_manifest_lists_artifacts_with_verification_and_issues(self, settings, store, repo):
        a = add(store, write(settings, "a.png", PNG), step_id="s1")
        repo.save_capture_issue(CaptureIssue(run_id=RUN, test_case_id=CASE, stage="stop", message="video missing"))
        m = store.manifest(RUN, CASE)
        assert m["totals"] == {"count": 1, "bytes": len(PNG), "by_kind": {"screenshot": 1}}
        assert m["artifacts"][0]["id"] == a.id and m["artifacts"][0]["verification"] == "ok"
        assert m["artifacts"][0]["relpath"] == f"{RUN}/{CASE}/{Path(a.relpath).name}"
        assert m["capture_issues"][0]["message"] == "video missing"
        path = store.write_manifest(RUN, CASE)
        assert path.name == "manifest.json" and path.parent == store.case_dir(RUN, CASE)

    def test_usage_reports_quota_and_breakdown(self, tmp_path, workspace):
        s = make_settings(tmp_path, workspace, evidence=EvidenceSettings(max_total_bytes=1000))
        s.ensure_dirs()
        store = ArtifactStore(s, SQLiteKnowledgeRepository(s.db_path))
        add(store, write(s, "a.png", PNG))
        u = store.usage()
        assert u["artifacts"] == 1 and u["indexed_bytes"] == len(PNG)
        assert u["quota_remaining_bytes"] == 1000 - len(PNG) and u["by_kind"]["screenshot"]["count"] == 1
        assert u["disk_bytes"] >= len(PNG)


class TestDefectProtection:
    def defect(self, evidence=()):
        return Defect(title="d", environment="qa", signature="sig", evidence=list(evidence))

    def test_saving_a_defect_links_its_artifacts_and_blocks_deletion(self, settings, store, repo):
        art = add(store, write(settings, "a.png", PNG))
        d = repo.save_defect(self.defect([store.evidence_for(art)]))
        assert [a.id for a in repo.list_defect_artifacts(d.id)] == [art.id]
        assert repo.defects_for_artifact(art.id) == [d.id]
        with pytest.raises(ArtifactInUse):
            store.delete(art)
        assert store.resolve(art).exists() and repo.get_artifact(art.id)

    def test_unreferenced_artifact_can_be_deleted(self, settings, store, repo):
        art = add(store, write(settings, "a.png", PNG))
        assert store.delete(art) == len(PNG)
        assert not store.resolve(art).exists()
        with pytest.raises(NotFound):
            repo.get_artifact(art.id)

    def test_links_survive_further_defect_saves_and_are_idempotent(self, settings, store, repo):
        a1, a2 = add(store, write(settings, "a.png", PNG)), add(store, write(settings, "b.png", PNG + b"1"))
        d = repo.save_defect(self.defect([store.evidence_for(a1)]))
        repo.save_defect(d.model_copy(update={"evidence": [store.evidence_for(a2)]}))  # a1 dropped from the list
        assert {a.id for a in repo.list_defect_artifacts(d.id)} == {a1.id, a2.id}
        assert repo.link_defect_artifacts(d.id, [a1.id, a2.id]) == 0
        assert repo.referenced_artifact_ids() == {a1.id, a2.id}
