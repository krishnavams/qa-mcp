"""Developer-ready investigation report: structured JSON plus Markdown rendered from it.

Built only from stored, immutable investigation records and the existing defect and approval records. It states
what the evidence established and what it did not; it never upgrades a hypothesis, a proposal or a verification to
more than its recorded status. Everything is passed through the redaction layer again and every list is bounded.
"""

from __future__ import annotations

from typing import Any

from coded_autonomous_qa.engines.context import EngineContext
from coded_autonomous_qa.investigation.models import Investigation, RecordKind
from coded_autonomous_qa.knowledge import NotFound
from coded_autonomous_qa.safety.masking import mask_text

SCHEMA_VERSION = 1
MAX_TIMELINE = 200
MAX_ITEMS = 50
MAX_TEXT = 1200
TITLES = {
    "defect": "1. Defect information",
    "investigation": "2. Investigation",
    "environment": "3. Environment",
    "original_failure": "4. Original failure",
    "evidence_inventory": "5. Evidence inventory",
    "timeline": "6. Chronological timeline",
    "reproduction": "7. Reproduction outcome",
    "hypotheses": "8. Root-cause hypotheses",
    "hypothesis_evidence": "9. Supporting and contradicting evidence",
    "test_proposal": "10. Regression-test proposal",
    "verification": "11. Verification outcome",
    "risks_and_questions": "12. Remaining risks and unanswered questions",
}


def _t(value: Any, limit: int = MAX_TEXT) -> str:
    return mask_text(str(value if value is not None else ""))[:limit]


def _ref(r: dict[str, Any]) -> str:
    return f"{r['type']}:{r['id']}" + (f" ({r['locator']})" if r.get("locator") else "")


