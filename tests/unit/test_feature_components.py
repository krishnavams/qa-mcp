"""Feature components: shared ones set apart, own ones grouped by form, plus tables, dialogs and messages."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coded_autonomous_qa.config import Settings
from coded_autonomous_qa.knowledge.models import (
    ControlObservation,
    DialogObservation,
    FieldObservation,
    ScreenObservation,
    TableObservation,
)
from coded_autonomous_qa.server import create_server

BASE = "http://localhost:8080"


@pytest.fixture
def site(tmp_path):
    mcp, svc = create_server(Settings(data_dir=tmp_path / ".qa-mcp", environment="qa", allowed_hosts=["localhost"]))
    app_id = svc.explorer.register_application("Shop", BASE, "qa")["application"]["id"]

    def call(name, **kw):
        return mcp._tool_manager._tools[name].fn(**kw)

    def observe(path, title, **kw):
        obs = ScreenObservation(url=f"{BASE}{path}", screen_name=title, source_tool="browser", **kw)
        return call("record_screen_observation", app_id=app_id, observation=obs)["screen"]["id"]

    help_link = ControlObservation(label="Help", kind="link", href="/help")
    home = observe(
        "/",
        "Home",
        controls=[help_link, ControlObservation(label="Apply for loan", kind="link", href="/apply")],
    )
    apply = observe(
        "/apply",
        "Apply Loan",
        fields=[FieldObservation(name="amount", label="Amount", selector="#amount", form="Loan details")],
        controls=[
            help_link,
            ControlObservation(label="Submit", kind="button", selector="#go", form="Loan details"),
            ControlObservation(label="Sign out", kind="button", region="header"),
        ],
        tables=[TableObservation(name="Repayments", columns=["Month", "EMI"], selector="#emi")],
        dialogs=[DialogObservation(title="Confirm application", selector="#confirm")],
        messages=["Amount is required"],
    )
    return call, svc, app_id, home, apply


def _names(items):
    return {c["name"] for c in items}


def test_shared_components_are_set_apart_and_defined_once(site):
    call, _svc, app_id, home, apply = site
    out = call("get_feature_path", app_id=app_id, feature_query="apply loan")
    assert _names(out["components"]) == {"amount", "Submit", "Repayments", "Confirm application", "Amount is required"}
    assert _names(out["shared_components"]) == {"Help", "Sign out"}
    help_def = next(c for c in out["shared_components"] if c["name"] == "Help")
    assert sorted(help_def["screen_ids"]) == sorted([home, apply])
    assert help_def["how_to_get"]["page_url"].startswith(BASE)
    home_out = call("get_feature_path", app_id=app_id, feature_query="home")
    assert _names(home_out["components"]) == {"Apply for loan"}
    assert help_def["id"] in {c["id"] for c in home_out["shared_components"]}


def test_own_components_are_grouped_by_form(site):
    call, _svc, app_id, *_ = site
    out = call("get_feature_path", app_id=app_id, feature_query="apply loan")
    by_id = {c["id"]: c["name"] for c in out["components"]}
    groups = {name: {by_id[i] for i in ids} for name, ids in out["groups"].items()}
    assert groups == {
        "Form: Loan details": {"amount", "Submit"},
        "Tables": {"Repayments"},
        "Dialogs": {"Confirm application"},
        "Messages": {"Amount is required"},
    }
    tree = Path(out["files"]["mermaid"]).read_text()
    assert "Form Loan details" in tree and "Shared" in tree
    doc = Path(out["files"]["markdown"]).read_text()
    for text in ("### Form: Loan details", "### Tables", "Month, EMI", "## Shared components", "Sign out"):
        assert text in doc


def test_rebuilding_and_redeclaring_change_nothing(site):
    call, svc, app_id, _home, apply = site
    d = call("build_feature_graph", app_id=app_id)
    assert d["changed"] is False, {k: v for k, v in d["diff"].items() if v and not k.endswith("_unchanged")}
    call("upsert_feature_node", app_id=app_id, feature_name="Loan", screen_ids=[apply])
    d = call("build_feature_graph", app_id=app_id)
    assert d["changed"] is False, {k: v for k, v in d["diff"].items() if v and not k.endswith("_unchanged")}
    graph = json.loads((svc.settings.data_dir / "graph" / f"feature-graph-{app_id}.json").read_text())
    loan = graph["features"]["feat:loan"]
    assert "Help" not in {graph["components"][c]["name"] for c in loan["component_ids"]}
    assert len(loan["shared_component_ids"]) == 2


def test_a_shared_component_can_still_be_chosen_for_a_feature(site):
    call, svc, app_id, _home, apply = site
    help_id = next(c.id for c in svc.repo.list_components(app_id, apply) if c.name == "Help")
    out = call(
        "upsert_feature_node", app_id=app_id, feature_name="Support", screen_ids=[apply], component_ids=[help_id]
    )
    assert out["feature"]["component_ids"] == [help_id]
