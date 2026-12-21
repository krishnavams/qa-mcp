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

from enum import StrEnum

from pydantic import Field, model_validator

from coded_autonomous_qa.knowledge.models import (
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
    ``verification_points`` are expectations stated in business terms. They are not assertions: nothing here is
    checked automatically until outcome checks decide it (a later phase), so a run whose steps pass is never, by
    itself, a business acceptance."""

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
