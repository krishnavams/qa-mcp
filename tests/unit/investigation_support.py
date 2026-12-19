"""Helpers for investigation tests: defects from host-mediated runs with chosen steps, and host step reports."""

from __future__ import annotations

from coded_autonomous_qa.investigation.models import RecordKind, ReproductionPlan
from coded_autonomous_qa.knowledge.models import StepAction, StepStatus, TestCase, TestStep
from coded_autonomous_qa.server import Services
from tests.conftest import BASE
from tests.unit.test_nl_bugs_regression import setup_app

ERROR = "Expected dashboard but error banner shown"


def step(action: StepAction, target: str | None = None, value: str | None = None, **kw) -> TestStep:
    return TestStep(action=action, target=target, value=value, **kw)


def safe_steps() -> list[TestStep]:
    return [
        step(StepAction.FILL, "Username", "qa@bank.test"),
        step(StepAction.FILL, "Password", "${secret:PW}"),
        step(StepAction.CLICK, "Sign in"),
    ]


def failed_defect(svc: Services, steps: list[TestStep], error: str = ERROR) -> dict:
    """Run `steps` through a host-mediated run where the last step fails, and report a defect for it."""
    app = setup_app(svc)
    case = TestCase(app_id=app, title="Login flow", start_url=f"{BASE}/login", steps=steps)
    plan = svc.execution.create_plan(app, "login flow", [case])
    run = svc.execution.start_run(plan.id)
    last = len(steps) - 1
    for i, s in enumerate(steps):
        svc.execution.record_step_result(
            run["run_id"],
            s.id,
            StepStatus.PASSED if i < last else StepStatus.FAILED,
            "browser",
            error=error if i == last else None,
        )
    return svc.bugs.create_defect_report(run["run_id"])["defect"]


def reproduction_run(svc: Services, plan_id: str):
    runs = [r for r in svc.repo.list_runs(limit=200) if r.plan_id == plan_id]
    return max(runs, key=lambda r: r.created_at) if runs else None


def plan_of(svc: Services, inv_id: str) -> ReproductionPlan:
    rec = svc.investigator.last_record(inv_id, RecordKind.REPRODUCTION_PLAN)
    return ReproductionPlan.model_validate(rec.payload)


def host_report(svc: Services, plan_id: str, outcomes: list[tuple[StepStatus, str | None]]) -> None:
    """The host reports every step of the reproduction run (status, error) in order."""
    run = reproduction_run(svc, plan_id)
    plan = svc.repo.get_plan(plan_id)
    case = svc.repo.get_test_case(plan.test_case_ids[0])
    for s, (status, error) in zip(case.steps, outcomes, strict=True):
        svc.execution.record_step_result(run.id, s.id, status, "browser", error=error)


def risky_steps_for_tests() -> list[TestStep]:
    return [*safe_steps()[:2], step(StepAction.CLICK, "Submit")]
