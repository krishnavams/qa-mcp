"""Building a defect's evidence package: which artifacts belong to it, the documents the server can derive from
its own records, and the "Evidence package" section of a defect report."""

from __future__ import annotations

import json
from typing import Any

from coded_autonomous_qa import __version__
from coded_autonomous_qa.evidence.store import ArtifactStore
from coded_autonomous_qa.knowledge.models import (
    Artifact,
    ArtifactSource,
    Defect,
    DefectOccurrence,
    Evidence,
    EvidenceKind,
    StepResult,
    StepStatus,
    TestCase,
)
from coded_autonomous_qa.knowledge.repository import KnowledgeRepository
from coded_autonomous_qa.logging_setup import get_logger
from coded_autonomous_qa.safety.masking import mask_text, mask_value

log = get_logger("evidence")


def case_artifacts(repo: KnowledgeRepository, run_id: str, test_case_id: str) -> list[Artifact]:
    return repo.list_artifacts(run_id=run_id, test_case_id=test_case_id)


def ensure_case_documents(
    store: ArtifactStore,
    repo: KnowledgeRepository,
    *,
    run_id: str,
    tc: TestCase,
    results: list[StepResult],
    engine: str,
    environment: str,
) -> list[Artifact]:
    """Reproduction steps and environment metadata, derived from what the *server* recorded.

    Direct engines already stored both while the test ran. For host-mediated runs the server writes them from the
    plan and the host's step reports; they say so (``capture_engine='server'``) and contain no browser details the
    server cannot know."""
    have = {a.kind for a in case_artifacts(repo, run_id, tc.id)}
    made: list[Artifact] = []
    by_step = {r.step_id: r for r in results if r.test_case_id == tc.id}
    if EvidenceKind.REPRODUCTION_STEPS not in have:
        lines = [f"# Reproduce: {tc.title}", "", f"- Environment: {environment}", f"- Engine: {engine}", ""]
        lines += [f"- Start URL: {tc.start_url}", "", "## Steps", ""] if tc.start_url else ["## Steps", ""]
        for i, step in enumerate(tc.steps, 1):
            text = f"{step.action.value} {step.target or ''}" + (f" = '{step.value}'" if step.value else "")
            if step.expected:
                text += f" (expect: {step.expected})"
            r = by_step.get(step.id)
            lines.append(f"{i}. {mask_text(text).strip()} — {r.status.value if r else 'not reported'}")
            if r and r.status in (StepStatus.FAILED, StepStatus.BLOCKED) and r.error:
                lines.append(f"   - reported: {mask_text(r.error)[:500]}")
        made.append(
            store.add_bytes(
                ("\n".join(lines) + "\n").encode(),
                suffix=".md",
                run_id=run_id,
                test_case_id=tc.id,
                kind=EvidenceKind.REPRODUCTION_STEPS,
                source=ArtifactSource.SERVER,
                capture_engine="server",
                redacted=True,
                summary="reproduction steps derived from the test plan and the recorded step results",
            )
        )
    if EvidenceKind.ENVIRONMENT_METADATA not in have:
        meta = mask_value(
            {
                "run_id": run_id,
                "test_case_id": tc.id,
                "test_case_title": tc.title,
                "environment": environment,
                "engine": engine,
                "start_url": tc.start_url,
                "server_version": __version__,
                "note": "Derived by the server; browser details are known only to the host that executed the steps.",
            }
        )
        made.append(
            store.add_bytes(
                json.dumps(meta, indent=2).encode(),
                suffix=".json",
                run_id=run_id,
                test_case_id=tc.id,
                kind=EvidenceKind.ENVIRONMENT_METADATA,
                source=ArtifactSource.SERVER,
                capture_engine="server",
                redacted=True,
                summary="environment metadata known to the server",
            )
        )
    if made:
        store.write_manifest(run_id, tc.id)
    return made


