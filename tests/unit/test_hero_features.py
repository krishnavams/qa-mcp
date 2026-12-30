"""Unit tests for the six hero features: self-healing locators, visual baseline diff & static WCAG audit,
read-only API/async polling outcome checks, PR release readiness gate, fix-brief handoff, and HTML dashboard."""

from __future__ import annotations

import http.server
import json
import struct
import subprocess
import threading
import zlib
from pathlib import Path

import pytest
from pydantic import ValidationError

from coded_autonomous_qa.business.api_checks import extract_json_path, run_api_check
from coded_autonomous_qa.business.models import (
    AcceptanceVerdict,
    ApiCheck,
    Expectation,
    OutcomeCheck,
    OutcomeSource,
    ScenarioKind,
)
from coded_autonomous_qa.business.report import render_html
from coded_autonomous_qa.knowledge.models import ControlObservation, FieldObservation, ScreenObservation
from coded_autonomous_qa.safety.guards import SafetyError
from tests.unit.business_outcome_support import (
    _defect,
    _investigate,
    _positive_run,
    _rejected_business_run,
)
from tests.unit.business_support import build_app


def _write_png(path: Path, width: int, height: int, rgb: tuple[int, int, int], patch: dict | None = None) -> None:
    """Create a tiny valid non-interlaced 8-bit RGB PNG using stdlib only."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type None
        for x in range(width):
            color = rgb
            if patch and patch["x"] <= x < patch["x"] + patch["w"] and patch["y"] <= y < patch["y"] + patch["h"]:
                color = patch["rgb"]
            raw.extend(color)

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


# ----------------------------------------------------------------------------- 1. Self-healing locators
class TestLocatorHealing:
    def test_proposes_best_observed_component_and_never_auto_verifies(self, services):
        ids = build_app(services)
        out = services.healing.propose(
            ids["app"],
            ids["new"],
            broken_selector="#old-submit-btn",
            target_description="Submit loan application button",
            expected_role="button",
            expected_label="Submit application",
        )
        assert out["execution_state"] == "analyzed"
        assert out["proposals"]
        top = out["proposals"][0]
        assert top["component_name"] == "Submit application"
        assert top["status"] == "inferred" and top["confidence"] <= 0.6
        assert top["verification"] == "unverified"
        assert Path(out["audit_log"]).is_file()

        # Host report cannot promote a heal proposal to verified
        rec = services.healing.record_outcome(
            ids["app"], top["proposal_id"], "verified", verification="host_reported", note="looked good"
        )
        assert rec["status"] == "inferred" and rec["verification"] == "host_reported"
        hist = services.healing.history(ids["app"])
        assert len(hist["entries"]) == len(out["proposals"]) + 1
        logged_ids = {e.get("proposal_id") for e in hist["entries"] if e.get("event") != "outcome"}
        assert logged_ids == {p["proposal_id"] for p in out["proposals"]}

    def test_foreign_screen_refused(self, services):
        ids = build_app(services)
        app2 = services.explorer.register_application("Other", "http://localhost:9001/")["application"]["id"]
        with pytest.raises(SafetyError) as err:
            services.healing.propose(app2, ids["new"], "#x", "submit")
        assert err.value.code == "foreign_screen"


# ----------------------------------------------------------------------------- 2. Release readiness gate
class TestReleaseGate:
    def _init_git_repo(self, path: Path) -> Path:
        repo = path / "apprepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "qa@example.test"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "QA"], cwd=repo, check=True, capture_output=True)
        (repo / "loans").mkdir()
        (repo / "loans" / "service.py").write_text("def submit():\n    return True\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
        (repo / "loans" / "service.py").write_text("def submit():\n    return False\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "change loans"], cwd=repo, check=True, capture_output=True)
        return repo

    def test_no_go_when_impacted_process_has_rejected_outcome(self, loan, workspace):
        svc, ids, pid, db = loan
        repo = self._init_git_repo(workspace)
        _rejected_business_run(svc, pid, db)
        out = svc.release_gate.assess(str(repo), base="HEAD~1", head="HEAD", app_id=ids["app"])
        assert out["execution_state"] == "analyzed"
        assert out["verdict"] == "no_go"
        assert out["impacted_processes"]
        assert Path(out["report_path"]).is_file()
        assert Path(out["json_path"]).is_file()
        assert "NO GO" in out["markdown"]

    def test_go_when_impacted_process_is_accepted(self, loan, workspace):
        svc, ids, pid, db = loan
        repo = self._init_git_repo(workspace)
        _positive_run(svc, pid, db)
        out = svc.release_gate.assess(str(repo), base="HEAD~1", head="HEAD", app_id=ids["app"])
        assert out["verdict"] == "go"
        assert out["blocking_defects"] == []


# ----------------------------------------------------------------------------- 3. Fix-brief loop
class TestFixBrief:
    def test_exports_masked_brief_with_verification_loop(self, loan):
        svc, _ids, pid, db = loan
        _out, _s, _m, _c, rid, _last = _rejected_business_run(svc, pid, db)
        d = _defect(svc, rid)["defect"]
        inv, _analysis, _rc = _investigate(svc, d["id"])
        out = svc.fix_brief.export(inv)
        assert out["execution_state"] == "analyzed"
        assert out["brief"]["classification"] == "probable_defect"
        assert out["brief"]["server_observed_facts"]
        assert any("verify_regression_test" in step for step in out["brief"]["verification_loop"])
        assert Path(out["report_path"]).is_file()
        assert Path(out["json_path"]).is_file()
        assert "## Red -> Fix -> Green verification loop" in out["markdown"]


# ----------------------------------------------------------------------------- 4. Read-only API & async polling
class TestApiOutcomeChecks:
    def test_json_path_extraction(self):
        from coded_autonomous_qa.business.api_checks import _MISSING

        payload = {"data": {"items": [{"status": "Approved"}, {"status": "Pending"}]}}
        assert extract_json_path(payload, "data.items.0.status") == "Approved"
        assert extract_json_path(payload, "data.items.5.status") is _MISSING

    def test_model_validates_api_get_shape(self):
        chk = OutcomeCheck(
            description="API shows Approved",
            source=OutcomeSource.API_GET,
            api=ApiCheck(url="http://localhost:8000/status", json_path="state", poll_timeout_s=5),
            expect=Expectation(op="equals", value="Approved"),
        )
        assert chk.source is OutcomeSource.API_GET
        with pytest.raises(ValidationError):
            OutcomeCheck(description="Missing api", source=OutcomeSource.API_GET, expect=Expectation(op="exists"))

    def test_blocks_disallowed_or_prod_host_without_request(self, settings):
        api = ApiCheck(url="https://prod.bank.com/api/status", json_path="state")
        res = run_api_check(api, Expectation(op="equals", value="Approved"), settings)
        assert res["verdict"] is AcceptanceVerdict.UNVERIFIED
        assert res["reason_code"] == "source_not_configured"

    def test_async_polling_reaches_accepted_eventually(self, settings):
        state = {"calls": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                state["calls"] += 1
                status = "Approved" if state["calls"] >= 2 else "Pending"
                body = json.dumps({"application": {"status": status}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://localhost:{srv.server_port}/api/app/1"
            res = run_api_check(
                ApiCheck(url=url, json_path="application.status", poll_timeout_s=2.0, poll_interval_s=0.2),
                Expectation(op="equals", value="Approved"),
                settings,
            )
            assert res["verdict"] is AcceptanceVerdict.ACCEPTED
            assert res["verification"].value == "independently_verified"
            assert state["calls"] >= 2
            assert "poll(s)" in res["reason"]
        finally:
            srv.shutdown()


# ----------------------------------------------------------------------------- 5. Visual diff & WCAG audit
class TestVisualAndA11y:
    def test_visual_baseline_save_match_diff_and_mask(self, services, workspace):
        ids = build_app(services)
        base_img = workspace / "base.png"
        same_img = workspace / "same.png"
        changed_img = workspace / "changed.png"
        _write_png(base_img, 10, 10, (255, 255, 255))
        _write_png(same_img, 10, 10, (255, 255, 255))
        _write_png(changed_img, 10, 10, (255, 255, 255), patch={"x": 0, "y": 0, "w": 5, "h": 5, "rgb": (0, 0, 0)})

        missing = services.visual_a11y.compare_visual_baseline(ids["app"], ids["new"], str(base_img))
        assert missing["status"] == "baseline_missing"

        saved = services.visual_a11y.compare_visual_baseline(ids["app"], ids["new"], str(base_img), save_baseline=True)
        assert saved["status"] == "baseline_saved"

        matched = services.visual_a11y.compare_visual_baseline(ids["app"], ids["new"], str(same_img))
        assert matched["status"] == "match" and matched["diff_ratio"] == 0.0

        changed = services.visual_a11y.compare_visual_baseline(ids["app"], ids["new"], str(changed_img))
        assert changed["status"] == "changed" and changed["diff_ratio"] == 0.25

        masked = services.visual_a11y.compare_visual_baseline(
            ids["app"],
            ids["new"],
            str(changed_img),
            mask_regions=[{"x": 0, "y": 0, "width": 5, "height": 5}],
        )
        assert masked["status"] == "match" and masked["diff_ratio"] == 0.0

    def test_static_accessibility_audit_reports_wcag_findings(self, services):
        ids = build_app(services)
        obs = ScreenObservation(
            url="http://localhost:8000/bad",
            title="",
            headings=[],
            fields=[
                FieldObservation(name="email", type="text", placeholder="Email", selector="#email"),
                FieldObservation(name="dup", type="text", label="First", selector="#d1"),
                FieldObservation(name="dup", type="text", label="Second", selector="#d2"),
            ],
            controls=[ControlObservation(kind="button", label=" ", selector="#icon-btn")],
            source_tool="browser",
        )
        sid = services.explorer.record_screen_observation(ids["app"], obs)["screen"]["id"]
        audit = services.visual_a11y.audit_accessibility(ids["app"], sid)
        assert audit["audit_basis"] == "observed_static_audit"
        rules = {f["rule"] for f in audit["findings"]}
        assert {"page-has-title", "missing-heading", "input-missing-label", "duplicate-field-name"} <= rules
        assert "control-missing-accessible-name" in rules


# ----------------------------------------------------------------------------- 6. HTML dashboard
class TestHtmlDashboard:
    def test_dashboard_has_kpis_heatmap_csp_and_no_script(self, loan):
        svc, ids, pid, db = loan
        _positive_run(svc, pid, db)
        data = svc.reports.application_report(ids["app"])
        page = render_html(data)
        assert "<script" not in page.lower()
        assert "default-src 'none'; style-src 'unsafe-inline'" in page
        assert "Business QA Dashboard" in page
        assert "Scenario Coverage Matrix" in page
        assert 'class="kpis"' in page
        assert '<details class="card" open>' in page
        assert ScenarioKind.POSITIVE.value.replace("_", " ") in page
