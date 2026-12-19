"""Shared helpers for the real-browser evidence tests (a small site with cookies, auth headers and console logs)."""

from __future__ import annotations

import glob
import http.server
import os
import zipfile

import pytest

from coded_autonomous_qa.config import BrowserSettings, EvidenceSettings
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import EvidenceKind, StepAction, TestCase, TestStep
from coded_autonomous_qa.server import Services
from tests.conftest import make_settings

SECRET = "Zx9-s3cret-pw-Q7"
BEARER = "abc123tokenvalue"
COOKIE = "SESSIONVALUE123456"

LOGIN = f"""<!doctype html><html><head><title>Bank login</title></head><body>
<h1>Sign in</h1>
<form id="f"><label for="username">Username</label><input id="username" name="username" type="email">
<label for="password">Password</label><input id="password" name="password" type="password">
<button type="submit">Sign in</button></form><p id="msg" role="status"></p>
<script>
fetch('/api/ping', {{headers: {{Authorization: 'Bearer {BEARER}', 'X-Trace': '1'}}}});
console.error("boom on load");
document.getElementById('f').addEventListener('submit', function (e) {{
  e.preventDefault();
  console.log('submitted with ' + document.getElementById('password').value);
  document.getElementById('msg').textContent = 'Welcome ' + document.getElementById('username').value;
}});
</script></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass

    def do_GET(self):
        if self.path.startswith("/api/ping"):
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Request-Id", "req-abc-123")
            self.send_header("Set-Cookie", f"session={COOKIE}; Path=/")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = LOGIN.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _chromium() -> str | None:
    if os.environ.get("CODED_QA_TEST_CHROMIUM"):
        return os.environ["CODED_QA_TEST_CHROMIUM"]
    hits = sorted(glob.glob("/opt/pw-browsers/chromium-*/chrome-linux*/chrome"))
    return hits[-1] if hits else None


def make_services(tmp_path, workspace, **evidence) -> Services:
    s = make_settings(
        tmp_path,
        workspace,
        automation_engine="playwright",
        browser=BrowserSettings(name="chromium", executable_path=_chromium(), action_timeout_ms=5000),
        evidence=EvidenceSettings(**evidence),
    )
    s.ensure_dirs()
    svc = Services(s, SQLiteKnowledgeRepository(s.db_path))
    probe = svc.ctx.direct_adapter("probe")
    try:
        probe.start()
    except Exception as exc:
        pytest.skip(f"playwright browser cannot start here: {str(exc).splitlines()[0]}")
    probe.stop()
    return svc


def step(action, target=None, value=None, **kw):
    return TestStep(action=action, target=target, value=value, **kw)


def login_steps(password="pw-1234", expect="verify 'Welcome qa@bank.test' is shown"):
    return [
        step(StepAction.FILL, "Username", "qa@bank.test"),
        step(StepAction.FILL, "password", password),
        step(StepAction.CLICK, "Sign in"),
        step(StepAction.ASSERT, expected=expect),
    ]


def run_cases(svc: Services, site: str, *cases: tuple[str, list[TestStep]]) -> dict:
    app = svc.explorer.register_application("Evidence app", f"{site}/login.html")["application"]["id"]
    tcs = [TestCase(app_id=app, title=title, start_url=f"{site}/login.html", steps=steps) for title, steps in cases]
    plan = svc.execution.create_plan(app, "capture evidence", tcs)
    out = svc.execution.start_run(plan.id)
    out["case_ids"] = [tc.id for tc in tcs]
    return out


def kinds(svc: Services, run_id: str, case_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for a in svc.repo.list_artifacts(run_id=run_id, test_case_id=case_id):
        counts[a.kind.value] = counts.get(a.kind.value, 0) + 1
    return counts


def stored_text(svc: Services, run_id: str) -> str:
    """Every stored artifact as searchable text (trace archives are unpacked)."""
    chunks = []
    for a in svc.repo.list_artifacts(run_id=run_id):
        path = svc.ctx.artifacts.resolve(a)
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                chunks += [z.read(n).decode("utf-8", errors="ignore") for n in z.namelist()]
        elif a.kind not in (EvidenceKind.SCREENSHOT, EvidenceKind.VIDEO):
            chunks.append(path.read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(chunks)
