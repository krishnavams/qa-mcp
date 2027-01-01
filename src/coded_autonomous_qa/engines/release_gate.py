"""PR / Diff-Driven Release Readiness Gate.

Combines the Regression Brain (read-only git diff, import graph, risk score), Business Process Intelligence
(impacted processes, latest scenario verdicts, open business defects and classifications) into a single honest
Go / Conditional Go / No-Go / Insufficient Evidence card.

Truthfulness rules:
* A test whose latest result on this change (same head commit) is a failure produces ``no_go``.
* A rejected verdict, ``confirmed_defect`` or ``probable_defect`` on an impacted process produces ``no_go``.
* Zero evaluated coverage on impacted processes (or high/critical risk with no evaluated run) produces
  ``insufficient_evidence``, never ``go``.
* Unverified or blocked outcomes on impacted processes produce ``conditional_go`` at best.
* Writes only Markdown + JSON reports under ``<data_dir>/reports/``; never modifies the repository.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from coded_autonomous_qa.business.report import BusinessReporter
from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.engines.regression import RegressionEngine
from coded_autonomous_qa.knowledge.models import ExecutionState, utcnow
from coded_autonomous_qa.safety.guards import data_path
from coded_autonomous_qa.safety.masking import mask_text, mask_value


def _decide_verdict(
    risk_level: str,
    impacted_processes: list[dict[str, Any]],
    blocking_defects: list[dict[str, Any]],
    any_impacted_screens: bool,
    *,
    impact_available: bool = True,
    failing_tests: list[str] | None = None,
) -> tuple[str, list[str]]:
    reasons: list[str] = []
    if failing_tests:
        names = ", ".join(failing_tests[:5])
        reasons.append(f"{len(failing_tests)} test(s) failed on this change: {names}")
    if blocking_defects:
        reasons.append(f"{len(blocking_defects)} blocking defect(s) (confirmed/probable or open critical/business)")
    rejected_procs = [p for p in impacted_processes if p["verdicts"].get("rejected", 0) > 0]
    if rejected_procs:
        names = ", ".join(p["name"] for p in rejected_procs[:5])
        reasons.append(f"rejected business outcome(s) on impacted process(es): {names}")
    if reasons:
        return "no_go", reasons

    if impacted_processes:
        unevaluated = [p for p in impacted_processes if p["evaluated"] == 0]
        unverified = [
            p
            for p in impacted_processes
            if p["verdicts"].get("unverified", 0) > 0 or p["verdicts"].get("blocked", 0) > 0
        ]
        no_positive = [p for p in impacted_processes if p["evaluated"] > 0 and p.get("positive_accepted", 0) == 0]
        if len(unevaluated) == len(impacted_processes):
            return (
                "insufficient_evidence",
                ["none of the impacted business processes has an evaluated scenario in recent runs"],
            )
        if unevaluated:
            reasons.append(f"{len(unevaluated)} impacted process(es) have no evaluated scenario")
        if no_positive:
            names = ", ".join(p["name"] for p in no_positive[:5])
            reasons.append(f"{len(no_positive)} impacted process(es) have no accepted positive scenario: {names}")
        if unverified:
            reasons.append(f"{len(unverified)} impacted process(es) have unverified or blocked verdicts")
        if risk_level in ("high", "critical"):
            reasons.append(f"regression risk is {risk_level}")
        if reasons:
            return "conditional_go", reasons
        return "go", ["all impacted processes have accepted business outcomes and no blocking defects"]

    if risk_level in ("high", "critical") or any_impacted_screens or not impact_available:
        if not impact_available and not any_impacted_screens and risk_level not in ("high", "critical"):
            return (
                "insufficient_evidence",
                ["dependency map unavailable (run map_test_dependencies) and no impacted business process matched"],
            )
        return (
            "insufficient_evidence",
            [
                f"regression risk is {risk_level}"
                + (" with impacted screens" if any_impacted_screens else "")
                + ", and no linked business process verdict exists"
            ],
        )
    return "go", ["low regression risk with no impacted business process rejections or blocking defects"]


class ReleaseGateEngine:
    """Single-command PR / diff release readiness assessment."""

    def __init__(self, ctx: EngineContext, regression: RegressionEngine, reporter: BusinessReporter) -> None:
        self.ctx = ctx
        self.regression = regression
        self.reporter = reporter

    def _failing_tests(self, change_id: str) -> list[str]:
        """Tests whose latest pass/fail result on this change is a failure.

        "This change" is the same repository at the same head commit (for a working-tree diff: the same files).
        A later run that skipped a test, or did not include it, does not clear its failure."""

        def identity(cid: str) -> tuple:
            cs = self.ctx.repo.get_change_set(cid)
            if cs.commits:
                return cs.repo_path, cs.commits[0]["sha"]
            return cs.repo_path, cs.head, json.dumps(cs.files, sort_keys=True)

        current = identity(change_id)
        failing: dict[str, None] = {}
        for run in reversed(self.ctx.repo.list_runs(None, limit=500)):  # oldest first
            if run.kind != "existing_tests" or not run.change_id or identity(run.change_id) != current:
                continue
            for o in run.summary.get("outcomes", []):
                if o["status"] in ("failed", "error"):
                    failing[o["test_id"]] = None
                elif o["status"] == "passed":
                    failing.pop(o["test_id"], None)
        return list(failing)

    def assess(
        self,
        repo_path: str,
        *,
        base: str = "HEAD~1",
        head: str | None = "HEAD",
        app_id: str | None = None,
        run_limit: int = 50,
    ) -> dict[str, Any]:
        diff = self.regression.analyze_git_changes(repo_path, base=base, head=head)
        if diff["execution_state"] != ExecutionState.ANALYZED.value:
            return diff
        change_id = diff["change_id"]
        risk = self.regression.calculate_regression_risk(change_id)
        impact = self.regression.identify_impacted_components(change_id)
        impact_available = impact["execution_state"] == ExecutionState.ANALYZED.value
        impacted_screen_ids = set((impact.get("screens") or {}).keys())
        changed_paths = [f["path"] for f in diff.get("files") or []]
        changed_tokens = {Path(p).stem.lower() for p in changed_paths} | {
            part.lower() for p in changed_paths for part in Path(p).parts[:-1] if part
        }

        apps = [self.ctx.repo.get_application(app_id)] if app_id else self.ctx.repo.list_applications()
        impacted_processes: list[dict[str, Any]] = []
        blocking_defects: list[dict[str, Any]] = []
        recommended_scenarios: list[dict[str, Any]] = []

        for app in apps:
            report = self.reporter.application_report(app.id, run_limit=run_limit)
            proc_by_id = {p.id: p for p in self.ctx.repo.list_processes(app.id)}
            for p_entry in report["processes"]:
                proc = proc_by_id.get(p_entry["id"])
                if proc is None:
                    continue
                screen_hit = any(s.screen_id in impacted_screen_ids for s in proc.steps if s.screen_id)
                mod_hit = any(m.lower() in changed_tokens for m in proc.modules)
                if not (screen_hit or mod_hit):
                    continue
                verdicts: dict[str, int] = {}
                evaluated = 0
                planned = 0
                for k in p_entry["scenario_kinds"].values():
                    planned += k["planned"]
                    evaluated += k["evaluated"]
                    for v, n in k["verdicts"].items():
                        verdicts[v] = verdicts.get(v, 0) + n
                pos_entry = p_entry["scenario_kinds"].get("positive", {})
                pos_accepted = (pos_entry.get("verdicts") or {}).get("accepted", 0)
                why = "linked screen impacted" if screen_hit else "module name matches changed path"
                impacted_processes.append(
                    {
                        "app_id": app.id,
                        "app_name": app.name,
                        "id": proc.id,
                        "name": proc.name,
                        "version": proc.version,
                        "status": proc.status.value,
                        "impact_basis": why,
                        "planned": planned,
                        "evaluated": evaluated,
                        "positive_accepted": pos_accepted,
                        "verdicts": verdicts,
                    }
                )
                missing_kinds = [
                    kind
                    for kind, k in p_entry["scenario_kinds"].items()
                    if (k["planned"] == 0 or k["evaluated"] == 0)
                    and kind in ("positive", "maker_checker", "role_based", "authorization", "duplicate_submission")
                ]
                recommended_scenarios.append(
                    {"process_id": proc.id, "process_name": proc.name, "kinds": missing_kinds or ["positive"]}
                )
            impacted_pids = {p["id"] for p in impacted_processes if p["app_id"] == app.id}
            report_defects = {d["id"]: d for d in report["defects"]}
            for raw_d in self.ctx.repo.list_defects(app.id):
                entry = report_defects.get(raw_d.id) or self.reporter._defect_entry(raw_d)
                pid = entry.get("process_id")
                if pid is not None and pid not in impacted_pids:
                    continue
                if entry.get("status") not in ("suspected", "reproduced"):
                    continue
                cls = entry.get("classification")
                if (
                    cls in ("confirmed_defect", "probable_defect")
                    or entry.get("category") == "business"
                    or (cls is None and entry.get("severity") in ("critical", "high"))
                ):
                    blocking_defects.append(entry)

        failing_tests = self._failing_tests(change_id)
        verdict, reasons = _decide_verdict(
            risk["level"],
            impacted_processes,
            blocking_defects,
            bool(impacted_screen_ids),
            impact_available=impact_available,
            failing_tests=failing_tests,
        )
        card: dict[str, Any] = mask_value(
            {
                "generated_at": utcnow(),
                "repo_path": str(repo_path),
                "base": base,
                "head": head or "WORKTREE",
                "change_id": change_id,
                "verdict": verdict,
                "reasons": reasons,
                "changed_files": len(changed_paths),
                "regression_risk": {"overall": risk["overall"], "level": risk["level"]},
                "impact_available": impact_available,
                "impacted_screens": list((impact.get("screens") or {}).values()),
                "recommended_test_files": sorted((impact.get("tests") or {}).keys())[:30],
                "impacted_processes": impacted_processes,
                "recommended_scenarios": recommended_scenarios,
                "blocking_defects": blocking_defects,
                "failing_tests": failing_tests,
            }
        )
        md = render_release_card_markdown(card)
        md_path = data_path(self.ctx.settings, "reports", f"release-gate-{change_id}.md")
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(md, encoding="utf-8")
        json_path = md_path.with_suffix(".json")
        json_path.write_text(json.dumps(card, indent=2, default=str), encoding="utf-8")
        return result(
            ExecutionState.ANALYZED,
            f"Release readiness: {verdict.upper()} — {'; '.join(reasons)}.",
            **card,
            report_path=str(md_path),
            json_path=str(json_path),
            markdown=md,
        )


def render_release_card_markdown(card: dict[str, Any]) -> str:
    label = card["verdict"].upper().replace("_", " ")
    risk = card["regression_risk"]
    lines = [
        f"# Release Readiness Gate — {label}",
        "",
        f"- Generated: {card['generated_at']}",
        f"- Change: `{mask_text(card['base'])}` → `{mask_text(card['head'])}` (`{card['change_id']}`)",
        f"- Files changed: {card['changed_files']}",
        f"- Regression risk: **{risk['level']}** ({risk['overall']}/100)",
        "",
        "## Decision basis",
        "",
        *[f"- {r}" for r in card["reasons"]],
    ]
    if card["impacted_processes"]:
        lines += [
            "",
            "## Impacted business processes",
            "",
            "| Process | Status | Basis | Planned | Evaluated | Latest verdicts |",
            "|---------|--------|-------|---------|-----------|-----------------|",
        ]
        for p in card["impacted_processes"]:
            vt = ", ".join(f"{k} {v}" for k, v in p["verdicts"].items()) or "-"
            lines.append(
                f"| {p['name']} (v{p['version']}) | {p['status']} | {p['impact_basis']} | "
                f"{p['planned']} | {p['evaluated']} | {vt} |"
            )
    if card["blocking_defects"]:
        lines += [
            "",
            "## Blocking defects",
            "",
            "| Defect | Title | Severity | Classification | Status |",
            "|--------|-------|----------|----------------|--------|",
        ]
        for d in card["blocking_defects"]:
            lines.append(
                f"| {d['id']} | {mask_text(d['title'])[:120]} | {d['severity']} | "
                f"{d.get('classification') or 'not analysed'} | {d['status']} |"
            )
    if card["recommended_test_files"] or card["recommended_scenarios"]:
        lines += ["", "## Recommended checks before release", ""]
        for t in card["recommended_test_files"]:
            lines.append(f"- Test file: `{t}`")
        for rec in card["recommended_scenarios"]:
            lines.append(f"- Business scenarios for **{rec['process_name']}**: {', '.join(rec['kinds'])}")
    lines += [
        "",
        "> This gate restates stored evidence only. Nothing was executed, modified, or approved.",
    ]
    return "\n".join(lines) + "\n"
