"""Business QA reports: a process view, a run's business acceptance and an application-wide business report.

Everything here reads stored records; nothing is executed, evaluated or changed. A report restates what the
server already decided (process status, business outcome verdicts, investigation classifications) and keeps the
same honesty rules: a planned scenario is not a tested one, an executed scenario is not an accepted one, and only
the stored verdicts are shown, never a verdict derived here. The static HTML rendering has no script and no external
resource; every value is escaped."""

from __future__ import annotations

import html
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from coded_autonomous_qa.business.models import (
    AcceptanceVerdict,
    BusinessOutcome,
    BusinessProcess,
    ScenarioKind,
    ScenarioPlanning,
)
from coded_autonomous_qa.business.outcomes import combine
from coded_autonomous_qa.business.process import BusinessProcessEngine
from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.investigation.models import RecordKind
from coded_autonomous_qa.knowledge.models import Defect, ExecutionState, RuleStatus, utcnow
from coded_autonomous_qa.knowledge.repository import KnowledgeRepository
from coded_autonomous_qa.safety.guards import data_path
from coded_autonomous_qa.safety.masking import mask_text, mask_value

A = AcceptanceVerdict
HISTORY_KEEP = 100  # export snapshots kept per application
ACCEPTANCE_LEGEND = (
    "accepted = every required outcome check independently verified; unverified = not decided (no check, source not "
    "configured, evidence missing, or only reported by the host); blocked = the step under test was not reached."
)


def cell(value: Any, limit: int = 200) -> str:
    """A Markdown table cell: masked, single line, no pipe."""
    text = mask_text("" if value is None else str(value))
    return " ".join(text.replace("|", "/").split())[:limit]


def acceptance_lines(
    repo: KnowledgeRepository, run_id: str, outcome: str | None, acceptance: dict[str, Any]
) -> list[str]:
    """The "Execution outcome" and "Business acceptance" sections of a run report (shared by the execution report
    and the acceptance resource)."""
    counts = ", ".join(f"{k} {v}" for k, v in acceptance["counts"].items() if v) or "none"
    lines = [
        "",
        "## Execution outcome",
        "",
        f"- Steps: **{outcome or 'not available'}** — what the steps did; this is not a business acceptance.",
        "",
        "## Business acceptance",
        "",
        f"- Verdict: **{acceptance['verdict']}** ({counts})",
        f"- {ACCEPTANCE_LEGEND}",
    ]
    for o in repo.list_business_outcomes(run_id):
        tc = repo.get_test_case(o.test_case_id)
        lines += ["", f"### {tc.title}: **{o.verdict.value}** (steps: {o.execution_outcome})", "", mask_text(o.reason)]
        if o.checks:
            lines += [
                "",
                "| Check | Source | Expected | Observed | Verdict | Verification | Reason |",
                "|-------|--------|----------|----------|---------|--------------|--------|",
            ]
        for c in o.checks:
            cells = [
                c.description + ("" if c.required else " (optional)"),
                c.source.value,
                c.expected,
                c.observed or "-",
                c.verdict.value.upper(),
                c.verification.value,
                c.reason,
            ]
            lines.append("| " + " | ".join(cell(x) for x in cells) + " |")
    return lines


