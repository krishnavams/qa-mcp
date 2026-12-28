"""Unit tests for .qa-mcp project-local storage/memory and the Feature Taxonomy & Incremental Graph engine."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coded_autonomous_qa.config import load_settings
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import ControlObservation, FieldObservation, ScreenObservation
from coded_autonomous_qa.safety.guards import SafetyError
from coded_autonomous_qa.server import Services


def _build_services(tmp_path: Path, workspace: Path, *, data_dir: Path, gitignore_all: bool = False) -> Services:
    from tests.conftest import make_settings

    s = make_settings(tmp_path, workspace)
    s = s.model_copy(
        update={
            "data_dir": data_dir,
            "local_storage": data_dir.name == ".qa-mcp",
            "gitignore_all": gitignore_all,
        }
    )
    s.ensure_dirs()
    return Services(s, SQLiteKnowledgeRepository(s.db_path))


def _seed_home_and_feature(svc: Services) -> dict[str, str]:
    app_id = svc.explorer.register_application("ShopApp", "http://localhost:3000/")["application"]["id"]
    home_obs = ScreenObservation(
        url="http://localhost:3000/",
        title="Home",
        screen_name="Home",
        headings=["Welcome"],
        controls=[ControlObservation(label="Loans", kind="link", selector="a[href='/loans']", href="/loans")],
        source_tool="browser",
    )
    home_id = svc.explorer.record_screen_observation(app_id, home_obs)["screen"]["id"]

    loans_obs = ScreenObservation(
        url="http://localhost:3000/loans/new",
        title="New Loan",
        screen_name="New Loan",
        headings=["Apply for loan"],
        fields=[
            FieldObservation(
                name="amount",
                label="Loan amount",
                type="number",
                required=True,
                min=1000,
                max=500000,
                selector="#amount",
                vision_description="the Loan amount numeric input",
            ),
            FieldObservation(name="notes", label="Notes", type="text", selector="#notes"),
        ],
        controls=[ControlObservation(label="Submit application", kind="button", selector="#submit")],
        source_tool="browser",
    )
    loans_id = svc.explorer.record_screen_observation(
        app_id, loans_obs, from_screen_id=home_id, via_action="click 'Loans'"
    )["screen"]["id"]

    orphan_obs = ScreenObservation(
        url="http://localhost:3000/admin/audit",
        title="Audit",
        screen_name="Audit",
        headings=["Audit Log"],
        source_tool="browser",
    )
    orphan_id = svc.explorer.record_screen_observation(app_id, orphan_obs)["screen"]["id"]
    return {"app": app_id, "home": home_id, "loans": loans_id, "orphan": orphan_id}


class TestWorkspaceStorageAndMemory:
    def test_project_dir_and_local_storage_resolve_to_dot_qa_mcp(self, tmp_path, monkeypatch):
        proj = tmp_path / "myapp"
        proj.mkdir()
        monkeypatch.delenv("CODED_QA_DATA_DIR", raising=False)
        monkeypatch.setenv("CODED_QA_PROJECT_DIR", str(proj))
        s = load_settings()
        assert s.data_dir == (proj / ".qa-mcp").resolve()
        assert s.local_storage is True
        s.ensure_dirs()
        for sub in (
            s.evidence_dir,
            s.memory_dir,
            s.graph_dir,
            s.reports_dir,
            s.exports_dir,
            s.healing_dir,
            s.visual_baselines_dir,
            s.audit_log_path.parent,
        ):
            assert sub.is_dir()
        gi = (s.data_dir / ".gitignore").read_text(encoding="utf-8")
        assert "evidence/" in gi and "knowledge.db*" in gi and "logs/" in gi

    def test_gitignore_all_option(self, tmp_path, workspace):
        svc = _build_services(tmp_path, workspace, data_dir=workspace / ".qa-mcp", gitignore_all=True)
        gi = (svc.settings.data_dir / ".gitignore").read_text(encoding="utf-8")
        assert gi == "*\n!.gitignore\n"

    def test_explicit_data_dir_overrides_project_dir(self, tmp_path, monkeypatch):
        override = tmp_path / "custom"
        monkeypatch.setenv("CODED_QA_PROJECT_DIR", str(tmp_path / "proj"))
        monkeypatch.setenv("CODED_QA_DATA_DIR", str(override))
        assert load_settings().data_dir == override.resolve()

    def test_storage_layout_and_memory_snapshot(self, tmp_path, workspace):
        svc = _build_services(tmp_path, workspace, data_dir=workspace / ".qa-mcp")
        ids = _seed_home_and_feature(svc)
        svc.feature_graph.build(ids["app"])
        layout = svc.workspace_memory.storage_layout()
        assert layout["is_dot_qa_mcp"] is True
        assert layout["gitignore"]["exists"] is True
        assert layout["knowledge_db"]["exists"] is True
        assert layout["folders"]["graph"]["files"] >= 3

        snap = svc.workspace_memory.export_memory_snapshot(ids["app"])
        assert snap["execution_state"] == "recorded"
        assert Path(snap["json_path"]).parent == svc.settings.memory_dir
        data = json.loads(Path(snap["json_path"]).read_text(encoding="utf-8"))
        assert data["counts"]["screens"] == 3
        assert data["feature_graph"]["version"] == 1
        assert Path(snap["markdown_path"]).is_file()


class TestFeatureTaxonomyGraph:
    def test_builds_taxonomy_home_paths_and_component_definitions(self, tmp_path, workspace):
        svc = _build_services(tmp_path, workspace, data_dir=workspace / ".qa-mcp")
        ids = _seed_home_and_feature(svc)
        out = svc.feature_graph.build(ids["app"])
        assert out["version"] == 1 and out["changed"] is True
        assert out["home_screen_id"] == ids["home"]
        assert Path(out["json_path"]).is_file()
        assert Path(out["markdown_path"]).is_file()
        assert Path(out["mermaid_path"]).is_file()

        # Reachable feature exposes Home -> Feature path and full component definitions
        res = svc.feature_graph.get_feature_path(ids["app"], "New Loan")
        assert res["taxonomy"] == ["ShopApp", "loans", "New Loan"]
        assert res["feature"]["reachable_from_home"] is True
        assert res["feature"]["home_path_readable"] == "Home --[click 'Loans']--> New Loan"
        amount = next(c for c in res["components"] if c["name"] == "amount")
        assert amount["definition"]["constraints"]["min"] == 1000
        assert amount["definition"]["constraints"]["required"] is True
        assert amount["how_to_get"]["selector"] == "#amount"
        assert amount["how_to_get"]["vision_description"] == "the Loan amount numeric input"
        assert amount["how_to_get"]["reachable_from_home"] is True

        # Unreachable screen is reported honestly
        orphan = svc.feature_graph.get_feature_path(ids["app"], "Audit")
        assert orphan["feature"]["reachable_from_home"] is False
        assert "unreachable" in orphan["feature"]["home_path_readable"]

    def test_incremental_update_preserves_untouched_and_marks_stale_components(self, tmp_path, workspace):
        svc = _build_services(tmp_path, workspace, data_dir=workspace / ".qa-mcp")
        ids = _seed_home_and_feature(svc)
        svc.feature_graph.build(ids["app"])
        before = json.loads((svc.settings.graph_dir / f"feature-graph-{ids['app']}.json").read_text(encoding="utf-8"))
        audit_before = before["features"]["feat:audit"]
        home_before = before["screens"][ids["home"]]

        # Upsert a custom feature node without touching anything else
        up = svc.feature_graph.upsert_feature(
            ids["app"],
            "Express Loan",
            module="loans",
            screen_ids=[ids["loans"]],
            description="Fast-track loan application",
            tags=["priority"],
        )
        assert up["version"] == 2 and up["unchanged"] is False

        # Re-observe New Loan with updated max and a new field; existing component 'notes' omitted -> kept as stale?
        # (components stay in repo unless deleted; verify updating one screen preserves untouched items verbatim)
        updated_obs = ScreenObservation(
            url="http://localhost:3000/loans/new",
            title="New Loan v2",
            screen_name="New Loan",
            headings=["Apply for loan"],
            fields=[
                FieldObservation(
                    name="amount",
                    label="Loan amount",
                    type="number",
                    required=True,
                    min=5000,
                    max=1000000,
                    selector="#amount-v2",
                ),
                FieldObservation(name="notes", label="Notes", type="text", selector="#notes"),
            ],
            controls=[ControlObservation(label="Submit application", kind="button", selector="#submit")],
            source_tool="browser",
        )
        svc.explorer.record_screen_observation(ids["app"], updated_obs)
        rebuilt = svc.feature_graph.build(ids["app"])
        assert rebuilt["version"] == 3 and rebuilt["changed"] is True

        after = json.loads((svc.settings.graph_dir / f"feature-graph-{ids['app']}.json").read_text(encoding="utf-8"))
        # Manually declared feature survives rebuild
        assert "feat:express-loan" in after["features"]
        # Untouched feature and screen remain identical (same updated_at and content_hash)
        assert after["features"]["feat:audit"] == audit_before
        assert after["screens"][ids["home"]] == home_before
        # Updated screen is reflected in diff
        assert ids["loans"] in rebuilt["diff"]["screens_updated"]

        # Removed items are marked stale rather than silently deleted
        from coded_autonomous_qa.engines.feature_graph import _merge_bucket

        merged, c_diff = _merge_bucket(
            {"cmp_old": {"id": "cmp_old", "status": "active", "content_hash": "h1"}},
            {},
            label="components",
            now="2026-12-28T00:00:00Z",
        )
        assert merged["cmp_old"]["status"] == "stale"
        assert c_diff["components_staled"] == ["cmp_old"]

        # Re-running build with no changes keeps version unchanged
        noop = svc.feature_graph.build(ids["app"])
        assert noop["version"] == 3 and noop["changed"] is False

        # Revision history snapshots exist
        hist = sorted((svc.settings.graph_dir / "history" / f"graph-{ids['app']}").glob("v*.json"))
        assert len(hist) >= 3

    def test_upsert_rejects_foreign_screen_ids(self, tmp_path, workspace):
        svc = _build_services(tmp_path, workspace, data_dir=workspace / ".qa-mcp")
        ids = _seed_home_and_feature(svc)
        with pytest.raises(SafetyError) as err:
            svc.feature_graph.upsert_feature(ids["app"], "Bad", screen_ids=["scr_does_not_exist"])
        assert err.value.code == "invalid_reference"
