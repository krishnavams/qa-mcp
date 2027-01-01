"""Names from features.yaml, tests linked to features, and success messages that follow a feature's button."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coded_autonomous_qa.config import PermissionMode, Settings
from coded_autonomous_qa.knowledge.models import (
    CodeDependency,
    ControlObservation,
    FieldObservation,
    PomReference,
    ScreenObservation,
)
from coded_autonomous_qa.server import create_server

BASE = "http://localhost:8080"

YAML = """
modules:
  apply.html: Loans
features:
  - name: Apply for loan
    module: Loans
    description: Customer applies for a loan
    pages: ["/apply*"]
    tests: ["tests/test_loan.py::*", "tests/test_missing.py"]
"""


@pytest.fixture
def site(tmp_path):
    mcp, svc = create_server(
        Settings(
            data_dir=tmp_path / ".qa-mcp",
            environment="qa",
            permission_mode=PermissionMode.EXECUTION,
            allowed_hosts=["localhost"],
            allowed_roots=[tmp_path],
        )
    )
    app_id = svc.explorer.register_application("Shop", BASE, "qa")["application"]["id"]

    def call(name, **kw):
        return mcp._tool_manager._tools[name].fn(**kw)

    def observe(path, title, from_screen=None, via=None, **kw):
        obs = ScreenObservation(url=f"{BASE}{path}", screen_name=title, source_tool="browser", **kw)
        return call(
            "record_screen_observation", app_id=app_id, observation=obs, from_screen_id=from_screen, via_action=via
        )["screen"]["id"]

    home = observe("/", "Home", controls=[ControlObservation(label="Apply", kind="link", href="/apply.html")])
    apply = observe(
        "/apply.html",
        "Apply Loan",
        from_screen=home,
        via="click 'Apply'",
        fields=[FieldObservation(name="amount", label="Amount", selector="#amount")],
        controls=[ControlObservation(label="Submit", kind="button", selector="#go")],
    )
    observe("/done.html", "Done", from_screen=apply, via="click 'Submit'", messages=["Application submitted"])

    def graph():
        return json.loads((svc.settings.data_dir / "graph" / f"feature-graph-{app_id}.json").read_text())

    def declare(text=YAML):
        (svc.settings.data_dir / "features.yaml").write_text(text)

    return call, svc, app_id, apply, graph, declare


def _junit(tmp_path: Path, **results: str) -> Path:
    cases = "".join(
        f'<testcase classname="tests.test_loan" file="tests/test_loan.py" name="{name}">'
        + ('<failure message="boom"/>' if status == "failed" else "")
        + "</testcase>"
        for name, status in results.items()
    )
    path = tmp_path / "junit.xml"
    path.write_text(f"<testsuite>{cases}</testsuite>")
    return path


def _ingest(call, tmp_path, **results):
    run = call("run_existing_tests", test_ids=[f"tests/test_loan.py::{n}" for n in results])
    out = call("ingest_test_results", run_id=run["run_id"], junit_path=str(_junit(tmp_path, **results)))
    assert out["execution_state"] == "executed", out


def test_declared_names_replace_guessed_ones(site):
    call, _svc, app_id, apply, graph, declare = site
    declare()
    call("build_feature_graph", app_id=app_id)
    g = graph()
    active = {f["name"]: f for f in g["features"].values() if f["status"] == "active"}
    assert "Apply Loan" not in {f["name"] for f in g["features"].values()}
    loan = active["Apply for loan"]
    assert loan["module"] == "loans" and loan["screen_ids"] == [apply] and loan["reachable_from_home"]
    assert g["screens"][apply]["module"] == "loans"
    assert "apply.html" not in g["modules"]
    assert call("build_feature_graph", app_id=app_id)["changed"] is False


def test_removing_a_declared_feature_marks_it_stale_and_restores_the_page(site):
    call, _svc, app_id, _apply, graph, declare = site
    declare()
    call("build_feature_graph", app_id=app_id)
    declare("features: []\n")
    call("build_feature_graph", app_id=app_id)
    features = {f["name"]: f["status"] for f in graph()["features"].values()}
    assert features["Apply for loan"] == "stale" and features["Apply Loan"] == "active"


def test_a_broken_or_unmatched_file_is_reported(site):
    call, _svc, app_id, _apply, _graph, declare = site
    declare("features:\n  - nmae: typo\n")
    out = call("build_feature_graph", app_id=app_id)
    assert out["execution_state"] == "blocked" and out["error_code"] == "invalid_features_file"
    declare("features:\n  - name: Ghost\n    pages: ['/nope']\n")
    assert "Ghost" in call("build_feature_graph", app_id=app_id)["warnings"][0]


def test_declared_tests_and_their_results_show_on_the_feature(site, tmp_path):
    call, _svc, app_id, _apply, _graph, declare = site
    declare()
    _ingest(call, tmp_path, test_ok="passed", test_bad="failed")
    out = call("get_feature_path", app_id=app_id, feature_query="apply for loan")
    links = {t["test"]: (t["status"], t["basis"]) for t in out["tests"]}
    assert links == {
        "tests/test_loan.py::test_bad": ("failed", "declared"),
        "tests/test_loan.py::test_ok": ("passed", "declared"),
        "tests/test_missing.py": ("never run", "declared"),
    }
    doc = Path(out["files"]["markdown"]).read_text()
    assert "## Linked tests" in doc and "test_bad" in doc
    assert "Tests 1 failed, 1 never run, 1 passed" in Path(out["files"]["mermaid"]).read_text()


def test_tests_are_inferred_through_page_objects_and_coverage_is_listed(site, tmp_path):
    call, svc, _app_id, apply, graph, _declare = site
    svc.repo.save_pom(PomReference(class_name="ApplyPage", file_path="pages/apply.py", screen_id=apply))
    svc.repo.replace_dependencies(
        "repo",
        [
            CodeDependency(
                source="tests/test_loan.py",
                source_type="test",
                target="ApplyPage",
                target_type="pom",
                relation="uses_pom",
            ),
            CodeDependency(
                source="ApplyPage", source_type="pom", target=apply, target_type="screen", relation="covers_screen"
            ),
        ],
    )
    _ingest(call, tmp_path, test_ok="passed")
    g = graph()
    (link,) = g["test_links"]["feat:apply-loan"]
    assert link == {"test": "tests/test_loan.py::test_ok", "status": "passed", "basis": "inferred from page object"}
    assert "Apply Loan" not in g["coverage"]["untested"] and "Home" in g["coverage"]["untested"]


def test_the_success_message_follows_the_feature_button(site):
    call, _svc, app_id = site[:3]
    out = call("get_feature_path", app_id=app_id, feature_query="apply loan")
    names = {c["id"]: c["name"] for c in out["components"]}
    assert [names[i] for i in out["groups"]["Results"]] == ["Application submitted"]
    home = call("get_feature_path", app_id=app_id, feature_query="home")
    assert "Results" not in home["groups"]
