"""Regression-test proposals (stage 6): grounded names only, proposal-only, approval bound to content."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from coded_autonomous_qa.investigation.models import InvestigationState as S
from coded_autonomous_qa.investigation.models import RecordKind, TestProposal
from coded_autonomous_qa.knowledge.models import StepAction
from coded_autonomous_qa.safety.guards import SafetyError
from tests.unit.investigation_support import failed_defect, safe_steps, step

POM = """
class LoginPage:
    def __init__(self, page):
        self.page = page
        self.username = page.locator("#user")
        self.sign_in = "#signin"
        self.legacy = ("id", "legacy")

    def login(self, user, password):
        pass


class WeirdPage:
    def __init__(self, page, extra):
        self.weird_field = "#w"
"""
CONFTEST = """
import pytest


@pytest.fixture
def page():
    pass


@pytest.fixture(scope="session")
def data_loader():
    pass
"""


@pytest.fixture
def framework(workspace: Path) -> Path:
    pages, tests = workspace / "pages", workspace / "tests"
    pages.mkdir()
    tests.mkdir()
    (pages / "login_page.py").write_text(POM)
    (tests / "conftest.py").write_text(CONFTEST)
    (tests / "test_existing.py").write_text("def test_existing(page):\n    pass\n")
    return workspace


def snapshot(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}


def diagnosed(svc, steps=None):
    defect = failed_defect(svc, steps or safe_steps())
    inv, _ = svc.investigator.start(defect["id"])
    svc.investigator.analyse(inv.id)
    svc.investigator.analyse_root_cause(inv.id)
    return inv


def configure(svc, root: Path) -> None:
    svc.settings.pom_dirs = [root / "pages"]
    svc.settings.test_dirs = [root / "tests"]
    svc.explorer.index_existing_poms([str(root / "pages")])


def proposal_of(out) -> TestProposal:
    return TestProposal.model_validate(out["record"].payload)


# ----------------------------------------------------------------------------- grounding
def test_without_discovered_conventions_it_is_a_specification_with_no_code(services, workspace):
    inv = diagnosed(services)
    before = snapshot(workspace)
    out = services.investigator.generate_regression_test(inv.id)
    p = proposal_of(out)
    assert p.code is None and p.code_status == "specification_only" and p.suggested_path is None
    assert any("No POM classes are indexed" in x for x in p.limitations)
    assert any("No test directory is configured" in x for x in p.limitations)
    assert p.steps and p.assertions and p.preconditions and p.evidence_requirements
    assert p.source_defect_id == inv.defect_id and "fail" in p.verification_expectation
    assert snapshot(workspace) == before  # nothing written anywhere


def test_code_uses_only_discovered_names_and_withholds_values(services, framework):
    configure(services, framework)
    inv = diagnosed(services)
    before = snapshot(framework)
    p = proposal_of(services.investigator.generate_regression_test(inv.id))
    assert p.code_status == "partial" and p.code
    ast.parse(p.code)
    assert "loginpage = LoginPage(page)" in p.code
    assert "page.locator(loginpage.sign_in).click()" in p.code  # plain-selector form
    assert "# NOT GENERATED" in p.code and "input value is withheld" in p.code
    assert "qa@bank.test" not in p.code and "${secret" not in p.code  # secrets appear by name only
    assert "login(" not in p.code  # a method is never invented into a flow
    assert any(c.startswith("LoginPage.sign_in") for c in p.conventions_used)
    assert any("Add the import for `LoginPage`" in x for x in p.limitations)
    assert "page" in p.required_fixtures and not any("Fixture `page` was not found" in x for x in p.limitations)
    assert p.suggested_path and p.suggested_path.startswith(str(framework / "tests"))
    assert snapshot(framework) == before  # the suggested path is never created


def test_ambiguous_wrong_form_and_bad_constructor_are_not_generated(services, framework):
    (framework / "pages" / "other_page.py").write_text(
        'class OtherPage:\n    def __init__(self, page):\n        self.sign_in = "#o"\n'
    )
    configure(services, framework)  # `sign_in` now exists in two POMs (ambiguous); `legacy` is a tuple locator
    steps = [
        step(StepAction.CLICK, "Sign in"),
        step(StepAction.CLICK, "Legacy"),
        step(StepAction.CLICK, "Something undiscovered"),
    ]
    p = proposal_of(services.investigator.generate_regression_test(diagnosed(services, steps).id))
    assert p.code_status == "specification_only" and p.code is None
    assert len(p.limitations) >= 3
    assert any("no discovered POM locator matches target 'Sign in'" in x for x in p.limitations)
    assert any("not a plain selector or Playwright locator" in x for x in p.limitations)


def test_pom_ref_selects_the_exact_member_even_when_the_name_is_ambiguous(services, framework):
    configure(services, framework)
    click = step(StepAction.CLICK, "Sign in")
    click = click.model_copy(update={"pom_ref": "LoginPage.sign_in"})
    p = proposal_of(services.investigator.generate_regression_test(diagnosed(services, [click]).id))
    assert "page.locator(loginpage.sign_in).click()" in p.code
    other = click.model_copy(update={"pom_ref": "WeirdPage.weird_field"})
    p2 = proposal_of(services.investigator.generate_regression_test(diagnosed(services, [other]).id))
    assert p2.code is None and any("constructor of WeirdPage" in x for x in p2.limitations)


def test_missing_page_fixture_is_reported_not_assumed(services, workspace):
    (workspace / "tests").mkdir()
    (workspace / "tests" / "conftest.py").write_text("import pytest\n")
    services.settings.test_dirs = [workspace / "tests"]
    p = proposal_of(services.investigator.generate_regression_test(diagnosed(services).id))
    assert any("Fixture `page` was not found" in x for x in p.limitations)


def test_secret_references_and_literals_never_appear(services, framework):
    configure(services, framework)
    steps = [
        step(StepAction.FILL, "Username", "qa@bank.test"),
        step(StepAction.FILL, "Password", "${secret:PW}"),
        step(StepAction.CLICK, "Sign in"),
    ]
    p = proposal_of(services.investigator.generate_regression_test(diagnosed(services, steps).id))
    blob = p.model_dump_json()
    assert "qa@bank.test" not in blob and "${secret" not in blob and "<secret PW>" in blob


# ----------------------------------------------------------------------------- lifecycle and approval
def test_ready_proposal_requests_a_hash_bound_approval_and_is_idempotent(services, framework):
    configure(services, framework)
    inv = diagnosed(services)
    out = services.investigator.generate_regression_test(inv.id)
    p, approval = proposal_of(out), out["approval"]
    assert out["investigation"].state is S.AWAITING_TEST_APPROVAL and out["created"]
    assert approval.subject_type == "test_proposal" and approval.subject_id == out["record"].id
    assert approval.content_hash == p.content_hash and approval.status.value == "pending"
    again = services.investigator.generate_regression_test(inv.id)
    assert not again["created"] and again["record"].id == out["record"].id and again["approval"].id == approval.id
    assert len(services.repo.list_investigation_records(inv.id, RecordKind.TEST_PROPOSAL)) == 1


def test_a_revised_proposal_cannot_ride_on_the_old_approval(services, framework):
    configure(services, framework)
    inv = diagnosed(services)
    first = services.investigator.generate_regression_test(inv.id)
    services.execution.decide_approval(first["approval"].id, True, "tester")
    host = {"code": "def test_it(page):\n    assert True\n", "title": "Host version"}
    second = services.investigator.generate_regression_test(inv.id, host)
    assert second["created"] and second["record"].id != first["record"].id
    assert second["approval"].id != first["approval"].id and second["approval"].status.value == "pending"
    new = proposal_of(second)
    with pytest.raises(SafetyError) as exc:  # the old approval does not authorise the new content
        services.execution._check_approval(first["approval"].id, second["record"].id, new.content_hash)
    assert exc.value.code == "approval_mismatch"
    services.execution._check_approval(first["approval"].id, first["record"].id, proposal_of(first).content_hash)


def test_requires_a_diagnosed_investigation(services):
    defect = failed_defect(services, safe_steps())
    inv, _ = services.investigator.start(defect["id"])
    with pytest.raises(SafetyError) as exc:
        services.investigator.generate_regression_test(inv.id)
    assert exc.value.code == "diagnosis_required"
    services.investigator.analyse(inv.id)
    with pytest.raises(SafetyError) as exc:  # still analysing: root-cause analysis comes first
        services.investigator.generate_regression_test(inv.id)
    assert exc.value.code == "diagnosis_required"


# ----------------------------------------------------------------------------- host-supplied test is untrusted
GOOD = "import pytest\n\n\ndef test_login_denied(page):\n    assert page is not None\n"


@pytest.mark.parametrize(
    "host",
    [
        {"code": "import os\n\n\ndef test_x(page):\n    os.system('id')\n"},
        {"code": "import subprocess\n\n\ndef test_x(page):\n    pass\n"},
        {"code": "def test_x(page):\n    eval('1')\n"},
        {"code": "def test_x(page):\n    open('/etc/passwd')\n"},
        {"code": "def test_x(page):\n    page.__class__\n"},
        {"code": "def test_x(page:\n"},
        {"code": "x = 1\nprint('hi')\n\n\ndef test_x(page):\n    pass\n"},
        {"code": "def helper():\n    pass\n"},
        {"code": "def test_x(page):\n    token = 'Authorization: Bearer abc123tokenvalue'\n"},
        {"code": "x" * 20_001},
        {"code": GOOD, "status": "approved"},
        {"code": ""},
    ],
)
def test_unsafe_or_malformed_host_tests_are_refused_and_store_nothing(services, framework, host):
    configure(services, framework)
    inv = diagnosed(services)
    with pytest.raises(SafetyError) as exc:
        services.investigator.generate_regression_test(inv.id, host)
    assert exc.value.code == "invalid_host_test"
    assert services.repo.list_investigation_records(inv.id, RecordKind.TEST_PROPOSAL) == []
    assert services.investigator.get(inv.id).state is S.DIAGNOSING


def test_host_test_with_discovered_names_is_ready_and_marked_host_authored(services, framework):
    configure(services, framework)
    out = services.investigator.generate_regression_test(diagnosed(services).id, {"code": GOOD, "title": "Denied"})
    p = proposal_of(out)
    assert p.origin == "host" and p.title == "Denied" and p.ready_for_approval and out["approval"] is not None
    assert p.required_fixtures == ["page"] and any("never executed" in x for x in p.limitations)


def test_host_test_using_undiscovered_names_is_stored_but_cannot_reach_approval(services, framework):
    configure(services, framework)
    code = "from pages.checkout_page import CheckoutPage\n\n\ndef test_x(page, made_up_fixture):\n    pass\n"
    inv = diagnosed(services)
    out = services.investigator.generate_regression_test(inv.id, {"code": code})
    p = proposal_of(out)
    assert not p.ready_for_approval and out["approval"] is None
    assert any("`CheckoutPage`" in x for x in p.limitations) and any("`made_up_fixture`" in x for x in p.limitations)
    assert out["investigation"].state is S.GENERATING_TEST
    assert services.repo.list_approvals() == [] or all(
        a.subject_type != "test_proposal" for a in services.repo.list_approvals()
    )
