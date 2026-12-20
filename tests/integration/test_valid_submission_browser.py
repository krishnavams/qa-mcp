# ruff: noqa: E501  (embedded HTML/JS fixture)
"""Real-browser check of full valid submissions: accepted forms verify the submit transition, and a rejection of a
form that satisfies every known rule teaches the rule nobody had seen.

Ground truth: ``Phone`` carries no marker and no ``required`` attribute, but the application refuses the form without
it. The minimal submission (only the fields known to be mandatory) must therefore be rejected, and the rejection must
become a mandatory rule for Phone; the next minimal submission includes Phone and is accepted."""

from __future__ import annotations

import functools
import http.server
import threading
from pathlib import Path

import pytest

from coded_autonomous_qa.knowledge.models import RuleStatus, RuleType
from tests.integration.test_direct_engines import engine, svc  # noqa: F401  (fixtures)

APP = """<!doctype html><html><head><title>Service request</title></head><body>
<h1>Service request</h1>
<form id="f" novalidate>
 <label for="full_name">Full name</label><input id="full_name" name="full_name" required maxlength="40"><span class="field-error" id="full_name-err"></span>
 <label for="email">Email *</label><input id="email" name="email" type="email"><span class="field-error" id="email-err"></span>
 <label for="phone">Phone</label><input id="phone" name="phone" type="tel"><span class="field-error" id="phone-err"></span>
 <label for="notes">Notes</label><textarea id="notes" name="notes"></textarea>
 <button type="submit">Submit application</button>
</form>
<script>
const $ = (id) => document.getElementById(id);
$('f').addEventListener('submit', (e) => {
  e.preventDefault();
  document.querySelectorAll('.field-error').forEach(s => s.textContent = '');
  const err = {};
  if (!$('full_name').value.trim()) err.full_name = 'Full name is required';
  if (!/^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$/.test($('email').value)) err.email = 'Enter a valid email';
  if (!$('phone').value.trim()) err.phone = 'Phone number is required';   // enforced, never marked
  setTimeout(() => {
    if (Object.keys(err).length) { for (const [k, m] of Object.entries(err)) $(k + '-err').textContent = m; }
    else { location.href = '/done.html?ref=SR1001'; }
  }, 300);  // "server" latency
});
</script></body></html>"""
DONE = "<!doctype html><html><head><title>Received</title></head><body><h1>Request received</h1><p>Reference SR1001</p></body></html>"


@pytest.fixture
def site(workspace: Path):
    root = workspace / "site"
    root.mkdir()
    (root / "request.html").write_text(APP)
    (root / "done.html").write_text(DONE)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
    handler.log_message = lambda *a, **k: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_port}"
    srv.shutdown()


def run_approved(svc, out):  # noqa: F811
    """'Submit application' is destructive: the run waits for a human approval (granted here as the CLI would)."""
    assert out["execution_state"] == "requires_approval", out
    svc.execution.decide_approval(out["approval_id"], True, "tester")
    started = svc.execution.start_run(out["plan_id"], approval_id=out["approval_id"])
    assert started.get("run_id"), started
    return started


def outcome(svc, run_id):  # noqa: F811
    """variant -> the final assertion's step result."""
    results = svc.repo.list_step_results(run_id)
    by_case = {}
    for r in results:
        tc = svc.repo.get_test_case(r.test_case_id)
        if r.step_id == tc.steps[-1].id:
            by_case[tc.context["variant"]] = r
    return by_case


def test_valid_submissions_verify_acceptance_and_learn_hidden_rules(svc, site):  # noqa: F811
    app = svc.explorer.register_application("Requests", f"{site}/request.html", "qa")["application"]["id"]
    svc.explorer.explore_application(app, max_screens=1)
    screen = svc.repo.list_screens(app)[0]
    svc.rules.discover_business_rules(app)

    out = svc.submissions.generate_valid_submission_tests(app, screen.id, variants=["full", "minimal"], execute=True)
    started = run_approved(svc, out)
    res = outcome(svc, started["run_id"])
    assert res["full"].status.value == "passed", res["full"].assertion_result
    assert res["full"].assertion_result["observed"]["url"].endswith("/done.html?ref=SR1001")
    assert res["minimal"].status.value == "failed"
    errors = res["minimal"].assertion_result["observed"]["field_errors"]
    assert [e["field"] for e in errors] == ["phone"], errors

    rules = svc.repo.list_rules(app)
    transition = [r for r in rules if r.rule_type is RuleType.WORKFLOW_TRANSITION]
    assert transition and transition[0].status is RuleStatus.VERIFIED and "/done.html" in transition[0].statement
    phone = [r for r in rules if r.rule_type is RuleType.MANDATORY and r.fields == ["phone"]]
    assert phone and phone[0].status is RuleStatus.OBSERVED and "Phone number is required" in phone[0].statement

    # what was learned is used: the next minimal submission includes Phone and is accepted
    again = svc.submissions.generate_valid_submission_tests(app, screen.id, variants=["minimal"], execute=True)
    assert "phone" in again["scenarios"][0]["fields"]
    res = outcome(svc, run_approved(svc, again)["run_id"])
    assert res["minimal"].status.value == "passed", res["minimal"].assertion_result
