"""An API token must not follow a redirect elsewhere; grouped inputs are not duplicate field names."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from coded_autonomous_qa.business import api_checks
from coded_autonomous_qa.business.models import ApiCheck, Expectation, ExpectOp
from coded_autonomous_qa.knowledge.models import FieldObservation, ScreenObservation


@pytest.fixture
def servers():
    seen: dict[str, str | None] = {}
    running = []

    def start(handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        running.append(server)
        return server.server_port

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/to/"):
                self.send_response(302)
                self.send_header("Location", self.path[4:])
                self.end_headers()
                return
            seen[self.path] = self.headers.get("Authorization")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"a": 1}')

    yield start(Handler), start(Handler), seen
    for server in running:
        server.shutdown()


def _check(url, settings, monkeypatch):
    monkeypatch.setattr(api_checks, "resolve_secrets", lambda ref: "SECRET-TOKEN")
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    settings = settings.model_copy(update={"allow_secret_injection": True})
    api_checks.run_api_check(ApiCheck(url=url, auth_secret_ref="probe"), Expectation(op=ExpectOp.EXISTS), settings)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_token_is_dropped_when_a_redirect_changes_host_or_port(servers, settings, monkeypatch, host):
    first, other, seen = servers
    _check(f"http://127.0.0.1:{first}/to/http://{host}:{other}/elsewhere", settings, monkeypatch)
    assert seen == {"/elsewhere": None}


def test_token_is_kept_on_a_same_origin_redirect(servers, settings, monkeypatch):
    first, _other, seen = servers
    _check(f"http://127.0.0.1:{first}/to//here", settings, monkeypatch)
    assert seen == {"/here": "Bearer SECRET-TOKEN"}


def _duplicates(services, *fields):
    app_id = services.explorer.register_application("Shop", "http://localhost:8080", "qa")["application"]["id"]
    observation = ScreenObservation(url="http://localhost:8080/f", source_tool="b", fields=list(fields))
    screen_id = services.explorer.record_screen_observation(app_id, observation)["screen"]["id"]
    findings = services.visual_a11y.audit_accessibility(app_id, screen_id)["findings"]
    return [f for f in findings if f["rule"] == "duplicate-field-name"]


@pytest.mark.parametrize("kind", ["radio", "checkbox"])
def test_a_group_sharing_one_name_is_not_a_duplicate(services, kind):
    fields = [FieldObservation(name="choice", label=label, type=kind) for label in ("One", "Two")]
    assert _duplicates(services, *fields) == []


def test_two_text_inputs_with_one_name_are_still_reported(services):
    fields = [FieldObservation(name="amount", label=label) for label in ("One", "Two")]
    assert len(_duplicates(services, *fields)) == 1
