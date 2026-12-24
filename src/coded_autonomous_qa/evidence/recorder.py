"""Per-test-case evidence capture for direct engines.

One :class:`CaseSession` wraps one test case: it asks the adapter to start recording *before* the first step
(``begin``), registers the step screenshots as they are taken, and after the last step (``finish``) collects
what the adapter recorded, redacts it, stores it, writes the manifest and applies the retention policy.

Capture must never change what the test reports. ``finish`` and the screenshot registration therefore catch
every error and turn it into a stored :class:`~coded_autonomous_qa.knowledge.models.CaptureIssue`.
"""

from __future__ import annotations

import json
import platform
import shutil
import sys
import uuid
from typing import Any

from coded_autonomous_qa import __version__
from coded_autonomous_qa.adapters.browser.base import (
    BrowserAdapter,
    CapturedFile,
    CaptureScope,
    CaseCapture,
    StepOutcome,
)
from coded_autonomous_qa.config import Settings
from coded_autonomous_qa.evidence.backend_logs import collect_backend_logs
from coded_autonomous_qa.evidence.formats import HEAVY_KINDS, EvidenceError
from coded_autonomous_qa.evidence.redaction import Redactor
from coded_autonomous_qa.evidence.store import ArtifactStore
from coded_autonomous_qa.knowledge.models import (
    Artifact,
    ArtifactSource,
    CaptureIssue,
    Evidence,
    EvidenceKind,
    TestCase,
    TestStep,
    utcnow,
)
from coded_autonomous_qa.knowledge.repository import KnowledgeRepository
from coded_autonomous_qa.logging_setup import get_logger
from coded_autonomous_qa.safety.guards import SafetyError
from coded_autonomous_qa.safety.masking import mask_text, mask_value
from coded_autonomous_qa.safety.secrets import SecretUnavailable, resolve_secrets, secret_names

log = get_logger("evidence")

_TEXT_KINDS = {
    EvidenceKind.CONSOLE_LOG,
    EvidenceKind.NETWORK_LOG,
    EvidenceKind.BACKEND_LOG,
    EvidenceKind.DOM_SNAPSHOT,
}


class EvidenceRecorder:
    """Factory for :class:`CaseSession`; holds the settings, repository and artifact store."""

    def __init__(self, settings: Settings, repo: KnowledgeRepository, store: ArtifactStore | None = None) -> None:
        self.settings = settings
        self.repo = repo
        self.store = store or ArtifactStore(settings, repo)

    def case(
        self, *, run_id: str, test_case: TestCase, adapter: BrowserAdapter, engine: str, base_url: str
    ) -> CaseSession:
        return CaseSession(self, run_id, test_case, adapter, engine, base_url)

    def record_issue(
        self, run_id: str, test_case_id: str | None, stage: str, message: str, kind: EvidenceKind | None = None
    ) -> None:
        log.warning("evidence capture issue", extra={"ctx": {"run": run_id, "stage": stage, "message": message}})
        try:
            self.repo.save_capture_issue(
                CaptureIssue(
                    run_id=run_id,
                    test_case_id=test_case_id,
                    kind=kind,
                    stage=stage,
                    message=mask_text(message)[:2000],
                )
            )
        except Exception:  # the issue log itself failing must not escape either
            log.exception("could not store capture issue")


