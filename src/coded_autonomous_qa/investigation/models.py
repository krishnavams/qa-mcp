"""Investigation records. Persisted as JSON like every other knowledge model; evidence is only ever referenced
by id (artifact, run, test case, step), never copied."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import Field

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
