"""Real-browser evidence capture with Playwright: video, trace, HAR, logs, screenshots, redaction, retention.

Needs ``uv sync --extra playwright`` and a Chromium (``CODED_QA_TEST_CHROMIUM`` or ``playwright install chromium``).
A browser that cannot start here skips these tests with the reason; nothing else is substituted.
"""

from __future__ import annotations

import glob
import http.server
import importlib.util
import json
import os
import threading
import zipfile
from pathlib import Path

import pytest

from coded_autonomous_qa.adapters.browser import CaptureScope
from coded_autonomous_qa.config import BrowserSettings, EvidenceSettings
from coded_autonomous_qa.evidence.redaction import Redactor
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import EvidenceKind, StepAction, StepStatus, TestCase, TestStep
from coded_autonomous_qa.server import Services
from tests.conftest import make_settings

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("playwright") is None, reason="playwright not installed (uv sync --extra playwright)"
)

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


@pytest.fixture
def site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_port}"
    srv.shutdown()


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


@pytest.fixture
def svc(tmp_path, workspace):
    return make_services(tmp_path, workspace)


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


def test_failed_case_keeps_the_full_evidence_set(svc, site):
    out = run_cases(svc, site, ("Login is denied", login_steps(expect="verify 'Access denied' is shown")))
    assert out["outcome"] == "failed", out
    run_id, case_id = out["run_id"], out["case_ids"][0]
    found = kinds(svc, run_id, case_id)
    for kind in (
        "video",
        "playwright_trace",
        "har",
        "console_log",
        "network_log",
        "dom_snapshot",
        "environment_metadata",
        "reproduction_steps",
    ):
        assert found.get(kind) == 1, (kind, found)
    assert found["screenshot"] == 4  # one per step
    for a in svc.repo.list_artifacts(run_id=run_id):
        assert svc.ctx.artifacts.verify(a) == {"status": "ok"}
        assert Path(svc.ctx.artifacts.resolve(a)).parent == svc.settings.evidence_dir / run_id / case_id
    video = next(a for a in svc.repo.list_artifacts(run_id=run_id, kind="video"))
    assert svc.ctx.artifacts.resolve(video).read_bytes()[:4] == b"\x1a\x45\xdf\xa3" and video.size_bytes > 1000
    trace = svc.repo.list_artifacts(run_id=run_id, kind="playwright_trace")[0]
    with zipfile.ZipFile(svc.ctx.artifacts.resolve(trace)) as z:
        assert "trace.trace" in z.namelist() and "trace.network" in z.namelist()
    manifest = json.loads((svc.settings.evidence_dir / run_id / case_id / "manifest.json").read_text())
    assert manifest["totals"]["count"] == len(svc.repo.list_artifacts(run_id=run_id))
    assert all(e["verification"] == "ok" for e in manifest["artifacts"])
    shots = svc.repo.list_artifacts(run_id=run_id, kind="screenshot")
    failed = [a for a in shots if a.metadata["step_status"] == "failed"]
    assert len(failed) == 1 and failed[0].step_id  # failed-step screenshot is identifiable
    meta = json.loads(
        svc.ctx.artifacts.resolve(svc.repo.list_artifacts(run_id=run_id, kind="environment_metadata")[0]).read_text()
    )
    assert "req-abc-123" in meta["correlation_ids"] and meta["engine"] == "playwright"
    assert svc.repo.list_capture_issues(run_id) == []


def test_each_test_case_is_recorded_independently(svc, site):
    out = run_cases(
        svc,
        site,
        ("First", login_steps(expect="verify 'Access denied' is shown")),
        ("Second", login_steps(expect="verify 'Access denied' is shown")),
    )
    a, b = out["case_ids"]
    va = svc.repo.list_artifacts(run_id=out["run_id"], test_case_id=a, kind="video")
    vb = svc.repo.list_artifacts(run_id=out["run_id"], test_case_id=b, kind="video")
    assert len(va) == len(vb) == 1 and va[0].sha256 != vb[0].sha256 and va[0].relpath != vb[0].relpath
    assert kinds(svc, out["run_id"], a)["playwright_trace"] == kinds(svc, out["run_id"], b)["playwright_trace"] == 1


def test_passing_case_keeps_screenshots_and_drops_heavy_artifacts(svc, site):
    out = run_cases(svc, site, ("Login works", login_steps()))
    assert out["outcome"] == "passed", out
    found = kinds(svc, out["run_id"], out["case_ids"][0])
    assert found["screenshot"] == 4 and "video" not in found and "playwright_trace" not in found and "har" not in found
    assert (svc.settings.evidence_dir / out["run_id"] / out["case_ids"][0] / "manifest.json").is_file()
    summary = svc.repo.get_run(out["run_id"]).summary["evidence"][out["case_ids"][0]]
    assert summary["discarded_bytes"] > 0 and {"video", "playwright_trace"} <= set(summary["discarded"])
    assert not list((svc.settings.evidence_dir / out["run_id"]).rglob(".work-*"))  # no temp files left behind


