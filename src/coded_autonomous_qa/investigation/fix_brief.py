"""Fix-brief export for the red -> fix -> green verification loop with any coding agent.

Packages everything an external coding agent needs to fix an investigated defect—without leaking secret values,
without modifying the repository, and with explicit instructions for how ``qa-mcp`` independently verifies the fix.
"""

from __future__ import annotations

import json
from typing import Any

from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.investigation.models import Investigation, RecordKind
from coded_autonomous_qa.knowledge.models import ExecutionState, utcnow
from coded_autonomous_qa.safety.guards import data_path
from coded_autonomous_qa.safety.masking import mask_text, mask_value


class FixBriefBuilder:
    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx

    def _latest(self, inv_id: str, kind: RecordKind) -> dict[str, Any] | None:
        records = self.ctx.repo.list_investigation_records(inv_id, kind)
        return records[-1].payload if records else None

    def export(self, inv: Investigation) -> dict[str, Any]:
        defect = self.ctx.repo.get_defect(inv.defect_id)
        analysis = self._latest(inv.id, RecordKind.ANALYSIS) or {}
        rc = self._latest(inv.id, RecordKind.HYPOTHESES) or {}
        repro = self._latest(inv.id, RecordKind.REPRODUCTION)
        test_prop = self._latest(inv.id, RecordKind.TEST_PROPOSAL)
        verif = self._latest(inv.id, RecordKind.VERIFICATION)

        facts = [
            f["statement"]
            for f in (analysis.get("findings") or [])
            if f.get("kind") == "observed_fact" and f.get("trust") != "host_supplied"
        ][:12]
        unknowns = [m.get("impact") or m.get("kind") for m in (analysis.get("missing_evidence") or [])][:10]
        business = analysis.get("business")
        warnings: list[str] = []
        if not analysis:
            warnings.append(
                "Evidence analysis has not been run yet "
                f"(run analyze_failure_evidence(investigation_id='{inv.id}') first)."
            )
        if not rc:
            warnings.append(
                "Root-cause hypotheses have not been generated yet (classification below is an unverified default)."
            )
        prop_info = inv.summary.get("test_proposal") or {}
        approval_id = prop_info.get("approval_id")
        if approval_id:
            verify_step = (
                f"3. After deploying/restarting the fixed test app, approve the regression test "
                f"(`coded-qa approve {approval_id}`) if still pending, then call "
                f"verify_regression_test(investigation_id='{inv.id}', approval_id='{approval_id}', ...) "
                "to prove red -> fix -> green via an isolated server-established replay."
            )
        else:
            verify_step = (
                "3. Generate and approve a regression test "
                f"(generate_regression_test(investigation_id='{inv.id}') -> coded-qa approve <approval_id>), "
                "then after deploying/restarting the fixed test app call "
                f"verify_regression_test(investigation_id='{inv.id}', approval_id='<approval_id>', ...) "
                "to prove red -> fix -> green via an isolated server-established replay."
            )

        brief: dict[str, Any] = mask_value(
            {
                "generated_at": utcnow(),
                "investigation_id": inv.id,
                "warnings": warnings,
                "defect": {
                    "id": defect.id,
                    "title": defect.title,
                    "category": defect.category,
                    "severity": defect.severity,
                    "status": defect.status.value,
                    "expected": defect.expected,
                    "actual": defect.actual,
                },
                "classification": rc.get("classification", "unverified_hypothesis"),
                "root_cause_established": bool(rc.get("root_cause_established")),
                "competing_classifications": rc.get("competing_classifications", []),
                "failing_step": {
                    "step_id": analysis.get("failing_step_id"),
                    "error": mask_text(analysis.get("failing_error") or "")[:500] or None,
                },
                "business_context": business,
                "server_observed_facts": facts,
                "unknowns_and_missing_evidence": unknowns,
                "reproduction": (
                    {
                        "run_id": repro.get("run_id"),
                        "outcome": repro.get("outcome"),
                        "reason": repro.get("reason"),
                    }
                    if repro
                    else None
                ),
                "regression_test_proposal": (
                    {
                        "test_name": test_prop.get("test_name"),
                        "code": test_prop.get("code"),
                        "limitations": test_prop.get("limitations", []),
                        "approval_id": approval_id,
                    }
                    if test_prop
                    else None
                ),
                "latest_verification": (
                    {"verdict": verif.get("verdict"), "reason": verif.get("reason")} if verif else None
                ),
                "verification_loop": [
                    "1. Fix the root cause in the application repository (do not weaken checks or tests).",
                    "2. Ensure the defect was reproduced first (red): "
                    f"plan_bug_reproduction(investigation_id='{inv.id}') -> approve if needed -> run_bug_reproduction.",
                    verify_step,
                    "4. Only treat the fix as verified when verify_regression_test returns "
                    "'not_reproducible_after_change'.",
                ],
            }
        )
        md = _render_markdown(brief)
        md_path = data_path(self.ctx.settings, "reports", f"fix-brief-{inv.id}.md")
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(md, encoding="utf-8")
        json_path = md_path.with_suffix(".json")
        json_path.write_text(json.dumps(brief, indent=2, default=str), encoding="utf-8")
        return result(
            ExecutionState.ANALYZED,
            f"Fix brief exported for {defect.id} ({brief['classification']}).",
            brief=brief,
            report_path=str(md_path),
            json_path=str(json_path),
            markdown=md,
        )


