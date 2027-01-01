"""Evidence intelligence: inventory, chronological timeline and classified findings for one investigation.

Read-only. It only reads stored, hash-verified artifacts and existing records, applies named deterministic rules,
and never states more than the evidence shows. Pixels (screenshots, video) are inventoried but not interpreted.
Everything that reaches a finding or the timeline is bounded in size and passed through the redaction layer again.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from coded_autonomous_qa.engines.context import EngineContext
from coded_autonomous_qa.evidence.backend_logs import parse_timestamp
from coded_autonomous_qa.evidence.completeness import INCOMPLETE, case_completeness
from coded_autonomous_qa.evidence.redaction import Redactor
from coded_autonomous_qa.investigation.models import (
    EvidenceRef,
    Finding,
    FindingKind,
    Investigation,
    MissingEvidence,
    TimelineEntry,
)
from coded_autonomous_qa.knowledge.models import (
    Artifact,
    ArtifactSource,
    EvidenceKind,
    StepResult,
    StepStatus,
    TestCase,
)
from coded_autonomous_qa.safety.masking import mask_text

MAX_TEXT_BYTES = 256 * 1024
MAX_HAR_BYTES = 8 * 1024 * 1024
MAX_LINE = 300
MAX_FACTS_PER_SOURCE = 10
MAX_TIMELINE = 400
SLACK = timedelta(seconds=1)  # step timestamps have one-second resolution

IMPACT = {
    "video": "The visual sequence of the failure is not available to cross-check the logs.",
    "playwright_trace": "No step-by-step action/DOM trace: timing and element state at the failure are unverified.",
    "har": "Request/response timing and status cannot be correlated to the failing step.",
    "console_log": "Browser-side errors around the failure are unknown.",
    "network_log": "Failed requests around the failure are unknown.",
    "dom_snapshot": "The page state at the end of the test case cannot be inspected.",
    "screenshot": "No image of the page at the failing step.",
    "backend_log": "Server-side events cannot be correlated; a backend cause can be neither supported nor ruled out.",
    "environment_metadata": "Engine, browser and correlation ids of the execution are unknown.",
    "reproduction_steps": "There is no recorded reproduction recipe for the failed case.",
}


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _iso(ts: datetime | None) -> str | None:
    return ts.astimezone(UTC).isoformat(timespec="milliseconds") if ts else None


class EvidenceAnalyzer:
    def __init__(self, ctx: EngineContext) -> None:
        self.ctx, self.repo, self.store = ctx, ctx.repo, ctx.artifacts
        self.redactor = Redactor()
        self.findings: list[Finding] = []
        self.timeline: list[tuple[datetime | None, int, TimelineEntry]] = []
        self.notes: list[str] = []
        self.business: dict[str, Any] | None = None

    # ------------------------------------------------------------------ entry point
    def analyse(self, inv: Investigation) -> tuple[dict[str, Any], dict[str, Any]]:
        """Returns (record payload, idempotency key). Raises only for programming errors; missing or unreadable
        evidence becomes ``unknown`` findings."""
        defect = self.repo.get_defect(inv.defect_id)
        if not inv.run_id:
            self._unknown(
                "The defect has no recorded execution, so there is no execution evidence to analyse.",
                "Nothing can be correlated; reproduction is the only way to produce evidence.",
            )
            return self._payload(inv, defect, [], None, [], {}, {"defect": defect.id}), {"defect": defect.id}

        run = self.repo.get_run(inv.run_id)
        results = [r for r in self.repo.list_step_results(inv.run_id) if inv.test_case_id in (None, r.test_case_id)]
        tc = self._test_case(inv.test_case_id or (results[0].test_case_id if results else None))
        artifacts = [  # a report the server generated earlier is output, never evidence
            a
            for a in self.repo.list_artifacts(run_id=inv.run_id, test_case_id=inv.test_case_id)
            if a.kind is not EvidenceKind.INVESTIGATION_REPORT
        ]
        inventory = [self._inventory(a) for a in artifacts]
        usable = [a for a, i in zip(artifacts, inventory, strict=True) if i["verification"] == "ok"]
        for a, i in zip(artifacts, inventory, strict=True):
            if i["verification"] != "ok":
                self._unknown(
                    f"Artifact {a.id} ({a.kind.value}) failed integrity verification ({i['verification']}); not used.",
                    "Its content cannot be trusted; findings that would rely on it are not made.",
                    [EvidenceRef(type="artifact", id=a.id)],
                )
        completeness = (
            case_completeness(self.ctx.settings, self.repo, self.store, inv.run_id, inv.test_case_id)
            if inv.test_case_id
            else {}
        )
        order = {s.id: i for i, s in enumerate(tc.steps)} if tc else {}
        results.sort(key=lambda r: order.get(r.step_id, 10_000))
        failing = next((r for r in results if r.status is StepStatus.FAILED), None) or next(
            (r for r in results if r.status is StepStatus.BLOCKED), None
        )
        window = self._failing_window(run.created_at, results, failing)

        self._run_entries(run)
        self._step_entries(tc, results, usable, failing)
        outcome = self._business_outcome(inv)
        if tc is not None and outcome is not None:
            self._business(tc, outcome, results)
        by_kind: dict[EvidenceKind, list[Artifact]] = {}
        for a in usable:
            by_kind.setdefault(a.kind, []).append(a)
        meta, meta_captured = self._environment(by_kind)
        for a in by_kind.get(EvidenceKind.CONSOLE_LOG, []):
            self._log_lines(a, "console", ("error", "uncaught", "severe"))
        for a in by_kind.get(EvidenceKind.NETWORK_LOG, []):
            self._log_lines(a, "network", ("severe",), markers=("-> HTTP 4", "-> HTTP 5", "(failed", "net::"))
        for a in by_kind.get(EvidenceKind.HAR, []):
            self._har(a, window, failing)
        ids = [str(i) for i in meta.get("correlation_ids", []) if i]
        for a in by_kind.get(EvidenceKind.BACKEND_LOG, []):
            self._backend(a, ids, meta_ref=by_kind.get(EvidenceKind.ENVIRONMENT_METADATA, []))
        for issue in self.repo.list_capture_issues(inv.run_id, inv.test_case_id):
            self._add_time(
                _when(issue.created_at),
                TimelineEntry(
                    at=_iso(_when(issue.created_at)),
                    source="capture_issue",
                    kind=issue.stage,
                    summary=self._clean(f"capture issue ({issue.stage}): {issue.message}"),
                    refs=[EvidenceRef(type="issue", id=issue.id)],
                ),
            )
        comparison = self._occurrences(defect, inv, failing)
        missing = self._missing(completeness)
        self._standing_unknowns(by_kind)
        payload = self._payload(
            inv, defect, inventory, failing, missing, completeness, meta_captured, comparison, run.outcome
        )
        key = {
            "defect": defect.id,
            "run": inv.run_id,
            "case": inv.test_case_id,
            "artifacts": sorted((a.id, a.sha256) for a in artifacts),
            "steps": [(r.step_id, r.status.value, r.error, r.recorded_at) for r in results],
            "occurrences": [(o.run_id, o.test_case_id, o.step_id) for o in defect.occurrences],
            "business_outcome": [outcome.id, outcome.verdict.value, outcome.evaluated_at] if outcome else None,
        }
        return payload, key

    # ------------------------------------------------------------------ pieces
    def _payload(
        self,
        inv: Investigation,
        defect: Any,
        inventory: list[dict[str, Any]],
        failing: StepResult | None,
        missing: list[MissingEvidence],
        completeness: dict[str, Any],
        environment: dict[str, str],
        comparison: list[dict[str, Any]] | None = None,
        outcome: str | None = None,
    ) -> dict[str, Any]:
        dated = sorted((t for t in self.timeline if t[0] is not None), key=lambda t: (t[0], t[1]))
        untimed = [t[2] for t in self.timeline if t[0] is None]
        timeline = [t[2] for t in dated]
        counts = {k.value: sum(1 for f in self.findings if f.kind is k) for k in FindingKind}
        return {
            "target": {"defect_id": defect.id, "run_id": inv.run_id, "test_case_id": inv.test_case_id},
            "run_outcome": outcome,
            "environment": environment,
            "failing_step_id": failing.step_id if failing else None,
            "failing_error": self._clean(failing.error or "") if failing else None,
            "inventory": inventory,
            "completeness": {k: completeness.get(k) for k in ("complete", "incomplete_kinds", "kinds") if completeness},
            "timeline": [t.model_dump(mode="json") for t in timeline[:MAX_TIMELINE]],
            "untimed": [t.model_dump(mode="json") for t in untimed[:MAX_TIMELINE]],
            "timeline_truncated": len(timeline) > MAX_TIMELINE or len(untimed) > MAX_TIMELINE,
            "findings": [f.model_dump(mode="json") for f in self.findings],
            "missing_evidence": [m.model_dump(mode="json") for m in missing],
            "occurrence_comparison": comparison or [],
            "business": self.business,
            "summary": {
                "findings": counts,
                "artifacts": len(inventory),
                "usable_artifacts": sum(1 for i in inventory if i["verification"] == "ok"),
                "timeline_entries": len(timeline),
                "untimed_entries": len(untimed),
                "missing_kinds": [m.kind for m in missing if m.affects_conclusions],
                "usable_evidence": counts["observed_fact"] + counts["inference"],
            },
        }

    def _inventory(self, a: Artifact) -> dict[str, Any]:
        return {
            "artifact_id": a.id,
            "kind": a.kind.value,
            "sha256": a.sha256,
            "size_bytes": a.size_bytes,
            "step_id": a.step_id,
            "source": a.source.value,
            "capture_engine": a.capture_engine,
            "redacted": a.redacted,
            "verification": self.store.verify(a)["status"],
            "interpreted": a.kind not in (EvidenceKind.SCREENSHOT, EvidenceKind.VIDEO),
        }

    def _test_case(self, tc_id: str | None) -> TestCase | None:
        if not tc_id:
            return None
        try:
            return self.repo.get_test_case(tc_id)
        except Exception:
            self.notes.append(f"test case {tc_id} is not in the knowledge base")
            return None

    @staticmethod
    def _failing_window(
        run_start: str, results: list[StepResult], failing: StepResult | None
    ) -> tuple[datetime | None, datetime | None]:
        if failing is None:
            return None, None
        end = _when(failing.recorded_at)
        start = _when(run_start)
        for r in results:
            if r is failing:
                break
            if r.recorded_at and (t := _when(r.recorded_at)):
                start = t
        return (start - SLACK if start else None), (end + SLACK if end else None)

    def _clean(self, text: str, limit: int = MAX_LINE) -> str:
        return mask_text(self.redactor.text(text))[:limit]

    def _add_time(self, at: datetime | None, entry: TimelineEntry, rank: int = 5) -> None:
        self.timeline.append((at, rank, entry))

    def _unknown(self, statement: str, impact: str, refs: list[EvidenceRef] | None = None) -> None:
        self.findings.append(
            Finding(
                kind=FindingKind.UNKNOWN, statement=statement[:1200], impact=impact, refs=refs or [], trust="derived"
            )
        )

    def _fact(
        self,
        statement: str,
        refs: list[EvidenceRef],
        art: Artifact | None = None,
        rule: str | None = None,
        http_status: int | None = None,
    ) -> Finding:
        """Server-captured content is a fact about what the artifact contains; host-supplied content is never
        promoted above an inference."""
        host = art is not None and art.source is ArtifactSource.HOST
        if art is not None and host:
            f = Finding(
                kind=FindingKind.INFERENCE,
                statement=f"Host-supplied {art.kind.value} contains: {statement}"[:1200],
                refs=refs,
                rule="host_supplied_content",
                trust="host_supplied",
                http_status=http_status,
            )
        else:
            f = Finding(
                kind=FindingKind.OBSERVED_FACT,
                statement=statement[:1200],
                refs=refs,
                rule=rule,
                http_status=http_status,
            )
        self.findings.append(f)
        return f

    def _read(self, a: Artifact, limit: int = MAX_TEXT_BYTES) -> tuple[str, bool] | None:
        try:
            _, path = self.store.open_path(a.id, verify=True)
            with path.open("rb") as fh:
                raw = fh.read(limit + 1)
        except Exception as exc:
            self._unknown(
                f"Artifact {a.id} ({a.kind.value}) could not be read: {type(exc).__name__}.",
                IMPACT.get(a.kind.value, "Its content is unavailable."),
                [EvidenceRef(type="artifact", id=a.id)],
            )
            return None
        return raw[:limit].decode("utf-8", errors="replace"), len(raw) > limit

    def _environment(self, by_kind: dict[EvidenceKind, list[Artifact]]) -> tuple[dict[str, Any], dict[str, str]]:
        """The execution's metadata, and the part of it the server itself captured, fit to be reported."""
        meta: dict[str, Any] = {}
        captured: dict[str, str] = {}
        ids: list[Any] = []
        for a in by_kind.get(EvidenceKind.ENVIRONMENT_METADATA, []):
            if (got := self._read(a)) is None:
                continue
            try:
                data = json.loads(got[0])
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if isinstance(found := data.get("correlation_ids"), list):
                ids += found
            for k, v in data.items():
                meta.setdefault(k, v)
                if a.source is not ArtifactSource.HOST and isinstance(v, (str, int, float, bool)):
                    captured.setdefault(str(k), self._clean(str(v), 200))
        if ids:
            meta["correlation_ids"] = list(dict.fromkeys(str(i) for i in ids))
        return meta, captured

    # ------------------------------------------------------------------ timeline sources
    def _run_entries(self, run: Any) -> None:
        refs = [EvidenceRef(type="run", id=run.id)]
        if t := _when(run.created_at):
            self._add_time(
                t,
                TimelineEntry(at=_iso(t), source="run", kind="started", summary=f"run {run.id} started", refs=refs),
                0,
            )
        if t := _when(run.finished_at):
            self._add_time(
                t,
                TimelineEntry(
                    at=_iso(t), source="run", kind="finished", summary=f"run finished: {run.outcome}", refs=refs
                ),
                9,
            )

    def _step_entries(
        self, tc: TestCase | None, results: list[StepResult], arts: list[Artifact], failing: StepResult | None
    ) -> None:
        steps = {s.id: s for s in tc.steps} if tc else {}
        shots = {a.step_id: a for a in arts if a.kind is EvidenceKind.SCREENSHOT and a.step_id}
        for i, r in enumerate(results, 1):
            s = steps.get(r.step_id)
            what = self._clean(f"{s.action.value} {s.target or ''} {s.value or ''}".strip()) if s else r.step_id
            refs = [EvidenceRef(type="step", id=r.step_id)]
            if r.step_id in shots:
                refs.append(EvidenceRef(type="artifact", id=shots[r.step_id].id))
            err = f": {self._clean(r.error)}" if r.error else ""
            at = _when(r.recorded_at)
            self._add_time(
                at,
                TimelineEntry(
                    at=_iso(at),
                    source="step",
                    kind=r.status.value,
                    summary=f"step {i} {what} -> {r.status.value}{err}",
                    refs=refs,
                ),
                3,
            )
            if r is failing:
                self._fact(
                    f"Step {i} ({what}) was recorded as {r.status.value}"
                    + (f" with error: {self._clean(r.error)}" if r.error else ""),
                    [EvidenceRef(type="step", id=r.step_id)],
                    rule="failing_step",
                )

    # ------------------------------------------------------------------ business outcome
    def _business_outcome(self, inv: Investigation) -> Any:
        if not (inv.run_id and inv.test_case_id):
            return None
        return next(
            (o for o in self.repo.list_business_outcomes(inv.run_id) if o.test_case_id == inv.test_case_id), None
        )

    def _business(self, tc: TestCase, outcome: Any, results: list[StepResult]) -> None:
        """The case's business outcome as evidence. A check the server decided itself (independently verified) is a
        fact about the application; a host-reported one is an inference; an undecided one is an unknown."""
        ctx = tc.context
        anchor = (ctx.get("attempt_step_ids") or [None])[-1] or (tc.steps[-1].id if tc.steps else None)
        if anchor not in {r.step_id for r in results}:
            anchor = None
        process = None
        if ctx.get("process_id"):
            try:
                process = self.repo.get_process(ctx["process_id"], ctx.get("process_version"))
            except Exception:
                self.notes.append(f"process {ctx['process_id']} is not in the knowledge base")
        step_names = {st.id: st.name for st in process.steps} if process else {}
        actor = None
        if ctx.get("actor_id") and process is not None:
            actor = next((a.name for a in self.repo.list_actors(process.app_id) if a.id == ctx["actor_id"]), None)
        rules = []
        for rid in tc.rule_ids[:MAX_FACTS_PER_SOURCE]:
            try:
                rule = self.repo.get_rule(rid)
            except Exception:
                continue
            rules.append({"id": rule.id, "statement": self._clean(rule.statement, 200), "status": rule.status.value})
        rejected = []
        for c in outcome.checks:
            ref = [EvidenceRef(type="outcome", id=outcome.id, locator=f"check {c.check_id}")]
            ref += [EvidenceRef(type="artifact", id=a) for a in c.evidence_refs[:3]]
            text = (
                f"business check '{self._clean(c.description, 200)}' ({c.source.value}) {c.verdict.value}: expected "
                f"{self._clean(c.expected, 200)}, observed {self._clean(c.observed or 'nothing', 200)} "
                f"({self._clean(c.reason, 200)})"
            )
            if c.verdict.value == "rejected" and c.required:
                rejected.append(c.check_id)
                if c.verification.value == "independently_verified":
                    self._fact(text, ref, rule="business_check_failed")
                else:
                    self.findings.append(
                        Finding(
                            kind=FindingKind.INFERENCE,
                            statement=f"Reported by the host, not checked by the server: {text}"[:1200],
                            refs=ref,
                            rule="host_reported_business_check",
                            trust="host_supplied",
                        )
                    )
            elif c.verdict.value in ("unverified", "blocked") and c.required:
                self._unknown(
                    f"Business check '{self._clean(c.description, 200)}' was not decided ({c.verdict.value}): "
                    f"{self._clean(c.reason, 300)}",
                    "This business expectation is neither confirmed nor refuted by the evidence.",
                    ref,
                )
        at = _when(outcome.evaluated_at)
        self._add_time(
            at,
            TimelineEntry(
                at=_iso(at),
                source="business",
                kind=outcome.verdict.value,
                summary=self._clean(f"business outcome {outcome.verdict.value}: {outcome.reason}", 600),
                refs=[EvidenceRef(type="outcome", id=outcome.id)],
            ),
            8,
        )
        self.business = {
            "outcome_id": outcome.id,
            "verdict": outcome.verdict.value,
            "execution_outcome": outcome.execution_outcome,
            "reason": self._clean(outcome.reason, 600),
            "scenario_id": outcome.scenario_id,
            "scenario_kind": outcome.scenario_kind,
            "process_id": outcome.process_id,
            "process_name": self._clean(process.name, 200) if process else None,
            "process_version": outcome.process_version,
            "process_steps": [step_names.get(i, i) for i in ctx.get("process_step_ids") or []],
            "attempted_step": step_names.get(outcome.attempted_step_id or "", outcome.attempted_step_id),
            "actor": actor,
            "expects_refusal": outcome.expects_refusal,
            "anchor_step_id": anchor,
            "rejected_check_ids": rejected,
            "independently_rejected": any(
                c.check_id in rejected and c.verification.value == "independently_verified" for c in outcome.checks
            ),
            "checks": [
                {
                    "check_id": c.check_id,
                    "description": self._clean(c.description, 200),
                    "source": c.source.value,
                    "required": c.required,
                    "expected": self._clean(c.expected, 200),
                    "observed": self._clean(c.observed or "", 200) or None,
                    "verdict": c.verdict.value,
                    "verification": c.verification.value,
                    "reason": self._clean(c.reason, 300),
                }
                for c in outcome.checks[: MAX_FACTS_PER_SOURCE * 2]
            ],
            "rules": rules,
        }

    def _log_lines(self, a: Artifact, source: str, prefixes: tuple[str, ...], markers: tuple[str, ...] = ()) -> None:
        got = self._read(a)
        if got is None:
            return
        text, cut = got
        shown = 0
        for n, line in enumerate(text.splitlines(), 1):
            low = line.lower()
            if not (low.startswith(prefixes) or any(m in low for m in markers)):
                continue
            ref = [EvidenceRef(type="artifact", id=a.id, locator=f"line {n}")]
            clean = self._clean(line)
            self._add_time(
                None,
                TimelineEntry(source=source, kind="error", summary=clean, refs=ref, trust=self._trust(a)),
                4,
            )
            if shown < MAX_FACTS_PER_SOURCE:
                self._fact(f"{source} line {n}: {clean}", ref, a)
            shown += 1
        if shown > MAX_FACTS_PER_SOURCE:
            self.notes.append(f"{source}: {shown - MAX_FACTS_PER_SOURCE} further error lines not itemised")
        if cut:
            self.notes.append(f"{a.kind.value} {a.id} was truncated to {MAX_TEXT_BYTES} bytes for analysis")

    @staticmethod
    def _trust(a: Artifact) -> str:
        return "host_supplied" if a.source is ArtifactSource.HOST else "server_captured"

    def _har(self, a: Artifact, window: tuple[datetime | None, datetime | None], failing: StepResult | None) -> None:
        if a.size_bytes > MAX_HAR_BYTES:
            self._unknown(
                f"HAR {a.id} is larger than the analysis limit and was not parsed.",
                IMPACT["har"],
                [EvidenceRef(type="artifact", id=a.id)],
            )
            return
        got = self._read(a, MAX_HAR_BYTES)
        if got is None:
            return
        try:
            entries = json.loads(got[0])["log"]["entries"]
        except (ValueError, KeyError, TypeError):
            self._unknown(f"HAR {a.id} could not be parsed.", IMPACT["har"], [EvidenceRef(type="artifact", id=a.id)])
            return
        start, end = window
        facts: list[tuple[bool, int, str, str, int, list[EvidenceRef]]] = []  # (outside the window, entry, ...)
        for n, e in enumerate(entries, 1):
            try:
                at = _when(e.get("startedDateTime"))
                status = int(e["response"]["status"])
                method, url = e["request"]["method"], self._clean(e["request"]["url"], 200)
            except (KeyError, TypeError, ValueError):
                continue
            in_window = bool(at and start and end and start <= at <= end)
            failed = status >= 400 or status == 0
            if not (failed or in_window):
                continue
            ref = [EvidenceRef(type="artifact", id=a.id, locator=f"entry {n}")]
            self._add_time(
                at,
                TimelineEntry(
                    at=_iso(at),
                    source="har",
                    kind="failed" if failed else "request",
                    summary=f"{method} {url} -> HTTP {status}",
                    refs=ref,
                    trust=self._trust(a),
                ),
                4,
            )
            if failed:
                facts.append((not in_window, n, method, url, status, ref))
        # the failing step's own requests are itemised first, then the rest in order, up to the limit
        for outside, n, method, url, status, ref in sorted(
            sorted(facts, key=lambda f: f[:2])[:MAX_FACTS_PER_SOURCE], key=lambda f: f[1]
        ):
            fact = self._fact(f"HAR entry {n}: {method} {url} returned HTTP {status}", ref, a, http_status=status)
            if not outside and failing is not None and fact.kind is FindingKind.OBSERVED_FACT:
                self.findings.append(
                    Finding(
                        kind=FindingKind.INFERENCE,
                        statement=(
                            f"The failed request {method} {url} (HTTP {status}) happened while the failing step "
                            "was running; it may be related, which this rule alone does not establish."
                        ),
                        refs=[*ref, EvidenceRef(type="step", id=failing.step_id)],
                        rule="failed_request_in_failing_step_window",
                        derived_from=[fact.id],
                        trust="derived",
                    )
                )
        if len(facts) > MAX_FACTS_PER_SOURCE:
            self.notes.append(f"har: {len(facts) - MAX_FACTS_PER_SOURCE} further failed requests not itemised")

    def _backend(self, a: Artifact, ids: list[str], meta_ref: list[Artifact]) -> None:
        got = self._read(a)
        if got is None:
            return
        hits: list[tuple[int, list[str], str]] = []
        for n, line in enumerate(got[0].splitlines(), 1):
            by_id = [i for i in ids if i in line]
            level_hit = any(w in line.upper() for w in ("ERROR", "EXCEPTION", "FATAL", "TRACEBACK", "WARN"))
            if not (by_id or level_hit):
                continue
            at = parse_timestamp(line)
            ref = [EvidenceRef(type="artifact", id=a.id, locator=f"line {n}")]
            clean = self._clean(line)
            self._add_time(
                at,
                TimelineEntry(
                    at=_iso(at),
                    source="backend_log",
                    kind="error" if level_hit else "info",
                    summary=clean,
                    refs=ref,
                    trust=self._trust(a),
                ),
                4,
            )
            hits.append((n, by_id, clean))
        # lines carrying this execution's ids are itemised first, then the rest in order, up to the limit
        for n, by_id, clean in sorted(sorted(hits, key=lambda h: (not h[1], h[0]))[:MAX_FACTS_PER_SOURCE]):
            ref = [EvidenceRef(type="artifact", id=a.id, locator=f"line {n}")]
            fact = self._fact(f"backend log line {n}: {clean}", ref, a)
            if by_id and meta_ref:
                self.findings.append(
                    Finding(
                        kind=FindingKind.INFERENCE,
                        statement=(
                            f"Backend log line {n} carries correlation id '{self._clean(by_id[0], 80)}' "
                            "that the browser recorded for this execution."
                        ),
                        refs=[*ref, EvidenceRef(type="artifact", id=meta_ref[0].id)],
                        rule="backend_log_matches_correlation_id",
                        derived_from=[fact.id],
                        trust="derived",
                    )
                )
        if len(hits) > MAX_FACTS_PER_SOURCE:
            self.notes.append(f"backend_log: {len(hits) - MAX_FACTS_PER_SOURCE} further lines not itemised")

    def _occurrences(self, defect: Any, inv: Investigation, failing: StepResult | None) -> list[dict[str, Any]]:
        occ = defect.occurrences
        if len(occ) < 2:
            return []
        out = []
        for o in occ:
            err = None
            for r in self.repo.list_step_results(o.run_id):
                if r.step_id == o.step_id:
                    err = self._clean(r.error or "")
            out.append(
                {
                    "run_id": o.run_id,
                    "test_case_id": o.test_case_id,
                    "step_id": o.step_id,
                    "error": err,
                    "is_target": o.run_id == inv.run_id,
                    "artifact_count": len(o.artifact_ids),
                    "same_error_as_target": bool(
                        failing and err is not None and err == self._clean(failing.error or "")
                    ),
                }
            )
        same = [o for o in out if o["same_error_as_target"]]
        if failing and len(same) >= 2:
            self.findings.append(
                Finding(
                    kind=FindingKind.INFERENCE,
                    statement=(
                        f"The same failure message was recorded in {len(same)} separate executions of this defect."
                    ),
                    refs=[EvidenceRef(type="run", id=o["run_id"]) for o in same],
                    rule="recurring_identical_failure",
                    trust="derived",
                )
            )
        elif failing and len(out) >= 2:
            self._unknown(
                "Other executions of this defect recorded a different failure message than the one analysed.",
                "The defect may group distinct problems or an intermittent one; compare executions before concluding.",
                [EvidenceRef(type="run", id=o["run_id"]) for o in out],
            )
        return out

    # ------------------------------------------------------------------ gaps
    def _missing(self, completeness: dict[str, Any]) -> list[MissingEvidence]:
        out = []
        for kind, info in (completeness.get("kinds") or {}).items():
            status = info.get("status")
            if status in ("captured", "not_applicable"):
                continue
            affects = status in INCOMPLETE
            impact = IMPACT.get(kind, "Not available.")
            out.append(
                MissingEvidence(
                    kind=kind,
                    status=status,
                    reason=self._clean(info.get("reason", ""), 400),
                    impact=impact,
                    affects_conclusions=affects,
                )
            )
            if affects or kind in ("har", "backend_log", "console_log", "network_log"):
                self._unknown(f"{kind.replace('_', ' ')} is not available ({status}).", impact)
        return out

    def _standing_unknowns(self, by_kind: dict[EvidenceKind, list[Artifact]]) -> None:
        if by_kind.get(EvidenceKind.SCREENSHOT) or by_kind.get(EvidenceKind.VIDEO):
            self._unknown(
                "Screenshots and video were stored but are not interpreted by QA-MCP.",
                "What the page looked like at the failure is unverified unless the host describes it.",
            )
        self._unknown(
            "The cause of the failure is not established by evidence analysis alone.",
            "Root-cause analysis and reproduction are separate stages; nothing here is a conclusion.",
        )
