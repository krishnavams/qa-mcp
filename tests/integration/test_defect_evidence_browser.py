"""Defect evidence from real Playwright executions: duplicates keep every execution's artifacts."""

from __future__ import annotations

import http.server
import importlib.util
import json
import threading
import zipfile
from pathlib import Path

import pytest

from tests.integration.evidence_support import SECRET, Handler, login_steps, make_services, run_cases

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("playwright") is None, reason="playwright not installed (uv sync --extra playwright)"
)

DENIED = "verify 'Access denied' is shown"


@pytest.fixture
def site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
def svc(tmp_path, workspace):
    return make_services(tmp_path, workspace)


def failing_run(svc, site, title="Login is denied", password="pw-1234"):
    """The same failing test, re-executed: a fresh plan each time, so the defect signature is identical."""
    out = run_cases(svc, site, (title, login_steps(password, DENIED)))
    assert out["outcome"] == "failed", out
    return out


def test_defect_links_run_case_step_and_the_full_artifact_set(svc, site):
    out = failing_run(svc, site)
    res = svc.bugs.create_defect_report(out["run_id"])
    d = res["defect"]
    occ = d["occurrences"][0]
    assert occ["run_id"] == out["run_id"] and occ["test_case_id"] == out["case_ids"][0] and occ["step_id"]
    kinds = {a.kind.value for a in svc.repo.list_defect_artifacts(d["id"])}
    assert {"video", "playwright_trace", "har", "console_log", "network_log", "dom_snapshot", "screenshot"} <= kinds
    assert {"environment_metadata", "reproduction_steps"} <= kinds
    assert res["evidence_completeness"]["complete"] is True, res["evidence_completeness"]
    report = Path(d["report_path"]).read_text()
    assert "## Evidence package" in report and "req-abc-123" in report and "Reproduction information" in report
    failed_shot = [a for a in svc.repo.list_defect_artifacts(d["id"]) if a.metadata.get("step_status") == "failed"]
    assert failed_shot and failed_shot[0].step_id == occ["step_id"]


def test_duplicate_defect_retains_artifacts_from_separate_executions(svc, site):
    first, second = failing_run(svc, site), failing_run(svc, site)
    d1 = svc.bugs.create_defect_report(first["run_id"])["defect"]
    d2 = svc.bugs.create_defect_report(second["run_id"])["defect"]
    assert d2["id"] == d1["id"] and d2["status"] == "reproduced"
    arts = svc.repo.list_defect_artifacts(d1["id"])
    videos = [a for a in arts if a.kind.value == "video"]
    assert {a.run_id for a in videos} == {first["run_id"], second["run_id"]} and len({a.sha256 for a in videos}) == 2
    assert {o["run_id"] for o in d2["occurrences"]} == {first["run_id"], second["run_id"]}
    # the first execution's evidence is still intact and verifiable after the second was merged in
    assert all(svc.ctx.artifacts.verify(a) == {"status": "ok"} for a in arts)
    report = Path(d2["report_path"]).read_text()
    assert "Execution 1" in report and "Execution 2" in report
    # cleanup (even a real one) cannot touch either execution's evidence
    cleaned = svc.evidence.cleanup(dry_run=False)
    assert cleaned["removed"] == []
    assert len(svc.repo.list_defect_artifacts(d1["id"])) == len(arts)


def test_export_zip_of_a_duplicate_defect_contains_both_executions(svc, site):
    first, second = failing_run(svc, site), failing_run(svc, site)
    svc.bugs.create_defect_report(first["run_id"])
    d = svc.bugs.create_defect_report(second["run_id"])["defect"]
    out = svc.evidence.export_zip(d["id"])
    assert out["complete"] is True
    with zipfile.ZipFile(out["export_path"]) as z:
        manifest = json.loads(z.read("manifest.json"))
        runs = {e["run_id"] for e in manifest["artifacts"]}
        assert runs == {first["run_id"], second["run_id"]}
        videos = [n for n in z.namelist() if n.endswith(".webm")]
        assert len(videos) == 2 and all(z.read(n)[:4] == b"\x1a\x45\xdf\xa3" for n in videos)
        assert len(manifest["completeness"]) == 2


def test_secret_run_defect_package_is_clean_and_explains_the_missing_video(svc, site, monkeypatch):
    monkeypatch.setenv("CODED_QA_SECRET_UNIT_PW", SECRET)
    out = failing_run(svc, site, "Login with secret", "${secret:UNIT_PW}")
    res = svc.bugs.create_defect_report(out["run_id"])
    comp = res["evidence_completeness"]
    assert comp["kinds"]["video"]["status"] == "disabled_by_policy" and "redacted" in comp["kinds"]["video"]["reason"]
    assert comp["complete"] is True  # a deliberately disabled kind is not a gap
    zipped = svc.evidence.export_zip(res["defect"]["id"])
    with zipfile.ZipFile(zipped["export_path"]) as z:
        blob = b"".join(z.read(n) for n in z.namelist() if not n.endswith((".png", ".webm")))
        inner = [n for n in z.namelist() if n.endswith("playwright_trace" + ".zip") or "playwright_trace" in n]
        assert SECRET.encode() not in blob
        for name in inner:
            import io

            with zipfile.ZipFile(io.BytesIO(z.read(name))) as t:
                assert all(SECRET.encode() not in t.read(n) for n in t.namelist() if not n.endswith((".jpeg", ".png")))
    assert SECRET not in Path(res["defect"]["report_path"]).read_text()
    assert SECRET not in json.dumps(res["defect"])


def test_passing_runs_report_discarded_heavy_kinds_as_such(svc, site):
    out = run_cases(svc, site, ("Login works", login_steps()))
    assert out["outcome"] == "passed"
    comp = svc.evidence.completeness(run_id=out["run_id"])["cases"][0]
    assert comp["complete"] is True
    assert comp["kinds"]["video"]["status"] == "discarded_by_retention"
    assert comp["kinds"]["screenshot"]["status"] == "captured"
    assert comp["kinds"]["reproduction_steps"]["status"] == "not_applicable"