def merge_evidence(old: list[Evidence], new: list[Evidence]) -> list[Evidence]:
    """Accumulate evidence across executions. Stored artifacts are never dropped (and not duplicated);
    other evidence keeps the 30 most recent entries as before."""
    plain = [e for e in [*old, *new] if e.artifact_id is None][-30:]
    seen: set[str] = set()
    stored: list[Evidence] = []
    for e in [*old, *new]:
        if e.artifact_id and e.artifact_id not in seen:
            seen.add(e.artifact_id)
            stored.append(e)
    return [*plain, *stored]


def merge_occurrence(existing: list[DefectOccurrence], new: DefectOccurrence) -> list[DefectOccurrence]:
    """Add an occurrence, or extend the one for the same run/test case/step."""
    out = []
    merged = False
    for o in existing:
        if (o.run_id, o.test_case_id, o.step_id) == (new.run_id, new.test_case_id, new.step_id):
            ids = list(dict.fromkeys([*o.artifact_ids, *new.artifact_ids]))
            out.append(o.model_copy(update={"artifact_ids": ids}))
            merged = True
        else:
            out.append(o)
    return out if merged else [*out, new]


def _short(sha: str) -> str:
    return sha[:12]


def render_evidence_section(defect: Defect, repo: KnowledgeRepository, store: ArtifactStore) -> list[str]:
    """Markdown lines: artifact references per execution, plus the reproduction information captured with them."""
    if not defect.occurrences:
        return []
    lines = ["", "## Evidence package", ""]
    lines.append(
        "Artifacts are stored under the server's evidence directory; hashes are SHA-256. "
        "Use `get_defect_evidence` / `export_defect_evidence_zip` to retrieve them."
    )
    for n, occ in enumerate(defect.occurrences, 1):
        lines += ["", f"### Execution {n}: run `{occ.run_id}`", ""]
        lines.append(f"- Test case: `{occ.test_case_id or '-'}`  failed step: `{occ.step_id or '-'}`")
        lines.append(f"- Recorded: {occ.recorded_at}")
        arts = []
        for aid in occ.artifact_ids:
            try:
                arts.append(repo.get_artifact(aid))
            except KeyError:
                lines.append(f"- artifact `{aid}` is no longer in the index")
        if arts:
            lines += ["", "| Kind | Artifact | SHA-256 | Size | Captured by | Redacted |", "|---|---|---|---|---|---|"]
            for a in arts:
                lines.append(
                    f"| {a.kind.value} | `{a.id}` | `{_short(a.sha256)}…` | {a.size_bytes} | "
                    f"{a.capture_engine} ({a.source.value}) | {'yes' if a.redacted else 'no'} |"
                )
        lines += _reproduction_info(arts, store)
        issues = repo.list_capture_issues(occ.run_id, occ.test_case_id)
        if issues:
            lines += ["", "Capture issues (evidence that could not be captured):", ""]
            lines += [f"- [{i.stage}] {i.kind.value + ': ' if i.kind else ''}{i.message}" for i in issues]
    return lines


def _reproduction_info(arts: list[Artifact], store: ArtifactStore) -> list[str]:
    env = next((a for a in arts if a.kind is EvidenceKind.ENVIRONMENT_METADATA), None)
    if env is None:
        return []
    try:
        meta: dict[str, Any] = json.loads(store.resolve(env).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    adapter = meta.get("adapter") or {}
    bits = [
        f"engine {meta.get('engine')}",
        f"browser {adapter.get('browser')} {adapter.get('browser_version') or ''}".strip()
        if adapter.get("browser")
        else None,
        f"environment {meta.get('environment')}",
        f"started {meta.get('started_at')}" if meta.get("started_at") else None,
    ]
    out = ["", "Reproduction information: " + "; ".join(b for b in bits if b)]
    if meta.get("correlation_ids"):
        out.append("Correlation ids: " + ", ".join(f"`{c}`" for c in meta["correlation_ids"]))
    return out
