"""Root-cause analysis: ranked, evidence-backed hypotheses. Deterministic; it never calls a model.

Server hypotheses come from named rules over the stored analysis (and the reproduction outcome). Hypotheses proposed
by the host's LLM are untrusted input: their evidence references are validated against stored records, identifiers
they mention must literally appear in the cited evidence, they can never set their own status or confidence, and
they are capped at ``supported``. Only a rule-derived hypothesis can be ``confirmed``, and only when every explicit
criterion holds. "No root cause is established" is a normal, honest result.

Each hypothesis also gets a classification, derived from its rule and status (never declared): a confirmed defect
rule is ``confirmed_defect``; a supported business-outcome mismatch is ``probable_defect``; supported environment,
test-data and permission signals are ``environmental``, ``test_data`` and ``permission``; anything else, and every
host hypothesis, is ``unverified_hypothesis``.
"""

from __future__ import annotations

import re
from typing import Any

from coded_autonomous_qa.engines.context import EngineContext
from coded_autonomous_qa.investigation.analysis import EvidenceAnalyzer
from coded_autonomous_qa.investigation.models import (
    SIGNAL_CLASSES,
    Classification,
    EvidenceRef,
    FindingKind,
    Hypothesis,
    HypothesisStatus,
    Investigation,
)
from coded_autonomous_qa.investigation.signals import (
    PERMISSION_STATUSES,
    TEST_DATA_STATUSES,
    UNAVAILABLE_STATUSES,
    SignalMatcher,
    explain,
)
from coded_autonomous_qa.knowledge import NotFound
from coded_autonomous_qa.knowledge.models import ArtifactSource, stable_hash
from coded_autonomous_qa.safety.masking import mask_text

MAX_HOST_HYPOTHESES = 10
MAX_HOST_CARRIED = 20
MAX_REFS = 20
MAX_HAYSTACK_ARTIFACTS = 6
# Pseudo-kinds that anchor a hypothesis in time but are not independent evidence of its cause.
ANCHORS = frozenset({"step_result", "run_record", "capture_issue"})
STATUS_ORDER = {
    HypothesisStatus.CONFIRMED: 0,
    HypothesisStatus.SUPPORTED: 1,
    HypothesisStatus.UNVERIFIED: 2,
    HypothesisStatus.REJECTED: 3,
}
NOT_CAUSAL = frozenset({"no_anomaly_ui_state", "recurring_deterministic", "intermittent_or_environment"})
# Classification precedence for the investigation as a whole (first match wins).
CLASS_ORDER = [
    Classification.CONFIRMED_DEFECT,
    Classification.PROBABLE_DEFECT,
    Classification.PERMISSION,
    Classification.TEST_DATA,
    Classification.ENVIRONMENTAL,
    Classification.UNVERIFIED_HYPOTHESIS,
]
_IDENT = [
    re.compile(r"`([^`]{2,120})`"),
    re.compile(r'"([^"]{3,120})"'),
    re.compile(r"(?<![\w/])(/[\w.~%-]+(?:/[\w.~%{}:-]+)+)"),
    re.compile(r"\b([A-Z][A-Za-z0-9]*(?:Exception|Error))\b"),
    re.compile(r"\bHTTP\s+([1-5]\d\d)\b"),
]
#: Response statuses that point at the account, the test data or the environment rather than at the application.
_EXPLAINED_STATUSES = PERMISSION_STATUSES | TEST_DATA_STATUSES | UNAVAILABLE_STATUSES
_WINDOW_STATUS = re.compile(r"\(HTTP (\d{1,3})\)")
NEXT = {
    "http_failure_near_failing_step": (
        "Inspect how the failed request is handled server-side (backend log for its correlation id, response body) "
        "and re-run the reproduction to see whether the same request fails."
    ),
    "backend_log_correlated": "Read the matched backend log entries around the failing step and name the component.",
    "client_error_signal": "Open the cited console lines and relate each to the failing step's element or request.",
    "no_anomaly_ui_state": "Capture a DOM snapshot and trace for the failing step; check the locator and data.",
    "recurring_deterministic": "Treat the failure as deterministic; diagnose the first failing step, not retries.",
    "intermittent_or_environment": "Reproduce again under a fresh approval and compare timing, data and environment.",
    "business_outcome_mismatch": (
        "Query the business record the check names (read-only) and the server log for the action; find where the "
        "application acknowledged the action without producing its business result."
    ),
    "permission_signal": (
        "Check the actor's role and permissions in the environment and the login used; the refusal may be correct "
        "for this account rather than a defect."
    ),
    "test_data_signal": (
        "Check the test data (uniqueness, format, leftovers from earlier runs) and re-run with fresh scenario data."
    ),
    "environment_signal": (
        "Check the environment's health (service status, connectivity, recent deployments) and re-run when stable."
    ),
}


