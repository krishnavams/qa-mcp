"""Evidence completeness: for a test case, which kinds were captured, which could not be and *why*.

A kind that an engine cannot capture is reported as ``unsupported_by_engine`` — never as captured and never as a
failure of the capture. Only ``missing``, ``corrupt`` and ``missing_host_evidence`` make a package incomplete.
"""

from __future__ import annotations

from typing import Any

from coded_autonomous_qa.config import Settings
from coded_autonomous_qa.evidence.formats import HEAVY_KINDS
from coded_autonomous_qa.evidence.store import ArtifactStore
from coded_autonomous_qa.knowledge.models import EvidenceKind, StepStatus
from coded_autonomous_qa.knowledge.repository import KnowledgeRepository

REPORTED_KINDS = [
    EvidenceKind.SCREENSHOT,
    EvidenceKind.VIDEO,
    EvidenceKind.PLAYWRIGHT_TRACE,
    EvidenceKind.HAR,
    EvidenceKind.CONSOLE_LOG,
    EvidenceKind.NETWORK_LOG,
    EvidenceKind.DOM_SNAPSHOT,
    EvidenceKind.ENVIRONMENT_METADATA,
    EvidenceKind.REPRODUCTION_STEPS,
    EvidenceKind.BACKEND_LOG,
]
#: Statuses that make an evidence package incomplete.
INCOMPLETE = frozenset({"missing", "corrupt", "missing_host_evidence"})


def case_completeness(
    settings: Settings, repo: KnowledgeRepository, store: ArtifactStore, run_id: str, test_case_id: str
) -> dict[str, Any]:
    run = repo.get_run(run_id)
    results = [r for r in repo.list_step_results(run_id) if r.test_case_id == test_case_id]
    failed = any(r.status in (StepStatus.FAILED, StepStatus.BLOCKED) for r in results)
    direct = run.summary.get("engine_mode") == "direct"
    case_summary = run.summary.get("evidence", {}).get(test_case_id, {})
    plan = case_summary.get("capture_plan") or {}
    discarded = set(case_summary.get("discarded", {}))
    artifacts = repo.list_artifacts(run_id=run_id, test_case_id=test_case_id)
    issues = repo.list_capture_issues(run_id, test_case_id)
    kinds: dict[str, dict[str, Any]] = {}
    for kind in REPORTED_KINDS:
        have = [a for a in artifacts if a.kind is kind]
        if have:
            corrupt = [a.id for a in have if store.verify(a)["status"] != "ok"]
            kinds[kind.value] = {"status": "corrupt" if corrupt else "captured", "count": len(have)}
            if corrupt:
                kinds[kind.value]["corrupt_artifacts"] = corrupt
            continue
        reasons = "; ".join(i.message for i in issues if i.kind is kind)
        status, why = _absent(kind, failed, direct, plan, discarded, settings, issues, bool(results))
        reason = reasons if status == "missing" and reasons else why or reasons
        kinds[kind.value] = {"status": status, "count": 0, **({"reason": reason} if reason else {})}
    incomplete = sorted(k for k, v in kinds.items() if v["status"] in INCOMPLETE)
    return {
        "run_id": run_id,
        "test_case_id": test_case_id,
        "outcome": "failed" if failed else "passed",
        "engine": run.summary.get("engine"),
        "engine_mode": run.summary.get("engine_mode", "host_mediated"),
        "complete": not incomplete,
        "incomplete_kinds": incomplete,
        "kinds": kinds,
        "artifact_count": len(artifacts),
        "total_bytes": sum(a.size_bytes for a in artifacts),
        "capture_issues": [i.model_dump(mode="json") for i in issues],
    }


def _absent(
    kind: EvidenceKind,
    failed: bool,
    direct: bool,
    plan: dict[str, Any],
    discarded: set[str],
    settings: Settings,
    issues: list[Any],
    has_steps: bool,
) -> tuple[str, str]:
    if kind is EvidenceKind.REPRODUCTION_STEPS:
        return ("missing", "") if failed else ("not_applicable", "only produced for failed test cases")
    if kind is EvidenceKind.ENVIRONMENT_METADATA:
        return ("missing", "") if failed or direct else ("not_applicable", "")
    if kind is EvidenceKind.BACKEND_LOG:
        if not failed:
            return "not_applicable", "only collected for failed test cases"
        if settings.evidence.backend_log_file is None:
            return "not_configured", "no backend log provider configured (CODED_QA_EVIDENCE_BACKEND_LOG_FILE)"
        if any(i.stage == "backend_logs" and "no matching" in i.message for i in issues):
            return "not_found", "the provider found no matching log lines"
        return "missing", ""
    if not direct:
        if kind is EvidenceKind.SCREENSHOT:
            return (
                ("missing_host_evidence", "the host did not supply one (ingest_evidence)")
                if has_steps
                else (
                    "not_applicable",
                    "",
                )
            )
        return "not_supplied", "host-mediated engines supply this themselves (ingest_evidence)"
    if not plan:
        return "not_applicable", "the run predates evidence capture"
    if kind is EvidenceKind.SCREENSHOT:
        return "missing", ""
    if kind.value not in plan.get("engine_capabilities", []):
        return "unsupported_by_engine", "the engine cannot capture this kind"
    if kind.value in discarded and kind in HEAVY_KINDS:
        return "discarded_by_retention", "passing test case; keep_passed='screenshots'"
    if kind.value not in plan.get("requested", []):
        return "disabled_by_config", "turned off in CODED_QA_EVIDENCE_*"
    policy = plan.get("disabled_by_policy", {})
    if kind is EvidenceKind.VIDEO and "video" in policy:
        return "disabled_by_policy", policy["video"]
    return "missing", ""