def test_keep_passed_all_retains_heavy_artifacts(tmp_path, workspace, site):
    svc = make_services(tmp_path, workspace, keep_passed="all")
    out = run_cases(svc, site, ("Login works", login_steps()))
    found = kinds(svc, out["run_id"], out["case_ids"][0])
    assert out["outcome"] == "passed" and found["video"] == found["playwright_trace"] == found["har"] == 1


def test_secrets_never_reach_stored_artifacts_and_video_is_disabled(svc, site, monkeypatch):
    monkeypatch.setenv("CODED_QA_SECRET_UNIT_PW", SECRET)
    out = run_cases(
        svc, site, ("Login with secret", login_steps("${secret:UNIT_PW}", "verify 'Access denied' is shown"))
    )
    assert out["outcome"] == "failed"
    run_id = out["run_id"]
    found = kinds(svc, run_id, out["case_ids"][0])
    assert "video" not in found  # pixels cannot be redacted: off by default when secrets are typed
    assert found["playwright_trace"] == found["har"] == found["console_log"] == 1
    issues = svc.repo.list_capture_issues(run_id)
    assert any(i.stage == "policy" and "video" in i.message for i in issues)
    text = stored_text(svc, run_id)
    for leaked in (SECRET, BEARER, COOKIE):
        assert leaked not in text, f"{leaked} leaked into a stored artifact"
    assert "submitted with" in text  # the log line is kept, only the value is masked
    assert all(a.redacted for a in svc.repo.list_artifacts(run_id=run_id) if a.kind.value not in ("screenshot",))
    assert SECRET not in svc.repo.get_run(run_id).model_dump_json()


def test_video_with_secrets_only_when_explicitly_allowed(tmp_path, workspace, site, monkeypatch):
    monkeypatch.setenv("CODED_QA_SECRET_UNIT_PW", SECRET)
    svc = make_services(tmp_path, workspace, video_when_secrets=True)
    out = run_cases(svc, site, ("Login with secret", login_steps("${secret:UNIT_PW}")))
    assert kinds(svc, out["run_id"], out["case_ids"][0]).get("video", 0) == 0  # passed: heavy dropped anyway
    out = run_cases(
        svc, site, ("Login with secret again", login_steps("${secret:UNIT_PW}", "verify 'Access denied' is shown"))
    )
    assert kinds(svc, out["run_id"], out["case_ids"][0])["video"] == 1


def test_video_can_be_disabled(tmp_path, workspace, site):
    svc = make_services(tmp_path, workspace, video=False)
    out = run_cases(svc, site, ("Denied", login_steps(expect="verify 'Access denied' is shown")))
    found = kinds(svc, out["run_id"], out["case_ids"][0])
    assert "video" not in found and found["playwright_trace"] == 1


def test_capture_failures_never_change_the_test_outcome(tmp_path, workspace, site, monkeypatch):
    baseline = make_services(tmp_path / "a", workspace)
    base = run_cases(baseline, site, ("Denied", login_steps(expect="verify 'Access denied' is shown")))
    broken = make_services(tmp_path / "b", workspace)

    def boom(self, *a, **k):
        raise RuntimeError("disk exploded")

    from coded_autonomous_qa.adapters.browser.playwright_adapter import PlaywrightAdapter
    from coded_autonomous_qa.evidence.store import ArtifactStore

    monkeypatch.setattr(PlaywrightAdapter, "end_case", boom)
    monkeypatch.setattr(ArtifactStore, "write_manifest", boom)
    out = run_cases(broken, site, ("Denied", login_steps(expect="verify 'Access denied' is shown")))
    assert out["outcome"] == base["outcome"] == "failed"
    assert out["step_counts"] == base["step_counts"] and out["pass_basis"] == base["pass_basis"]
    issues = broken.repo.list_capture_issues(out["run_id"])
    assert any("disk exploded" in i.message for i in issues)


def test_store_failures_are_reported_and_screenshots_fall_back(tmp_path, workspace, site, monkeypatch):
    svc = make_services(tmp_path, workspace)
    from coded_autonomous_qa.evidence.formats import EvidenceError
    from coded_autonomous_qa.evidence.store import ArtifactStore

    def refuse(self, *a, **k):
        raise EvidenceError("quota", code="storage_quota_exceeded")

    monkeypatch.setattr(ArtifactStore, "add_file", refuse)
    monkeypatch.setattr(ArtifactStore, "add_bytes", refuse)
    out = run_cases(svc, site, ("Denied", login_steps(expect="verify 'Access denied' is shown")))
    assert out["outcome"] == "failed"
    results = svc.repo.list_step_results(out["run_id"])
    shots = [e for r in results for e in r.evidence if e.kind is EvidenceKind.SCREENSHOT]
    assert shots and all(e.file_verified and e.artifact_id is None for e in shots)  # legacy file reference kept
    assert len(svc.repo.list_capture_issues(out["run_id"])) >= 4
    assert [r.status for r in results][-1] is StepStatus.FAILED


