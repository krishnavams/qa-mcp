"""Evidence engine: retrieval, manifests, ZIP export, host ingestion, completeness and storage reporting.

The artifact store, redaction and retention live in :mod:`coded_autonomous_qa.evidence`; this engine is the
tool-facing layer over them. Nothing here uploads anywhere: exports are files under the data directory.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
import zipfile
from datetime import UTC, datetime
from typing import Any

from pydantic import Field

from coded_autonomous_qa.engines.bug_hunter import BugHunterEngine
from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.evidence import retention
from coded_autonomous_qa.evidence.completeness import case_completeness
from coded_autonomous_qa.evidence.formats import ARTIFACT_KINDS, SERVER_ONLY_KINDS, EvidenceError
from coded_autonomous_qa.evidence.package import merge_evidence, merge_occurrence
from coded_autonomous_qa.evidence.redaction import Redactor
from coded_autonomous_qa.evidence.store import sha256_file
from coded_autonomous_qa.knowledge.models import (
    Artifact,
    ArtifactSource,
    DefectOccurrence,
    EvidenceKind,
    ExecutionState,
    Strict,
)
from coded_autonomous_qa.safety.guards import SafetyError, data_path, resolve_readable_path
from coded_autonomous_qa.safety.masking import mask_text

_TEXT_KINDS = {
    EvidenceKind.CONSOLE_LOG,
    EvidenceKind.NETWORK_LOG,
    EvidenceKind.BACKEND_LOG,
    EvidenceKind.DOM_SNAPSHOT,
    EvidenceKind.ENVIRONMENT_METADATA,
    EvidenceKind.REPRODUCTION_STEPS,
}


class HostEvidenceItem(Strict):
    """One file the host produced while executing a test case (a video, a trace, a log...)."""

    kind: EvidenceKind = Field(description="video, playwright_trace, screenshot, console_log, network_log, har, ...")
    path: str = Field(description="Path to the file; must be under an allowed root. It is copied and re-hashed.")
    step_id: str | None = Field(default=None, description="The step this belongs to, if it is step-specific.")
    summary: str | None = Field(default=None, max_length=1000)


class EvidenceEngine:
    def __init__(self, ctx: EngineContext, bugs: BugHunterEngine) -> None:
        self.ctx = ctx
        self.bugs = bugs
        self.store = ctx.artifacts

    # ------------------------------------------------------------------ retrieval
    def defect_evidence(
        self,
        defect_id: str,
        kinds: list[EvidenceKind] | None = None,
        run_id: str | None = None,
        include_text: bool = False,
        max_chars: int = 20000,
    ) -> dict[str, Any]:
        d = self.ctx.repo.get_defect(defect_id)
        wanted = set(kinds or [])
        artifacts = [
            a
            for a in self.ctx.repo.list_defect_artifacts(defect_id)
            if (not wanted or a.kind in wanted) and (run_id is None or a.run_id == run_id)
        ]
        items = [self._describe(a, include_text, max_chars) for a in artifacts]
        by_execution: dict[str, list[str]] = {}
        for a in artifacts:
            by_execution.setdefault(a.run_id, []).append(a.id)
        return result(
            ExecutionState.ANALYZED,
            f"{len(items)} artifact(s) for defect {defect_id} across {len(by_execution)} execution(s).",
            defect={"id": d.id, "title": d.title, "status": d.status.value, "report_path": d.report_path},
            occurrences=[o.model_dump() for o in d.occurrences],
            by_execution=by_execution,
            artifacts=items,
        )

    def _describe(self, a: Artifact, include_text: bool, max_chars: int) -> dict[str, Any]:
        check = self.store.verify(a)
        item = {
            **a.model_dump(mode="json", exclude={"relpath"}),
            "path": str(self.store.resolve(a)),
            "verification": check["status"],
        }
        if include_text and a.kind in _TEXT_KINDS and check["status"] == "ok":
            text = self.store.resolve(a).read_text(encoding="utf-8", errors="replace")
            item["text"] = mask_text(text[:max_chars])
            item["truncated"] = len(text) > max_chars
        return item

    def manifest(self, run_id: str, test_case_id: str | None = None, verify: bool = True) -> dict[str, Any]:
        self.ctx.repo.get_run(run_id)
        m = self.store.manifest(run_id, test_case_id, verify=verify)
        bad = [e["id"] for e in m["artifacts"] if e.get("verification", "ok") != "ok"]
        return result(
            ExecutionState.ANALYZED,
            f"{m['totals']['count']} artifact(s)" + (f"; {len(bad)} failed verification." if bad else "."),
            manifest=m,
            failed_verification=bad,
        )

    # ------------------------------------------------------------------ export
    def export_zip(self, defect_id: str, kinds: list[EvidenceKind] | None = None) -> dict[str, Any]:
        """A ZIP of a defect's evidence: the artifacts of every execution, a manifest, the report and completeness.

        Every file is re-verified first; a corrupt or missing artifact fails the export (no silent gaps)."""
        d = self.ctx.repo.get_defect(defect_id)
        wanted = set(kinds or [])
        arts = [a for a in self.ctx.repo.list_defect_artifacts(defect_id) if not wanted or a.kind in wanted]
        bad = {a.id: v["status"] for a in arts if (v := self.store.verify(a))["status"] != "ok"}
        if bad:
            raise EvidenceError(f"Export refused: artifacts failed verification: {bad}", code="artifact_corrupt")
        entries = []
        for a in arts:
            entries.append(
                {
                    **a.model_dump(mode="json", exclude={"relpath"}),
                    "archive_path": f"artifacts/{a.run_id}/{a.test_case_id}/{os.path.basename(a.relpath)}",
                    "verification": "ok",
                }
            )
        completeness = [
            case_completeness(self.ctx.settings, self.ctx.repo, self.store, o.run_id, o.test_case_id)
            for o in d.occurrences
            if o.test_case_id
        ]
        manifest = {
            "schema": "coded-qa-defect-evidence/1",
            "defect": {"id": d.id, "title": d.title, "status": d.status.value, "signature": d.signature},
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "occurrences": [o.model_dump() for o in d.occurrences],
            "artifacts": entries,
            "completeness": completeness,
        }
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        target = data_path(self.ctx.settings, "exports", f"{d.id}-{stamp}.zip")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:6]}")
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=True))
                z.writestr("defect.json", json.dumps(d.model_dump(mode="json"), indent=2))
                if d.report_path and os.path.isfile(d.report_path):
                    z.write(d.report_path, "defect.md")
                for a, e in zip(arts, entries, strict=True):
                    z.write(self.store.resolve(a), e["archive_path"])
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        digest, size = sha256_file(target)
        return result(
            ExecutionState.RECORDED,
            f"Exported {len(arts)} artifact(s) for defect {d.id} to {target.name}. The file stays on this machine.",
            export_path=str(target),
            sha256=digest,
            size_bytes=size,
            artifact_count=len(arts),
            complete=all(c["complete"] for c in completeness) if completeness else None,
        )

    # ------------------------------------------------------------------ ingestion
    def ingest(
        self, run_id: str, test_case_id: str, items: list[HostEvidenceItem], defect_id: str | None = None
    ) -> dict[str, Any]:
        """Verified ingestion of host-produced evidence: each file is copied into the store, hashed and indexed.

        Text, HAR and trace files are redacted on the way in. Provenance is always ``host``; the server never
        presents ingested files as something it captured itself."""
        run = self.ctx.repo.get_run(run_id)
        results = [r for r in self.ctx.repo.list_step_results(run_id) if r.test_case_id == test_case_id]
        if not results:
            raise SafetyError(f"Test case {test_case_id} is not part of run {run_id}.", code="unknown_test_case")
        step_ids = {r.step_id for r in results}
        occurrence = None
        if defect_id:
            defect = self.ctx.repo.get_defect(defect_id)
            occurrence = next(
                (o for o in defect.occurrences if o.run_id == run_id and o.test_case_id == test_case_id), None
            )
            if occurrence is None:
                raise SafetyError(
                    f"Defect {defect_id} has no occurrence for run {run_id} / test case {test_case_id}.",
                    code="defect_run_mismatch",
                )
        source = run.summary.get("engine") or "host"
        stored: list[Artifact] = []
        outcomes: list[dict[str, Any]] = []
        for item in items:
            try:
                if item.kind not in ARTIFACT_KINDS:
                    raise EvidenceError(f"{item.kind.value} is not a file artifact.", code="unsupported_kind")
                if item.kind in SERVER_ONLY_KINDS:
                    raise EvidenceError(f"{item.kind.value} is produced by the server only.", code="server_only_kind")
                if item.step_id and item.step_id not in step_ids:
                    raise SafetyError(f"Step {item.step_id} is not part of that test case.", code="unknown_step")
                art = self._ingest_one(run_id, test_case_id, item, source)
            except (EvidenceError, SafetyError) as exc:
                outcomes.append(
                    {
                        "path": item.path,
                        "kind": item.kind.value,
                        "stored": False,
                        "error": str(exc),
                        "error_code": exc.code,
                    }
                )
                continue
            stored.append(art)
            outcomes.append(
                {
                    "path": item.path,
                    "kind": item.kind.value,
                    "stored": True,
                    "artifact_id": art.id,
                    "sha256": art.sha256,
                    "size_bytes": art.size_bytes,
                    "redacted": art.redacted,
                }
            )
        if stored:
            self.store.write_manifest(run_id, test_case_id)
        if stored and defect_id and occurrence:
            self._attach(defect_id, occurrence, stored)
        refused = len(outcomes) - len(stored)
        return result(
            ExecutionState.RECORDED,
            f"{len(stored)} artifact(s) stored" + (f", {refused} refused" if refused else "") + ". Provenance: host.",
            items=outcomes,
            attached_to_defect=defect_id if stored and defect_id else None,
        )

    def _ingest_one(self, run_id: str, test_case_id: str, item: HostEvidenceItem, source_tool: str) -> Artifact:
        src = resolve_readable_path(item.path, self.ctx.settings)
        redactor, work = Redactor(), self.store.case_dir(run_id, test_case_id) / f".ingest-{uuid.uuid4().hex[:8]}"
        redacted, upload = False, src
        try:
            if item.kind in _TEXT_KINDS or item.kind in (EvidenceKind.HAR, EvidenceKind.PLAYWRIGHT_TRACE):
                work.mkdir(parents=True, exist_ok=True)
                upload = work / src.name
                if item.kind is EvidenceKind.HAR:
                    redactor.sanitize_har(src, upload)
                elif item.kind is EvidenceKind.PLAYWRIGHT_TRACE:
                    redactor.sanitize_trace_zip(src, upload)
                else:
                    redactor.sanitize_text_file(src, upload)
                redacted = True
            return self.store.add_file(
                upload,
                run_id=run_id,
                test_case_id=test_case_id,
                kind=item.kind,
                source=ArtifactSource.HOST,
                capture_engine=source_tool,
                step_id=item.step_id,
                redacted=redacted,
                summary=item.summary or f"{item.kind.value} supplied by the host",
                metadata={"original_name": src.name},
                move=redacted,
            )
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _attach(self, defect_id: str, occurrence: DefectOccurrence, arts: list[Artifact]) -> None:
        d = self.ctx.repo.get_defect(defect_id)
        d = d.model_copy(
            update={
                "evidence": merge_evidence(d.evidence, [self.store.evidence_for(a) for a in arts]),
                "occurrences": merge_occurrence(
                    d.occurrences, occurrence.model_copy(update={"artifact_ids": [a.id for a in arts]})
                ),
            }
        )
        self.ctx.repo.save_defect(d)
        self.bugs.write_defect_report(d)

    # ------------------------------------------------------------------ completeness / storage
    def completeness(
        self, run_id: str | None = None, test_case_id: str | None = None, defect_id: str | None = None
    ) -> dict[str, Any]:
        targets: list[tuple[str, str]] = []
        if defect_id:
            d = self.ctx.repo.get_defect(defect_id)
            targets = [(o.run_id, o.test_case_id) for o in d.occurrences if o.test_case_id]
            if not targets:
                return result(
                    ExecutionState.ANALYZED,
                    "This defect has no executed occurrence, so there is no evidence package to check.",
                    complete=None,
                    cases=[],
                )
        elif run_id:
            run = self.ctx.repo.get_run(run_id)
            ids = [test_case_id] if test_case_id else run.summary.get("test_cases", [])
            targets = [(run_id, i) for i in ids]
        else:
            raise SafetyError("Give defect_id or run_id.", code="invalid_arguments")
        cases = [case_completeness(self.ctx.settings, self.ctx.repo, self.store, r, t) for r, t in targets]
        incomplete = [c for c in cases if not c["complete"]]
        return result(
            ExecutionState.ANALYZED,
            f"{len(cases) - len(incomplete)} of {len(cases)} evidence package(s) complete."
            + (" Unsupported or disabled kinds are reported as such and do not count as incomplete." if cases else ""),
            complete=not incomplete,
            cases=cases,
        )

    def storage_report(self) -> dict[str, Any]:
        usage = self.store.usage()
        return result(
            ExecutionState.ANALYZED,
            f"{usage['artifacts']} artifact(s), {usage['indexed_bytes']} bytes indexed"
            + (f" of {usage['quota_bytes']} allowed." if usage["quota_bytes"] else " (no quota set)."),
            usage=usage,
            retention={
                "keep_passed": self.ctx.settings.evidence.keep_passed,
                "failed_retention_days": self.ctx.settings.evidence.failed_retention_days or None,
                "max_artifact_bytes": self.ctx.settings.evidence.max_artifact_bytes,
            },
        )

    def cleanup(self, dry_run: bool = True) -> dict[str, Any]:
        report = retention.cleanup(self.store, self.ctx.repo, dry_run=dry_run)
        verb = "would remove" if dry_run else "removed"
        return result(
            ExecutionState.ANALYZED if dry_run else ExecutionState.RECORDED,
            f"{verb} {len(report['removed'])} artifact(s), {report['freed_bytes']} bytes; "
            f"{len(report['protected_by_defects'])} protected by defects.",
            **report,
        )
