"""Regressions from the repository audit: results must not overstate, secrets must not be stored."""

from __future__ import annotations

import json

import pytest

from coded_autonomous_qa.evidence.redaction import Redactor
from coded_autonomous_qa.knowledge.models import ElementTarget, StepAction, StepStatus, TestStep
from coded_autonomous_qa.safety.masking import mask_text, mask_value

BASE = "http://localhost:8080"


def _app(services) -> str:
    return services.explorer.register_application("Shop", BASE, "qa")["application"]["id"]


def _plan(services, *steps, instruction="check the page", **kw):
    return services.nl.generate_test_plan(_app(services), instruction, list(steps), include_negative=False, **kw)


def _step(action, target=None, **kw):
    return TestStep(action=action, target=target, **kw)


def test_an_open_page_only_plan_keeps_its_step(services):
    plan = _plan(services, _step(StepAction.NAVIGATE, value=f"{BASE}/"))
    run = services.execution.start_run(plan["plan_id"])
    assert len(services.repo.list_step_results(run["run_id"])) == 1


def test_a_reported_step_cannot_be_rewritten(services):
    plan = _plan(services, _step(StepAction.CLICK, "Go"), _step(StepAction.CLICK, "Stop"))
    run_id = services.execution.start_run(plan["plan_id"])["run_id"]
    first = services.repo.list_step_results(run_id)[0].step_id
    services.execution.record_step_result(run_id, first, StepStatus.FAILED, "browser", error="boom")
    with pytest.raises(Exception, match="already reported"):
        services.execution.record_step_result(run_id, first, StepStatus.PASSED, "browser")


def test_host_reports_do_not_store_secrets(services, monkeypatch):
    monkeypatch.setenv("CODED_QA_SECRET_PW", "Zx9-topsecret-Q")
    plan = _plan(services, _step(StepAction.FILL, "Password", value="${secret:PW}"))
    run_id = services.execution.start_run(plan["plan_id"])["run_id"]
    step = services.repo.list_step_results(run_id)[0].step_id
    services.execution.record_step_result(
        run_id, step, StepStatus.FAILED, "browser", actual="typed Zx9-topsecret-Q", log_excerpt="pw Zx9-topsecret-Q"
    )
    stored = [r.model_dump(mode="json") for r in services.repo.list_step_results(run_id)]
    assert "Zx9-topsecret-Q" not in json.dumps(stored)


def _junit(services, workspace, body, *requested):
    run = services.execution.run_existing_tests(list(requested) or ["tests/test_a.py::test_one"])
    path = workspace / "junit.xml"
    path.write_text(f"<testsuite>{body}</testsuite>")
    services.execution.ingest_test_results(run["run_id"], str(path))
    return services.repo.get_run(run["run_id"]).outcome


def _case(name, inner="", classname="tests.test_a"):
    return f'<testcase classname="{classname}" name="{name}">{inner}</testcase>'


@pytest.mark.parametrize(
    "body",
    ["", _case("test_one", "<skipped/>"), _case("zzz", classname="other")],
    ids=["empty", "all-skipped", "other-tests"],
)
def test_a_run_without_the_requested_results_is_not_a_pass(services, workspace, body):
    assert _junit(services, workspace, body) == "incomplete"


@pytest.mark.parametrize(
    ("requested", "body"),
    [
        ("tests/test_a.py", _case("test_one")),
        ("tests/test_a.py::test_one", _case("test_one[1]")),
        ("tests/test_a.py::TestX::test_one", _case("test_one", classname="tests.test_a.TestX")),
        ("tests/", _case("test_one")),
    ],
)
def test_requested_results_are_recognised(services, workspace, requested, body):
    assert _junit(services, workspace, body, requested) == "passed"


@pytest.mark.parametrize(
    "text",
    [
        '{"password":"hunter2XY"}',
        '{"access_token": "hunter2XY"}',
        "'otp': 'hunter2XY'",
        "user_password=hunter2XY",
        "newPassword: hunter2XY",
        "Cookie: sid=hunter2XY",
        "Set-Cookie: JSESSIONID=hunter2XY; Path=/",
        "GET /x?access_token=hunter2XY -> 500",
    ],
)
def test_text_masking_covers_json_cookies_and_query_tokens(text):
    assert "hunter2XY" not in mask_text(text)
    assert "hunter2XY" not in Redactor().text(text)


@pytest.mark.parametrize("key", ["userPassword", "newPassword", "refreshToken", "JSESSIONID", "passwordConfirmation"])
def test_camel_case_keys_are_sensitive(key):
    assert mask_value({key: "hunter2XY"}) == {key: "***"}


def test_ordinary_text_is_left_alone():
    for text in ("spinner: visible", "mapping=done", "GET /items?page=2", "password=${secret:PW}"):
        assert mask_text(text) == text


@pytest.mark.parametrize(
    "step",
    [
        _step(StepAction.CLICK, "the bin", selector="#delete-account"),
        _step(StepAction.CLICK, "the bin", selector="#deleteAccount"),
        _step(StepAction.CLICK, "the bin", element=ElementTarget(test_id="remove_user")),
    ],
)
def test_a_destructive_selector_needs_approval(services, step):
    assert _plan(services, step, instruction="tidy up")["requires_approval"]


def test_filling_a_payment_form_field_needs_no_approval(services):
    step = _step(StepAction.FILL, "Name", value="Asha", selector="#payment-form input")
    assert not _plan(services, step, instruction="fill the name")["requires_approval"]


def test_the_crawler_does_not_follow_a_delete_link(services):
    from coded_autonomous_qa.knowledge.models import ControlObservation, ScreenObservation

    app_id = _app(services)
    run = services.explorer.explore_application(app_id)
    hint = run["action_requests"][0]["report_hint"]
    observation = ScreenObservation(
        url=f"{BASE}/",
        source_tool="browser",
        controls=[
            ControlObservation(label="Bin", kind="link", href="/items/5/delete"),
            ControlObservation(label="x", kind="button", selector="#delete-row"),
            ControlObservation(label="About", kind="link", href="/about"),
        ],
    )
    out = services.explorer.record_screen_observation(app_id, observation, run["run_id"], hint["pending_id"])
    assert {s["control"] for s in out["skipped_controls"]} == {"Bin", "x"}


def test_the_release_gate_sees_a_failing_test_for_the_change(services, workspace):
    import subprocess

    def git(*args):
        base = ["git", "-C", str(workspace), "-c", "user.email=a@b", "-c", "user.name=a", "-c", "commit.gpgsign=false"]
        subprocess.run([*base, *args], check=True, capture_output=True)

    git("init")
    for value in ("1", "2"):
        (workspace / "a.py").write_text(f"x = {value}\n")
        git("add", "a.py")
        git("commit", "-m", value)
    failing = _case("test_one", '<failure message="x"/>')

    def run_tests(body):
        change = services.regression.analyze_git_changes(str(workspace))["change_id"]
        run = services.execution.run_existing_tests(["tests/test_a.py::test_one"], change)
        (workspace / "junit.xml").write_text(f"<testsuite>{body}</testsuite>")
        services.execution.ingest_test_results(run["run_id"], str(workspace / "junit.xml"))
        return services.release_gate.assess(str(workspace))

    assert run_tests(failing)["verdict"] == "no_go"
    assert run_tests("")["verdict"] == "no_go"  # a later run that proves nothing does not clear the failure
    cleared = run_tests(_case("test_one"))
    assert cleared["verdict"] != "no_go" and cleared["failing_tests"] == []
