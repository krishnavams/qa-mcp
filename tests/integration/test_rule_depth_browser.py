# ruff: noqa: E501  (embedded HTML/JS fixture)
"""Real-browser check that rules enforced by the application (not by HTML attributes) are found and decided.

The fixture validates like a typical SPA: no ``required``/``pattern`` attributes on most fields; after submit it
waits (as for a server round-trip) and renders messages into ``<span class="field-error">`` next to each field.
Ground truth is encoded in the assertions: what the app enforces must end ``verified``, what it only *marks*
(``Start date *`` is never checked) must end ``refuted`` — never the other way round."""

from __future__ import annotations

import functools
import http.server
import threading
from pathlib import Path

import pytest

from coded_autonomous_qa.knowledge.models import RuleStatus, RuleType
from tests.integration.test_direct_engines import engine, svc  # noqa: F401  (fixtures)

APP = """<!doctype html><html><head><title>Customer profile</title></head><body>
<h1>Customer profile</h1>
<form id="f" novalidate>
 <label for="full_name">Full name *</label><input id="full_name" name="full_name"><span class="field-error" id="full_name-err"></span>
 <label for="loan_amount">Loan amount *</label><input id="loan_amount" name="loan_amount" aria-describedby="amt-help">
 <small id="amt-help">Between 10,000 and 50,00,000</small><span class="field-error" id="loan_amount-err"></span>
 <label for="pan">PAN *</label><input id="pan" name="pan" aria-describedby="pan-help"><small id="pan-help">Format: ABCDE1234F</small>
 <span class="field-error" id="pan-err"></span>
 <fieldset><legend>Employment</legend>
  <label><input type="radio" name="employment" value="salaried" checked> Salaried</label>
  <label><input type="radio" name="employment" value="self"> Self-employed</label></fieldset>
 <div id="bizbox" style="display:none"><label for="business_name">Business name *</label><input id="business_name" name="business_name">
  <span class="field-error" id="business_name-err"></span></div>
 <label for="start_date">Start date *</label><input id="start_date" name="start_date" type="date">
 <label for="end_date">End date</label><input id="end_date" name="end_date" type="date"><span class="field-error" id="end_date-err"></span>
 <label for="password">Password</label><input id="password" name="password" type="password">
 <label for="confirm_password">Confirm password</label><input id="confirm_password" name="confirm_password" type="password">
 <span class="field-error" id="confirm_password-err"></span>
 <label><input type="checkbox" id="terms" name="terms"> I accept the terms *</label><span class="field-error" id="terms-err"></span>
 <button type="submit">Save details</button>
</form>
<a href="/info.html">About this form</a>
<script>
const $ = (id) => document.getElementById(id);
document.querySelectorAll('input[name=employment]').forEach(r => r.addEventListener('change', () => {
  $('bizbox').style.display = document.querySelector('input[name=employment]:checked').value === 'self' ? 'block' : 'none'; }));
$('f').addEventListener('submit', (e) => {
  e.preventDefault();
  document.querySelectorAll('.field-error').forEach(s => s.textContent = '');
  const v = (id) => $(id).value; const err = {};
  if (!v('full_name').trim()) err.full_name = 'Full name is required';
  const amt = v('loan_amount').replace(/,/g, '');
  if (!amt) err.loan_amount = 'Loan amount is required';
  else if (!/^[0-9]+$/.test(amt) || +amt < 10000 || +amt > 5000000) err.loan_amount = 'Loan amount must be between 10,000 and 50,00,000';
  if (!v('pan')) err.pan = 'PAN is required'; else if (!/^[A-Z]{5}[0-9]{4}[A-Z]$/.test(v('pan'))) err.pan = 'Enter a valid PAN';
  if (document.querySelector('input[name=employment]:checked').value === 'self' && !v('business_name')) err.business_name = 'Business name is required';
  if (v('start_date') && v('end_date') && v('end_date') <= v('start_date')) err.end_date = 'End date must be after start date';
  if (v('password') !== v('confirm_password')) err.confirm_password = 'Passwords do not match';
  if (!$('terms').checked) err.terms = 'You must accept the terms';
  setTimeout(() => { for (const [k, m] of Object.entries(err)) $(k + '-err').textContent = m; }, 300);  // "server" latency
});
</script></body></html>"""
INFO = "<!doctype html><html><head><title>About</title></head><body><h1>About</h1><a href='/profile.html'>Back</a></body></html>"


