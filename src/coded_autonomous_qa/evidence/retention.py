"""Retention: what may be cleaned up, and a report of what was (or would be).

Rules, in order of precedence:

1. An artifact referenced by any defect is **never** removed (``protected`` in the report). The repository
   enforces this again at delete time, so a bug here cannot lose defect evidence.
2. Failed test cases keep everything unless ``failed_retention_days`` is set, and then only artifacts older
   than that go.
3. Passing test cases keep step screenshots and the manifest; their video/trace/HAR go unless ``keep_passed='all'``
   (normally they are discarded before being stored, this catches leftovers and changed settings).

Files on disk that the index does not know (for example screenshots from before the artifact store existed) are
reported but never deleted.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from coded_autonomous_qa.evidence.formats import HEAVY_KINDS
from coded_autonomous_qa.evidence.store import MANIFEST_NAME, ArtifactStore
from coded_autonomous_qa.knowledge import ArtifactInUse
from coded_autonomous_qa.knowledge.models import Artifact
from coded_autonomous_qa.knowledge.repository import KnowledgeRepository


def _case_outcome(repo: KnowledgeRepository, run_id: str, test_case_id: str) -> str | None:
    try:
        return repo.get_run(run_id).summary.get("evidence", {}).get(test_case_id, {}).get("outcome")
    except KeyError:
        return None


def plan_cleanup(
    store: ArtifactStore, repo: KnowledgeRepository, *, now: datetime | None = None
) -> tuple[list[tuple[Artifact, str]], list[Artifact]]:
    """(artifacts to remove with the reason, artifacts that would be removed but a defect protects)."""
    cfg = store.settings.evidence
    now = now or datetime.now(UTC)
    protected_ids = repo.referenced_artifact_ids()
    doomed: list[tuple[Artifact, str]] = []
    protected: list[Artifact] = []
    for art in repo.list_artifacts():
        outcome = _case_outcome(repo, art.run_id, art.test_case_id)
        reason = None
        if outcome == "passed" and cfg.keep_passed != "all" and art.kind in HEAVY_KINDS:
            reason = "heavy artifact of a passing test case"
        elif outcome == "failed" and cfg.failed_retention_days:
            created = datetime.fromisoformat(art.created_at)
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            if now - created > timedelta(days=cfg.failed_retention_days):
                reason = f"older than {cfg.failed_retention_days} day(s)"
        if reason is None:
            continue
        if art.id in protected_ids:
            protected.append(art)
        else:
            doomed.append((art, reason))
    return doomed, protected


def cleanup(
    store: ArtifactStore, repo: KnowledgeRepository, *, dry_run: bool = True, now: datetime | None = None
) -> dict[str, Any]:
    """Apply the retention policy. ``dry_run`` (the default) only reports."""
    before = store.usage()
    doomed, protected = plan_cleanup(store, repo, now=now)
    removed, skipped, freed = [], [], 0
    touched: set[tuple[str, str]] = set()
    for art, reason in doomed:
        entry = {"id": art.id, "kind": art.kind.value, "bytes": art.size_bytes, "reason": reason}
        if dry_run:
            removed.append(entry)
            continue
        try:
            freed += store.delete(art)
        except ArtifactInUse:  # a defect linked it after the plan was made
            skipped.append({**entry, "reason": "referenced by a defect"})
            continue
        removed.append(entry)
        touched.add((art.run_id, art.test_case_id))
    for run_id, case_id in touched:
        store.write_manifest(run_id, case_id)
    after = before if dry_run else store.usage()
    indexed = {store.resolve(a) for a in repo.list_artifacts()}
    orphans = [
        str(p.relative_to(store.root))
        for p in sorted(store.root.rglob("*"))
        if p.is_file() and p.name != MANIFEST_NAME and p.resolve() not in indexed
    ]
    return {
        "dry_run": dry_run,
        "removed": removed,
        "protected_by_defects": [
            {"id": a.id, "kind": a.kind.value, "bytes": a.size_bytes, "defects": repo.defects_for_artifact(a.id)}
            for a in protected
        ],
        "skipped": skipped,
        "freed_bytes": sum(e["bytes"] for e in removed) if dry_run else freed,
        "usage_before": before,
        "usage_after": after,
        "unindexed_files": orphans[:200],
        "unindexed_file_count": len(orphans),
    }