class RootCauseAnalyzer:
    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx
        self.repo = ctx.repo

    # ------------------------------------------------------------------ entry point
    def analyse(
        self,
        inv: Investigation,
        analysis: dict[str, Any],
        reproduction: dict[str, Any] | None,
        host_inputs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        outcome = reproduction.get("outcome") if reproduction else None
        repro_run = reproduction.get("run_id") if reproduction else None
        allowed = self._allowed_runs(inv, analysis, repro_run)
        findings = analysis.get("findings", [])
        cases = self._server_cases(findings, analysis, outcome, repro_run, self._matcher(inv))
        hypotheses: list[Hypothesis] = []
        for case in cases:
            hypotheses.append(self._build(case, outcome, repro_run, host=False, allowed=allowed))
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for n, raw in enumerate(host_inputs):
            problem, case = self._host_case(raw, analysis, allowed)
            if problem:
                rejected.append(
                    {"index": n, "reason": problem, "description": mask_text(str(raw.get("description", ""))[:200])}
                )
                continue
            accepted.append(raw)
            hypotheses.append(self._build(case, outcome, repro_run, host=True, allowed=allowed))
        ranked = sorted(hypotheses, key=lambda h: (STATUS_ORDER[h.status], -h.score.get("total", 0), h.id))
        confirmed = [h.id for h in ranked if h.status is HypothesisStatus.CONFIRMED]
        overall = overall_classification(ranked)
        return {
            "analysis_record_id": analysis.get("record_id"),
            "reproduction_outcome": outcome,
            "reproduction_run_id": repro_run,
            "hypotheses": [h.model_dump(mode="json") for h in ranked],
            "host_inputs": accepted,
            "rejected_host_input": rejected,
            "root_cause_established": bool(confirmed),
            "classification": overall["classification"],
            "classification_basis": overall["basis"],
            "competing_classifications": overall["competing"],
            "confirmed": confirmed,
            "statement": (
                "A hypothesis met every confirmation criterion."
                if confirmed
                else "No root cause is established. The hypotheses below are candidates ranked by the evidence; "
                "none is a finding of fact."
            ),
            "missing_evidence": analysis.get("missing_evidence", []),
            "summary": {
                "hypotheses": len(ranked),
                "by_status": {s.value: sum(1 for h in ranked if h.status is s) for s in HypothesisStatus},
                "host_accepted": len(accepted),
                "host_rejected": len(rejected),
                "classification": overall["classification"],
            },
        }

    # ------------------------------------------------------------------ server rules
    def _matcher(self, inv: Investigation) -> SignalMatcher:
        """Built-in signals plus those declared for the defect's application."""
        try:
            app_id = self.repo.get_defect(inv.defect_id).app_id
        except NotFound:
            app_id = None
        return SignalMatcher(self.repo.list_failure_signals(app_id) if app_id else [])

    def _server_cases(
        self,
        findings: list[dict[str, Any]],
        analysis: dict[str, Any],
        outcome: str | None,
        repro_run: str | None,
        matcher: SignalMatcher,
    ) -> list[dict[str, Any]]:
        def refs_of(items: list[dict[str, Any]]) -> list[EvidenceRef]:
            seen: dict[tuple[str, str, str | None], EvidenceRef] = {}
            for f in items:
                for r in f.get("refs", []):
                    ref = EvidenceRef.model_validate(r)
                    seen.setdefault((ref.type, ref.id, ref.locator), ref)
            return list(seen.values())[:MAX_REFS]

        by_rule: dict[str, list[dict[str, Any]]] = {}
        for f in findings:
            if f.get("rule") and f.get("trust") != "host_supplied":
                by_rule.setdefault(f["rule"], []).append(f)
        facts = [f for f in findings if f["kind"] == FindingKind.OBSERVED_FACT.value]
        client = [f for f in facts if f["statement"].startswith("console line")]
        netlog = [f for f in facts if f["statement"].startswith("network line")]
        cases: list[dict[str, Any]] = []

        def add(rule: str, desc: str, items: list[dict[str, Any]], extra: list[EvidenceRef] | None = None) -> None:
            cases.append(
                {"rule": rule, "description": desc, "supporting": refs_of(items) + (extra or []), "origin": "server"}
            )

        if g := by_rule.get("failed_request_in_failing_step_window"):
            shown = "; ".join(f["statement"] for f in g[:3])
            add(
                "http_failure_near_failing_step",
                f"A request that failed while the failing step ran is a candidate cause. {shown}",
                g,
            )
        if g := by_rule.get("backend_log_matches_correlation_id"):
            shown = "; ".join(f["statement"] for f in g[:3])
            add(
                "backend_log_correlated",
                f"Backend log entries correlate with this execution's ids and may show the failing component. {shown}",
                g,
            )
        http = next((c for c in cases if c["rule"] == "http_failure_near_failing_step"), None)
        backend = next((c for c in cases if c["rule"] == "backend_log_correlated"), None)
        if http and backend:  # two independent captures describing the same execution corroborate each other
            for mine, other in ((http, backend), (backend, http)):
                have = {(r.type, r.id, r.locator) for r in mine["supporting"]}
                mine["supporting"] += [
                    r for r in other["supporting"] if r.type == "artifact" and (r.type, r.id, r.locator) not in have
                ]
                mine["description"] += " Corroborated by an independent capture of the same execution."
        if client or netlog:
            shown = "; ".join(f["statement"] for f in (client + netlog)[:3])
            add(
                "client_error_signal",
                f"Browser-side errors were logged during the execution and are candidate causes. {shown}",
                client + netlog,
            )
        has_signal = any(c["rule"] != "no_anomaly_ui_state" for c in cases)
        observed_kinds = {i["kind"] for i in analysis.get("inventory", []) if i.get("verification") == "ok"}
        failing = by_rule.get("failing_step", [])
        if failing and not has_signal and {"har", "console_log"} & observed_kinds:
            add(
                "no_anomaly_ui_state",
                "The failing step failed with no failed request and no console error in the captured evidence; a "
                "UI-state, data or locator problem is a candidate. This rests on the absence of signals in the "
                "evidence "
                "that was captured, which is weaker than evidence of a cause.",
                failing,
            )
        if g := by_rule.get("recurring_identical_failure"):
            add(
                "recurring_deterministic",
                ("The same failure recurs across executions, so a deterministic cause is more likely."),
                g,
            )
        cases += self._business_cases(findings, analysis, by_rule, outcome, repro_run, refs_of, matcher)
        explained = _explained_by_status(by_rule.get("failed_request_in_failing_step_window", []))
        for case in cases:
            case["explained_by_status"] = explained and case["rule"] not in SIGNAL_CLASSES
        if outcome == "not_reproduced" and repro_run:
            cases.append(
                {
                    "rule": "intermittent_or_environment",
                    "description": (
                        "The failure did not recur in an isolated reproduction; a timing, data or environment "
                        "dependence is a candidate."
                    ),
                    "supporting": [EvidenceRef(type="run", id=repro_run)],
                    "origin": "server",
                }
            )
        return cases

    def _business_cases(
        self,
        findings: list[dict[str, Any]],
        analysis: dict[str, Any],
        by_rule: dict[str, list[dict[str, Any]]],
        outcome: str | None,
        repro_run: str | None,
        refs_of: Any,
        matcher: SignalMatcher,
    ) -> list[dict[str, Any]]:
        """Business-outcome mismatch and the signals that explain a failure without an application defect."""
        cases: list[dict[str, Any]] = []
        business = analysis.get("business") or {}
        anchor = [EvidenceRef(type="step", id=business["anchor_step_id"])] if business.get("anchor_step_id") else []
        failing = by_rule.get("failing_step", [])
        if failing:
            anchor = (
                [EvidenceRef(type="step", id=analysis["failing_step_id"])] if analysis.get("failing_step_id") else []
            )
        trusted = [f for f in findings if f.get("trust") != "host_supplied" and f["kind"] != FindingKind.UNKNOWN.value]

        if g := by_rule.get("business_check_failed"):
            shown = "; ".join(f["statement"] for f in g[:3])
            cases.append(
                {
                    "rule": "business_outcome_mismatch",
                    "description": "The application did not produce the expected business result, as checked by the "
                    f"server itself. {shown}",
                    "supporting": refs_of(g) + anchor,
                    "origin": "server",
                }
            )

        expects_refusal = bool(business.get("expects_refusal"))
        if not expects_refusal:  # a refusal the scenario expects is the correct behaviour, not a signal
            hits = matcher.match(trusted, "permission")
            if hits:
                cases.append(
                    {
                        "rule": "permission_signal",
                        "description": "The application refused the action for this account (an authorization "
                        f"response or refusal message) where no refusal was expected. {explain(hits)}",
                        "supporting": refs_of([h.finding for h in hits]),
                        "origin": "server",
                    }
                )

        hits = matcher.match(trusted, "test_data")
        if hits:
            cases.append(
                {
                    "rule": "test_data_signal",
                    "description": "Conflict or validation responses, or messages about duplicate, non-unique or "
                    f"invalid data appeared; the test data may be the cause rather than the application. "
                    f"{explain(hits)}",
                    "supporting": refs_of([h.finding for h in hits]),
                    "origin": "server",
                }
            )

        signalled = matcher.match(trusted, "environmental")
        five = matcher.server_errors(trusted)
        env_ids = {id(h.finding) for h in signalled}
        cluster = [f for f in five if id(f) not in env_ids] if len(five) >= 2 else []
        env = [h.finding for h in signalled] + cluster
        extra: list[EvidenceRef] = []
        if outcome == "setup_failed" and repro_run:
            extra.append(EvidenceRef(type="run", id=repro_run, locator="reproduction setup failed"))
        if env or extra:
            issues = [
                EvidenceRef.model_validate(r)
                for t in analysis.get("timeline", []) + analysis.get("untimed", [])
                if t.get("source") == "capture_issue"
                for r in t.get("refs", [])
            ][:5]
            parts = []
            if signalled:
                parts.append("connection errors or unavailable responses")
            if len(five) >= 2:
                parts.append(f"{len(five)} server errors (HTTP 5xx)")
            if extra:
                parts.append("the reproduction could not be set up")
            shown = "; ".join([explain(signalled)] + [f["statement"] for f in cluster[: max(0, 3 - len(signalled))]])
            shown = shown.strip("; ")
            cases.append(
                {
                    "rule": "environment_signal",
                    "description": f"The environment showed {', '.join(parts)}; an environment problem is a "
                    f"candidate rather than an application defect. {shown}".strip(),
                    "supporting": refs_of(env) + extra + issues,
                    "origin": "server",
                }
            )
        return cases

    # ------------------------------------------------------------------ host input
    def _host_case(
        self, raw: dict[str, Any], analysis: dict[str, Any], allowed: set[str]
    ) -> tuple[str | None, dict[str, Any]]:
        try:
            description = str(raw["description"]).strip()
            if not description or len(description) > 1000:
                return "description must be 1-1000 characters", {}
            sup = [EvidenceRef.model_validate(r) for r in raw.get("supporting_refs", [])][:MAX_REFS]
            con = [EvidenceRef.model_validate(r) for r in raw.get("contradicting_refs", [])][:MAX_REFS]
        except (KeyError, TypeError, ValueError) as exc:
            return f"malformed hypothesis: {type(exc).__name__}", {}
        unknown = set(raw) - {"description", "supporting_refs", "contradicting_refs", "next_action"}
        if unknown:  # a host may not set status, confidence, rule or score
            return f"fields not accepted from the host: {sorted(unknown)}", {}
        for ref in sup + con:
            if why := self._ref_problem(ref, analysis, allowed):
                return why, {}
        description = mask_text(description)
        missing = [i for i in self._identifiers(description) if not self._appears(i, sup, analysis)]
        if missing:
            return f"identifier(s) not found in the cited evidence: {missing[:3]}", {}
        return None, {
            "rule": None,
            "description": description,
            "supporting": sup,
            "contradicting": con,
            "origin": "host",
            "next_action": mask_text(str(raw.get("next_action") or ""))[:400],
        }

    @staticmethod
    def _identifiers(text: str) -> list[str]:
        found: list[str] = []
        for rx in _IDENT:
            found += [m if isinstance(m, str) else m[0] for m in rx.findall(text)]
        return list(dict.fromkeys(found))

    def _appears(self, ident: str, refs: list[EvidenceRef], analysis: dict[str, Any]) -> bool:
        cited = {(r.type, r.id) for r in refs}
        hay = [analysis.get("failing_error") or ""]
        for f in analysis.get("findings", []):
            if any((r["type"], r["id"]) in cited for r in f.get("refs", [])):
                hay.append(f["statement"])
        for t in (*analysis.get("timeline", []), *analysis.get("untimed", [])):
            if any((r["type"], r["id"]) in cited for r in t.get("refs", [])):
                hay.append(t["summary"])
        if any(ident in h for h in hay):
            return True
        reader = EvidenceAnalyzer(self.ctx)
        for ref in [r for r in refs if r.type == "artifact"][:MAX_HAYSTACK_ARTIFACTS]:
            try:
                art = self.repo.get_artifact(ref.id)
            except NotFound:
                continue
            if art.source is ArtifactSource.HOST:
                continue  # host-supplied content cannot vouch for a host-supplied claim
            got = reader._read(art)
            if got and ident in got[0]:
                return True
        return False

    def _allowed_runs(self, inv: Investigation, analysis: dict[str, Any], repro_run: str | None) -> set[str]:
        runs = {r for r in (inv.run_id, repro_run) if r}
        runs |= {o["run_id"] for o in analysis.get("occurrence_comparison", [])}
        return runs

    def _ref_problem(self, ref: EvidenceRef, analysis: dict[str, Any], allowed: set[str]) -> str | None:
        try:
            if ref.type == "artifact":
                art = self.repo.get_artifact(ref.id)
                linked = {a.id for a in self.repo.list_defect_artifacts(analysis["target"]["defect_id"])}
                if art.run_id not in allowed and art.id not in linked:
                    return f"artifact {ref.id} does not belong to this investigation"
            elif ref.type == "run":
                if ref.id not in allowed:
                    return f"run {ref.id} does not belong to this investigation"
            elif ref.type == "outcome":
                if self.repo.get_business_outcome(ref.id).run_id not in allowed:
                    return f"business outcome {ref.id} does not belong to this investigation"
            elif ref.type == "step":
                if not any(r.step_id == ref.id for run in allowed for r in self.repo.list_step_results(run)):
                    return f"step {ref.id} has no result in this investigation's runs"
            else:  # issue: only ids the analysis itself cited
                cited = {(r["type"], r["id"]) for f in analysis.get("findings", []) for r in f.get("refs", [])}
                if ("issue", ref.id) not in cited:
                    return f"issue {ref.id} is not part of this investigation's analysis"
        except NotFound:
            return f"{ref.type} {ref.id} does not exist"
        return None

    # ------------------------------------------------------------------ scoring and status
    def _kind(self, ref: EvidenceRef) -> tuple[str, bool]:
        """(evidence kind, server-captured?) of a reference."""
        if ref.type == "artifact":
            try:
                art = self.repo.get_artifact(ref.id)
            except NotFound:
                return "missing", False
            return art.kind.value, art.source is not ArtifactSource.HOST
        if ref.type == "outcome":  # one evidence kind per source the server read (database, HAR, log, UI)
            try:
                o = self.repo.get_business_outcome(ref.id)
            except (NotFound, KeyError):
                return "missing", False
            check = next((c for c in o.checks if ref.locator == f"check {c.check_id}"), None)
            if check is None:
                return "business_outcome", True
            kind = {"api_har": "har", "backend_log": "backend_log"}.get(
                check.source.value, f"business_{check.source.value}"
            )
            return kind, check.verification.value == "independently_verified"
        return {"step": "step_result", "run": "run_record", "issue": "capture_issue"}[ref.type], True

    def _build(
        self, case: dict[str, Any], outcome: str | None, repro_run: str | None, *, host: bool, allowed: set[str]
    ) -> Hypothesis:
        rule = case["rule"]
        supporting: list[EvidenceRef] = list(case["supporting"])
        contradicting: list[EvidenceRef] = list(case.get("contradicting", []))
        missing: list[str] = []
        if repro_run and rule != "intermittent_or_environment":
            if outcome == "reproduced":
                supporting.append(EvidenceRef(type="run", id=repro_run, locator="reproduction"))
            elif outcome == "not_reproduced":
                contradicting.append(EvidenceRef(type="run", id=repro_run, locator="reproduction"))
        if outcome is None:
            missing.append("No reproduction was attempted; the failure has not been shown to recur.")
        elif outcome not in ("reproduced", "not_reproduced"):
            missing.append(f"The reproduction was {outcome}; it neither supports nor contradicts this hypothesis.")
        if not supporting:
            missing.append("No evidence was cited for this hypothesis.")
        kinds: set[str] = set()
        trusted_support = False
        for ref in supporting:
            kind, trusted = self._kind(ref)
            if trusted:
                trusted_support = True
                if kind not in ANCHORS:
                    kinds.add(kind)
        reproduced = outcome == "reproduced" and bool(repro_run)
        has_step_anchor = any(r.type == "step" for r in supporting) or rule in {
            "http_failure_near_failing_step",
            "backend_log_correlated",
        }
        total = 2 * len(kinds) + (3 if reproduced else 0) - 3 * len(contradicting)
        confidence = "high" if total >= 8 and not contradicting else "medium" if total >= 4 else "low"
        criteria = {
            "claim_derived_by_rule": not host and rule not in NOT_CAUSAL,
            "reproduced_in_isolated_run": reproduced,
            "two_independent_evidence_kinds": len(kinds) >= 2,
            "correlated_with_failing_step": has_step_anchor,
            "no_unresolved_contradiction": not contradicting,
            "not_explained_by_response_status": not case.get("explained_by_status"),
        }
        if all(criteria.values()):
            status = HypothesisStatus.CONFIRMED
        elif contradicting and len(contradicting) >= max(1, len(supporting)):
            status = HypothesisStatus.REJECTED
        elif supporting and trusted_support and not contradicting:
            status = HypothesisStatus.SUPPORTED
        else:
            status = HypothesisStatus.UNVERIFIED
        if not host and rule == "intermittent_or_environment" and status is HypothesisStatus.CONFIRMED:
            status = HypothesisStatus.SUPPORTED  # unreachable by criteria; kept as an explicit guard
        reason = (
            f"score {total}: {len(kinds)} independent evidence kind(s) {sorted(kinds)}"
            f"{', reproduced in an isolated run' if reproduced else ''}"
            f"{f', {len(contradicting)} contradicting reference(s)' if contradicting else ''}."
            f"{' Proposed by the host; it cannot exceed supported.' if host else ''}"
        )
        failed = [k for k, v in criteria.items() if not v]
        if failed and status is not HypothesisStatus.CONFIRMED:
            reason += f" Not confirmed: {', '.join(failed)}."
        classification = _classify(rule, status, host)
        return Hypothesis(
            id="hyp_" + stable_hash([rule, case["description"], host])[:12],
            description=case["description"][:1000],
            origin="host" if host else "server",
            rule=rule,
            supporting=supporting[:MAX_REFS],
            contradicting=contradicting[:MAX_REFS],
            missing_evidence=missing,
            confidence=confidence,
            confidence_reason=reason,
            score={
                "total": total,
                "independent_kinds": sorted(kinds),
                "reproduced": reproduced,
                "contradictions": len(contradicting),
            },
            next_action=case.get("next_action")
            or NEXT.get(rule or "", "Collect the evidence that would confirm or reject this."),
            status=status,
            criteria=criteria,
            classification=classification,
        )


def _explained_by_status(window: list[dict[str, Any]]) -> bool:
    """Every request that failed during the failing step has a status with its own explanation."""
    statuses = [int(found[-1]) for f in window if (found := _WINDOW_STATUS.findall(f.get("statement", "")))]
    return bool(statuses) and all(s in _EXPLAINED_STATUSES for s in statuses)


def _classify(rule: str | None, status: HypothesisStatus, host: bool) -> Classification:
    """Derived from the rule and status only; the host can never raise it."""
    held = status in (HypothesisStatus.SUPPORTED, HypothesisStatus.CONFIRMED)
    if host or rule is None or not held:
        return Classification.UNVERIFIED_HYPOTHESIS
    if rule in SIGNAL_CLASSES:
        return SIGNAL_CLASSES[rule]
    if status is HypothesisStatus.CONFIRMED and rule not in NOT_CAUSAL:
        return Classification.CONFIRMED_DEFECT
    if rule == "business_outcome_mismatch":
        return Classification.PROBABLE_DEFECT
    return Classification.UNVERIFIED_HYPOTHESIS


def overall_classification(hypotheses: list[Hypothesis]) -> dict[str, Any]:
    """The investigation's classification: the strongest one any hypothesis earned, with the others that compete."""
    earned = {h.classification for h in hypotheses}
    top = next(c for c in CLASS_ORDER if c in earned or c is Classification.UNVERIFIED_HYPOTHESIS)
    basis = [h.id for h in hypotheses if h.classification is top and top is not Classification.UNVERIFIED_HYPOTHESIS]
    competing = sorted(c.value for c in earned if c not in (top, Classification.UNVERIFIED_HYPOTHESIS))
    return {"classification": top.value, "basis": basis, "competing": competing}