def test_video_that_cannot_start_degrades_without_losing_the_rest(tmp_path, workspace, site, monkeypatch):
    """E.g. ffmpeg missing: the test still runs, trace/HAR/logs are kept and the missing video is reported."""
    from coded_autonomous_qa.adapters.browser.playwright_adapter import PlaywrightAdapter

    svc = make_services(tmp_path, workspace)
    real = PlaywrightAdapter._open_context

    def no_video(self, options=None):
        if options and "record_video_dir" in options:
            raise RuntimeError("Video rendering requires ffmpeg binary.")
        return real(self, options)

    monkeypatch.setattr(PlaywrightAdapter, "_open_context", no_video)
    out = run_cases(svc, site, ("Denied", login_steps(expect="verify 'Access denied' is shown")))
    assert out["outcome"] == "failed" and out["step_counts"]["failed"] == 1
    found = kinds(svc, out["run_id"], out["case_ids"][0])
    assert "video" not in found and found["har"] == found["playwright_trace"] == 1
    issues = svc.repo.list_capture_issues(out["run_id"])
    assert any(i.stage == "start" and "video" in i.message and "ffmpeg" in i.message for i in issues)


class TestAdapterLifecycle:
    def scope(self, tmp_path, **kw):
        return CaptureScope(
            work_dir=tmp_path / "work",
            video=True,
            trace=True,
            trace_screenshots=True,
            har=True,
            console_log=True,
            network_log=True,
            dom_snapshot=True,
            correlation_headers=("x-request-id",),
            **kw,
        )

    def test_context_is_closed_before_files_are_read(self, svc, site, tmp_path):
        adapter = svc.ctx.direct_adapter("unit")
        with adapter.session():
            adapter.begin_case(self.scope(tmp_path))
            adapter.navigate(f"{site}/login.html")
            context = adapter._context
            cap = adapter.end_case()
            assert adapter._context is None and adapter.page is None
            with pytest.raises(Exception):  # noqa: B017 - the Playwright context really is closed
                context.new_page()
        by_kind = {f.kind: f for f in cap.files}
        assert by_kind[EvidenceKind.VIDEO].path.read_bytes()[:4] == b"\x1a\x45\xdf\xa3"
        assert zipfile.is_zipfile(by_kind[EvidenceKind.PLAYWRIGHT_TRACE].path)
        assert json.loads(by_kind[EvidenceKind.HAR].path.read_text())["log"]["entries"]
        assert cap.issues == [] and cap.correlation_ids == ["req-abc-123"]

    def test_screenshot_still_works_during_recording(self, svc, site, tmp_path):
        adapter = svc.ctx.direct_adapter("unit")
        with adapter.session():
            adapter.begin_case(self.scope(tmp_path))
            adapter.navigate(f"{site}/login.html")
            shot = adapter.screenshot("during")
            adapter.end_case()
        assert shot and Path(shot).read_bytes()[:4] == b"\x89PNG"

    def test_raw_capture_contains_secrets_and_redaction_removes_them(self, svc, site, tmp_path):
        """Proves the redaction tests have teeth: the raw files really do contain the secret values."""
        adapter = svc.ctx.direct_adapter("unit")
        with adapter.session():
            adapter.begin_case(self.scope(tmp_path))
            adapter.navigate(f"{site}/login.html")
            adapter.run_step(step(StepAction.FILL, "password", SECRET), base_url=site)
            adapter.run_step(step(StepAction.CLICK, "Sign in"), base_url=site)
            cap = adapter.end_case()
        files = {f.kind: f.path for f in cap.files}

        def raw_text(path: Path) -> str:
            if zipfile.is_zipfile(path):
                with zipfile.ZipFile(path) as z:
                    return "\n".join(z.read(n).decode("utf-8", errors="ignore") for n in z.namelist())
            return path.read_text(encoding="utf-8", errors="ignore")

        redactor = Redactor([SECRET])
        assert SECRET in raw_text(files[EvidenceKind.PLAYWRIGHT_TRACE]) or SECRET in raw_text(
            files[EvidenceKind.CONSOLE_LOG]
        )
        assert COOKIE in raw_text(files[EvidenceKind.HAR]) or BEARER in raw_text(files[EvidenceKind.HAR])
        trace_out, har_out, log_out = (tmp_path / n for n in ("t.zip", "h.har", "c.log"))
        redactor.sanitize_trace_zip(files[EvidenceKind.PLAYWRIGHT_TRACE], trace_out)
        redactor.sanitize_har(files[EvidenceKind.HAR], har_out)
        redactor.sanitize_text_file(files[EvidenceKind.CONSOLE_LOG], log_out)
        for out in (trace_out, har_out, log_out):
            text = raw_text(out)
            assert SECRET not in text and BEARER not in text and COOKIE not in text
        assert zipfile.is_zipfile(trace_out) and json.loads(har_out.read_text())["log"]["entries"]
