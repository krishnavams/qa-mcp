"""Business process knowledge: actors, processes, steps, business states and transitions.

A business process is a claim about *why* and *by whom* screens are used, not a navigation path. So:

* Every actor, process, step and transition carries a :class:`~coded_autonomous_qa.knowledge.models.RuleStatus`
  with the same meaning as for business rules. Nothing here is ``verified`` or ``refuted`` without independently
  verified execution evidence, and a whole process is never ``observed``: seeing its screens and transitions does
  not show that the business outcome happens.
* ``origin`` says where the claim came from. ``human_declared`` is a requirement relayed by the host (the server
  cannot tell a person's words from the host's), so it is an *expectation*, not an observation of the application.
* Observed facts (screens, components, navigation edges, rules) are referenced by id; their own status is shown next
  to the process when it is read (see ``BusinessProcessEngine.get_process``), never copied into it.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, model_validator

from coded_autonomous_qa.knowledge.models import (
    Assertion,
    Evidence,
    EvidenceKind,
    RuleStatus,
    Strict,
    VerificationLevel,
    new_id,
    utcnow,
)

#: Confidence caps by origin: host reasoning stays below the level of anything observed.
HOST_CONFIDENCE_CAP = 0.6
DECLARED_CONFIDENCE_CAP = 0.8

#: Evidence kinds that show something about the application itself (not a claim about it).
_OBSERVATION_KINDS = frozenset(EvidenceKind) - {EvidenceKind.AI_INFERENCE, EvidenceKind.HUMAN}


class KnowledgeOrigin(StrEnum):
    DISCOVERED = "discovered"  # derived by the server from observed application knowledge
    HOST_INFERRED = "host_inferred"  # reasoning by the host agent (e.g. its LLM)
    HUMAN_DECLARED = "human_declared"  # a requirement a person stated, relayed by the host


def check_truthful(
    what: str, status: RuleStatus, origin: KnowledgeOrigin, confidence: float, evidence: list[Evidence]
) -> None:
    """The status rules shared by actors, steps, transitions and processes (mirrors ``BusinessRule``)."""
    if not evidence:
        raise ValueError(f"A {what} needs at least one evidence item.")
    if status in (RuleStatus.VERIFIED, RuleStatus.REFUTED) and not any(
        e.kind is EvidenceKind.EXECUTION and e.verification is VerificationLevel.INDEPENDENTLY_VERIFIED
        for e in evidence
    ):
        raise ValueError(
            f"A {what} can only be {status.value} with independently verified execution evidence "
            "(a business outcome the server checked itself)."
        )
    if status is RuleStatus.OBSERVED and not any(e.kind in _OBSERVATION_KINDS for e in evidence):
        raise ValueError(f"An observed {what} needs evidence observed in the application, not a claim.")
    if origin is KnowledgeOrigin.HOST_INFERRED:
        if status is RuleStatus.OBSERVED:
            raise ValueError(f"A host-inferred {what} starts as inferred.")
        if confidence > HOST_CONFIDENCE_CAP:
            raise ValueError(f"A host-inferred {what} has confidence of at most {HOST_CONFIDENCE_CAP}.")
    if origin is KnowledgeOrigin.HUMAN_DECLARED and confidence > DECLARED_CONFIDENCE_CAP:
        raise ValueError(f"A declared {what} has confidence of at most {DECLARED_CONFIDENCE_CAP} until executed.")


# ----------------------------------------------------------------------------- outcome checks (phase 3)
class OutcomeSource(StrEnum):
    UI = "ui"  # a structured UI assertion step added to the case (independently verified only by direct engines)
    DATABASE = "database"  # a read-only SELECT: an allow-listed SQLite file or a configured PostgreSQL database
    API_HAR = "api_har"  # requests in the case's HAR, as captured by the server
    API_GET = "api_get"  # read-only HTTP GET (with optional bounded async polling), run by the server
    BACKEND_LOG = "backend_log"  # lines in the case's backend-log window, as collected by the server
    HOST = "host"  # reported by the host with record_business_check_result: never more than host_reported


class ExpectOp(StrEnum):
    EQUALS = "equals"  # first column of the single row (text) equals value
    NOT_EQUALS = "not_equals"
    EQUALS_NUMBER = "equals_number"  # Decimal comparison within tolerance (never float, never eval)
    MATCHES = "matches"  # regular expression search on the text
    NOT_MATCHES = "not_matches"
    EXISTS = "exists"  # at least one row / request / log line
    ABSENT = "absent"  # none
    COUNT_EQUALS = "count_equals"  # exactly ``value`` rows / requests / lines


_NEEDS_VALUE = {
    ExpectOp.EQUALS,
    ExpectOp.NOT_EQUALS,
    ExpectOp.EQUALS_NUMBER,
    ExpectOp.MATCHES,
    ExpectOp.NOT_MATCHES,
    ExpectOp.COUNT_EQUALS,
}
#: Ops that count matches; the only ones that make sense for HAR entries and log lines.
COUNT_OPS = frozenset({ExpectOp.EXISTS, ExpectOp.ABSENT, ExpectOp.COUNT_EQUALS})
#: The opposite of each op, used for scenarios that expect a refusal ("the postcondition must not hold").
INVERSE_OP = {
    ExpectOp.EQUALS: ExpectOp.NOT_EQUALS,
    ExpectOp.NOT_EQUALS: ExpectOp.EQUALS,
    ExpectOp.MATCHES: ExpectOp.NOT_MATCHES,
    ExpectOp.NOT_MATCHES: ExpectOp.MATCHES,
    ExpectOp.EXISTS: ExpectOp.ABSENT,
    ExpectOp.ABSENT: ExpectOp.EXISTS,
}


def decimal_of(value: Any) -> Decimal | None:
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


class Expectation(Strict):
    op: ExpectOp
    value: str | None = Field(default=None, max_length=2000)
    tolerance: str | None = Field(default=None, description="Absolute tolerance for equals_number, e.g. '0.01'.")

    @model_validator(mode="after")
    def _valid(self) -> Expectation:
        if self.op in _NEEDS_VALUE and self.value is None:
            raise ValueError(f"'{self.op.value}' needs a value.")
        if self.op in (ExpectOp.EXISTS, ExpectOp.ABSENT) and self.value is not None:
            raise ValueError(f"'{self.op.value}' takes no value.")
        if self.op is ExpectOp.EQUALS_NUMBER and decimal_of(self.value) is None and "{" not in (self.value or ""):
            raise ValueError("equals_number needs a decimal value (or a placeholder).")
        if self.op is ExpectOp.COUNT_EQUALS and not re.fullmatch(r"[0-9]+", str(self.value)):
            raise ValueError("count_equals needs a non-negative integer.")
        if self.op in (ExpectOp.MATCHES, ExpectOp.NOT_MATCHES):
            if len(self.value or "") > 500:
                raise ValueError("A pattern may have at most 500 characters.")
            try:
                re.compile(self.value or "")
            except re.error as exc:
                raise ValueError(f"Invalid pattern: {exc}") from exc
        if self.tolerance is not None:
            tol = decimal_of(self.tolerance)
            if self.op is not ExpectOp.EQUALS_NUMBER or tol is None or tol < 0:
                raise ValueError("tolerance is a non-negative decimal and only applies to equals_number.")
        return self

    def describe(self) -> str:
        tol = f" (±{self.tolerance})" if self.tolerance else ""
        return f"{self.op.value} {self.value!r}{tol}" if self.value is not None else self.op.value


class HarMatch(Strict):
    url_contains: str = Field(min_length=1, max_length=500)
    method: str | None = Field(default=None, pattern="^(GET|POST|PUT|PATCH|DELETE)$")
    status: int | None = Field(default=None, ge=100, le=599, description="Only responses with this status count.")


class LogMatch(Strict):
    contains: str = Field(min_length=1, max_length=500, description="Literal text a log line must contain.")


class ApiCheck(Strict):
    """A read-only HTTP GET request (with optional bounded async polling) evaluated by the server itself."""

    url: str = Field(min_length=8, max_length=2048, description="Absolute http(s) URL (validated by allowed_hosts).")
    json_path: str | None = Field(
        default=None,
        max_length=300,
        pattern=r"^[A-Za-z0-9_.\-]+$",
        description="Optional dotted JSON path (e.g. 'data.status' or 'items.0.state').",
    )
    expected_status: int | None = Field(
        default=200, ge=100, le=599, description="Required HTTP status (None = any <500)."
    )
    poll_timeout_s: float = Field(
        default=0.0, ge=0.0, le=60.0, description="Async eventual-consistency wait (max 60s)."
    )
    poll_interval_s: float = Field(default=1.0, ge=0.2, le=10.0, description="Seconds between poll attempts.")
    auth_secret_ref: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9_]{1,64}$",
        description="Optional secret NAME for Authorization: Bearer (resolved only when allow_secret_injection=true).",
    )
    not_found_as_absent: bool = Field(
        default=False,
        description="When True (used by refusal inversion), HTTP 404 counts as resource absent rather than a failure.",
    )


class OutcomeCheck(Strict):
    """A machine-checkable business expectation, decided by the server after the case ran.

    Placeholders, replaced when scenarios are planned: ``{marker}`` (the scenario's unique generated value),
    ``{token}`` (its test data token) and ``{field:<name>}`` (the value the scenario typed into that field). They are
    whole query parameters or literal text, never SQL."""

    id: str = Field(default_factory=lambda: new_id("chk"))
    description: str = Field(min_length=3, max_length=1000)
    source: OutcomeSource
    ui: Assertion | None = None
    query: str | None = Field(default=None, max_length=4000)
    params: list[str | int | float] = Field(default_factory=list, max_length=20)
    db_path: str | None = Field(default=None, max_length=1000, description="A SQLite file (CODED_QA_APP_DB_PATHS).")
    database: str | None = Field(
        default=None,
        pattern=r"^[a-z][a-z0-9_]{0,31}$",
        description="A configured PostgreSQL database by name (CODED_QA_APP_DATABASES); use %s placeholders.",
    )
    har: HarMatch | None = None
    api: ApiCheck | None = None
    log: LogMatch | None = None
    expect: Expectation | None = None
    required: bool = True
    when: Literal["end_of_run", "after_case"] = Field(
        default="end_of_run",
        description="Database checks only: 'after_case' reads the state right after the case that performs the step "
        "(e.g. 'Pending Approval' before a later case approves it). Decided only when the server ran the case itself.",
    )
    step_id: str | None = Field(default=None, description="Set by the server: the UI assertion step of this check.")
    process_step_id: str | None = Field(default=None, description="Set by the server: the step this check decides.")

    @model_validator(mode="after")
    def _shape(self) -> OutcomeCheck:
        allowed = {
            OutcomeSource.UI: {"ui"},
            OutcomeSource.DATABASE: {"query", "db_path", "database", "expect"},
            OutcomeSource.API_HAR: {"har", "expect"},
            OutcomeSource.API_GET: {"api", "expect"},
            OutcomeSource.BACKEND_LOG: {"log", "expect"},
            OutcomeSource.HOST: {"expect"},
        }[self.source]
        for name in ("ui", "query", "db_path", "database", "har", "api", "log", "expect"):
            present = getattr(self, name) is not None
            if present and name not in allowed:
                raise ValueError(f"A {self.source.value} check takes no '{name}'.")
            optional = (name == "expect" and self.source is OutcomeSource.HOST) or name in ("db_path", "database")
            if not present and name in allowed and not optional:
                raise ValueError(f"A {self.source.value} check needs '{name}'.")
        if self.when == "after_case" and self.source is not OutcomeSource.DATABASE:
            raise ValueError("Only a database check reads state that later cases change; 'after_case' is for those.")
        if self.source is OutcomeSource.DATABASE and (self.db_path is None) == (self.database is None):
            raise ValueError("A database check names exactly one of 'db_path' (SQLite) or 'database' (PostgreSQL).")
        if self.params and self.source is not OutcomeSource.DATABASE:
            raise ValueError("Only database checks take params.")
        if self.source is OutcomeSource.DATABASE and not re.match(r"^\s*(select|with)\b", self.query or "", re.I):
            raise ValueError("A database check runs a single read-only SELECT.")
        if (
            self.source in (OutcomeSource.API_HAR, OutcomeSource.BACKEND_LOG)
            and self.expect
            and self.expect.op not in COUNT_OPS
        ):
            raise ValueError(f"A {self.source.value} check counts matches: use exists, absent or count_equals.")
        return self

    def counts_items(self) -> bool:
        """Whether the check would fail if there were two items instead of one."""
        if self.expect is None:
            return False
        op = self.expect.op
        if self.source is OutcomeSource.API_GET:
            return op is ExpectOp.COUNT_EQUALS
        if self.source is not OutcomeSource.DATABASE:
            return False  # a HAR or log counts requests and lines, not items
        query = self.query or ""
        if re.search(r"\blimit\s+1\b", query, re.I):
            return False
        if op is ExpectOp.COUNT_EQUALS:
            return not re.search(r"\bcount\s*\(", query, re.I)  # an aggregate is always one row
        return op not in COUNT_OPS  # a value check needs exactly one row


class AcceptanceVerdict(StrEnum):
    ACCEPTED = "accepted"  # every required check held, verified by the server itself
    REJECTED = "rejected"  # a required check did not hold
    UNVERIFIED = "unverified"  # no business assertion, or no trustworthy source for one
    BLOCKED = "blocked"  # the case did not get far enough for its business outcome to mean anything


class CheckResult(Strict):
    check_id: str
    description: str
    source: OutcomeSource
    required: bool = True
    process_step_id: str | None = None
    verdict: AcceptanceVerdict
    verification: VerificationLevel = VerificationLevel.UNVERIFIED
    expected: str = ""
    observed: str | None = Field(default=None, max_length=1000, description="Masked.")
    reason: str = Field(default="", max_length=2000)
    reason_code: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)


class BusinessOutcome(Strict):
    """The business verdict for one executed test case, kept apart from its execution outcome."""

    id: str = Field(default_factory=lambda: new_id("bout"))
    run_id: str
    test_case_id: str
    scenario_id: str | None = None
    scenario_kind: str | None = None
    process_id: str | None = None
    process_version: int | None = None
    expects_refusal: bool = False
    attempted_step_id: str | None = Field(default=None, description="The process step a refusal scenario attempted.")
    execution_outcome: str = Field(description="passed | failed | incomplete, from the case's step results.")
    verdict: AcceptanceVerdict
    checks: list[CheckResult] = Field(default_factory=list)
    reason: str = Field(max_length=4000)
    evaluated_at: str = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def _honest(self) -> BusinessOutcome:
        required = [c for c in self.checks if c.required]
        if self.verdict is AcceptanceVerdict.ACCEPTED and not (
            required
            and all(
                c.verdict is AcceptanceVerdict.ACCEPTED and c.verification is VerificationLevel.INDEPENDENTLY_VERIFIED
                for c in required
            )
        ):
            raise ValueError("A business outcome is accepted only when every required check is independently verified.")
        return self


class ScenarioPlanning(Strict):
    """One call of the scenario planner: which kinds were asked for, which were built and why the others were not.

    Kept even when nothing could be built (then there is no plan), so a report can say why a kind is missing.
    """

    id: str = Field(default_factory=lambda: new_id("spln"))
    app_id: str
    process_id: str
    process_version: int
    requested_kinds: list[str]
    generated: dict[str, list[str]] = Field(default_factory=dict, description="Kind -> ids of the scenarios built.")
    not_generated: list[dict[str, str]] = Field(default_factory=list, description="[{kind, reason}] from the planner.")
    plan_id: str | None = Field(default=None, description="None when no scenario could be built.")
    created_at: str = Field(default_factory=utcnow)


class BusinessActor(Strict):
    """Someone who takes part in business processes, with the business actions they may and may not take."""

    id: str = Field(default_factory=lambda: new_id("act"))
    app_id: str
    name: str = Field(min_length=1, max_length=120, description="e.g. 'Maker'.")
    role: str = Field(min_length=1, max_length=120, description="Business role, e.g. 'Loan officer'.")
    description: str = Field(default="", max_length=2000)
    permissions: list[str] = Field(default_factory=list, description="Business actions this actor may take.")
    forbidden: list[str] = Field(default_factory=list, description="Business actions this actor must not take.")
    login_ref: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9_.-]{1,64}$",
        description="Name of the ${secret:NAME} reference holding this actor's login. Never the value.",
    )
    origin: KnowledgeOrigin
    status: RuleStatus = RuleStatus.INFERRED
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[Evidence] = Field(default_factory=list)
    created_at: str = Field(default_factory=utcnow)
    updated_at: str = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def _truthful(self) -> BusinessActor:
        check_truthful("actor", self.status, self.origin, self.confidence, self.evidence)
        if overlap := set(self.permissions) & set(self.forbidden):
            raise ValueError(f"Actions both permitted and forbidden: {', '.join(sorted(overlap))}.")
        return self


class Condition(Strict):
    """A pre- or postcondition. Structured fields make it checkable later; ``description`` is always kept."""

    description: str = Field(min_length=3, max_length=1000)
    kind: str = Field(default="free_text", pattern="^(state|data|role|record|free_text)$")
    entity: str | None = Field(default=None, max_length=120, description="Business entity, e.g. 'application'.")
    state: str | None = Field(default=None, max_length=120, description="Business state, for kind 'state'.")
    check: OutcomeCheck | None = Field(
        default=None, description="How the server decides this condition after a run (postconditions only)."
    )


class BusinessState(Strict):
    name: str = Field(min_length=1, max_length=120, description="e.g. 'Pending Approval'.")
    entity: str = Field(default="", max_length=120, description="The business entity in this state.")
    description: str = Field(default="", max_length=1000)
    initial: bool = False
    terminal: bool = False


class StateTransition(Strict):
    id: str = Field(default_factory=lambda: new_id("trn"))
    from_state: str
    to_state: str
    action: str = Field(min_length=1, max_length=300)
    allowed_actor_ids: list[str] = Field(default_factory=list)
    forbidden_actor_ids: list[str] = Field(default_factory=list)
    rule_ids: list[str] = Field(default_factory=list, description="Business rules that govern it.")
    step_id: str | None = Field(default=None, description="The process step that performs it.")
    origin: KnowledgeOrigin
    status: RuleStatus = RuleStatus.INFERRED
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[Evidence] = Field(default_factory=list)

    @model_validator(mode="after")
    def _truthful(self) -> StateTransition:
        check_truthful("state transition", self.status, self.origin, self.confidence, self.evidence)
        if overlap := set(self.allowed_actor_ids) & set(self.forbidden_actor_ids):
            raise ValueError(f"Actors both allowed and forbidden: {', '.join(sorted(overlap))}.")
        return self


class ProcessStep(Strict):
    id: str = Field(default_factory=lambda: new_id("pstep"))
    order: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=300)
    actor_id: str | None = Field(default=None, description="None when the actor is not known.")
    action: str = Field(min_length=1, max_length=1000, description="What the actor does, in business terms.")
    module: str | None = Field(default=None, max_length=120, description="Application module the step runs in.")
    screen_id: str | None = None
    component_ids: list[str] = Field(default_factory=list)
    edge_ids: list[str] = Field(default_factory=list, description="Observed navigation edges the step uses.")
    workflow_id: str | None = None
    rule_ids: list[str] = Field(default_factory=list)
    preconditions: list[Condition] = Field(default_factory=list)
    postconditions: list[Condition] = Field(default_factory=list)
    from_state: str | None = None
    to_state: str | None = None
    depends_on: list[str] = Field(default_factory=list, description="Ids of steps that must complete first.")
    changes_business_state: bool | None = Field(
        default=None, description="True/False when known. Unknown (None) is treated as state-changing."
    )
    origin: KnowledgeOrigin
    status: RuleStatus = RuleStatus.INFERRED
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[Evidence] = Field(default_factory=list)

    @model_validator(mode="after")
    def _truthful(self) -> ProcessStep:
        check_truthful("process step", self.status, self.origin, self.confidence, self.evidence)
        if self.id in self.depends_on:
            raise ValueError(f"Step {self.id} depends on itself.")
        if (self.from_state is None) != (self.to_state is None):
            raise ValueError("A step that moves business state needs both from_state and to_state.")
        return self

    @property
    def may_change_state(self) -> bool:
        return self.changes_business_state is not False


class BusinessProcess(Strict):
    """An end-to-end business process. ``id`` stays the same across versions; each version is stored."""

    id: str = Field(default_factory=lambda: new_id("proc"))
    app_id: str
    name: str = Field(min_length=3, max_length=200)
    objective: str = Field(default="", max_length=4000, description="Why the process exists.")
    requirement_refs: list[str] = Field(default_factory=list, description="Requirement ids or document references.")
    actor_ids: list[str] = Field(default_factory=list)
    steps: list[ProcessStep] = Field(min_length=1)
    states: list[BusinessState] = Field(default_factory=list)
    transitions: list[StateTransition] = Field(default_factory=list)
    modules: list[str] = Field(default_factory=list)
    cleanup_procedure: str = Field(
        default="", max_length=4000, description="How test data is cleaned up. Documentation only; never executed."
    )
    origin: KnowledgeOrigin
    status: RuleStatus = RuleStatus.INFERRED
    confidence: float = Field(ge=0.0, le=1.0)
    version: int = Field(default=1, ge=1)
    content_hash: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    created_at: str = Field(default_factory=utcnow)
    updated_at: str = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def _consistent(self) -> BusinessProcess:
        check_truthful("process", self.status, self.origin, self.confidence, self.evidence)
        if self.status is RuleStatus.OBSERVED:
            raise ValueError(
                "A process is never 'observed': seeing its screens and transitions does not show that its business "
                "outcome happens. It stays inferred until an executed scenario verifies the outcome."
            )
        ids = [s.id for s in self.steps]
        if len(set(ids)) != len(ids):
            raise ValueError("Step ids must be unique.")
        if len({s.order for s in self.steps}) != len(self.steps):
            raise ValueError("Step order numbers must be unique.")
        known_states = {s.name for s in self.states}
        actors = set(self.actor_ids)
        for s in self.steps:
            if missing := set(s.depends_on) - set(ids):
                raise ValueError(f"Step '{s.name}' depends on unknown step(s): {', '.join(sorted(missing))}.")
            if s.actor_id and s.actor_id not in actors:
                raise ValueError(f"Step '{s.name}' uses actor {s.actor_id}, which is not one of the process actors.")
            for state in (s.from_state, s.to_state):
                if state and state not in known_states:
                    raise ValueError(f"Step '{s.name}' uses undeclared business state {state!r}.")
        for t in self.transitions:
            for state in (t.from_state, t.to_state):
                if state not in known_states:
                    raise ValueError(f"Transition '{t.action}' uses undeclared business state {state!r}.")
            if t.step_id and t.step_id not in ids:
                raise ValueError(f"Transition '{t.action}' points at unknown step {t.step_id}.")
            if unknown := (set(t.allowed_actor_ids) | set(t.forbidden_actor_ids)) - actors:
                raise ValueError(f"Transition '{t.action}' names actor(s) outside the process: {sorted(unknown)}.")
        if _has_cycle({s.id: s.depends_on for s in self.steps}):
            raise ValueError("Step dependencies form a cycle.")
        return self

    def ordered_steps(self) -> list[ProcessStep]:
        return sorted(self.steps, key=lambda s: s.order)


def _has_cycle(graph: dict[str, list[str]]) -> bool:
    done: set[str] = set()
    active: set[str] = set()

    def visit(node: str) -> bool:
        if node in active:
            return True
        if node in done:
            return False
        active.add(node)
        cyclic = any(visit(n) for n in graph.get(node, []))
        active.discard(node)
        done.add(node)
        return cyclic

    return any(visit(n) for n in graph)


# ----------------------------------------------------------------------------- scenarios
class ScenarioKind(StrEnum):
    POSITIVE = "positive"  # the process end to end, each step by its own actor
    NEGATIVE = "negative"  # invalid input on a process form
    BOUNDARY = "boundary"  # values at the edges of what a process form allows
    ROLE_BASED = "role_based"  # an actor who may not take a step attempts it
    MAKER_CHECKER = "maker_checker"  # the actor who made an item attempts the step reserved for someone else
    STATE_TRANSITION = "state_transition"  # a step attempted while the item is in a state the step does not start from
    CROSS_MODULE = "cross_module"  # data entered in one module is used in another
    DUPLICATE_SUBMISSION = "duplicate_submission"  # the same state-changing step is sent twice with the same data
    FAILURE_RECOVERY = "failure_recovery"  # a step is abandoned part-way, then done again
    AUTHORIZATION = "authorization"  # a state-changing step is attempted without signing in


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class BusinessScenario(Strict):
    """A business test scenario: why it exists, who takes part, what it needs and what must be true afterwards.

    Its steps are ordinary test cases in one plan (one case per actor segment, in order). ``expected_outcomes`` and
    ``verification_points`` are expectations stated in business terms. They are not assertions: only the outcome
    checks declared on the process steps' postconditions are checked automatically, so a run whose steps pass is
    never, by itself, a business acceptance."""

    id: str = Field(default_factory=lambda: new_id("scn"))
    process_id: str
    process_version: int
    kind: ScenarioKind
    title: str = Field(min_length=3, max_length=300)
    objective: str = Field(min_length=3, max_length=2000)
    actor_ids: list[str] = Field(default_factory=list, description="Actors taking part, in the order they act.")
    roles: list[str] = Field(default_factory=list)
    preconditions: list[str] = Field(default_factory=list)
    test_data: list[str] = Field(
        default_factory=list, description="Test data needs. Secrets appear by reference name only, never as values."
    )
    test_data_token: str = Field(description="Unique marker in this scenario's generated values, to find its items.")
    test_case_ids: list[str] = Field(min_length=1, description="The scenario's cases, in execution order.")
    process_step_ids: list[str] = Field(default_factory=list)
    expected_outcomes: list[str] = Field(min_length=1)
    expects_refusal: bool = Field(
        default=False, description="The business expects the attempted step to be refused (negative paths)."
    )
    verification_points: list[str] = Field(default_factory=list)
    required_evidence: list[str] = Field(default_factory=list)
    state_changing: bool = False
    outcome_check_count: int = Field(default=0, ge=0, description="Machine-checkable outcome checks in its cases.")
    risk: RiskLevel
    risk_reasons: list[str] = Field(min_length=1)
    limitations: list[str] = Field(default_factory=list)


# ----------------------------------------------------------------------------- tool input (untrusted proposals)
class ProposedStep(Strict):
    """A step as the host proposes it. Ids, status, confidence and evidence are set by the server."""

    key: str = Field(min_length=1, max_length=60, description="Your local name for the step, e.g. 's1'.")
    name: str = Field(min_length=1, max_length=300)
    action: str = Field(min_length=1, max_length=1000)
    actor: str | None = Field(default=None, description="Actor id or name (register it first).")
    module: str | None = Field(default=None, max_length=120)
    screen_id: str | None = None
    component_ids: list[str] = Field(default_factory=list)
    edge_ids: list[str] = Field(default_factory=list)
    workflow_id: str | None = None
    rule_ids: list[str] = Field(default_factory=list)
    preconditions: list[Condition] = Field(default_factory=list)
    postconditions: list[Condition] = Field(default_factory=list)
    from_state: str | None = None
    to_state: str | None = None
    depends_on: list[str] = Field(default_factory=list, description="Keys of steps that must complete first.")
    changes_business_state: bool | None = Field(default=None, description="Leave unset when unsure.")


class ProposedTransition(Strict):
    from_state: str
    to_state: str
    action: str = Field(min_length=1, max_length=300)
    allowed_actors: list[str] = Field(default_factory=list, description="Actor ids or names.")
    forbidden_actors: list[str] = Field(default_factory=list, description="Actor ids or names.")
    rule_ids: list[str] = Field(default_factory=list)
    step: str | None = Field(default=None, description="Key of the step that performs it.")


class ProcessProposal(Strict):
    name: str = Field(min_length=3, max_length=200)
    objective: str = Field(default="", max_length=4000)
    requirement_refs: list[str] = Field(default_factory=list)
    actors: list[str] = Field(default_factory=list, description="Actor ids or names taking part (steps add theirs).")
    steps: list[ProposedStep] = Field(min_length=1, max_length=100)
    states: list[BusinessState] = Field(default_factory=list)
    transitions: list[ProposedTransition] = Field(default_factory=list)
    cleanup_procedure: str = Field(default="", max_length=4000)