class ReportBuilder:
    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx
        self.repo = ctx.repo

    def build(self, inv: Investigation) -> dict[str, Any]:
        """Deterministic for unchanged records: no clock or random value enters the content."""
        last = {k: self._last(inv.id, k) for k in RecordKind}
        analysis = last[RecordKind.ANALYSIS]
        repro = self._finished(inv.id, RecordKind.REPRODUCTION)
        hyp = last[RecordKind.HYPOTHESES]
        proposal = last[RecordKind.TEST_PROPOSAL]
        verification = self._finished(inv.id, RecordKind.VERIFICATION, require_run=True)
        sections = {
            "defect": self._defect(inv),
            "investigation": self._investigation(inv),
            "environment": self._environment(inv, analysis),
            "original_failure": self._failure(inv, analysis),
            "evidence_inventory": self._inventory(analysis),
            "timeline": self._timeline(analysis),
            "reproduction": self._reproduction(repro),
            "hypotheses": self._hypotheses(hyp),
            "hypothesis_evidence": self._hypothesis_evidence(hyp),
            "test_proposal": self._proposal(inv, proposal),
            "verification": self._verification(verification),
            "risks_and_questions": self._risks(inv, analysis, repro, hyp, proposal, verification),
        }
        return {
            "schema_version": SCHEMA_VERSION,
            "investigation_id": inv.id,
            "state": inv.state.value,
            "state_note": (
                None
                if inv.state.value == "completed"
                else f"The investigation is {inv.state.value}; this report shows only what has been recorded so far."
            ),
            "sections": sections,
        }

    # ------------------------------------------------------------------ records
    def _last(self, inv_id: str, kind: RecordKind) -> dict[str, Any] | None:
        recs = self.repo.list_investigation_records(inv_id, kind)
        return {**recs[-1].payload, "_record_id": recs[-1].id} if recs else None

    def _finished(self, inv_id: str, kind: RecordKind, require_run: bool = False) -> dict[str, Any] | None:
        recs = [
            r
            for r in self.repo.list_investigation_records(inv_id, kind)
            if r.payload.get("stage") == "finished" and (r.payload.get("run_id") or not require_run)
        ]
        return {**recs[-1].payload, "_record_id": recs[-1].id} if recs else None

    # ------------------------------------------------------------------ sections
    def _defect(self, inv: Investigation) -> dict[str, Any]:
        try:
            d = self.repo.get_defect(inv.defect_id)
        except NotFound:
            return {"id": inv.defect_id, "available": False}
        return {
            "id": d.id,
            "title": _t(d.title, 300),
            "severity": d.severity,
            "status": d.status.value,
            "category": d.category,
            "expected": _t(d.expected),
            "actual": _t(d.actual),
            "steps_to_reproduce": [_t(s, 300) for s in d.steps_to_reproduce[:MAX_ITEMS]],
            "occurrences": len(d.occurrences),
            "run_ids": d.run_ids[:MAX_ITEMS],
        }

    def _investigation(self, inv: Investigation) -> dict[str, Any]:
        # exporting is not part of the investigation's own history; including it would change every export
        events = [e for e in self.repo.list_investigation_events(inv.id) if e.tool != "export_investigation_report"]
        return {
            "id": inv.id,
            "state": inv.state.value,
            "created_at": inv.created_at,
            "error_code": inv.error_code,
            "message": _t(inv.message, 500),
            "history": [
                {
                    "seq": e.seq,
                    "at": e.at,
                    "kind": e.kind,
                    "from": e.from_state.value if e.from_state else None,
                    "to": e.to_state.value if e.to_state else None,
                    "tool": e.tool,
                    "outcome": _t(e.outcome, 200),
                    "error_code": e.error_code,
                }
                for e in events[-MAX_ITEMS * 2 :]
            ],
        }

    def _environment(self, inv: Investigation, analysis: dict[str, Any] | None) -> dict[str, Any]:
        env = (analysis or {}).get("environment") or {}
        return {
            "environment": inv.environment,
            "metadata": {k: _t(v, 200) for k, v in list(env.items())[:20]} if isinstance(env, dict) else {},
            "test_environment": self.ctx.settings.is_test_environment,
        }

    def _failure(self, inv: Investigation, analysis: dict[str, Any] | None) -> dict[str, Any]:
        a = analysis or {}
        return {
            "run_id": inv.run_id,
            "test_case_id": inv.test_case_id,
            "run_outcome": a.get("run_outcome"),
            "failing_step_id": a.get("failing_step_id"),
            "failing_error": _t(a.get("failing_error"), 500),
            "analysed": analysis is not None,
            "business": self._business(a.get("business")),
        }

    @staticmethod
    def _business(b: dict[str, Any] | None) -> dict[str, Any] | None:
        if not b:
            return None
        return {
            "process": _t(b.get("process_name") or b.get("process_id"), 200),
            "process_id": b.get("process_id"),
            "process_steps": [_t(x, 200) for x in (b.get("process_steps") or [])[:MAX_ITEMS]],
            "attempted_step": _t(b.get("attempted_step"), 200) if b.get("attempted_step") else None,
            "actor": _t(b.get("actor"), 100) if b.get("actor") else None,
            "scenario_id": b.get("scenario_id"),
            "scenario_kind": b.get("scenario_kind"),
            "expects_refusal": b.get("expects_refusal"),
            "outcome_id": b.get("outcome_id"),
            "execution_outcome": b.get("execution_outcome"),
            "business_verdict": b.get("verdict"),
            "reason": _t(b.get("reason"), 600),
            "checks": [
                {
                    "description": _t(c["description"], 200),
                    "source": c["source"],
                    "expected": _t(c["expected"], 200),
                    "observed": _t(c.get("observed"), 200),
                    "verdict": c["verdict"],
                    "verification": c["verification"],
                }
                for c in (b.get("checks") or [])[:MAX_ITEMS]
            ],
            "rules": [
                {"id": r["id"], "statement": _t(r["statement"], 200), "status": r["status"]}
                for r in (b.get("rules") or [])[:MAX_ITEMS]
            ],
        }

    def _inventory(self, analysis: dict[str, Any] | None) -> dict[str, Any]:
        a = analysis or {}
        return {
            "artifacts": [
                {
                    k: i.get(k)
                    for k in (
                        "artifact_id",
                        "kind",
                        "sha256",
                        "source",
                        "capture_engine",
                        "verification",
                        "interpreted",
                    )
                }
                for i in a.get("inventory", [])[: MAX_ITEMS * 4]
            ],
            "completeness": a.get("completeness", {}),
            "missing_evidence": [
                {"kind": m["kind"], "status": m["status"], "impact": _t(m["impact"], 300)}
                for m in a.get("missing_evidence", [])
            ],
        }

    def _timeline(self, analysis: dict[str, Any] | None) -> dict[str, Any]:
        a = analysis or {}

        def row(t: dict[str, Any]) -> dict[str, Any]:
            return {
                "at": t.get("at"),
                "source": t["source"],
                "kind": t["kind"],
                "summary": _t(t["summary"], 300),
                "trust": t.get("trust"),
                "refs": [_ref(r) for r in t.get("refs", [])[:4]],
            }

        timeline, untimed = a.get("timeline", []), a.get("untimed", [])
        return {
            "entries": [row(t) for t in timeline[:MAX_TIMELINE]],
            "untimed": [row(t) for t in untimed[:MAX_TIMELINE]],
            "truncated": len(timeline) > MAX_TIMELINE
            or len(untimed) > MAX_TIMELINE
            or bool(a.get("timeline_truncated")),
            "note": "Entries without a trustworthy time are listed separately and never placed in the order.",
        }

    def _reproduction(self, repro: dict[str, Any] | None) -> dict[str, Any]:
        if repro is None:
            return {"performed": False, "note": "No reproduction has finished."}
        return {
            "performed": True,
            "outcome": repro.get("outcome"),
            "reason": _t(repro.get("reason"), 500),
            "run_id": repro.get("run_id"),
            "engine_mode": repro.get("engine_mode"),
            "same_failure": repro.get("same_failure"),
            "verification_levels": repro.get("verification_levels", []),
            "evidence_kinds": repro.get("evidence", {}).get("kinds", []),
            "evidence_complete": repro.get("evidence", {}).get("complete"),
            "dropped_checks": [
                {"check_id": d.get("check_id"), "description": _t(d.get("description"), 200)}
                for d in repro.get("dropped_checks") or []
            ],
        }

    def _hypotheses(self, hyp: dict[str, Any] | None) -> dict[str, Any]:
        if hyp is None:
            return {"analysed": False, "root_cause_established": False, "note": "Root-cause analysis has not run."}
        return {
            "analysed": True,
            "root_cause_established": hyp["root_cause_established"],
            "statement": _t(hyp["statement"], 500),
            "classification": hyp.get("classification", "unverified_hypothesis"),
            "classification_basis": hyp.get("classification_basis", []),
            "competing_classifications": hyp.get("competing_classifications", []),
            "hypotheses": [
                {
                    "id": h["id"],
                    "origin": h["origin"],
                    "rule": h.get("rule"),
                    "status": h["status"],
                    "confidence": h["confidence"],
                    "confidence_reason": _t(h["confidence_reason"], 500),
                    "description": _t(h["description"], 600),
                    "next_action": _t(h["next_action"], 400),
                    "criteria": h.get("criteria", {}),
                    "classification": h.get("classification", "unverified_hypothesis"),
                }
                for h in hyp["hypotheses"][:MAX_ITEMS]
            ],
            "rejected_host_input": hyp.get("rejected_host_input", []),
        }

    def _hypothesis_evidence(self, hyp: dict[str, Any] | None) -> list[dict[str, Any]]:
        return [
            {
                "hypothesis_id": h["id"],
                "supporting": [_ref(r) for r in h["supporting"][:MAX_ITEMS]],
                "contradicting": [_ref(r) for r in h["contradicting"][:MAX_ITEMS]],
                "missing_evidence": [_t(m, 300) for m in h["missing_evidence"]],
            }
            for h in (hyp or {}).get("hypotheses", [])[:MAX_ITEMS]
        ]

    def _proposal(self, inv: Investigation, proposal: dict[str, Any] | None) -> dict[str, Any]:
        if proposal is None:
            return {"proposed": False}
        info = inv.summary.get("test_proposal") or {}
        approval = None
        if info.get("record_id") == proposal["_record_id"] and info.get("approval_id"):
            try:
                approval = self.repo.get_approval(info["approval_id"]).status.value
            except NotFound:
                approval = None
        return {
            "proposed": True,
            "record_id": proposal["_record_id"],
            "origin": proposal["origin"],
            "title": _t(proposal["title"], 300),
            "objective": _t(proposal["objective"], 500),
            "steps": [_t(s, 300) for s in proposal["steps"][:MAX_ITEMS]],
            "assertions": [_t(s, 300) for s in proposal["assertions"][:MAX_ITEMS]],
            "required_fixtures": proposal["required_fixtures"],
            "code_status": proposal["code_status"],
            "ready_for_approval": proposal["ready_for_approval"],
            "approval_status": approval,
            "suggested_path": proposal.get("suggested_path"),
            "limitations": [_t(x, 400) for x in proposal["limitations"][:MAX_ITEMS]],
            "code": proposal.get("code"),
            "note": "A proposal only: it was never written to a repository, committed or executed here.",
        }

    def _verification(self, v: dict[str, Any] | None) -> dict[str, Any]:
        if v is None:
            return {"performed": False, "note": "No verification has run."}
        return {
            "performed": True,
            "verdict": v["verdict"],
            "reason": _t(v["reason"], 500),
            "baseline_reproduced": v["baseline_reproduced"],
            "executions": v["executions"],
            "notes": [_t(n, 300) for n in v.get("notes", [])],
            "scope": _t(v.get("scope"), 400),
        }

    def _risks(
        self,
        inv: Investigation,
        analysis: dict[str, Any] | None,
        repro: dict[str, Any] | None,
        hyp: dict[str, Any] | None,
        proposal: dict[str, Any] | None,
        verification: dict[str, Any] | None,
    ) -> dict[str, Any]:
        risks: list[str] = []
        questions: list[str] = []
        if analysis is None:
            risks.append("The recorded evidence has not been analysed.")
        else:
            for f in analysis.get("findings", []):
                if f["kind"] == "unknown":
                    questions.append(f"{_t(f['statement'], 300)} Impact: {_t(f.get('impact'), 300)}")
                if f.get("trust") == "host_supplied":
                    risks.append(
                        f"Based on host-supplied content, which the server cannot vouch for: {_t(f['statement'], 200)}"
                    )
            for m in analysis.get("missing_evidence", []):
                if m.get("affects_conclusions"):
                    questions.append(f"Missing {m['kind']} ({m['status']}): {_t(m['impact'], 300)}")
        if repro is None:
            questions.append("Does the failure recur in an isolated run? No reproduction has finished.")
        elif repro.get("outcome") != "reproduced":
            risks.append(f"The reproduction outcome was {repro.get('outcome')}: {_t(repro.get('reason'), 300)}")
        if (hyp or {}).get("competing_classifications"):
            risks.append(
                f"Classified {hyp['classification']}, but other explanations also have support: "
                + ", ".join(hyp["competing_classifications"])
            )
        if hyp is None or not hyp.get("root_cause_established"):
            risks.append("No root cause is established; every hypothesis is a candidate, not a finding of fact.")
        for h in (hyp or {}).get("hypotheses", []):
            if h["status"] in ("unverified", "supported"):
                questions.append(f"Next diagnostic step for '{_t(h['description'], 120)}': {_t(h['next_action'], 300)}")
        if proposal is None:
            questions.append("No regression test has been proposed.")
        else:
            risks += [f"Test proposal limitation: {_t(x, 300)}" for x in proposal["limitations"][:MAX_ITEMS]]
        if verification is None:
            questions.append("Is the defect fixed? No verification has run.")
        elif verification["verdict"] != "not_reproducible_after_change":
            risks.append(f"Verification verdict: {verification['verdict']}: {_t(verification['reason'], 300)}")
        if inv.state.value in ("blocked", "failed", "inconclusive"):
            risks.append(f"The investigation is {inv.state.value} ({inv.error_code}): {_t(inv.message, 300)}")
        return {"risks": list(dict.fromkeys(risks)), "unanswered_questions": list(dict.fromkeys(questions))}


