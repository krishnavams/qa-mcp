"""Defect-to-evidence relationships, host ingestion, export, completeness and masking (host-mediated runs)."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from coded_autonomous_qa.config import EvidenceSettings
from coded_autonomous_qa.engines.evidence import HostEvidenceItem
from coded_autonomous_qa.evidence import EvidenceError
from coded_autonomous_qa.evidence.package import merge_evidence
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import Evidence, EvidenceKind, StepStatus
from coded_autonomous_qa.safety.guards import SafetyError
from coded_autonomous_qa.server import Services
from tests.conftest import make_settings
from tests.unit.test_nl_bugs_regression import setup_app

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 128


def item(path: Path, kind: str, **kw) -> HostEvidenceItem:
    return HostEvidenceItem(kind=EvidenceKind(kind), path=str(path), **kw)


def write(ws: Path, name: str, data: bytes | str) -> Path:
    p = ws / name
    p.write_bytes(data if isinstance(data, bytes) else data.encode())
    return p


class Scenario:
    """A host-mediated plan that can be failed any number of times."""

    def __init__(self, svc: Services):
        self.svc = svc
        self.app = setup_app(svc)
        self.plan = svc.nl.generate_test_plan(
            self.app, "Click Sign in and verify dashboard is shown", include_negative=False
        )

    def fail_run(self, screenshot: Path | None = None) -> dict:
        run = self.svc.execution.start_run(self.plan["plan_id"])
        for i, r in enumerate(self.svc.repo.list_step_results(run["run_id"])):
            self.svc.execution.record_step_result(
                run["run_id"],
                r.step_id,
                StepStatus.FAILED,
                "browser",
                error="Expected dashboard but error banner shown",
                screenshot_path=str(screenshot) if screenshot and i == 0 else None,
            )
        run["case_id"] = self.svc.repo.list_step_results(run["run_id"])[0].test_case_id
        return run

    def defect(self, run: dict) -> dict:
        return self.svc.bugs.create_defect_report(run["run_id"])


@pytest.fixture
def scenario(services: Services) -> Scenario:
    return Scenario(services)


class TestDefectEvidenceLinks:
    def test_defect_is_connected_to_run_test_case_step_and_documents(self, scenario, services):
        run = scenario.fail_run()
        out = scenario.defect(run)
        d = out["defect"]
        occ = d["occurrences"][0]
        failed = next(r for r in services.repo.list_step_results(run["run_id"]) if r.status is StepStatus.FAILED)
        assert (occ["run_id"], occ["test_case_id"], occ["step_id"]) == (run["run_id"], run["case_id"], failed.step_id)
        arts = services.repo.list_defect_artifacts(d["id"])
        assert {a.kind for a in arts} == {EvidenceKind.REPRODUCTION_STEPS, EvidenceKind.ENVIRONMENT_METADATA}
        assert all(a.capture_engine == "server" and a.run_id == run["run_id"] for a in arts)  # derived, labelled
        assert set(occ["artifact_ids"]) == {a.id for a in arts}
        report = Path(d["report_path"]).read_text()
        assert "## Evidence package" in report and run["run_id"] in report and arts[0].id in report
        assert "Expected dashboard but error banner shown" in report  # repro text includes the host's report

    def test_defect_report_without_host_evidence_is_honest_about_gaps(self, scenario):
        out = scenario.defect(scenario.fail_run())
        c = out["evidence_completeness"]
        assert c["complete"] is False and c["incomplete_kinds"] == ["screenshot"]
        assert c["kinds"]["screenshot"]["status"] == "missing_host_evidence"
        assert c["kinds"]["video"]["status"] == "not_supplied"  # the server never claims a host capability
        assert c["kinds"]["backend_log"]["status"] == "not_configured"
        assert "incomplete" in out["message"]

    def test_host_screenshot_reported_with_the_step_is_part_of_the_package(self, scenario, workspace, services):
        shot = write(workspace, "fail.png", PNG)
        out = scenario.defect(scenario.fail_run(shot))
        d = out["defect"]
        shots = [e for e in d["evidence"] if e["kind"] == "screenshot"]
        assert shots and shots[0]["file_verified"] and shots[0]["sha256"] == hashlib.sha256(PNG).hexdigest()
        assert out["evidence_completeness"]["kinds"]["screenshot"]["status"] == "captured"
        assert out["evidence_completeness"]["complete"] is True

    def test_duplicate_defect_keeps_every_executions_evidence(self, scenario, services, workspace):
        first, second = scenario.fail_run(), scenario.fail_run()
        d1 = scenario.defect(first)["defect"]
        shared = services.evidence.ingest(
            first["run_id"],
            first["case_id"],
            [item(write(workspace, "a.webm", WEBM), "video")],
            defect_id=d1["id"],
        )
        assert shared["items"][0]["stored"]
        d2 = scenario.defect(second)["defect"]
        assert d2["id"] == d1["id"] and d2["status"] == "reproduced"
        by_run = {o["run_id"]: o for o in d2["occurrences"]}
        assert set(by_run) == {first["run_id"], second["run_id"]}
        assert len(by_run[first["run_id"]]["artifact_ids"]) == 3  # repro, env, and the ingested video
        arts = services.repo.list_defect_artifacts(d1["id"])
        assert {a.run_id for a in arts} == {first["run_id"], second["run_id"]}
        assert any(a.kind is EvidenceKind.VIDEO and a.run_id == first["run_id"] for a in arts)
        report = Path(d2["report_path"]).read_text()
        assert "Execution 1" in report and "Execution 2" in report

    def test_more_than_thirty_artifacts_are_never_truncated(self):
        old = [Evidence(kind=EvidenceKind.VIDEO, summary=f"v{i}", artifact_id=f"art_{i}") for i in range(40)]
        plain = [Evidence(kind=EvidenceKind.OBSERVATION, summary=f"o{i}") for i in range(40)]
        merged = merge_evidence(
            [*plain[:20], *old], [*plain[20:], Evidence(kind=EvidenceKind.VIDEO, summary="d", artifact_id="art_0")]
        )
        assert [e.artifact_id for e in merged if e.artifact_id] == [f"art_{i}" for i in range(40)]  # no loss, no dupes
        assert len([e for e in merged if e.artifact_id is None]) == 30  # non-artifact evidence keeps its old cap

    def test_defect_artifacts_survive_cleanup(self, scenario, services, workspace):
        run = scenario.fail_run()
        d = scenario.defect(run)["defect"]
        services.evidence.ingest(
            run["run_id"], run["case_id"], [item(write(workspace, "a.webm", WEBM), "video")], d["id"]
        )
        out = services.evidence.cleanup(dry_run=False)
        assert out["removed"] == []
        assert len(services.repo.list_defect_artifacts(d["id"])) == 3


class TestHostIngestion:
    def test_ingest_copies_hashes_and_labels_provenance(self, scenario, services, workspace):
        run = scenario.fail_run()
        src = write(workspace, "rec.webm", WEBM)
        out = services.evidence.ingest(run["run_id"], run["case_id"], [item(src, "video", summary="host recording")])
        r = out["items"][0]
        assert r["stored"] and r["sha256"] == hashlib.sha256(WEBM).hexdigest() and r["redacted"] is False
        art = services.repo.get_artifact(r["artifact_id"])
        assert art.source.value == "host" and art.capture_engine == "coded-browser"
        stored = services.ctx.artifacts.resolve(art)
        assert stored != src and stored.read_bytes() == WEBM  # a verified copy, not a reference to the host's file
        assert src.exists()
        assert stored.is_relative_to(services.settings.evidence_dir / run["run_id"] / run["case_id"])

    def test_text_har_and_trace_are_redacted_on_ingest(self, scenario, services, workspace):
        run = scenario.fail_run()
        log = write(
            workspace,
            "console.log",
            "login failed password=hunter22 for qa@bank.test\nAuthorization: Bearer abcdefgh12345\n",
        )
        har = write(
            workspace,
            "n.har",
            json.dumps(
                {
                    "log": {
                        "entries": [{"request": {"headers": [{"name": "Cookie", "value": "session=SECRETCOOKIE123"}]}}]
                    }
                }
            ),
        )
        out = services.evidence.ingest(run["run_id"], run["case_id"], [item(log, "console_log"), item(har, "har")])
        assert all(i["stored"] and i["redacted"] for i in out["items"])
        for i in out["items"]:
            text = services.ctx.artifacts.resolve(services.repo.get_artifact(i["artifact_id"])).read_text()
            for leaked in ("hunter22", "qa@bank.test", "abcdefgh12345", "SECRETCOOKIE123"):
                assert leaked not in text
        assert (
            "login failed"
            in services.ctx.artifacts.resolve(services.repo.get_artifact(out["items"][0]["artifact_id"])).read_text()
        )

    def test_invalid_items_are_refused_individually(self, scenario, services, workspace, tmp_path):
        run = scenario.fail_run()
        outside = tmp_path / "outside.png"
        outside.write_bytes(PNG)
        out = services.evidence.ingest(
            run["run_id"],
            run["case_id"],
            [
                item(outside, "screenshot"),  # outside allowed roots
                item(write(workspace, "fake.png", "<html>no</html>"), "screenshot"),  # content is not a PNG
                item(workspace / "missing.png", "screenshot"),
                item(write(workspace, "x.webm", WEBM), "video", step_id="step_nope"),  # step not in the case
                item(write(workspace, "ok.png", PNG), "screenshot"),
            ],
        )
        codes = [i.get("error_code") for i in out["items"]]
        assert codes == ["path_not_allowed", "invalid_artifact_type", "path_missing", "unknown_step", None]
        assert [i["stored"] for i in out["items"]] == [False, False, False, False, True]
        assert len(services.repo.list_artifacts(run_id=run["run_id"], kind="screenshot")) == 1

    def test_oversized_file_is_refused_without_storing_anything(self, tmp_path, workspace):
        s = make_settings(tmp_path, workspace, evidence=EvidenceSettings(max_artifact_bytes=100))
        s.ensure_dirs()
        svc = Services(s, SQLiteKnowledgeRepository(s.db_path))
        sc = Scenario(svc)
        run = sc.fail_run()
        out = svc.evidence.ingest(
            run["run_id"], run["case_id"], [item(write(workspace, "big.webm", WEBM + b"\x00" * 500), "video")]
        )
        assert out["items"][0]["error_code"] == "artifact_too_large"
        assert svc.repo.list_artifacts(run_id=run["run_id"], kind="video") == []
        assert not list((s.evidence_dir / run["run_id"]).rglob("*.webm"))

    def test_unknown_run_test_case_and_defect_mismatch(self, scenario, services, workspace):
        run, other = scenario.fail_run(), scenario.fail_run()
        f = item(write(workspace, "a.png", PNG), "screenshot")
        with pytest.raises(SafetyError) as exc:
            services.evidence.ingest(run["run_id"], "tc_unknown", [f])
        assert exc.value.code == "unknown_test_case"
        d = scenario.defect(other)["defect"]
        with pytest.raises(SafetyError) as exc:  # the defect has no occurrence in `run`
            services.evidence.ingest(run["run_id"], run["case_id"], [f], defect_id=d["id"])
        assert exc.value.code == "defect_run_mismatch"
        assert services.repo.list_artifacts(run_id=run["run_id"], kind="screenshot") == []

    def test_non_file_kinds_are_refused(self, scenario, services, workspace):
        run = scenario.fail_run()
        out = services.evidence.ingest(
            run["run_id"], run["case_id"], [item(write(workspace, "a.txt", "x"), "observation")]
        )
        assert out["items"][0]["error_code"] == "unsupported_kind"

    def test_ingest_with_defect_id_attaches_and_updates_the_report(self, scenario, services, workspace):
        run = scenario.fail_run()
        d = scenario.defect(run)["defect"]
        out = services.evidence.ingest(
            run["run_id"], run["case_id"], [item(write(workspace, "a.png", PNG), "screenshot")], d["id"]
        )
        assert out["attached_to_defect"] == d["id"]
        art_id = out["items"][0]["artifact_id"]
        assert art_id in [a.id for a in services.repo.list_defect_artifacts(d["id"])]
        assert art_id in Path(services.repo.get_defect(d["id"]).report_path).read_text()
        c = services.evidence.completeness(defect_id=d["id"])
        assert c["complete"] is True and c["cases"][0]["kinds"]["screenshot"]["status"] == "captured"


class TestRetrievalAndExport:
    @pytest.fixture
    def packed(self, scenario, services, workspace):
        run = scenario.fail_run()
        d = scenario.defect(run)["defect"]
        services.evidence.ingest(
            run["run_id"],
            run["case_id"],
            [
                item(write(workspace, "a.webm", WEBM), "video"),
                item(write(workspace, "c.log", "console line one\n"), "console_log"),
            ],
            d["id"],
        )
        return run, d

    def test_get_defect_evidence_reports_verification_and_text(self, packed, services):
        run, d = packed
        out = services.evidence.defect_evidence(d["id"], include_text=True)
        by_kind = {a["kind"]: a for a in out["artifacts"]}
        assert {"video", "console_log", "reproduction_steps", "environment_metadata"} == set(by_kind)
        assert all(a["verification"] == "ok" for a in out["artifacts"])
        assert "console line one" in by_kind["console_log"]["text"] and "text" not in by_kind["video"]
        assert out["by_execution"][run["run_id"]]
        only_video = services.evidence.defect_evidence(d["id"], kinds=[EvidenceKind.VIDEO])
        assert [a["kind"] for a in only_video["artifacts"]] == ["video"]
        assert services.evidence.defect_evidence(d["id"], run_id="run_other")["artifacts"] == []
        services.ctx.artifacts.resolve(services.repo.get_artifact(by_kind["video"]["id"])).write_bytes(b"tampered")
        again = {a["kind"]: a for a in services.evidence.defect_evidence(d["id"])["artifacts"]}
        assert again["video"]["verification"] == "size_mismatch"

    def test_manifest_tool_verifies_files(self, packed, services):
        run, _ = packed
        m = services.evidence.manifest(run["run_id"], run["case_id"])
        assert m["failed_verification"] == [] and m["manifest"]["totals"]["count"] == 4
        video = next(a for a in m["manifest"]["artifacts"] if a["kind"] == "video")
        assert video["sha256"] == hashlib.sha256(WEBM).hexdigest() and video["mime_type"] == "video/webm"
        services.ctx.artifacts.resolve(services.repo.get_artifact(video["id"])).unlink()
        assert services.evidence.manifest(run["run_id"])["failed_verification"] == [video["id"]]
        assert services.evidence.manifest(run["run_id"], verify=False)["failed_verification"] == []

    def test_export_zip_contains_verified_artifacts_manifest_and_report(self, packed, services):
        _, d = packed
        out = services.evidence.export_zip(d["id"])
        path = Path(out["export_path"])
        assert path.parent == services.settings.exports_dir and path.is_file()
        assert hashlib.sha256(path.read_bytes()).hexdigest() == out["sha256"] and out["artifact_count"] == 4
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            assert {"manifest.json", "defect.json", "defect.md"} <= set(names)
            manifest = json.loads(z.read("manifest.json"))
            assert all(not n.startswith(("/", "..")) and ".." not in n for n in names)
            for entry in manifest["artifacts"]:
                assert hashlib.sha256(z.read(entry["archive_path"])).hexdigest() == entry["sha256"]
            assert manifest["completeness"][0]["run_id"] == d["run_ids"][0]
        assert services.evidence.export_zip(d["id"], kinds=[EvidenceKind.VIDEO])["artifact_count"] == 1

    def test_export_refuses_corrupt_evidence(self, packed, services):
        _, d = packed
        video = next(a for a in services.repo.list_defect_artifacts(d["id"]) if a.kind is EvidenceKind.VIDEO)
        services.ctx.artifacts.resolve(video).write_bytes(WEBM + b"x")
        with pytest.raises(EvidenceError) as exc:
            services.evidence.export_zip(d["id"])
        assert exc.value.code == "artifact_corrupt" and not list(services.settings.exports_dir.glob("*.zip"))

    def test_storage_report_and_cleanup_report(self, packed, services):
        out = services.evidence.storage_report()
        assert out["usage"]["artifacts"] == 4 and out["retention"]["keep_passed"] == "screenshots"
        clean = services.evidence.cleanup()
        assert clean["dry_run"] is True and clean["freed_bytes"] == 0 and clean["usage_before"]["artifacts"] == 4

    def test_completeness_requires_a_target(self, services):
        with pytest.raises(SafetyError) as exc:
            services.evidence.completeness()
        assert exc.value.code == "invalid_arguments"
