"""Regression tests covering fixes across feature graph, release gate, API checks,
healing, visual/a11y, config/CLI, reports, and fix briefs."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import threading
import zlib
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from coded_autonomous_qa.adapters.browser.base import StepOutcome
from coded_autonomous_qa.business import report as report_mod
from coded_autonomous_qa.business.api_checks import MAX_API_BYTES, run_api_check
from coded_autonomous_qa.business.models import (
    AcceptanceVerdict,
    ApiCheck,
    BusinessOutcome,
    BusinessProcess,
    CheckResult,
    Condition,
    Expectation,
    ExpectOp,
    KnowledgeOrigin,
    OutcomeCheck,
    OutcomeSource,
    ProcessProposal,
    ProcessStep,
    ProposedStep,
    ScenarioKind,
    ScenarioPlanning,
)
from coded_autonomous_qa.business.scenarios import _CaseBuilder
from coded_autonomous_qa.cli import cmd_coded_config
from coded_autonomous_qa.config import PermissionMode, Settings, load_settings
from coded_autonomous_qa.investigation.models import Investigation
from coded_autonomous_qa.knowledge.models import (
    ControlObservation,
    Defect,
    Evidence,
    EvidenceKind,
    ExecutionState,
    FieldObservation,
    PomReference,
    ScreenObservation,
    StepStatus,
    TestCase,
    TestRun,
    VerificationLevel,
)
from coded_autonomous_qa.safety.guards import SafetyError
from coded_autonomous_qa.server import Services, create_server


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _encode_png(
    width: int,
    height: int,
    rows: list[bytes],
    *,
    color_type: int = 2,
    palette: list[tuple[int, int, int]] | None = None,
) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    raw = b"".join(b"\x00" + row for row in rows)
    parts = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr)]
    if palette is not None:
        plte = b"".join(bytes((r, g, b)) for r, g, b in palette)
        parts.append(_png_chunk(b"PLTE", plte))
    parts.append(_png_chunk(b"IDAT", zlib.compress(raw)))
    parts.append(_png_chunk(b"IEND", b""))
    return b"".join(parts)


def _init_git_repo(repo_dir: Path, files_v1: dict[str, str], files_v2: dict[str, str]) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "qa@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "QA Bot"], cwd=repo_dir, check=True, capture_output=True)
    for rel, content in files_v1.items():
        path = repo_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v1"], cwd=repo_dir, check=True, capture_output=True)
    for rel, content in files_v2.items():
        path = repo_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v2"], cwd=repo_dir, check=True, capture_output=True)
    return repo_dir


def _isolated_server(
    tmp_path: Path,
    *,
    mode: PermissionMode = PermissionMode.DISCOVERY,
    automation_engine: str | None = None,
) -> tuple[object, Services]:
    s = Settings(
        data_dir=tmp_path / ".qa-mcp",
        environment="qa",
        permission_mode=mode,
        automation_engine=automation_engine,
        allowed_hosts=["localhost", "127.0.0.1"],
        allowed_roots=[tmp_path],
    )
    return create_server(s)


def _setup_app(services: Services, base_url: str = "http://localhost:8080") -> str:
    return services.explorer.register_application("FixApp", base_url, "qa")["application"]["id"]


def _verified_check() -> list[CheckResult]:
    return [
        CheckResult(
            check_id="chk_1",
            description="Verified check",
            source=OutcomeSource.API_GET,
            verdict=AcceptanceVerdict.ACCEPTED,
            verification=VerificationLevel.INDEPENDENTLY_VERIFIED,
            reason="ok",
        )
    ]


class TestExplorerAndFeatureGraphFixes:
    def test_reobserving_unchanged_screen_keeps_component_ids_stable(self, services):
        app_id = _setup_app(services)
        obs = ScreenObservation(
            url="http://localhost:8080/profile",
            source_tool="playwright",
            title="Profile",
            headings=["Profile"],
            fields=[
                FieldObservation(name="email", label="Email", selector="#email"),
                FieldObservation(name="dup", label="Dup 1", selector="#dup-1"),
                FieldObservation(name="dup", label="Dup 2", selector="#dup-2"),
            ],
            controls=[ControlObservation(label="Save", kind="button", selector="#save-btn")],
        )
        scr1 = services.explorer.record_screen_observation(app_id, obs)["screen"]
        cmps1 = [(c.kind, c.name, c.id) for c in services.repo.list_components(scr1["id"])]
        g1 = services.feature_graph.build(app_id)
        assert g1["version"] == 1

        scr2 = services.explorer.record_screen_observation(app_id, obs)["screen"]
        cmps2 = [(c.kind, c.name, c.id) for c in services.repo.list_components(scr2["id"])]
        assert scr1["id"] == scr2["id"]
        assert cmps1 == cmps2

        g2 = services.feature_graph.build(app_id)
        assert g2["changed"] is False
        assert g2["summary"]["components_stale"] == 0

    def test_pom_selector_correlation_and_upsert_persistence(self, tmp_path):
        _, svc = _isolated_server(tmp_path)
        app_id = _setup_app(svc)
        home_id = svc.explorer.record_screen_observation(
            app_id,
            ScreenObservation(
                url="http://localhost:8080/",
                source_tool="playwright",
                title="Home",
                headings=["Home"],
                controls=[ControlObservation(label="Billing", kind="link", href="/billing")],
            ),
        )["screen"]["id"]
        login_id = svc.explorer.record_screen_observation(
            app_id,
            ScreenObservation(
                url="http://localhost:8080/login",
                source_tool="playwright",
                title="Login",
                headings=["Login"],
                fields=[FieldObservation(name="email", label="Email Address", selector="#email")],
                controls=[ControlObservation(label="Sign in", kind="button", selector="button.primary")],
            ),
        )["screen"]["id"]
        svc.explorer.record_navigation(app_id, home_id, login_id, "Click Login", "playwright")
        pom_file = tmp_path / "login_page.py"
        pom_file.write_text("class LoginPage: pass\n", encoding="utf-8")
        svc.repo.save_pom(
            PomReference(
                id="pom_login",
                class_name="LoginPage",
                file_path=str(pom_file),
                locators={"email_input": "#email", "submit_btn": "button.primary"},
                screen_id=login_id,
                match_confidence=0.95,
            )
        )

        svc.feature_graph.build(app_id, home_screen_id=home_id)
        login_path = svc.feature_graph.get_feature_path(app_id, "Login")
        email_cmp = next(c for c in login_path["components"] if c["name"] == "email")
        assert any(
            ref["pom_class"] == "LoginPage" and ref["locator_key"] == "email_input"
            for ref in email_cmp["how_to_get"]["pom_refs"]
        )

        # Enrich existing feature and create a custom feature in a custom module
        svc.feature_graph.upsert_feature(
            app_id,
            "Login",
            module="identity",
            screen_ids=[login_id],
            description="User curated login description",
            tags=["auth-critical"],
        )
        svc.feature_graph.upsert_feature(
            app_id,
            "Invoice Export",
            module="CustomBilling",
            screen_ids=[login_id],
            description="Custom module feature",
        )
        # Rebuild derived graph: overrides & custom module stay active (not stale)
        svc.feature_graph.build(app_id, home_screen_id=home_id)
        stored = svc.feature_graph._load(app_id)
        assert stored["modules"]["custombilling"]["status"] == "active"
        assert stored["features"]["feat:invoice-export"]["status"] == "active"
        assert stored["features"]["feat:login"]["description"] == "User curated login description"
        assert stored["features"]["feat:login"]["module"] == "identity"

        # Move Invoice Export to Reporting and confirm old module no longer references it
        svc.feature_graph.upsert_feature(
            app_id,
            "Invoice Export",
            module="Reporting",
            screen_ids=[login_id],
            description="Moved to reporting",
        )
        after_move = svc.feature_graph._load(app_id)
        assert "feat:invoice-export" not in after_move["modules"]["custombilling"]["feature_ids"]
        assert "feat:invoice-export" in after_move["modules"]["reporting"]["feature_ids"]

    def test_upsert_strict_validation_slug_collision_bfs_shortest_ranking_and_md_escape(self, services):
        app_id = _setup_app(services)
        home_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(url="http://localhost:8080/", source_tool="pw", title="Home", headings=["Home"]),
        )["screen"]["id"]
        a_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(url="http://localhost:8080/a", source_tool="pw", title="Mid A", headings=["Mid A"]),
        )["screen"]["id"]
        x_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(url="http://localhost:8080/x", source_tool="pw", title="Mid X", headings=["Mid X"]),
        )["screen"]["id"]
        y_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(url="http://localhost:8080/y", source_tool="pw", title="Mid Y", headings=["Mid Y"]),
        )["screen"]["id"]
        pay_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(
                url="http://localhost:8080/pay",
                source_tool="pw",
                title="Pay",
                headings=["Pay"],
                controls=[ControlObservation(label="Save | Now", kind="button", selector="#pay-save")],
            ),
        )["screen"]["id"]
        payment_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(
                url="http://localhost:8080/payment",
                source_tool="pw",
                title="Payment | Portal",
                headings=["Payment | Portal"],
            ),
        )["screen"]["id"]
        login1_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(url="http://localhost:8080/login", source_tool="pw", title="Login", headings=["Login"]),
        )["screen"]["id"]
        login2_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(
                url="http://localhost:8080/login2", source_tool="pw", title="Login!", headings=["Login!"]
            ),
        )["screen"]["id"]

        with pytest.raises(SafetyError):
            services.feature_graph.upsert_feature(app_id, "Bad", screen_ids=[home_id, "scr_missing"])
        with pytest.raises(SafetyError):
            services.feature_graph.upsert_feature(
                app_id, "BadCmp", screen_ids=[pay_id], component_ids=["cmp_nonexistent"]
            )

        services.explorer.record_navigation(app_id, home_id, x_id, "Go X", "pw")
        services.explorer.record_navigation(app_id, x_id, y_id, "Go Y", "pw")
        services.explorer.record_navigation(app_id, y_id, pay_id, "Go Pay Slow", "pw")
        services.explorer.record_navigation(app_id, home_id, a_id, "Go A", "pw")
        services.explorer.record_navigation(app_id, a_id, pay_id, "Go Pay Fast", "pw")
        services.explorer.record_navigation(app_id, home_id, payment_id, "Go Payment", "pw")
        services.explorer.record_navigation(app_id, home_id, login1_id, "Go Login 1", "pw")
        services.explorer.record_navigation(app_id, home_id, login2_id, "Go Login 2", "pw")

        services.feature_graph.build(app_id, home_screen_id=home_id)
        stored = services.feature_graph._load(app_id)
        login_feats = [f for f in stored["features"].values() if f["name"] in ("Login", "Login!")]
        assert len(login_feats) == 2 and len({f["id"] for f in login_feats}) == 2

        pay_res = services.feature_graph.get_feature_path(app_id, "Pay")
        assert pay_res["feature"]["name"] == "Pay"
        assert len(pay_res["feature"]["home_path"]) == 2

        md = services.feature_graph.markdown(app_id)
        assert "Save \\| Now" in md
        assert "Payment \\| Portal" in md


class TestConfigAndCliFixes:
    def test_project_dir_defaults_allowed_roots_without_overriding_explicit(self, monkeypatch, tmp_path):
        proj = tmp_path / "proj"
        other = tmp_path / "explicit_root"
        monkeypatch.setenv("CODED_QA_PROJECT_DIR", str(proj))
        monkeypatch.delenv("CODED_QA_ALLOWED_ROOTS", raising=False)
        monkeypatch.delenv("CODED_QA_DATA_DIR", raising=False)
        s1 = load_settings()
        assert s1.allowed_roots == [proj.resolve()]

        monkeypatch.setenv("CODED_QA_ALLOWED_ROOTS", str(other))
        s2 = load_settings()
        assert s2.allowed_roots == [other.resolve()]

    def test_cli_coded_config_includes_project_dir(self, capsys, tmp_path):
        class Args:
            project_dir = str(tmp_path)

        assert cmd_coded_config(Args()) == 0
        payload = json.loads(capsys.readouterr().out)
        env = payload["mcp_servers"]["coded-autonomous-qa"]["env"]
        assert env["CODED_QA_PROJECT_DIR"] == str(tmp_path.resolve())
        assert env["CODED_QA_ALLOWED_ROOTS"] == str(tmp_path.resolve())


class TestLocatorHealingFixes:
    def test_logs_all_candidates_and_rejects_unknown_proposal_id(self, services):
        app_id = _setup_app(services)
        scr_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(
                url="http://localhost:8080/apply",
                source_tool="pw",
                title="Apply",
                controls=[
                    ControlObservation(label="Submit application", kind="button", selector="#submit-app"),
                    ControlObservation(label="Save application", kind="button", selector="#save-app"),
                ],
            ),
        )["screen"]["id"]
        out = services.healing.propose(
            app_id,
            scr_id,
            broken_selector="#old-submit",
            target_description="Submit application button",
            expected_role="button",
            expected_label="Submit application",
        )
        assert len(out["proposals"]) >= 2
        hist = services.healing.history(app_id)
        logged_ids = {e["proposal_id"] for e in hist["entries"] if e.get("event") != "outcome"}
        assert {p["proposal_id"] for p in out["proposals"]}.issubset(logged_ids)

        with pytest.raises(SafetyError) as exc_info:
            services.healing.record_outcome(app_id, "heal_unknown_id", "verified")
        assert exc_info.value.code == "invalid_reference"

    def test_verify_locator_heal_mcp_gate_and_direct_verification(self, tmp_path):
        mcp_exec, svc_exec = _isolated_server(tmp_path, mode=PermissionMode.EXECUTION, automation_engine="playwright")
        app_id = _setup_app(svc_exec)
        scr_id = svc_exec.explorer.record_screen_observation(
            app_id,
            ScreenObservation(
                url="http://localhost:8080/apply",
                source_tool="pw",
                title="Apply",
                controls=[ControlObservation(label="Submit", kind="button", selector="#submit-btn")],
            ),
        )["screen"]["id"]
        proposal_id = svc_exec.healing.propose(
            app_id,
            scr_id,
            broken_selector="#old",
            target_description="Submit",
            expected_role="button",
            expected_label="Submit",
        )["proposals"][0]["proposal_id"]

        class _FakeDirectAdapter:
            @contextmanager
            def session(self):
                yield self

            def navigate(self, url: str) -> str:
                return url

            def evaluate(self, assertion, resolve_value=None):
                return {"passed": True, "status": "passed", "actual": "visible"}

            def _assert(self, assertion, resolve_value):
                return StepOutcome(
                    status=StepStatus.PASSED,
                    verification=VerificationLevel.INDEPENDENTLY_VERIFIED,
                    actual="visible",
                )

            def _count(self, target, action):
                return 1

            def _locate(self, target, action):
                return object()

            def run_step(self, step, **kwargs):
                return StepOutcome(
                    status=StepStatus.PASSED,
                    verification=VerificationLevel.INDEPENDENTLY_VERIFIED,
                    actual="visible",
                )

        class _ReadyEngine:
            name = "playwright"
            mode = "direct"
            ready = True

        # An engine that is not available fails closed (faked, so the result does not depend on what is installed)
        def _no_engine():
            raise SafetyError("Engine 'playwright' is not installed.", code="engine_unavailable")

        svc_exec.ctx.engine = _no_engine
        unavail_res = mcp_exec._tool_manager._tools["verify_locator_heal"].fn(app_id=app_id, proposal_id=proposal_id)
        assert unavail_res["execution_state"] == "blocked"
        assert unavail_res["error_code"] == "engine_unavailable"

        svc_exec.ctx.engine = lambda: _ReadyEngine()
        svc_exec.ctx.direct_adapter = lambda _run_id: _FakeDirectAdapter()
        tool_fn = mcp_exec._tool_manager._tools["verify_locator_heal"].fn
        res = tool_fn(app_id=app_id, proposal_id=proposal_id)
        assert res["execution_state"] == "executed"
        assert res["status"] == "verified"
        assert res["verification"] == "independently_verified"

        # Host-mediated engine refuses direct verification
        mcp_host, _ = _isolated_server(tmp_path, mode=PermissionMode.EXECUTION)
        host_res = mcp_host._tool_manager._tools["verify_locator_heal"].fn(app_id=app_id, proposal_id=proposal_id)
        assert host_res["execution_state"] == "blocked"
        assert host_res["error_code"] == "direct_engine_required"

        # Discovery mode blocks verify_locator_heal
        mcp_disc, _ = _isolated_server(tmp_path, mode=PermissionMode.DISCOVERY, automation_engine="playwright")
        blocked_res = mcp_disc._tool_manager._tools["verify_locator_heal"].fn(app_id=app_id, proposal_id=proposal_id)
        assert blocked_res["execution_state"] == "blocked"


class TestReleaseGateFixes:
    def test_unmapped_no_match_repo_returns_insufficient_evidence(self, tmp_path):
        _, svc = _isolated_server(tmp_path)
        app_id = _setup_app(svc)
        repo = _init_git_repo(tmp_path / "repo_empty", {"a.py": "x = 1\n"}, {"a.py": "x = 2\n"})
        gate = svc.release_gate.assess(str(repo), base="HEAD~1", head="HEAD", app_id=app_id)
        assert gate["verdict"] == "insufficient_evidence"

    def test_open_critical_non_business_defect_blocks_release(self, tmp_path):
        _, svc = _isolated_server(tmp_path)
        app_id = _setup_app(svc)
        scr_id = svc.explorer.record_screen_observation(
            app_id,
            ScreenObservation(
                url="http://localhost:8080/checkout",
                source_tool="pw",
                title="Checkout",
                controls=[ControlObservation(label="Pay", kind="button", selector="#pay")],
            ),
        )["screen"]["id"]
        proc_res = svc.processes.propose_process(
            app_id,
            ProcessProposal(
                name="Checkout",
                objective="Pay",
                steps=[ProposedStep(key="s1", name="Pay", action="Submit payment", screen_id=scr_id)],
            ),
            KnowledgeOrigin.HOST_INFERRED,
            0.9,
            "Observed checkout",
        )
        proc_id = proc_res["process"]["id"]
        svc.repo.save_test_case(
            TestCase(
                id="scn_ok",
                app_id=app_id,
                title="Positive scenario",
                kind=ScenarioKind.POSITIVE.value,
                steps=[],
                context={
                    "process_id": proc_id,
                    "scenario_id": "scn_ok",
                    "scenario_kind": ScenarioKind.POSITIVE.value,
                },
            )
        )
        svc.repo.save_run(TestRun(id="run_ok", app_id=app_id, state=ExecutionState.EXECUTED))
        svc.repo.save_scenario_planning(
            ScenarioPlanning(
                app_id=app_id,
                process_id=proc_id,
                process_version=1,
                requested_kinds=[ScenarioKind.POSITIVE.value],
                generated={ScenarioKind.POSITIVE.value: ["scn_ok"]},
            )
        )
        svc.repo.save_business_outcome(
            BusinessOutcome(
                run_id="run_ok",
                test_case_id="scn_ok",
                scenario_id="scn_ok",
                scenario_kind=ScenarioKind.POSITIVE.value,
                process_id=proc_id,
                process_version=1,
                execution_outcome="executed",
                verdict=AcceptanceVerdict.ACCEPTED,
                checks=_verified_check(),
                reason="Verified",
            )
        )
        # Open critical defect not attached to any business process or investigation must still block
        svc.repo.save_defect(
            Defect(
                app_id=app_id,
                title="Unhandled crash on payment page",
                environment="qa",
                severity="critical",
                signature="sig_crash",
            )
        )
        repo = _init_git_repo(
            tmp_path / "repo_defect",
            {
                "pages/checkout.py": "class CheckoutPage:\n    URL = '/checkout'\n",
                "tests/test_checkout.py": "from pages.checkout import CheckoutPage\n",
            },
            {
                "pages/checkout.py": "class CheckoutPage:\n    URL = '/checkout'\n    VAL = 2\n",
                "tests/test_checkout.py": "from pages.checkout import CheckoutPage\n",
            },
        )
        svc.repo.save_pom(
            PomReference(
                id="pom_checkout",
                class_name="CheckoutPage",
                file_path=str(repo / "pages/checkout.py"),
                locators={"pay": "#pay"},
                screen_id=scr_id,
                match_confidence=0.95,
            )
        )
        svc.regression.map_test_dependencies(str(repo))
        gate = svc.release_gate.assess(str(repo), base="HEAD~1", head="HEAD", app_id=app_id)
        assert gate["verdict"] == "no_go"

    def test_negative_only_accepted_without_positive_run_returns_conditional_go(self, tmp_path):
        _, svc = _isolated_server(tmp_path)
        app_id = _setup_app(svc)
        scr_id = svc.explorer.record_screen_observation(
            app_id,
            ScreenObservation(
                url="http://localhost:8080/transfer",
                source_tool="pw",
                title="Transfer",
                controls=[ControlObservation(label="Send", kind="button", selector="#send")],
            ),
        )["screen"]["id"]
        proc_id = svc.processes.propose_process(
            app_id,
            ProcessProposal(
                name="Transfer",
                objective="Transfer funds",
                steps=[ProposedStep(key="s1", name="Send", action="Submit transfer", screen_id=scr_id)],
            ),
            KnowledgeOrigin.HOST_INFERRED,
            0.9,
            "Observed transfer",
        )["process"]["id"]
        svc.repo.save_test_case(
            TestCase(
                id="scn_neg",
                app_id=app_id,
                title="Negative scenario",
                kind=ScenarioKind.NEGATIVE.value,
                steps=[],
                context={
                    "process_id": proc_id,
                    "scenario_id": "scn_neg",
                    "scenario_kind": ScenarioKind.NEGATIVE.value,
                },
            )
        )
        svc.repo.save_run(TestRun(id="run_neg", app_id=app_id, state=ExecutionState.EXECUTED))
        svc.repo.save_scenario_planning(
            ScenarioPlanning(
                app_id=app_id,
                process_id=proc_id,
                process_version=1,
                requested_kinds=[ScenarioKind.NEGATIVE.value],
                generated={ScenarioKind.NEGATIVE.value: ["scn_neg"]},
            )
        )
        svc.repo.save_business_outcome(
            BusinessOutcome(
                run_id="run_neg",
                test_case_id="scn_neg",
                scenario_id="scn_neg",
                scenario_kind=ScenarioKind.NEGATIVE.value,
                process_id=proc_id,
                process_version=1,
                execution_outcome="executed",
                verdict=AcceptanceVerdict.ACCEPTED,
                checks=_verified_check(),
                reason="Negative scenario passed",
            )
        )
        repo = _init_git_repo(
            tmp_path / "repo_neg_only",
            {
                "pages/transfer.py": "class TransferPage:\n    URL = '/transfer'\n",
                "tests/test_transfer.py": "from pages.transfer import TransferPage\n",
            },
            {
                "pages/transfer.py": "class TransferPage:\n    URL = '/transfer'\n    V = 2\n",
                "tests/test_transfer.py": "from pages.transfer import TransferPage\n",
            },
        )
        svc.repo.save_pom(
            PomReference(
                id="pom_transfer",
                class_name="TransferPage",
                file_path=str(repo / "pages/transfer.py"),
                locators={"send": "#send"},
                screen_id=scr_id,
                match_confidence=0.95,
            )
        )
        svc.regression.map_test_dependencies(str(repo))
        gate = svc.release_gate.assess(str(repo), base="HEAD~1", head="HEAD", app_id=app_id)
        assert gate["verdict"] == "conditional_go"


class TestApiChecksAndScenariosFixes:
    def test_scenario_builder_url_encodes_placeholder_with_spaces(self, services):
        app_id = _setup_app(services)
        scr_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(
                url="http://localhost:8080/orders",
                source_tool="pw",
                title="Orders",
                fields=[FieldObservation(name="note", label="Note", required=True, selector="#note")],
                controls=[ControlObservation(label="Create", kind="button", selector="#create")],
            ),
        )["screen"]["id"]
        proc_id = services.processes.propose_process(
            app_id,
            ProcessProposal(
                name="OrderFlow",
                objective="Create order",
                steps=[
                    ProposedStep(
                        key="create",
                        name="Create",
                        action="Submit order",
                        screen_id=scr_id,
                        postconditions=[
                            Condition(
                                description="Order exists via API",
                                check=OutcomeCheck(
                                    description="Lookup",
                                    source=OutcomeSource.API_GET,
                                    api=ApiCheck(url="http://localhost:8080/api/orders?q={marker}"),
                                    expect=Expectation(op=ExpectOp.EQUALS, value="{marker}"),
                                ),
                            )
                        ],
                    )
                ],
            ),
            KnowledgeOrigin.HOST_INFERRED,
            0.9,
            "Observed",
        )["process"]["id"]
        proc = services.repo.get_process(proc_id)
        builder = _CaseBuilder(proc, services.repo, [], "run_1")
        builder.marker = "run_marker_with spaces"
        filled = builder._fill(
            OutcomeCheck(
                description="Lookup",
                source=OutcomeSource.API_GET,
                api=ApiCheck(url="http://localhost:8080/orders?q={marker}"),
                expect=Expectation(op=ExpectOp.EQUALS, value="{marker}"),
            ),
            proc.steps[0],
        )
        assert filled is not None and filled.api is not None
        assert "run_marker_with%20spaces" in filled.api.url
        inverted = builder._invert(filled, proc.steps[0])
        assert inverted.api.not_found_as_absent is True
        assert inverted.api.expected_status is None

    def test_api_check_404_absent_explicit_500_and_oversized_http_error(self, tmp_path):
        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/missing":
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"{}")
                elif self.path == "/err500":
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"status": "degraded"}')
                elif self.path == "/huge400":
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"x" * (MAX_API_BYTES + 128))
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"ok": true}')

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        settings = Settings(
            data_dir=tmp_path / ".qa-mcp",
            environment="qa",
            allowed_hosts=["127.0.0.1", "localhost"],
            allowed_roots=[tmp_path],
        )
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            r_absent = run_api_check(
                ApiCheck(url=f"{base}/missing", not_found_as_absent=True),
                Expectation(op=ExpectOp.ABSENT),
                settings,
            )
            assert r_absent["verdict"] == AcceptanceVerdict.ACCEPTED

            r_eq_on_404 = run_api_check(
                ApiCheck(url=f"{base}/missing", not_found_as_absent=True),
                Expectation(op=ExpectOp.EQUALS, value="1"),
                settings,
            )
            assert r_eq_on_404["verdict"] == AcceptanceVerdict.REJECTED

            r_500 = run_api_check(
                ApiCheck(url=f"{base}/err500", json_path="status", expected_status=500),
                Expectation(op=ExpectOp.EQUALS, value="degraded"),
                settings,
            )
            assert r_500["verdict"] == AcceptanceVerdict.ACCEPTED

            r_huge = run_api_check(
                ApiCheck(url=f"{base}/huge400", expected_status=400),
                Expectation(op=ExpectOp.ABSENT),
                settings,
            )
            assert r_huge["verdict"] == AcceptanceVerdict.UNVERIFIED
            assert "exceed" in r_huge["reason"].lower() or str(MAX_API_BYTES) in r_huge["reason"]
        finally:
            srv.shutdown()
            srv.server_close()


class TestVisualAndA11yFixes:
    def test_rejects_non_png_baseline_and_invalid_masks(self, tmp_path):
        _, svc = _isolated_server(tmp_path)
        app_id = _setup_app(svc)
        scr_id = svc.explorer.record_screen_observation(
            app_id,
            ScreenObservation(url="http://localhost:8080/home", source_tool="pw", title="Home"),
        )["screen"]["id"]
        bad = tmp_path / "fake.png"
        bad.write_bytes(b"GIF89a_not_a_png")
        with pytest.raises(SafetyError):
            svc.visual_a11y.compare_visual_baseline(app_id, scr_id, str(bad), save_baseline=True)

        good = tmp_path / "valid.png"
        good.write_bytes(_encode_png(2, 2, [bytes([10, 20, 30, 40, 50, 60])] * 2, color_type=2))
        svc.visual_a11y.compare_visual_baseline(app_id, scr_id, str(good), save_baseline=True)
        with pytest.raises(SafetyError):
            svc.visual_a11y.compare_visual_baseline(
                app_id, scr_id, str(good), mask_regions=[{"x": -1, "y": 0, "width": 1, "height": 1}]
            )

    def test_decodes_grayscale_and_indexed_plte_pngs(self, tmp_path):
        _, svc = _isolated_server(tmp_path)
        app_id = _setup_app(svc)
        scr_id = svc.explorer.record_screen_observation(
            app_id,
            ScreenObservation(url="http://localhost:8080/chart", source_tool="pw", title="Chart"),
        )["screen"]["id"]
        gray1 = tmp_path / "gray1.png"
        gray1.write_bytes(_encode_png(2, 2, [bytes([100, 150]), bytes([100, 150])], color_type=0))
        svc.visual_a11y.compare_visual_baseline(app_id, scr_id, str(gray1), save_baseline=True)
        res_gray = svc.visual_a11y.compare_visual_baseline(app_id, scr_id, str(gray1))
        assert res_gray["status"] == "match" and res_gray["diff_ratio"] == 0.0

        pal = [(255, 0, 0), (0, 255, 0)]
        idx1 = tmp_path / "idx1.png"
        idx2 = tmp_path / "idx2.png"
        idx1.write_bytes(_encode_png(2, 2, [bytes([0, 1]), bytes([0, 1])], color_type=3, palette=pal))
        idx2.write_bytes(_encode_png(2, 2, [bytes([0, 0]), bytes([0, 1])], color_type=3, palette=pal))
        svc.visual_a11y.compare_visual_baseline(app_id, scr_id, str(idx1), save_baseline=True)
        assert svc.visual_a11y.compare_visual_baseline(app_id, scr_id, str(idx1))["status"] == "match"
        diff_idx = svc.visual_a11y.compare_visual_baseline(app_id, scr_id, str(idx2))
        assert diff_idx["status"] == "changed" and diff_idx["changed_pixels"] == 1 and diff_idx["method"] == "pixel_rgb"

    def test_wcag_2_4_4_flags_generic_link_not_submit_button(self, services):
        app_id = _setup_app(services)
        scr_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(
                url="http://localhost:8080/form",
                source_tool="pw",
                title="Form",
                headings=["Form"],
                controls=[
                    ControlObservation(label="Submit", kind="button", selector="#submit"),
                    ControlObservation(label="click here", kind="link", href="/help", selector="a.help"),
                ],
            ),
        )["screen"]["id"]
        audit = services.visual_a11y.audit_accessibility(app_id, scr_id)
        sc_244 = [f for f in audit["findings"] if f.get("wcag") == "2.4.4"]
        assert any("click here" in (f.get("target") or "").lower() for f in sc_244)
        assert not any("submit" in (f.get("target") or "").lower() for f in sc_244)


class TestFixBriefAndHtmlReportFixes:
    def test_fix_brief_warns_when_unanalysed_and_includes_approval_id(self, services):
        app_id = _setup_app(services)
        defect = services.repo.save_defect(
            Defect(app_id=app_id, title="Broken Save", environment="qa", severity="high", signature="sig_1")
        )
        inv = services.repo.save_investigation(Investigation(defect_id=defect.id))
        out1 = services.fix_brief.export(inv)
        assert len(out1["brief"]["warnings"]) == 2
        assert "## Warnings" in out1["markdown"]
        assert "generate_regression_test" in "\n".join(out1["brief"]["verification_loop"])

        inv.summary["test_proposal"] = {"approval_id": "apr_abc123"}
        out2 = services.fix_brief.export(inv)
        assert "apr_abc123" in "\n".join(out2["brief"]["verification_loop"])

    def test_html_report_shows_blocked_kpi_full_heatmap_labels_and_skips_empty_table(self, services):
        app_id = _setup_app(services)
        scr_id = services.explorer.record_screen_observation(
            app_id,
            ScreenObservation(url="http://localhost:8080/p", source_tool="pw", title="P"),
        )["screen"]["id"]
        ev = [Evidence(kind=EvidenceKind.OBSERVATION, summary="observed", ref=scr_id)]
        proc_blocked = services.repo.save_process(
            BusinessProcess(
                app_id=app_id,
                name="BlockedFlow",
                origin=KnowledgeOrigin.HOST_INFERRED,
                confidence=0.6,
                evidence=ev,
                steps=[
                    ProcessStep(
                        order=1,
                        name="Step 1",
                        action="Do step",
                        screen_id=scr_id,
                        origin=KnowledgeOrigin.HOST_INFERRED,
                        confidence=0.6,
                        evidence=ev,
                    )
                ],
            )
        )
        services.repo.save_test_case(
            TestCase(
                id="scn_1",
                app_id=app_id,
                title="Blocked scenario",
                kind=ScenarioKind.POSITIVE.value,
                steps=[],
                context={
                    "process_id": proc_blocked.id,
                    "scenario_id": "scn_1",
                    "scenario_kind": ScenarioKind.POSITIVE.value,
                },
            )
        )
        services.repo.save_run(TestRun(id="run_b", app_id=app_id, state=ExecutionState.EXECUTED))
        services.repo.save_scenario_planning(
            ScenarioPlanning(
                app_id=app_id,
                process_id=proc_blocked.id,
                process_version=1,
                requested_kinds=[ScenarioKind.POSITIVE.value],
                generated={ScenarioKind.POSITIVE.value: ["scn_1"]},
            )
        )
        services.repo.save_business_outcome(
            BusinessOutcome(
                run_id="run_b",
                test_case_id="scn_1",
                scenario_id="scn_1",
                scenario_kind=ScenarioKind.POSITIVE.value,
                process_id=proc_blocked.id,
                process_version=1,
                execution_outcome="blocked",
                verdict=AcceptanceVerdict.BLOCKED,
                reason="Never reached",
            )
        )
        proc_empty = services.repo.save_process(
            BusinessProcess(
                app_id=app_id,
                name="EmptyFlow",
                origin=KnowledgeOrigin.HOST_INFERRED,
                confidence=0.6,
                evidence=ev,
                steps=[
                    ProcessStep(
                        order=1,
                        name="Step 1",
                        action="Do step",
                        screen_id=scr_id,
                        origin=KnowledgeOrigin.HOST_INFERRED,
                        confidence=0.6,
                        evidence=ev,
                    )
                ],
            )
        )
        assert proc_empty.id != proc_blocked.id
        report_data = services.reports.application_report(app_id)
        html = report_mod.render_html(report_data)
        assert "1 blocked" in html
        assert "blocked 1/1" in html
        assert "bloc 1/1" not in html
        assert "No scenarios planned for this process yet." in html


class TestImportsAndMcpRegistration:
    @pytest.mark.parametrize(
        "module",
        [
            "coded_autonomous_qa.engines.feature_graph",
            "coded_autonomous_qa.engines.workspace_memory",
            "coded_autonomous_qa.engines.healing",
            "coded_autonomous_qa.engines.release_gate",
            "coded_autonomous_qa.engines.visual_a11y",
            "coded_autonomous_qa.business.api_checks",
            "coded_autonomous_qa.investigation.fix_brief",
        ],
    )
    def test_new_modules_import_cleanly_in_isolation(self, module):
        proc = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            capture_output=True,
            text=True,
            env={**os.environ},
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    def test_verify_locator_heal_registered_and_documented(self, tmp_path):
        s = Settings(data_dir=tmp_path / ".qa-mcp", allowed_hosts=["localhost"], allowed_roots=[tmp_path])
        mcp, _ = create_server(s)
        tool = mcp._tool_manager._tools["verify_locator_heal"]
        assert tool.annotations.read_only_hint is False
        docs_text = (Path(__file__).resolve().parents[2] / "docs" / "tools.md").read_text(encoding="utf-8")
        assert "`verify_locator_heal` | execution" in docs_text
