"""Investigation records. Persisted as JSON like every other knowledge model; evidence is only ever referenced
by id (artifact, run, test case, step), never copied."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, model_validator

from coded_autonomous_qa.knowledge.models import Strict, new_id, utcnow


class InvestigationState(StrEnum):
    PENDING = "pending"
    ANALYSING = "analysing"
    AWAITING_APPROVAL = "awaiting_approval"
    REPRODUCING = "reproducing"
    DIAGNOSING = "diagnosing"
    GENERATING_TEST = "generating_test"
    AWAITING_TEST_APPROVAL = "awaiting_test_approval"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    FAILED = "failed"  # a stage raised or timed out
    BLOCKED = "blocked"  # a safety gate or approval refused
    INCONCLUSIVE = "inconclusive"  # ran, but the evidence cannot decide


class RecordKind(StrEnum):
    ANALYSIS = "analysis"
    REPRODUCTION_PLAN = "reproduction_plan"
    REPRODUCTION = "reproduction"
    HYPOTHESES = "hypotheses"
    TEST_PROPOSAL = "test_proposal"
    VERIFICATION = "verification"
    REPORT = "report"


class Investigation(Strict):
    id: str = Field(default_factory=lambda: new_id("inv"))
    defect_id: str
    run_id: str | None = Field(default=None, description="The original failed run under investigation.")
    test_case_id: str | None = None
    state: InvestigationState = InvestigationState.PENDING
    resume_state: InvestigationState | None = Field(
        default=None, description="Where a terminal 'blocked'/'failed' investigation can resume once cleared."
    )
    environment: str = ""
    version: int = Field(default=0, description="Bumped on every save; writers compare-and-set on it.")
    error_code: str | None = None
    message: str = ""
    summary: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utcnow)
    updated_at: str = Field(default_factory=utcnow)


class InvestigationEvent(Strict):
    """Append-only history of what happened to an investigation."""

    id: str = Field(default_factory=lambda: new_id("ievt"))
    investigation_id: str
    seq: int = 0  # assigned by the repository
    at: str = Field(default_factory=utcnow)
    kind: str = Field(description="transition | stage | error | note")
    from_state: InvestigationState | None = None
    to_state: InvestigationState | None = None
    actor: str = Field(default="server", description="server | host | operator")
    tool: str | None = None
    outcome: str = ""
    error_code: str | None = None
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


class InvestigationRecord(Strict):
    """An immutable stage result (analysis, plan, reproduction, ...). History is appended, never rewritten.

    ``input_hash`` makes a stage idempotent: the same inputs produce the same hash, and the repository returns
    the existing record instead of adding a duplicate."""

    id: str = Field(default_factory=lambda: new_id("irec"))
    investigation_id: str
    kind: RecordKind
    input_hash: str | None = None
    created_at: str = Field(default_factory=utcnow)
    payload: dict[str, Any] = Field(default_factory=dict)


class FindingKind(StrEnum):
    OBSERVED_FACT = "observed_fact"  # literally present in a stored, verified, server-captured artifact or record
    INFERENCE = "inference"  # a named deterministic rule applied to facts, or content that came from the host
    HYPOTHESIS = "hypothesis"  # a candidate explanation; never a fact (produced by root-cause analysis)
    UNKNOWN = "unknown"  # something the evidence cannot establish


class EvidenceRef(Strict):
    """A stable pointer into existing records: an artifact id, a step id, a run id, a capture-issue id or a business
    outcome id (``locator`` names the check)."""

    type: str = Field(pattern="^(artifact|step|run|issue|outcome)$")
    id: str
    locator: str | None = Field(default=None, description="e.g. 'line 12' or 'entry 3' inside the artifact.")


class Finding(Strict):
    id: str = Field(default_factory=lambda: new_id("fnd"))
    kind: FindingKind
    statement: str = Field(max_length=1200)
    refs: list[EvidenceRef] = Field(default_factory=list)
    rule: str | None = Field(default=None, description="Deterministic rule id for an inference.")
    derived_from: list[str] = Field(default_factory=list, description="Finding ids an inference rests on.")
    trust: str = Field(default="server_captured", description="server_captured | host_supplied | derived")
    impact: str | None = Field(default=None, description="For unknowns: what the gap means for the investigation.")
    http_status: int | None = Field(
        default=None, ge=0, le=999, description="For a HAR entry: its response status as captured (0: no response)."
    )

    @model_validator(mode="after")
    def _honest(self) -> Finding:
        if self.kind is FindingKind.OBSERVED_FACT and (not self.refs or self.trust == "host_supplied"):
            raise ValueError("an observed_fact needs evidence references and server-captured provenance")
        if self.kind is FindingKind.INFERENCE and (not self.refs or not self.rule):
            raise ValueError("an inference needs a rule id and evidence references")
        if self.kind is FindingKind.UNKNOWN and not self.impact:
            raise ValueError("an unknown must state its impact")
        return self


class TimelineEntry(Strict):
    at: str | None = Field(default=None, description="UTC ISO timestamp; None when the source has no trustworthy time.")
    source: str = Field(description="run | step | har | backend_log | console | network | capture_issue")
    kind: str
    summary: str = Field(max_length=600)
    refs: list[EvidenceRef] = Field(default_factory=list)
    trust: str = "server_captured"


class MissingEvidence(Strict):
    kind: str
    status: str
    reason: str = ""
    impact: str
    affects_conclusions: bool


class StepAssessment(Strict):
    """Whether replaying one step could change business state. ``unknown`` is treated as state-changing."""

    index: int
    step_id: str
    action: str
    description: str
    classification: str = Field(pattern="^(read_only|state_changing|unknown)$")
    reason: str


class ReproductionPlan(Strict):
    investigation_id: str
    defect_id: str
    source_run_id: str
    source_test_case_id: str
    source_failing_step_id: str | None = None
    source_failing_error: str | None = None
    app_id: str
    environment: str
    engine: str
    base_url: str
    preconditions: list[str] = Field(default_factory=list)
    environment_requirements: list[str] = Field(default_factory=list)
    test_data_requirements: dict[str, Any] = Field(default_factory=dict)
    actions: list[dict[str, Any]] = Field(default_factory=list)
    expected_result: str = ""
    failure_indicators: list[str] = Field(default_factory=list)
    evidence_to_collect: list[str] = Field(default_factory=list)
    assessments: list[StepAssessment] = Field(default_factory=list)
    requires_approval: bool = False
    approval_reason: str = ""
    blockers: list[str] = Field(default_factory=list)
    plan_id: str | None = Field(default=None, description="The TestPlan the reproduction executes (own run id).")
    test_case_id: str | None = None
    content_hash: str | None = None
    approval_id: str | None = None
    failing_index: int | None = Field(default=None, description="Position of the original failing step in the plan.")
    business_outcome_id: str | None = Field(
        default=None, description="The rejected business outcome under investigation; its checks decide recurrence."
    )
    business_rejected_check_ids: list[str] = Field(default_factory=list)


class ReproductionOutcome(StrEnum):
    REPRODUCED = "reproduced"
    NOT_REPRODUCED = "not_reproduced"
    INCONCLUSIVE = "inconclusive"
    BLOCKED = "blocked"
    SETUP_FAILED = "setup_failed"


# ----------------------------------------------------------------------------- root cause
class Classification(StrEnum):
    """What a hypothesis says about the failure. Derived by the server from the hypothesis's rule and status; never
    declared by the host."""

    CONFIRMED_DEFECT = "confirmed_defect"  # a defect rule whose every confirmation criterion holds
    PROBABLE_DEFECT = "probable_defect"  # supported, and the business outcome independently did not hold
    ENVIRONMENTAL = "environmental"  # supported by environment signals (5xx cluster, connection error, setup)
    TEST_DATA = "test_data"  # supported by test-data signals (duplicate, unique, validation messages)
    PERMISSION = "permission"  # supported by permission signals (401/403, refusal text) where none was expected
    UNVERIFIED_HYPOTHESIS = "unverified_hypothesis"


SIGNAL_CLASSES = {
    "environment_signal": Classification.ENVIRONMENTAL,
    "test_data_signal": Classification.TEST_DATA,
    "permission_signal": Classification.PERMISSION,
}


class HypothesisStatus(StrEnum):
    UNVERIFIED = "unverified"
    SUPPORTED = "supported"
    REJECTED = "rejected"
    CONFIRMED = "confirmed"


class Hypothesis(Strict):
    """A candidate explanation. Never a fact; ``confirmed`` is only reachable through explicit criteria."""

    id: str = Field(default_factory=lambda: new_id("hyp"))
    description: str = Field(max_length=1000)
    origin: str = Field(pattern="^(server|host)$")
    rule: str | None = Field(default=None, description="Deterministic rule that proposed it (server origin).")
    supporting: list[EvidenceRef] = Field(default_factory=list)
    contradicting: list[EvidenceRef] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    confidence: str = Field(pattern="^(low|medium|high)$")
    confidence_reason: str
    score: dict[str, Any] = Field(default_factory=dict, description="Every input of the ranking, for audit.")
    next_action: str
    status: HypothesisStatus = HypothesisStatus.UNVERIFIED
    criteria: dict[str, bool] = Field(default_factory=dict, description="Confirmation criteria and whether each holds.")
    classification: Classification = Classification.UNVERIFIED_HYPOTHESIS

    @model_validator(mode="after")
    def _confirmed_needs_criteria(self) -> Hypothesis:
        if self.status is HypothesisStatus.CONFIRMED and not (self.criteria and all(self.criteria.values())):
            raise ValueError("a hypothesis can only be confirmed when every confirmation criterion holds")
        if self.status is HypothesisStatus.SUPPORTED and not self.supporting:
            raise ValueError("a supported hypothesis needs supporting evidence references")
        c = self.classification
        if c is not Classification.UNVERIFIED_HYPOTHESIS and self.origin != "server":
            raise ValueError("only a server rule can classify a hypothesis; host input stays unverified_hypothesis")
        if c is Classification.CONFIRMED_DEFECT and self.status is not HypothesisStatus.CONFIRMED:
            raise ValueError("confirmed_defect needs a confirmed hypothesis")
        if c is not Classification.UNVERIFIED_HYPOTHESIS and self.status not in (
            HypothesisStatus.SUPPORTED,
            HypothesisStatus.CONFIRMED,
        ):
            raise ValueError(f"{c.value} needs a supported or confirmed hypothesis")
        if c in SIGNAL_CLASSES.values() and SIGNAL_CLASSES.get(self.rule or "") is not c:
            raise ValueError(f"{c.value} can only come from its own signal rule")
        return self


# ----------------------------------------------------------------------------- regression-test proposal
class TestProposal(Strict):
    """A proposed regression test. Never written into a repository: it is a stored record until a person
    approves it, and a change to its content invalidates that approval."""

    __test__ = False

    id: str = Field(default_factory=lambda: new_id("tpr"))
    investigation_id: str
    source_defect_id: str
    origin: str = Field(pattern="^(server|host)$")
    title: str = Field(max_length=300)
    objective: str = Field(max_length=1200)
    preconditions: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list, description="Ordered actions; literal inputs are never shown.")
    expected_results: list[str] = Field(default_factory=list)
    assertions: list[str] = Field(default_factory=list)
    required_fixtures: list[str] = Field(default_factory=list)
    evidence_requirements: list[EvidenceRef] = Field(default_factory=list)
    conventions_used: list[str] = Field(default_factory=list, description="File paths / POM ids each name came from.")
    limitations: list[str] = Field(default_factory=list)
    code: str | None = Field(default=None, max_length=24_000)
    code_status: str = Field(pattern="^(generated|partial|specification_only)$")
    suggested_path: str | None = Field(default=None, description="Where a person could save it; never written to.")
    verification_expectation: str = (
        "Must fail on a build that still has the defect and pass once the defect is fixed; it asserts the "
        "expected behaviour, not the faulty one."
    )
    ready_for_approval: bool = True
    status: str = Field(default="proposed", pattern="^(proposed)$")
    content_hash: str = ""


DECLARABLE_CLASSES = tuple(c.value for c in SIGNAL_CLASSES.values())  # what a declared signal may point at


class FailureSignal(Strict):
    """A phrase or error code that a person declared means a permission, test data or environment problem in one
    application, for applications that do not use the wording the built-in rules know.

    A declared signal only lets the server's own signal rule fire on evidence that contains it; it never classifies a
    failure by itself, and the classifications it can lead to rank below a defect."""

    id: str = Field(default_factory=lambda: new_id("fsig"))
    app_id: str
    classification: Literal["permission", "test_data", "environmental"]
    match: Literal["phrase", "code"] = Field(
        description="phrase: any letter case, any whitespace between words; code: exact letter case."
    )
    value: str = Field(min_length=3, max_length=200)
    note: str = Field(default="", max_length=500, description="Why it means this, e.g. where it was documented.")
    created_at: str = Field(default_factory=utcnow)