# ----------------------------------------------------------------------------- markdown
def render_markdown(report: dict[str, Any]) -> str:
    s = report["sections"]
    out = [f"# Bug investigation report: {report['investigation_id']}", ""]
    out.append(f"State: **{report['state']}**. " + (report["state_note"] or ""))
    out.append("")

    def h(key: str) -> None:
        out.extend([f"## {TITLES[key]}", ""])

    def bullets(items: list[str], empty: str = "None recorded.") -> None:
        out.extend([f"- {i}" for i in items] if items else [empty])
        out.append("")

    h("defect")
    d = s["defect"]
    if d.get("available") is False:
        out += [f"Defect {d['id']} is not available.", ""]
    else:
        bullets(
            [
                f"{d['id']}: {d['title']}",
                f"Severity {d['severity']}, status {d['status']}, {d['occurrences']} occurrence(s)",
                f"Expected: {d['expected'] or 'not recorded'}",
                f"Actual: {d['actual'] or 'not recorded'}",
                *[f"Step: {x}" for x in d["steps_to_reproduce"]],
            ]
        )
    h("investigation")
    i = s["investigation"]
    bullets(
        [
            f"{i['id']} is {i['state']}",
            *[
                f"#{e['seq']} {e['at']} {e['kind']} {e['from'] or ''} -> {e['to'] or ''} {e['outcome']}"
                for e in i["history"]
            ],
        ]
    )
    h("environment")
    e = s["environment"]
    bullets([f"Environment: {e['environment'] or 'unknown'}", *[f"{k}: {v}" for k, v in e["metadata"].items()]])
    h("original_failure")
    f = s["original_failure"]
    bullets(
        [
            f"Run {f['run_id']}, test case {f['test_case_id']}",
            f"Failing step {f['failing_step_id']}: {f['failing_error']}",
        ]
    )
    if b := f.get("business"):
        out += ["### Business context", ""]
        bullets(
            [
                f"Process: {b['process'] or 'unknown'}; steps: {', '.join(b['process_steps']) or 'unknown'}",
                f"Actor: {b['actor'] or 'unknown'}; scenario {b['scenario_id'] or 'none'} ({b['scenario_kind'] or '-'})"
                + ("; the business expects a refusal" if b["expects_refusal"] else ""),
                f"Execution outcome: {b['execution_outcome']}; business outcome: **{b['business_verdict']}** "
                f"({b['reason']})",
                *[
                    f"{c['description']} [{c['source']}, {c['verification']}]: expected {c['expected']}, "
                    f"observed {c['observed'] or 'nothing'} -> {c['verdict']}"
                    for c in b["checks"]
                ],
                *[f"Rule {r['id']} ({r['status']}): {r['statement']}" for r in b["rules"]],
            ]
        )
    h("evidence_inventory")
    inv = s["evidence_inventory"]
    bullets(
        [
            f"{a['kind']} {a['artifact_id']} [{a['source']}, {a['verification']}] sha256 {str(a['sha256'])[:12]}"
            for a in inv["artifacts"]
        ]
    )
    if inv["missing_evidence"]:
        out += ["Missing evidence:", ""]
        bullets([f"{m['kind']} ({m['status']}): {m['impact']}" for m in inv["missing_evidence"]])
    h("timeline")
    t = s["timeline"]
    bullets([f"{x['at']} [{x['source']}/{x['kind']}] {x['summary']}" for x in t["entries"]])
    if t["untimed"]:
        out += ["Without a trustworthy time:", ""]
        bullets([f"[{x['source']}/{x['kind']}] {x['summary']}" for x in t["untimed"]])
    out += [f"_{t['note']}_" + (" (truncated)" if t["truncated"] else ""), ""]
    h("reproduction")
    r = s["reproduction"]
    bullets(
        [f"Outcome: {r['outcome']} ({r['reason']}), run {r['run_id']}, engine {r['engine_mode']}"]
        if r["performed"]
        else [r["note"]]
    )
    if r.get("dropped_checks"):
        out += ["Business checks the replay could not run (their steps were not replayed):", ""]
        bullets([f"{d['check_id']}: {d['description']}" for d in r["dropped_checks"]])
    h("hypotheses")
    hy = s["hypotheses"]
    if not hy["analysed"]:
        out += [hy["note"], ""]
    else:
        out += [f"**{hy['statement']}**", ""]
        out += [
            f"Classification: **{hy['classification']}**"
            + (f" (from {', '.join(hy['classification_basis'])})" if hy["classification_basis"] else "")
            + (f"; competing: {', '.join(hy['competing_classifications'])}" if hy["competing_classifications"] else ""),
            "",
        ]
        bullets(
            [
                f"[{x['status']}, {x['classification']}, {x['confidence']}, {x['origin']}] {x['description']}  "
                f"Next: {x['next_action']}"
                for x in hy["hypotheses"]
            ],
            "No hypotheses.",
        )
    h("hypothesis_evidence")
    bullets(
        [
            f"{x['hypothesis_id']}: supports {', '.join(x['supporting']) or 'none'}; "
            f"contradicts {', '.join(x['contradicting']) or 'none'}"
            for x in s["hypothesis_evidence"]
        ]
    )
    h("test_proposal")
    p = s["test_proposal"]
    if not p["proposed"]:
        out += ["No regression test has been proposed.", ""]
    else:
        bullets(
            [
                f"{p['title']} ({p['origin']}, {p['code_status']}, approval {p['approval_status']})",
                p["note"],
                *[f"Limitation: {x}" for x in p["limitations"]],
            ]
        )
        if p["code"]:
            out += ["```python", p["code"].rstrip("\n"), "```", ""]
    h("verification")
    v = s["verification"]
    if not v["performed"]:
        out += [v["note"], ""]
    else:
        bullets(
            [
                f"Verdict: {v['verdict']}. {v['reason']}",
                *[f"{x['role']}: run {x['run_id']}, {x['outcome']}" for x in v["executions"]],
                *v["notes"],
            ]
        )
    h("risks_and_questions")
    rq = s["risks_and_questions"]
    out += ["Risks:", ""]
    bullets(rq["risks"])
    out += ["Unanswered questions:", ""]
    bullets(rq["unanswered_questions"])
    return "\n".join(out).rstrip() + "\n"