@pytest.fixture
def site(workspace: Path):
    root = workspace / "site"
    root.mkdir()
    (root / "profile.html").write_text(APP)
    (root / "info.html").write_text(INFO)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
    handler.log_message = lambda *a, **k: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_port}"
    srv.shutdown()


def rule(svc, app, rule_type, field, **cond):  # noqa: F811
    hits = [
        r
        for r in svc.repo.list_rules(app)
        if r.rule_type is rule_type
        and r.fields
        and r.fields[-1] == field
        and all(r.condition.get(k) == v for k, v in cond.items())
    ]
    assert hits, f"no {rule_type.value} rule for {field} {cond}"
    return hits[0]


def test_app_enforced_rules_are_discovered_and_decided(svc, site):  # noqa: F811
    app = svc.explorer.register_application("Profile", f"{site}/profile.html", "qa")["application"]["id"]
    svc.explorer.explore_application(app, max_screens=3)
    screen = next(s for s in svc.repo.list_screens(app) if s.url.endswith("/profile.html"))
    fields = {f.name: f for f in screen.last_observation.fields}
    assert fields["employment"].options == ["Salaried", "Self-employed"]  # one radio group, with its choices
    assert fields["loan_amount"].hint == "Between 10,000 and 50,00,000"

    svc.rules.discover_business_rules(app)
    deps = svc.rules.analyze_field_dependencies(app, screen.id)  # executed by the direct engine itself
    assert deps["execution_state"] == "recorded", deps
    assert any("mandatory when 'employment' = 'Self-employed'" in r["statement"] for r in deps["rules"])

    out = svc.rules.verify_business_rules(app)
    assert out.get("outcome"), out
    status = lambda r: svc.repo.get_rule(r.id).status  # noqa: E731

    # enforced only by the app's JavaScript -> verified from the error text rendered next to the field
    assert status(rule(svc, app, RuleType.MANDATORY, "full_name")) is RuleStatus.VERIFIED
    assert status(rule(svc, app, RuleType.MANDATORY, "loan_amount")) is RuleStatus.VERIFIED
    assert status(rule(svc, app, RuleType.RANGE, "loan_amount", min=10000)) is RuleStatus.VERIFIED
    assert status(rule(svc, app, RuleType.MANDATORY, "terms")) is RuleStatus.VERIFIED  # error after the <label>
    assert (
        status(rule(svc, app, RuleType.INPUT_COMBINATION, "confirm_password", relation="equals")) is RuleStatus.VERIFIED
    )
    assert status(rule(svc, app, RuleType.INPUT_COMBINATION, "end_date", relation="after")) is RuleStatus.VERIFIED
    assert status(rule(svc, app, RuleType.CONDITIONAL_VALIDATION, "business_name")) is RuleStatus.VERIFIED
    # marked with '*' but never enforced -> refuted (a real finding), not "verified" by an unrelated rejection
    assert status(rule(svc, app, RuleType.MANDATORY, "start_date")) is RuleStatus.REFUTED
    anomalies = svc.bugs.detect_ui_anomalies(app, screen_id=screen.id)["anomalies"]
    assert any(a["type"] == "required_not_enforced" and "Start date" in a["title"] for a in anomalies)


def test_negative_suite_is_built_from_discovered_rules_executed_and_verified(svc, site):  # noqa: F811
    app = svc.explorer.register_application("Profile", f"{site}/profile.html", "qa")["application"]["id"]
    svc.explorer.explore_application(app, max_screens=1)
    screen = svc.repo.list_screens(app)[0]
    # no HTML constraints on these fields: the cases come from markers and hint text turned into rules
    svc.rules.discover_business_rules(app)
    out = svc.bugs.generate_negative_scenarios(app, screen.id, execute=True, limit=12)
    titles = [s["title"] for s in out["scenarios"]]
    assert "Loan amount: below minimum 10000" in titles and "Full name: required field left empty" in titles
    results = svc.repo.list_step_results(out["run_id"])
    asserts = [r for r in results if (r.assertion_result or {}).get("kind", "").startswith("input_")] or [
        r for r in results if r.assertion_result
    ]
    assert asserts and all(r.status.value in ("passed", "failed") for r in asserts)
    assert not [r for r in results if r.status.value == "blocked"], [r.error for r in results if r.error]