class BusinessReporter:
    def __init__(self, ctx: EngineContext, processes: BusinessProcessEngine) -> None:
        self.ctx = ctx
        self.processes = processes

    # ------------------------------------------------------------------ one process
    def process_markdown(self, process_id: str, version: int | None = None) -> str:
        view = self.processes.get_process(process_id, version)
        p = BusinessProcess.model_validate(view["process"])
        repo = self.ctx.repo
        all_actors = {a.id: a for a in repo.list_actors(p.app_id)}
        actors = {a: all_actors[a] for a in p.actor_ids if a in all_actors}
        screens = {s.id: s.name for s in repo.list_screens(p.app_id)}
        knowledge = view["knowledge"]
        lines = [
            f"# Business process — {cell(p.name)} (v{p.version})",
            "",
            f"- Status: **{p.status.value}** (origin {p.origin.value}, confidence {p.confidence:.2f})",
            f"- {cell(view['message'], 600)}",
            f"- Versions: {', '.join(f'v{v}' for v in view['versions'])}",
        ]
        if p.objective:
            lines.append(f"- Objective: {cell(p.objective, 1000)}")
        if p.requirement_refs:
            lines.append(f"- Requirements: {cell(', '.join(p.requirement_refs), 1000)}")
        lines += ["", "## Actors", ""]
        lines += [f"- {cell(a.name)} ({cell(a.role)}), status {a.status.value}" for a in actors.values()] or ["- none"]
        lines += [
            "",
            "## Steps",
            "",
            "| # | Step | Actor | Screen | Changes business data | Outcome checks | Status |",
            "|---|------|-------|--------|-----------------------|----------------|--------|",
        ]
        for s in p.ordered_steps():
            changes = {True: "yes", False: "no", None: "not stated (treated as yes)"}[s.changes_business_state]
            checks = sum(1 for c in s.postconditions if c.check)
            lines.append(
                "| "
                + " | ".join(
                    [
                        str(s.order),
                        cell(s.name),
                        cell(actors[s.actor_id].name) if s.actor_id in actors else "unknown",
                        cell(screens.get(s.screen_id or "", "not linked")),
                        changes,
                        str(checks),
                        s.status.value,
                    ]
                )
                + " |"
            )
        lines += ["", "## Flow", "", "```mermaid", view["mermaid_flow"], "```", "", "## Business states", ""]
        if view["mermaid_states"]:
            lines += ["```mermaid", view["mermaid_states"], "```"]
        else:
            lines.append("No business states declared.")
        if p.transitions:
            name = {a: actors[a].name for a in actors}
            lines += [
                "",
                "| From | To | Action | Allowed | Forbidden | Status |",
                "|------|----|--------|---------|-----------|--------|",
            ]
            for t in p.transitions:
                allowed = ", ".join(name.get(a, a) for a in t.allowed_actor_ids) or "-"
                forbidden = ", ".join(name.get(a, a) for a in t.forbidden_actor_ids) or "-"
                lines.append(
                    f"| {cell(t.from_state)} | {cell(t.to_state)} | {cell(t.action)} | {cell(allowed)} | "
                    f"{cell(forbidden)} | {t.status.value} |"
                )
        lines += [
            "",
            "## Facts and claims",
            "",
            f"- Observed application knowledge referenced: {len(knowledge['observed_facts'])}",
            f"- Claims (process, steps, transitions): {knowledge['claims_verified']} verified, "
            f"{knowledge['claims_unverified']} not verified",
        ]
        if knowledge["dangling_references"]:
            lines.append(f"- References to knowledge that no longer exists: {len(knowledge['dangling_references'])}")
        if knowledge["open_questions"]:
            lines += ["", "Open questions:", ""] + [f"- {cell(q, 400)}" for q in knowledge["open_questions"]]
        return "\n".join(lines) + "\n"

    # ------------------------------------------------------------------ one run
    def acceptance_markdown(self, run_id: str) -> str:
        run = self.ctx.repo.get_run(run_id)
        lines = [f"# Business acceptance — {run.id}", "", f"- Execution state: **{run.state.value}**"]
        acceptance = run.summary.get("business_acceptance")
        if not acceptance:
            reason = (
                "the run is not finished"
                if run.state is not ExecutionState.EXECUTED
                else "the run has no business test case"
            )
            return "\n".join([*lines, "", f"No business outcome recorded: {reason}."]) + "\n"
        return "\n".join(lines + acceptance_lines(self.ctx.repo, run.id, run.outcome, acceptance)) + "\n"

    # ------------------------------------------------------------------ whole application
    def application_report(self, app_id: str, run_limit: int = 50) -> dict[str, Any]:
        """Stored business knowledge, scenario coverage, latest business verdicts and business defects."""
        repo = self.ctx.repo
        app = repo.get_application(app_id)
        processes = repo.list_processes(app.id)
        runs = repo.list_runs(app.id, run_limit)
        outcomes = [o for r in runs for o in repo.list_business_outcomes(r.id)]
        planned: dict[str, dict[str, str]] = defaultdict(dict)  # process id -> scenario id -> kind
        aliases: dict[str, list[tuple[str, str]]] = defaultdict(list)  # test_case_id -> [(scenario_id, kind)]
        for tc in repo.list_test_cases(app.id):
            pid, sid = tc.context.get("process_id"), tc.context.get("scenario_id")
            if pid and sid:
                planned[pid][sid] = str(tc.context.get("scenario_kind") or "unknown")
            for shared in tc.context.get("shared_scenarios") or []:
                sh_id, sh_kind = shared.get("scenario_id"), shared.get("scenario_kind")
                if pid and sh_id and sh_kind:
                    planned[pid][sh_id] = str(sh_kind)
                    aliases[tc.id].append((sh_id, str(sh_kind)))
        expanded: list[BusinessOutcome] = list(outcomes)
        for o in outcomes:
            for sh_id, sh_kind in aliases.get(o.test_case_id, []):
                expanded.append(o.model_copy(update={"scenario_id": sh_id, "scenario_kind": sh_kind}))
        latest = self._latest_by_scenario(expanded)
        actor_names = {a.id: a.name for a in repo.list_actors(app.id)}
        defects = [d for d in repo.list_defects(app.id) if d.process_id or d.business_outcome_id]
        data = {
            "app_id": app.id,
            "app_name": app.name,
            "generated_at": utcnow(),
            "environment": self.ctx.settings.environment,
            "runs_considered": len(runs),
            "run_limit": run_limit,
            "processes": [self._process_entry(p, planned.get(p.id, {}), latest, actor_names) for p in processes],
            "defects": [self._defect_entry(d) for d in defects],
        }
        data["summary"] = self._summary(data)
        data["since_previous_export"] = changes_since(self._previous_export(app.id), data)
        return mask_value(data)

    def report(self, app_id: str, run_limit: int = 50) -> dict[str, Any]:
        data = self.application_report(app_id, run_limit)
        return {"data": data, "markdown": render_markdown(data)}

    def export(self, app_id: str, html_report: bool = False, run_limit: int = 50) -> dict[str, Any]:
        """Write the report into the server's own data directory (Markdown and JSON; optionally static HTML)."""
        out = self.report(app_id, run_limit)
        data, md = out["data"], out["markdown"]
        path = data_path(self.ctx.settings, "reports", f"business-{data['app_id']}.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(md, encoding="utf-8")
        json_path = path.with_suffix(".json")
        json_path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        paths = {"report_path": str(path), "json_path": str(json_path)}
        if html_report:
            html_path = path.with_suffix(".html")
            html_path.write_text(render_html(data), encoding="utf-8")
            paths["html_path"] = str(html_path)
        paths["history_path"] = str(self._record_export(data))
        s = data["summary"]
        return result(
            ExecutionState.ANALYZED,
            f"Business report for '{data['app_name']}': {s['processes']} process(es), {s['processes_verified']} "
            f"verified; {s['scenarios_planned']} scenario(s) planned, {s['scenarios_evaluated']} evaluated; "
            f"{s['defects']} business defect(s).",
            summary=s,
            markdown=md[:20000],
            **paths,
        )

    # ------------------------------------------------------------------ export history
    def _history_dir(self, app_id: str) -> Path:
        return data_path(self.ctx.settings, "reports", "history", f"business-{app_id}")

    def _previous_export(self, app_id: str) -> dict[str, Any] | None:
        """The newest readable snapshot of an earlier export (unreadable ones are skipped, never trusted)."""
        folder = self._history_dir(app_id)
        if not folder.is_dir():
            return None
        for f in sorted((f for f in folder.glob("*.json") if re.match(r"\d{8}-", f.name)), reverse=True):
            try:
                snap = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(snap, dict) and isinstance(snap.get("summary"), dict) and "generated_at" in snap:
                return snap
        return None

    def _record_export(self, data: dict[str, Any]) -> Path:
        """Keep a small snapshot of this export (summary and process statuses) for the next comparison; only the
        newest ``HISTORY_KEEP`` snapshots of an application are kept."""
        folder = self._history_dir(data["app_id"])
        folder.mkdir(parents=True, exist_ok=True)
        # A zero-padded sequence number orders the snapshots, also when two exports share a timestamp; the file is
        # created exclusively, so two exports at once never overwrite each other.
        seqs = [int(m.group(1)) for f in folder.glob("*.json") if (m := re.match(r"(\d{8})-", f.name))]
        stamp = re.sub(r"[^0-9T]", "", data["generated_at"])[:15]
        snap = {
            "generated_at": data["generated_at"],
            "summary": data["summary"],
            "processes": [
                {"id": p["id"], "name": p["name"], "version": p["version"], "status": p["status"]}
                for p in data["processes"]
            ],
        }
        seq = max(seqs, default=0) + 1
        while True:
            path = folder / f"{seq:08d}-{stamp}.json"
            try:
                with path.open("x", encoding="utf-8") as fh:
                    fh.write(json.dumps(snap, indent=2, default=str))
                break
            except FileExistsError:
                seq += 1
        for old in sorted(f for f in folder.glob("*.json") if re.match(r"\d{8}-", f.name))[:-HISTORY_KEEP]:
            old.unlink(missing_ok=True)
        return path

    @staticmethod
    def _latest_by_scenario(outcomes: list[BusinessOutcome]) -> dict[str, list[BusinessOutcome]]:
        """For each scenario, the outcomes of its most recent evaluation (one run)."""
        by: dict[tuple[str, str], list[BusinessOutcome]] = defaultdict(list)
        for o in outcomes:
            if o.scenario_id:
                by[(o.scenario_id, o.run_id)].append(o)
        latest: dict[str, list[BusinessOutcome]] = {}
        for (sid, _), group in by.items():
            when = max(o.evaluated_at for o in group)
            if sid not in latest or when > max(o.evaluated_at for o in latest[sid]):
                latest[sid] = group
        return latest

    def _process_entry(
        self,
        p: BusinessProcess,
        planned: dict[str, str],
        latest: dict[str, list[BusinessOutcome]],
        actor_names: dict[str, str],
    ) -> dict[str, Any]:
        kinds: dict[str, dict[str, Any]] = {}
        for kind in [k.value for k in ScenarioKind] + sorted(set(planned.values()) - {k.value for k in ScenarioKind}):
            ids = [sid for sid, k in planned.items() if k == kind]
            evaluated = [latest[sid] for sid in ids if sid in latest]
            verdicts = [combine(o.verdict for o in group) for group in evaluated]
            kinds[kind] = {
                "planned": len(ids),
                "evaluated": len(evaluated),
                "verdicts": {v.value: verdicts.count(v) for v in A if verdicts.count(v)},
                "latest_run_ids": sorted({group[0].run_id for group in evaluated}),
                "evaluated_on_older_version": sum(
                    1 for group in evaluated if any((o.process_version or p.version) < p.version for o in group)
                ),
            }
        claims = [p.status, *(s.status for s in p.steps), *(t.status for t in p.transitions)]
        not_planned = [k for k, v in kinds.items() if v["planned"] == 0]
        plannings = self.ctx.repo.list_scenario_plannings(p.id)
        return {
            "id": p.id,
            "name": p.name,
            "version": p.version,
            "status": p.status.value,
            "origin": p.origin.value,
            "confidence": p.confidence,
            "steps": len(p.steps),
            "actors": [actor_names.get(a, a) for a in p.actor_ids],
            "claims_verified": sum(1 for c in claims if c is RuleStatus.VERIFIED),
            "claims_refuted": sum(1 for c in claims if c is RuleStatus.REFUTED),
            "claims_total": len(claims),
            "scenario_kinds": kinds,
            "not_planned": not_planned,
            "not_planned_reasons": {k: self._why_not_planned(k, p, plannings) for k in not_planned},
            "never_evaluated": [k for k, v in kinds.items() if v["planned"] and not v["evaluated"]],
        }

    @staticmethod
    def _why_not_planned(kind: str, p: BusinessProcess, plannings: list[ScenarioPlanning]) -> dict[str, Any]:
        """What the latest planning that asked for this kind decided, as the planner stated it."""
        asked = [pl for pl in plannings if kind in pl.requested_kinds]
        if not asked:
            return {"status": "never_requested", "reason": "the scenario planner was never asked for this kind"}
        last = asked[-1]
        entry: dict[str, Any] = {
            "planning_id": last.id,
            "planned_at": last.created_at,
            "process_version": last.process_version,
            "on_older_version": last.process_version < p.version,
        }
        skipped = next((n["reason"] for n in last.not_generated if n["kind"] == kind), None)
        if skipped is not None:
            return {"status": "skipped", "reason": skipped, **entry}
        return {
            "status": "cases_missing",
            "reason": "the planner built this kind, but none of its test cases is stored any more",
            **entry,
        }

    def _defect_entry(self, d: Defect) -> dict[str, Any]:
        invs = sorted(self.ctx.repo.list_investigations(defect_id=d.id), key=lambda i: i.created_at)
        entry: dict[str, Any] = {
            "id": d.id,
            "title": d.title,
            "category": d.category,
            "severity": d.severity,
            "status": d.status.value,
            "process_id": d.process_id,
            "scenario_id": d.scenario_id,
            "business_outcome_id": d.business_outcome_id,
            "investigation_id": None,
            "investigation_state": None,
            "classification": None,
            "root_cause_established": None,
        }
        if invs:
            inv = invs[-1]
            entry.update(investigation_id=inv.id, investigation_state=inv.state.value)
            records = self.ctx.repo.list_investigation_records(inv.id, RecordKind.HYPOTHESES)
            if records:
                payload = records[-1].payload
                entry["classification"] = payload.get("classification")
                entry["root_cause_established"] = payload.get("root_cause_established")
        return entry

    @staticmethod
    def _summary(data: dict[str, Any]) -> dict[str, Any]:
        procs = data["processes"]
        verdicts: dict[str, int] = defaultdict(int)
        for p in procs:
            for k in p["scenario_kinds"].values():
                for v, n in k["verdicts"].items():
                    verdicts[v] += n
        classes: dict[str, int] = defaultdict(int)
        for d in data["defects"]:
            classes[d["classification"] or "not analysed"] += 1
        return {
            "processes": len(procs),
            "processes_verified": sum(1 for p in procs if p["status"] == RuleStatus.VERIFIED.value),
            "processes_refuted": sum(1 for p in procs if p["status"] == RuleStatus.REFUTED.value),
            "scenarios_planned": sum(k["planned"] for p in procs for k in p["scenario_kinds"].values()),
            "scenarios_evaluated": sum(k["evaluated"] for p in procs for k in p["scenario_kinds"].values()),
            "scenario_verdicts": dict(verdicts),
            "defects": len(data["defects"]),
            "defects_by_classification": dict(classes),
        }


# ---------------------------------------------------------------------- history
_COUNTS = (
    "processes",
    "processes_verified",
    "processes_refuted",
    "scenarios_planned",
    "scenarios_evaluated",
    "defects",
)


def _n(value: Any) -> int:
    """A count from a stored snapshot; anything that is not a whole number counts as 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def changes_since(previous: dict[str, Any] | None, data: dict[str, Any]) -> dict[str, Any]:
    """What changed between the previous export's snapshot and this report: counts, verdicts and process statuses."""
    if previous is None:
        return {"previous_export_at": None}
    before, now = previous["summary"], data["summary"]
    counts = {k: now[k] - _n(before.get(k)) for k in _COUNTS if now[k] != _n(before.get(k))}
    old_v = before.get("scenario_verdicts") if isinstance(before.get("scenario_verdicts"), dict) else {}
    new_v = now["scenario_verdicts"]
    verdicts = {str(v): new_v.get(v, 0) - _n(old_v.get(v)) for v in sorted({*old_v, *new_v})}
    listed = previous.get("processes")
    if not isinstance(listed, list):
        listed = []
    then = {p["id"]: p for p in listed if isinstance(p, dict) and "id" in p}
    statuses = [
        {"id": p["id"], "name": p["name"], "from": then[p["id"]].get("status"), "to": p["status"]}
        for p in data["processes"]
        if p["id"] in then and then[p["id"]].get("status") != p["status"]
    ]
    current = {p["id"] for p in data["processes"]}
    return {
        "previous_export_at": previous["generated_at"],
        "counts": counts,
        "scenario_verdicts": {v: d for v, d in verdicts.items() if d},
        "process_status_changes": statuses,
        "new_processes": [p["name"] for p in data["processes"] if p["id"] not in then],
        "processes_no_longer_listed": [p.get("name", p["id"]) for i, p in then.items() if i not in current],
    }


def change_lines(ch: dict[str, Any]) -> list[str]:
    if not ch.get("previous_export_at"):
        return ["No earlier export of this report to compare with."]
    lines = [f"{k.replace('_', ' ')}: {d:+d}" for k, d in ch["counts"].items()]
    lines += [f"latest {v} verdicts: {d:+d}" for v, d in ch["scenario_verdicts"].items()]
    lines += [f"{c['name']}: {c['from']} -> {c['to']}" for c in ch["process_status_changes"]]
    lines += [f"new process: {n}" for n in ch["new_processes"]]
    lines += [f"no longer listed: {n}" for n in ch["processes_no_longer_listed"]]
    return lines or ["No change."]


# ---------------------------------------------------------------------- renderers
_HONESTY = [
    "A process status is `verified` only when an executed scenario's business outcome was independently verified by "
    "the server; otherwise it is a claim.",
    "Planned is not tested and executed is not accepted: each scenario shows the verdict of its latest evaluation.",
    "A classification comes from the server's own root-cause rules; `not analysed` means no root-cause analysis "
    "has been stored.",
]


def why_text(why: dict[str, Any]) -> str:
    """One line on why a scenario kind has no planned scenario."""
    if why["status"] == "never_requested":
        return "never requested from the scenario planner"
    older = " (an older process version)" if why.get("on_older_version") else ""
    where = f"on v{why['process_version']}{older}"
    if why["status"] == "skipped":
        return f"skipped by the planner {where}: {why['reason']}"
    return f"built by the planner {where}, but its test cases are no longer stored"


def _verdicts_text(verdicts: dict[str, int]) -> str:
    return ", ".join(f"{k} {v}" for k, v in verdicts.items()) or "-"


def render_markdown(data: dict[str, Any]) -> str:
    s = data["summary"]
    lines = [
        f"# Business QA report — {cell(data['app_name'])}",
        "",
        f"- Generated: {data['generated_at']}",
        f"- Environment: {cell(data['environment'])}",
        f"- Runs considered: {data['runs_considered']} (most recent, limit {data['run_limit']})",
        "",
        "## Summary",
        "",
        f"- Processes: {s['processes']} ({s['processes_verified']} verified, {s['processes_refuted']} refuted)",
        f"- Scenarios: {s['scenarios_planned']} planned, {s['scenarios_evaluated']} evaluated; latest verdicts: "
        f"{_verdicts_text(s['scenario_verdicts'])}",
        f"- Business defects: {s['defects']}; by classification: {_verdicts_text(s['defects_by_classification'])}",
        "",
        *[f"> {line}" for line in _HONESTY],
    ]
    ch = data.get("since_previous_export") or {}
    lines += [
        "",
        "## Since the previous export" + (f" ({ch['previous_export_at']})" if ch.get("previous_export_at") else ""),
        "",
    ]
    lines += [f"- {cell(x, 300)}" for x in change_lines(ch)]
    for p in data["processes"]:
        lines += [
            "",
            f"## {cell(p['name'])} (v{p['version']})",
            "",
            f"- Status: **{p['status']}** (origin {p['origin']}, confidence {p['confidence']:.2f}); claims verified "
            f"{p['claims_verified']}/{p['claims_total']}, refuted {p['claims_refuted']}",
            f"- Actors: {cell(', '.join(p['actors']) or 'none')}; steps: {p['steps']}",
            "",
            "| Scenario kind | Planned | Evaluated | Latest verdicts | On an older version |",
            "|---------------|---------|-----------|-----------------|---------------------|",
        ]
        for kind, k in p["scenario_kinds"].items():
            if k["planned"]:
                lines.append(
                    f"| {kind} | {k['planned']} | {k['evaluated']} | {_verdicts_text(k['verdicts'])} | "
                    f"{k['evaluated_on_older_version']} |"
                )
        if p["not_planned"]:
            lines += ["", "Not planned:", ""]
            lines += [f"- {kind}: {cell(why_text(p['not_planned_reasons'][kind]), 600)}" for kind in p["not_planned"]]
        if p["never_evaluated"]:
            lines.append(f"- Planned but never evaluated: {', '.join(p['never_evaluated'])}")
    lines += ["", "## Business defects", ""]
    if not data["defects"]:
        lines.append("No defect linked to a business process or outcome.")
    else:
        lines += [
            "| Defect | Title | Severity | Status | Investigation | Classification | Root cause established |",
            "|--------|-------|----------|--------|---------------|----------------|------------------------|",
        ]
        for d in data["defects"]:
            est = {True: "yes", False: "no", None: "-"}[d["root_cause_established"]]
            lines.append(
                f"| {d['id']} | {cell(d['title'])} | {d['severity']} | {d['status']} | "
                f"{d['investigation_id'] or '-'} ({d['investigation_state'] or 'none'}) | "
                f"{d['classification'] or 'not analysed'} | {est} |"
            )
    return "\n".join(lines) + "\n"


_CSS = (
    "*{box-sizing:border-box}"
    "body{font-family:system-ui,-apple-system,sans-serif;margin:0;padding:2rem;background:#f7f8fa;color:#1b1f24}"
    ".wrap{max-width:78rem;margin:0 auto}"
    "header{margin-bottom:1.5rem}h1{margin:0 0 .25rem;font-size:1.75rem}"
    "h2{margin:1.5rem 0 .75rem;font-size:1.15rem}"
    ".note{color:#57606a;font-size:.875rem;margin:.3rem 0}"
    ".kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:.75rem;margin:1rem 0}"
    ".kpi{background:#fff;border:1px solid #d0d7de;border-radius:10px;padding:.9rem 1rem}"
    ".kpi .lbl{font-size:.75rem;text-transform:uppercase;letter-spacing:.04em;color:#57606a}"
    ".kpi .val{font-size:1.75rem;font-weight:700;margin:.15rem 0}"
    ".kpi .sub{font-size:.8rem;color:#57606a}"
    ".card{background:#fff;border:1px solid #d0d7de;border-radius:10px;padding:1rem 1.25rem;margin:1rem 0}"
    "details.card summary{cursor:pointer;font-weight:600;list-style:none;"
    "display:flex;justify-content:space-between;align-items:center}"
    "details.card summary::-webkit-details-marker{display:none}"
    "table{border-collapse:collapse;width:100%;margin:.6rem 0}th,td{border:1px solid #e1e4e8;padding:.4rem .6rem;"
    "text-align:left;vertical-align:top;font-size:.875rem}th{background:#f3f4f6;font-weight:600}"
    ".hm td{text-align:center;font-size:.75rem;padding:.35rem .45rem;min-width:84px;white-space:nowrap}"
    ".hm th.kind{font-size:.72rem;text-align:center;white-space:nowrap}"
    ".c-accepted{background:#dafbe1;color:#116329;font-weight:600}"
    ".c-rejected{background:#ffebe9;color:#a40e26;font-weight:700}"
    ".c-unverified,.c-blocked{background:#fff8c5;color:#7d4e00}"
    ".c-planned{background:#ddf4ff;color:#0969da}"
    ".c-skipped{background:#f3f4f6;color:#6e7781}"
    ".c-never{background:#fff;color:#afb8c1}"
    ".badge{display:inline-block;padding:.12rem .45rem;border-radius:999px;font-size:.75rem;font-weight:600}"
    ".v-accepted{color:#116329}.v-rejected{color:#a40e26;font-weight:600}.v-unverified,.v-blocked{color:#7d4e00}"
    ".b-confirmed_defect,.b-rejected,.b-critical,.b-high{background:#ffebe9;color:#a40e26}"
    ".b-probable_defect,.b-medium{background:#fff1e5;color:#bc4c00}"
    ".b-verified,.b-accepted{background:#dafbe1;color:#116329}"
    ".b-permission,.b-test_data,.b-environmental{background:#ddf4ff;color:#0969da}"
    ".b-inferred,.b-unverified_hypothesis,.b-low,.b-none{background:#f3f4f6;color:#57606a}"
    ".legend{display:flex;flex-wrap:wrap;gap:.5rem;margin:.5rem 0;font-size:.75rem}"
    ".legend span{padding:.15rem .45rem;border-radius:4px;border:1px solid #d0d7de}"
)


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _verdict_spans(verdicts: dict[str, int]) -> str:
    return ", ".join(f'<span class="v-{_e(k)}">{_e(k)} {v}</span>' for k, v in verdicts.items()) or "-"


def _heatmap_cell(k: dict[str, Any], why: dict[str, Any] | None) -> str:
    if not k["planned"]:
        if why and why.get("status") == "skipped":
            return f'<td class="c-skipped" title="{_e(why_text(why))}">skipped</td>'
        if why and why.get("status") == "cases_missing":
            return f'<td class="c-unverified" title="{_e(why_text(why))}">missing</td>'
        return '<td class="c-never" title="never requested">—</td>'
    if not k["evaluated"]:
        return f'<td class="c-planned" title="{_e(k["planned"])} planned, 0 evaluated">plan {k["planned"]}</td>'
    verdicts = k["verdicts"]
    for key in ("rejected", "blocked", "unverified", "accepted"):
        if verdicts.get(key):
            return (
                f'<td class="c-{_e(key)}" title="{_e(_verdicts_text(verdicts))}">'
                f"{_e(key)} {verdicts[key]}/{k['planned']}</td>"
            )
    return f'<td class="c-planned">{k["evaluated"]}/{k["planned"]}</td>'


def _badge(label: str) -> str:
    cls = re.sub(r"[^a-z0-9_]+", "_", label.lower())
    return f'<span class="badge b-{_e(cls)}">{_e(label)}</span>'


def render_html(data: dict[str, Any]) -> str:
    """A self-contained, script-free interactive dashboard: KPI cards, coverage heatmap, collapsible process cards."""
    s = data["summary"]
    sv = s["scenario_verdicts"]
    kinds = [k.value for k in ScenarioKind]
    out = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">",
        f"<title>Business QA Dashboard — {_e(data['app_name'])}</title><style>{_CSS}</style></head><body>",
        '<div class="wrap"><header>',
        f"<h1>Business QA Dashboard — {_e(data['app_name'])}</h1>",
        f'<p class="note">Generated {_e(data["generated_at"])} · environment <strong>{_e(data["environment"])}</strong>'
        f" · {_e(data['runs_considered'])} most recent run(s) considered</p>",
        "</header>",
        '<section class="kpis">',
        f'<div class="kpi"><div class="lbl">Processes</div><div class="val">{_e(s["processes"])}</div>'
        f'<div class="sub">{_e(s["processes_verified"])} verified · {_e(s["processes_refuted"])} refuted</div></div>',
        f'<div class="kpi"><div class="lbl">Scenarios</div><div class="val">{_e(s["scenarios_planned"])}</div>'
        f'<div class="sub">{_e(s["scenarios_evaluated"])} evaluated</div></div>',
        f'<div class="kpi"><div class="lbl">Accepted</div><div class="val v-accepted">{_e(sv.get("accepted", 0))}</div>'
        f'<div class="sub">{_e(sv.get("rejected", 0))} rejected · {_e(sv.get("blocked", 0))} blocked · '
        f"{_e(sv.get('unverified', 0))} unverified</div></div>",
        f'<div class="kpi"><div class="lbl">Business Defects</div><div class="val">{_e(s["defects"])}</div>'
        f'<div class="sub">{_e(_verdicts_text(s["defects_by_classification"]))}</div></div>',
        "</section>",
        '<div class="card"><h2>Summary &amp; Honesty Rules</h2><ul>',
        f"<li>Processes: {_e(s['processes'])} ({_e(s['processes_verified'])} verified, "
        f"{_e(s['processes_refuted'])} refuted)</li>",
        f"<li>Scenarios: {_e(s['scenarios_planned'])} planned, {_e(s['scenarios_evaluated'])} evaluated; latest "
        f"verdicts: {_verdict_spans(s['scenario_verdicts'])}</li>",
        f"<li>Business defects: {_e(s['defects'])}; by classification: "
        f"{_e(_verdicts_text(s['defects_by_classification']))}</li></ul>",
        "".join(f'<p class="note">{_e(line)}</p>' for line in _HONESTY),
        "</div>",
    ]
    ch = data.get("since_previous_export") or {}
    out.append(
        '<div class="card"><h2>Since the previous export'
        + (f" ({_e(ch['previous_export_at'])})" if ch.get("previous_export_at") else "")
        + "</h2><ul>"
        + "".join(f"<li>{_e(x)}</li>" for x in change_lines(ch))
        + "</ul></div>"
    )
    if data["processes"]:
        out.append('<div class="card"><h2>Scenario Coverage Matrix</h2>')
        out.append(
            '<div class="legend">'
            '<span class="c-accepted">accepted</span><span class="c-rejected">rejected</span>'
            '<span class="c-unverified">unverified / blocked</span><span class="c-planned">planned</span>'
            '<span class="c-skipped">skipped</span><span class="c-never">never requested</span></div>'
        )
        out.append(
            '<table class="hm"><tr><th>Process</th>'
            + "".join(f'<th class="kind">{_e(k.replace("_", " "))}</th>' for k in kinds)
            + "</tr>"
        )
        for p in data["processes"]:
            out.append(f'<tr><th title="v{_e(p["version"])}">{_e(p["name"])}</th>')
            for k in kinds:
                entry = p["scenario_kinds"].get(k) or {"planned": 0, "evaluated": 0, "verdicts": {}}
                out.append(_heatmap_cell(entry, p["not_planned_reasons"].get(k)))
            out.append("</tr>")
        out.append("</table></div>")

    for p in data["processes"]:
        confidence = f"{p['confidence']:.2f}"
        out += [
            '<details class="card" open>',
            f"<summary><span>{_e(p['name'])} (v{_e(p['version'])})</span><span>{_badge(p['status'])}</span></summary>",
            f'<p class="note">Origin {_e(p["origin"])} · confidence {_e(confidence)} · claims verified '
            f"{_e(p['claims_verified'])}/{_e(p['claims_total'])}, refuted {_e(p['claims_refuted'])} · "
            f"Actors: {_e(', '.join(p['actors']) or 'none')}.</p>",
        ]
        planned_rows = [
            f"<tr><td>{_e(kind)}</td><td>{_e(k['planned'])}</td><td>{_e(k['evaluated'])}</td>"
            f"<td>{_verdict_spans(k['verdicts'])}</td><td>{_e(k['evaluated_on_older_version'])}</td></tr>"
            for kind, k in p["scenario_kinds"].items()
            if k["planned"]
        ]
        if planned_rows:
            out += [
                "<table><tr><th>Scenario kind</th><th>Planned</th><th>Evaluated</th><th>Latest verdicts</th>"
                "<th>On an older version</th></tr>",
                *planned_rows,
                "</table>",
            ]
        else:
            out.append('<p class="note">No scenarios planned for this process yet.</p>')
        if p["not_planned"]:
            out.append('<p class="note">Not planned:</p><ul class="note">')
            out += [f"<li>{_e(kind)}: {_e(why_text(p['not_planned_reasons'][kind]))}</li>" for kind in p["not_planned"]]
            out.append("</ul>")
        if p["never_evaluated"]:
            out.append(f'<p class="note">Planned but never evaluated: {_e(", ".join(p["never_evaluated"]))}</p>')
        out.append("</details>")

    out.append('<div class="card"><h2>Business defects</h2>')
    if not data["defects"]:
        out.append('<p class="note">No defect linked to a business process or outcome.</p>')
    else:
        out.append(
            "<table><tr><th>Defect</th><th>Title</th><th>Severity</th><th>Status</th><th>Investigation</th>"
            "<th>Classification</th><th>Root cause established</th></tr>"
        )
        for d in data["defects"]:
            est = {True: "yes", False: "no", None: "-"}[d["root_cause_established"]]
            cls_label = d["classification"] or "not analysed"
            out.append(
                f"<tr><td><code>{_e(d['id'])}</code></td><td>{_e(d['title'])}</td>"
                f"<td>{_badge(d['severity'])}</td><td>{_e(d['status'])}</td>"
                f"<td>{_e(d['investigation_id'] or '-')} ({_e(d['investigation_state'] or 'none')})</td>"
                f"<td>{_badge(cls_label)}</td><td>{_e(est)}</td></tr>"
            )
        out.append("</table>")
    out.append("</div></div></body></html>")
    return "\n".join(out) + "\n"
