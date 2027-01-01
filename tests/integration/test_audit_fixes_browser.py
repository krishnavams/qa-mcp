"""Audit regressions that need a real browser: redirects off the allow list and secrets in step results."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from coded_autonomous_qa.knowledge.models import Assertion, AssertionKind, ElementTarget, StepAction, TestStep

from .evidence_support import make_services

pytest.importorskip("playwright.sync_api")


@pytest.fixture
def site():
    hits: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hits.append((self.headers.get("Host", "").split(":")[0], self.path))
            if self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{self.server.server_port}/outside")
                self.end_headers()
                return
            if self.path == "/go":
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<input type=password id=pw aria-label=Password><a href=/redir target=_blank>Help</a>")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()


def _run(tmp_path, workspace, base, *steps):
    services = make_services(tmp_path, workspace)
    services.settings.allowed_hosts = ["127.0.0.1"]
    app_id = services.explorer.register_application("Shop", base, "qa")["application"]["id"]
    plan = services.nl.generate_test_plan(app_id, "check the page", list(steps), include_negative=False)
    out = services.execution.start_run(plan["plan_id"])
    return services, out


def test_a_redirect_off_the_allow_list_is_never_requested(tmp_path, workspace, site):
    base, hits = site
    _services, out = _run(tmp_path, workspace, base, TestStep(action=StepAction.NAVIGATE, value=f"{base}/redir"))
    assert out["outcome"] != "passed"
    assert [h for h in hits if h[0] == "localhost"] == []


def test_an_allowed_redirect_still_works(tmp_path, workspace, site):
    base, _hits = site
    url_check = TestStep(action=StepAction.ASSERT, assertion=Assertion(kind=AssertionKind.URL_CONTAINS, value="/login"))
    _services, out = _run(
        tmp_path, workspace, base, TestStep(action=StepAction.NAVIGATE, value=f"{base}/go"), url_check
    )
    assert out["outcome"] == "passed"


def test_resolved_secrets_are_not_stored(tmp_path, workspace, site, monkeypatch):
    monkeypatch.setenv("CODED_QA_SECRET_PW", "Zx9-topsecret-Q")
    base, _hits = site
    field = ElementTarget(css="#pw")
    services, out = _run(
        tmp_path,
        workspace,
        base,
        TestStep(action=StepAction.FILL, target="Password", value="${secret:PW}", selector="#pw"),
        TestStep(
            action=StepAction.ASSERT,
            target="Password",
            assertion=Assertion(kind=AssertionKind.FIELD_VALUE_EQUALS, target=field, value="something else"),
        ),
    )
    services.bugs.create_defect_report(out["run_id"])
    stored = json.dumps([r.model_dump(mode="json") for r in services.repo.list_step_results(out["run_id"])])
    assert "Zx9-topsecret-Q" not in stored
    for path in services.settings.data_dir.rglob("*"):
        if path.is_file():
            assert b"Zx9-topsecret-Q" not in path.read_bytes(), path


def test_a_popup_redirect_off_the_allow_list_is_never_requested(tmp_path, workspace, site):
    base, hits = site
    _services, out = _run(
        tmp_path,
        workspace,
        base,
        TestStep(action=StepAction.NAVIGATE, value=f"{base}/page"),
        TestStep(action=StepAction.CLICK, target="Help"),
    )
    time.sleep(1)  # a request already on its way would have arrived by now
    assert out["outcome"] == "failed"
    assert [h for h in hits if h[0] == "localhost"] == []