def _render_markdown(b: dict[str, Any]) -> str:
    d = b["defect"]
    lines = [
        f"# Fix Brief — {d['id']}: {mask_text(d['title'])}",
        "",
        f"- Investigation: `{b['investigation_id']}`",
        f"- Classification: **{b['classification']}** "
        f"(root cause established: {'yes' if b['root_cause_established'] else 'no'})",
        f"- Severity: **{d['severity']}** | Category: `{d['category']}` | Status: `{d['status']}`",
    ]
    if b["competing_classifications"]:
        lines.append(f"- Competing classifications: {', '.join(b['competing_classifications'])}")
    if b.get("warnings"):
        lines += ["", "## Warnings", ""] + [f"- {w}" for w in b["warnings"]]
    lines += [
        "",
        "## Expected vs Actual",
        "",
        f"- **Expected:** {mask_text(d.get('expected') or 'not recorded')}",
        f"- **Actual:** {mask_text(d.get('actual') or 'not recorded')}",
    ]
    if fs := b["failing_step"].get("error"):
        lines += ["", f"- **Failing step error:** `{fs}`"]
    if b["business_context"]:
        bc = b["business_context"]
        lines += [
            "",
            "## Business context",
            "",
            f"- Process: {bc.get('process_name') or bc.get('process_id')} | Actor: {bc.get('actor') or 'unknown'}",
            f"- Business verdict: **{bc.get('verdict')}** (steps: {bc.get('execution_outcome')})",
        ]
    lines += ["", "## Server-observed facts", ""]
    lines += [f"- {f}" for f in b["server_observed_facts"]] or ["- None recorded."]
    if b["unknowns_and_missing_evidence"]:
        lines += ["", "## Unknowns and missing evidence", ""]
        lines += [f"- {u}" for u in b["unknowns_and_missing_evidence"]]
    if prop := b["regression_test_proposal"]:
        lines += ["", "## Proposed regression test (do not commit blindly — review first)", ""]
        if prop.get("approval_id"):
            lines.append(
                f"- Approval ID: `{prop['approval_id']}` (approve via `coded-qa approve {prop['approval_id']}`)"
            )
        if prop.get("code"):
            lines += ["```python", prop["code"].rstrip(), "```"]
        if prop.get("limitations"):
            lines += ["", "Limitations:"] + [f"- {lim}" for lim in prop["limitations"]]
    lines += ["", "## Red -> Fix -> Green verification loop", ""]
    lines += b["verification_loop"]
    return "\n".join(lines) + "\n"
