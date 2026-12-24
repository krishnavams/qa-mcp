"""A small synthetic maker-checker loan application, as discovered knowledge. Reference data for tests only: nothing
loan-specific belongs in the framework."""

from __future__ import annotations

from coded_autonomous_qa.business.models import (
    BusinessState,
    Condition,
    KnowledgeOrigin,
    ProcessProposal,
    ProposedStep,
    ProposedTransition,
)
from coded_autonomous_qa.knowledge.models import ControlObservation, FieldObservation, ScreenObservation

BASE = "http://localhost:8080"


def _obs(path: str, name: str, fields=(), controls=()) -> ScreenObservation:
    return ScreenObservation(
        url=f"{BASE}{path}",
        title=name,
        screen_name=name,
        fields=list(fields),
        controls=list(controls),
        source_tool="browser+view_image",
    )


SCREENS = {
    "login": _obs(
        "/login",
        "Login",
        [
            FieldObservation(name="username", label="Username", required=True),
            FieldObservation(name="password", label="Password", type="password", required=True),
        ],
        [ControlObservation(label="Sign in")],
    ),
    "new": _obs(
        "/loans/new",
        "New loan application",
        [
            FieldObservation(name="customer", label="Customer", required=True),
            FieldObservation(name="amount", label="Loan amount", type="number", required=True, min=10000, max=5000000),
        ],
        [ControlObservation(label="Submit application")],
    ),
    "queue": _obs("/approvals/queue", "Approval queue", [], [ControlObservation(label="Open")]),
    "review": _obs(
        "/approvals/review",
        "Review application",
        [],
        [ControlObservation(label="Approve"), ControlObservation(label="Reject")],
    ),
}


def build_app(svc) -> dict[str, str]:
    """Register the app, record its screens and observed navigation, discover rules and workflows."""
    app = svc.explorer.register_application("Loans QA", BASE + "/login")["application"]["id"]
    ids = {k: svc.explorer.record_screen_observation(app, o)["screen"]["id"] for k, o in SCREENS.items()}
    svc.explorer.record_navigation(app, ids["login"], ids["new"], "click 'Sign in'", "browser")
    svc.explorer.record_navigation(app, ids["new"], ids["queue"], "click 'Submit application'", "browser")
    svc.explorer.record_navigation(app, ids["queue"], ids["review"], "click 'Open'", "browser")
    svc.rules.discover_business_rules(app)
    svc.explorer.discover_workflows(app)
    return {"app": app, **ids}


def component(svc, app: str, screen_id: str, name: str) -> str:
    return next(c.id for c in svc.repo.list_components(app, screen_id) if c.name == name)


def register_actors(svc, app: str) -> None:
    common = {"origin": KnowledgeOrigin.HUMAN_DECLARED, "confidence": 0.9}
    svc.processes.register_actor(
        app,
        "Maker",
        "Loan officer",
        permissions=["create_application", "submit_application"],
        forbidden=["approve_application"],
        login_ref="MAKER",
        **common,
    )
    svc.processes.register_actor(
        app,
        "Checker",
        "Credit manager",
        permissions=["approve_application", "reject_application"],
        forbidden=["create_application"],
        login_ref="CHECKER",
        **common,
    )


def maker_checker_proposal(svc, ids: dict[str, str]) -> ProcessProposal:
    app = ids["app"]
    amount_rules = [r.id for r in svc.repo.list_rules(app) if r.screen_id == ids["new"] and "amount" in r.fields]
    return ProcessProposal(
        name="Loan application approval",
        objective="A maker's loan application is approved by a different person before an account is opened.",
        requirement_refs=["REQ-LOAN-7"],
        states=[
            BusinessState(name="Draft", entity="application", initial=True),
            BusinessState(name="Pending Approval", entity="application"),
            BusinessState(name="Approved", entity="application", terminal=True),
            BusinessState(name="Rejected", entity="application", terminal=True),
        ],
        steps=[
            ProposedStep(
                key="create",
                name="Create loan application",
                action="Maker enters the customer and the loan amount",
                actor="Maker",
                screen_id=ids["new"],
                component_ids=[component(svc, app, ids["new"], "amount")],
                rule_ids=amount_rules,
                preconditions=[Condition(description="Maker is signed in", kind="role")],
                changes_business_state=False,
            ),
            ProposedStep(
                key="submit",
                name="Submit for approval",
                action="Maker submits the application",
                actor="Maker",
                screen_id=ids["new"],
                component_ids=[component(svc, app, ids["new"], "Submit application")],
                from_state="Draft",
                to_state="Pending Approval",
                depends_on=["create"],
                postconditions=[
                    Condition(
                        description="Application is Pending Approval",
                        kind="state",
                        entity="application",
                        state="Pending Approval",
                    )
                ],
                changes_business_state=True,
            ),
            ProposedStep(
                key="approve",
                name="Approve application",
                action="Checker reviews and approves the application",
                actor="Checker",
                module="approvals",
                screen_id=ids["review"],
                component_ids=[component(svc, app, ids["review"], "Approve")],
                from_state="Pending Approval",
                to_state="Approved",
                depends_on=["submit"],
                postconditions=[Condition(description="A loan account exists for the application", kind="record")],
            ),
        ],
        transitions=[
            ProposedTransition(
                from_state="Draft",
                to_state="Pending Approval",
                action="submit",
                allowed_actors=["Maker"],
                step="submit",
            ),
            ProposedTransition(
                from_state="Pending Approval",
                to_state="Approved",
                action="approve",
                allowed_actors=["Checker"],
                forbidden_actors=["Maker"],
                step="approve",
            ),
            ProposedTransition(
                from_state="Pending Approval", to_state="Rejected", action="reject", allowed_actors=["Checker"]
            ),
        ],
        cleanup_procedure="Ask the UAT administrator to close test applications created with the QA customer.",
    )


def single_step_process(svc, ids, **step) -> str:
    """A one-step process with a single state: most scenario kinds cannot be built from it."""
    proposal = ProcessProposal(
        name="Quick application",
        states=[BusinessState(name="Draft", initial=True)],
        steps=[ProposedStep(key="s", name="Enter application", action="Maker types the details", **step)],
    )
    out = svc.processes.propose_process(ids["app"], proposal, KnowledgeOrigin.HUMAN_DECLARED, 0.7, "REQ")
    return out["process"]["id"]