class CaseSession:
    def __init__(
        self,
        recorder: EvidenceRecorder,
        run_id: str,
        tc: TestCase,
        adapter: BrowserAdapter,
        engine: str,
        base_url: str,
    ) -> None:
        self.rec, self.run_id, self.tc, self.adapter, self.engine, self.base_url = (
            recorder,
            run_id,
            tc,
            adapter,
            engine,
            base_url,
        )
        self.store = recorder.store
        self.redactor = Redactor()
        self.work_dir = self.store.case_dir(run_id, tc.id) / f".work-{uuid.uuid4().hex[:8]}"
        self.started_at = utcnow()
        self.plan: dict[str, Any] = {}
        self.stored: list[Artifact] = []
        self.discarded: dict[str, int] = {}

    # ------------------------------------------------------------------ start
    def begin(self) -> None:
        """Reset the browser for this test case with recording switched on. Only recording is best-effort:
        a failing reset propagates exactly as it did before evidence capture existed."""
        scope = None
        try:
            scope = self._build_scope()
        except Exception as exc:
            self.rec.record_issue(self.run_id, self.tc.id, "start", f"capture plan failed: {exc}")
        self.adapter.begin_case(scope)

    def _build_scope(self) -> CaptureScope:
        cfg, caps = self.rec.settings.evidence, self.adapter.evidence_capabilities
        names = secret_names([s.model_dump() for s in self.tc.steps])
        for name in names:
            try:
                self.redactor.add(resolve_secrets(f"${{secret:{name}}}"))
            except SecretUnavailable:
                pass  # the step that needs it will fail on its own; nothing to scrub
        visual_ok = cfg.video_when_secrets or not names
        wants = {
            EvidenceKind.VIDEO: cfg.video,
            EvidenceKind.PLAYWRIGHT_TRACE: cfg.trace,
            EvidenceKind.HAR: cfg.har,
            EvidenceKind.CONSOLE_LOG: cfg.console_log,
            EvidenceKind.NETWORK_LOG: cfg.network_log,
            EvidenceKind.DOM_SNAPSHOT: cfg.dom_snapshot,
        }
        disabled: dict[str, str] = {}
        if cfg.video and EvidenceKind.VIDEO in caps and not visual_ok:
            disabled["video"] = "test case types secret values and video cannot be redacted"
        if cfg.trace and EvidenceKind.PLAYWRIGHT_TRACE in caps and not visual_ok:
            disabled["trace_screenshots"] = "test case types secret values; the trace is recorded without screenshots"
        for reason in disabled.values():
            self.rec.record_issue(self.run_id, self.tc.id, "policy", f"not recorded: {reason}")
        self.plan = {
            "engine_capabilities": sorted(k.value for k in caps),
            "requested": sorted(k.value for k, v in wants.items() if v),
            "unsupported_by_engine": sorted(k.value for k, v in wants.items() if v and k not in caps),
            "disabled_by_policy": disabled,
        }
        return CaptureScope(
            work_dir=self.work_dir,
            video=wants[EvidenceKind.VIDEO] and EvidenceKind.VIDEO in caps and visual_ok,
            trace=wants[EvidenceKind.PLAYWRIGHT_TRACE] and EvidenceKind.PLAYWRIGHT_TRACE in caps,
            trace_screenshots=visual_ok,
            har=wants[EvidenceKind.HAR] and EvidenceKind.HAR in caps,
            console_log=wants[EvidenceKind.CONSOLE_LOG] and EvidenceKind.CONSOLE_LOG in caps,
            network_log=wants[EvidenceKind.NETWORK_LOG] and EvidenceKind.NETWORK_LOG in caps,
            dom_snapshot=wants[EvidenceKind.DOM_SNAPSHOT] and EvidenceKind.DOM_SNAPSHOT in caps,
            correlation_headers=tuple(cfg.correlation_headers),
        )

    # ------------------------------------------------------------------ per step
    def register_screenshot(self, step_id: str, out: StepOutcome, index: int) -> Evidence | None:
        """Move a step screenshot into the case directory and index it. ``None`` means "store failed"; the caller
        falls back to the plain file reference it used before the artifact store existed."""
        if not out.screenshot_path:
            return None
        try:
            art = self.store.add_file(
                out.screenshot_path,
                run_id=self.run_id,
                test_case_id=self.tc.id,
                kind=EvidenceKind.SCREENSHOT,
                source=ArtifactSource.SERVER,
                capture_engine=self.engine,
                step_id=step_id,
                summary="engine screenshot after step",
                metadata={"step_index": index, "step_status": out.status.value, "url": out.url},
                move=True,
            )
        except (EvidenceError, SafetyError, OSError) as exc:
            self.rec.record_issue(self.run_id, self.tc.id, "store", f"step screenshot: {exc}", EvidenceKind.SCREENSHOT)
            return None
        self.stored.append(art)
        return self.store.evidence_for(art)

    # ------------------------------------------------------------------ finish
    def finish(self, failed: bool, steps: list[tuple[TestStep, StepOutcome | None]]) -> dict[str, Any]:
        """Collect, redact, store and retain. Never raises; returns a summary for the run record."""
        try:
            self._finish(failed, steps)
        except Exception as exc:  # last line of defence: the test outcome is already decided
            self.rec.record_issue(self.run_id, self.tc.id, "stop", f"evidence finalization failed: {exc}")
        finally:
            shutil.rmtree(self.work_dir, ignore_errors=True)
        counts: dict[str, int] = {}
        for a in self.stored:
            counts[a.kind.value] = counts.get(a.kind.value, 0) + 1
        return {
            "outcome": "failed" if failed else "passed",
            "artifacts": counts,
            "discarded_bytes": sum(self.discarded.values()),
            "discarded": self.discarded,
            "capture_issues": len(self.rec.repo.list_capture_issues(self.run_id, self.tc.id)),
            "capture_plan": self.plan,
        }

    def _finish(self, failed: bool, steps: list[tuple[TestStep, StepOutcome | None]]) -> None:
        ended_at = utcnow()
        try:
            capture = self.adapter.end_case()
        except Exception as exc:
            capture = CaseCapture(issues=[(None, "stop", f"{type(exc).__name__}: {exc}")])
        for kind, stage, message in capture.issues:
            self.rec.record_issue(self.run_id, self.tc.id, stage, message, kind)
        drop_heavy = not failed and self.rec.settings.evidence.keep_passed != "all"
        # evidence the case's business outcome checks read is kept whatever the outcome (planned by the scenarios)
        needed = {str(k) for k in self.tc.context.get("outcome_evidence_kinds") or []}
        for captured in capture.files:
            if drop_heavy and captured.kind in HEAVY_KINDS and captured.kind.value not in needed:
                self._discard(captured)
                continue
            self._store_captured(captured)
        if failed or EvidenceKind.BACKEND_LOG.value in needed:
            self._collect_backend(capture, ended_at)
        self._store_generated(
            EvidenceKind.ENVIRONMENT_METADATA,
            ".json",
            "environment and capture metadata",
            json.dumps(self._environment(capture, ended_at), indent=2, default=str).encode(),
        )
        if failed:
            self._store_generated(
                EvidenceKind.REPRODUCTION_STEPS,
                ".md",
                "reproduction steps for the failed test case",
                self._reproduction(steps).encode(),
            )
        self.store.write_manifest(self.run_id, self.tc.id)

    def _collect_backend(self, capture: CaseCapture, ended_at: str) -> None:
        """Failed cases, and cases whose outcome checks read the backend log; only when the operator configured a
        log file. Never raises."""
        try:
            result = collect_backend_logs(self.rec.settings, self.started_at, ended_at, capture.correlation_ids)
            if result is None:
                return
            if not result.lines:
                self.rec.record_issue(self.run_id, self.tc.id, "backend_logs", result.note, EvidenceKind.BACKEND_LOG)
                return
            raw = self.work_dir / f"backend-{uuid.uuid4().hex[:8]}.log"
            raw.parent.mkdir(parents=True, exist_ok=True)
            raw.write_text("\n".join(result.lines) + "\n", encoding="utf-8")
            summary = f"backend log: {result.matched_by_id} lines by correlation id, {result.matched_by_time} by time"
            if result.note:
                summary += f" ({result.note})"
            self._store_captured(CapturedFile(EvidenceKind.BACKEND_LOG, raw, summary))
        except Exception as exc:
            self.rec.record_issue(
                self.run_id, self.tc.id, "backend_logs", f"backend logs not collected: {exc}", EvidenceKind.BACKEND_LOG
            )

    def _discard(self, captured: CapturedFile) -> None:
        try:
            size = captured.path.stat().st_size
        except OSError:
            size = 0
        self.discarded[captured.kind.value] = self.discarded.get(captured.kind.value, 0) + size

    def _store_captured(self, captured: CapturedFile) -> None:
        kind = captured.kind
        try:
            clean_dir = self.work_dir / "clean"
            clean_dir.mkdir(parents=True, exist_ok=True)
            clean = clean_dir / f"{uuid.uuid4().hex[:8]}-{captured.path.name}"
            redacted = True
            if kind in _TEXT_KINDS:
                self.redactor.sanitize_text_file(captured.path, clean)
            elif kind is EvidenceKind.HAR:
                self.redactor.sanitize_har(captured.path, clean)
            elif kind is EvidenceKind.PLAYWRIGHT_TRACE:
                self.redactor.sanitize_trace_zip(captured.path, clean)
            else:  # video: pixels, nothing to rewrite (it is only recorded when that is acceptable)
                shutil.copyfile(captured.path, clean)
                redacted = False
            if kind in _TEXT_KINDS and clean.stat().st_size == 0:
                return  # an empty log is no evidence
            art = self.store.add_file(
                clean,
                run_id=self.run_id,
                test_case_id=self.tc.id,
                kind=kind,
                source=ArtifactSource.SERVER,
                capture_engine=self.engine,
                redacted=redacted,
                summary=captured.summary,
                metadata=captured.metadata,
                move=True,
            )
            self.stored.append(art)
        except (EvidenceError, SafetyError, OSError, ValueError) as exc:
            stage = "sanitize" if getattr(exc, "code", "") == "redaction_failed" else "store"
            self.rec.record_issue(self.run_id, self.tc.id, stage, f"{kind.value} not stored: {exc}", kind)

    def _store_generated(self, kind: EvidenceKind, suffix: str, summary: str, data: bytes) -> None:
        try:
            clean = self.redactor.text(data.decode("utf-8")).encode()
            art = self.store.add_bytes(
                clean,
                suffix=suffix,
                run_id=self.run_id,
                test_case_id=self.tc.id,
                kind=kind,
                source=ArtifactSource.SERVER,
                capture_engine=self.engine,
                redacted=True,
                summary=summary,
            )
            self.stored.append(art)
        except (EvidenceError, SafetyError, OSError, ValueError) as exc:
            self.rec.record_issue(self.run_id, self.tc.id, "store", f"{kind.value} not stored: {exc}", kind)

    # ------------------------------------------------------------------ generated content
    def _environment(self, capture: CaseCapture, ended_at: str) -> dict[str, Any]:
        s = self.rec.settings
        meta = {
            "run_id": self.run_id,
            "test_case_id": self.tc.id,
            "test_case_title": self.tc.title,
            "environment": s.environment,
            "engine": self.engine,
            "adapter": self.adapter.describe(),
            "capture": capture.environment,
            "base_url": self.base_url,
            "started_at": self.started_at,
            "ended_at": ended_at,
            "correlation_ids": capture.correlation_ids,
            "capture_plan": self.plan,
            "server_version": __version__,
            "python": sys.version.split()[0],
            "platform": platform.platform(),
        }
        return mask_value(self.redactor.scrub(meta))

    def _reproduction(self, steps: list[tuple[TestStep, StepOutcome | None]]) -> str:
        lines = [
            f"# Reproduce: {self.tc.title}",
            "",
            f"- Environment: {self.rec.settings.environment}",
            f"- Engine: {self.engine}",
            f"- Start URL: {self.base_url}",
            "",
            "## Steps",
            "",
        ]
        executed = {s.id: o for s, o in steps if o is not None}
        for i, step in enumerate(self.tc.steps, 1):
            text = f"{step.action.value} {step.target or ''}" + (f" = '{step.value}'" if step.value else "")
            if step.expected:
                text += f" (expect: {step.expected})"
            out = executed.get(step.id)
            mark = "not run" if out is None else out.status.value
            lines.append(f"{i}. {mask_text(text).strip()} — {mark}")
            if out is not None and out.error:
                lines.append(f"   - error: {mask_text(out.error)[:500]}")
        lines.append("")
        return "\n".join(lines)
