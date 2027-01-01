"""Business Scenario Intelligence: test scenarios planned from a business process.

The planner turns a stored :class:`~coded_autonomous_qa.business.models.BusinessProcess` into scenarios of several
kinds (positive, negative, boundary, role-based, maker-checker, state transition, cross-module, duplicate submission,
failure/recovery, authorization). It plans only; nothing runs.

It builds steps only from what was observed or discovered, through the existing generators:

* form values from :func:`~coded_autonomous_qa.engines.forms.build_form_values` (rule-aware, unique per scenario);
* clicks from the observed controls the process steps reference (:func:`~coded_autonomous_qa.engines.forms.click_step`);
* sign-in from the observed login screen, with ``${secret:<LOGIN_REF>_USERNAME}`` / ``_PASSWORD`` references;
* negative and boundary probes from :meth:`BugHunterEngine.negative_cases`, which keep their structured assertions.
  Each probe types its own data. For a rejected input the server looks that data up and expects nothing; for a valid
  edge value the step's checks must hold. A check that could not show this is left out and listed as a limitation.

Rules it keeps:

* Each actor segment is its own test case (its own browser context), and a later segment depends on the earlier ones
  (``context["depends_on_case_ids"]``): the execution engine blocks it when one of them did not pass.
* Every click and free-form step of a process step that may change business state is flagged ``destructive``, so the
  plan needs a person's approval before it runs, whether or not its text matches a destructive keyword.
* Business expectations ("the application is Pending Approval") are kept as scenario metadata and are never turned
  into invented UI assertions. What is machine-checked is what the process declares: the ``check`` of each step's
  postconditions, copied into the case that performs the step (placeholders filled in). For a scenario that expects a
  refusal, the attempted step's checks are inverted ("must not hold"), and the business outcome validator decides.
* A later actor finds the earlier actor's item through an observed search field on the screen the item is opened
  from, using the scenario's unique value; without one, a free-form step is used and listed as a limitation.
* A process step with no observed component becomes a free-form step (direct engines report it blocked), and every
  such gap is listed as a limitation. A kind that cannot be built is reported with its reason, never dropped silently.
* Nothing loan-specific (or otherwise domain-specific) is assumed: kinds are derived from actors, states, transitions,
  modules and the observed screens.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any
from urllib.parse import quote, urlsplit

from pydantic import ValidationError

from coded_autonomous_qa.business.models import (
    INVERSE_OP,
    BusinessActor,
    BusinessProcess,
    BusinessScenario,
    Expectation,
    ExpectOp,
    OutcomeCheck,
    OutcomeSource,
    ProcessStep,
    RiskLevel,
    ScenarioKind,
    ScenarioPlanning,
    StateTransition,
)
from coded_autonomous_qa.business.process import _AppRefs
from coded_autonomous_qa.engines.bug_hunter import BugHunterEngine
from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.engines.execution import ExecutionEngine
from coded_autonomous_qa.engines.forms import (
    build_form_values,
    click_step,
    find_submit,
    form_steps,
    is_login_like,
    value_step,
)
from coded_autonomous_qa.knowledge.models import (
    Component,
    ControlObservation,
    ExecutionState,
    FieldObservation,
    Screen,
    StepAction,
    TestCase,
    TestStep,
    new_id,
)
from coded_autonomous_qa.logging_setup import get_logger
from coded_autonomous_qa.safety.secrets import SECRET_REF

log = get_logger("business.scenarios")

DEFAULT_MAX_PER_KIND = 5
_SECRET_NAME_MAX = 64
_LEVELS = list(RiskLevel)

_PLACEHOLDER = re.compile(r"\{(marker|token|field:[A-Za-z0-9_.\-]+)\}")
_SEARCH = re.compile(r"search|find|filter|query|^q$", re.I)
_EVIDENCE_OF = {OutcomeSource.API_HAR: "har", OutcomeSource.BACKEND_LOG: "backend_log"}
_ENVIRONMENT = "The target is UAT or another approved non-production environment (never production data)."
_SCREENSHOTS = "Step screenshots and the run's evidence package (console, network, HAR where the engine records them)."
_OUTCOME_EVIDENCE = (
    "Business outcome evidence for the expected state: a read-only database query, the captured HAR or the backend "
    "log (outcome checks). Until those checks exist, passing steps are not a business acceptance."
)
_REFUSAL_NOTE = (
    "This scenario expects a refusal. Steps that pass show only that they could be performed; if the business state "
    "changed, that is a defect. Outcome checks decide it."
)
# Postconditions that only a stored record can satisfy, and the only query shape whose "no row" means nothing is stored.
_STORED_OPS = {ExpectOp.EXISTS, ExpectOp.EQUALS, ExpectOp.EQUALS_NUMBER, ExpectOp.MATCHES, ExpectOp.COUNT_EQUALS}
_COLUMN = r"[A-Za-z_][\w.]*"
_BOUND = rf"{_COLUMN}\s*=\s*(?:\?|%s)"
_LOOKUP = re.compile(
    rf"^\s*select\s+(?P<what>.+?)\s+from\s+{_COLUMN}(?:\s+(?:as\s+)?(?!where\b){_COLUMN})?"
    rf"\s+where\s+{_BOUND}(?:\s+and\s+{_BOUND})*"
    r"(?P<tail>\s+(?:group\s+by|order\s+by|limit)\b[^'()]*?)?\s*;?\s*$",
    re.I | re.S,
)
_AGGREGATE = re.compile(r"\b(count|sum|max|min|avg|total|exists|coalesce|group_concat)\s*\(", re.I)
_PLAIN_COUNT = re.compile(r"count\s*\([^()]*\)(?:\s+(?:as\s+)?\w+)?", re.I)
_COUNTED_PATH = re.compile(r"count|total|size|length|num", re.I)  # there, 0 is a value and not an absence
_LOCATE_NOTE = (
    "Finding the earlier actor's item uses a free-form step (by the scenario's unique test data). Direct Playwright "
    "and Selenium engines report free-form steps blocked; a host or vision engine can perform it."
)


def _risk(base: RiskLevel, bump: bool) -> RiskLevel:
    return _LEVELS[min(_LEVELS.index(base) + int(bump), len(_LEVELS) - 1)]


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _clip(text: str, limit: int = 300) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass
class _Segment:
    """One actor's consecutive steps in one browser context."""

    actor: BusinessActor | None
    steps: list[ProcessStep]
    attempt: bool = False  # the business expects this segment's last step to be refused


@dataclass
class _Built:
    scenario: BusinessScenario
    cases: list[TestCase] = field(default_factory=list)


class _Skip(Exception):
    """A scenario kind (or one candidate) that cannot be built, with the reason reported to the caller."""


class ScenarioPlanner:
    def __init__(self, ctx: EngineContext, execution: ExecutionEngine, bugs: BugHunterEngine) -> None:
        self.ctx = ctx
        self.execution = execution
        self.bugs = bugs

    # ------------------------------------------------------------------ tool entry point
    def generate(
        self,
        process_id: str,
        kinds: list[ScenarioKind] | None = None,
        max_per_kind: int = DEFAULT_MAX_PER_KIND,
        version: int | None = None,
    ) -> dict[str, Any]:
        process = self.ctx.repo.get_process(process_id, version)
        app = self.ctx.repo.get_application(process.app_id)
        k = _Knowledge(_AppRefs(self.ctx, app))
        wanted = list(dict.fromkeys(kinds or list(ScenarioKind)))
        built: list[_Built] = []
        not_generated: list[dict[str, str]] = []
        positive: _Built | None = None
        for kind in wanted:
            try:
                items = self._kind(kind, process, k, max_per_kind, positive)
            except _Skip as why:
                not_generated.append({"kind": kind.value, "reason": str(why)})
                continue
            if kind is ScenarioKind.POSITIVE:
                positive = items[0]
            built.extend(items)
        cases = [c for b in built for c in b.cases]
        planning = ScenarioPlanning(
            app_id=process.app_id,
            process_id=process.id,
            process_version=process.version,
            requested_kinds=[k.value for k in wanted],
            not_generated=not_generated,
        )
        for b in built:
            planning.generated.setdefault(b.scenario.kind.value, []).append(b.scenario.id)
        if not built:
            self.ctx.repo.save_scenario_planning(planning)
            return result(
                ExecutionState.BLOCKED,
                f"No scenario could be built for process '{process.name}' v{process.version}. See not_generated.",
                error_code="no_scenarios",
                not_generated=not_generated,
                planning_id=planning.id,
            )
        plan = self.execution.create_plan(
            process.app_id, f"Business scenarios for process '{process.name}' v{process.version}", cases
        )
        planning.plan_id = plan.id
        self.ctx.repo.save_scenario_planning(planning)
        scenarios = [b.scenario.model_dump(mode="json") for b in built]
        log.info(
            "business scenarios planned",
            extra={"ctx": {"process_id": process.id, "plan_id": plan.id, "scenarios": len(built), "cases": len(cases)}},
        )
        gaps = sum(len(b.scenario.limitations) > 0 for b in built)
        return result(
            ExecutionState.PLANNED,
            f"{len(built)} scenario(s) in {len(cases)} test case(s), plan {plan.id}; nothing was executed. "
            + ("The plan has state-changing steps: running it needs a person's approval. " if plan.destructive else "")
            + (f"{gaps} scenario(s) have limitations (see each scenario). " if gaps else "")
            + (f"{len(not_generated)} kind(s) not generated (see not_generated). " if not_generated else "")
            + "Expected business outcomes are not checked by the run itself; passing steps are not an acceptance.",
            plan_id=plan.id,
            process_id=process.id,
            process_version=process.version,
            requires_approval=plan.destructive,
            destructive_terms=plan.destructive_terms,
            scenarios=scenarios,
            not_generated=not_generated,
            planning_id=planning.id,
            cleanup_procedure=process.cleanup_procedure or None,
            cleanup_note="Documentation only: the server never runs cleanup or reverses a business operation.",
        )

    def _kind(
        self,
        kind: ScenarioKind,
        process: BusinessProcess,
        k: _Knowledge,
        limit: int,
        positive: _Built | None,
    ) -> list[_Built]:
        builders: dict[ScenarioKind, Callable[[], list[_Built]]] = {
            ScenarioKind.POSITIVE: lambda: [self._positive(process, k)],
            ScenarioKind.NEGATIVE: lambda: self._probes(process, k, limit, boundary=False),
            ScenarioKind.BOUNDARY: lambda: self._probes(process, k, limit, boundary=True),
            ScenarioKind.ROLE_BASED: lambda: self._role_based(process, k, limit),
            ScenarioKind.MAKER_CHECKER: lambda: self._maker_checker(process, k, limit),
            ScenarioKind.STATE_TRANSITION: lambda: self._state_transition(process, k, limit),
            ScenarioKind.CROSS_MODULE: lambda: [self._cross_module(process, k, positive)],
            ScenarioKind.DUPLICATE_SUBMISSION: lambda: self._duplicate(process, k, limit),
            ScenarioKind.FAILURE_RECOVERY: lambda: self._recovery(process, k, limit),
            ScenarioKind.AUTHORIZATION: lambda: self._authorization(process, k, limit),
        }
        items = builders[kind]()
        if not items:
            raise _Skip("no candidate in this process")
        return items

    # ------------------------------------------------------------------ kinds
    def _positive(self, process: BusinessProcess, k: _Knowledge) -> _Built:
        steps = process.ordered_steps()
        b = _CaseBuilder(self, process, k, ScenarioKind.POSITIVE)
        b.flow(_segments(steps, k))
        last_state = next((s.to_state for s in reversed(steps) if s.to_state), None)
        outcomes = _postconditions(steps)
        if last_state:
            outcomes.append(f"The item ends in business state '{last_state}'.")
        if not outcomes:
            outcomes.append(f"Every step of '{process.name}' completes for its own actor.")
        return b.finish(
            title=f"{process.name}: end to end",
            objective=process.objective or f"Complete '{process.name}' with each step done by its own actor.",
            outcomes=outcomes,
            points=[_point(s) for s in steps],
            risk=(RiskLevel.MEDIUM, ["the main business path"]),
        )

    def _probes(self, process: BusinessProcess, k: _Knowledge, limit: int, *, boundary: bool) -> list[_Built]:
        kind = ScenarioKind.BOUNDARY if boundary else ScenarioKind.NEGATIVE
        out: list[_Built] = []
        seen: set[str] = set()
        form_steps_ = [s for s in process.ordered_steps() if s.screen_id and k.fields_of(s)]
        if not form_steps_:
            raise _Skip("no process step references a form field")
        reasons: list[str] = []
        for pstep in form_steps_:
            if pstep.screen_id in seen:
                continue
            seen.add(pstep.screen_id or "")
            screen = k.refs.screens[pstep.screen_id or ""]
            probes = [
                c
                for c in self.bugs.negative_cases(process.app_id, screen, limit=max(limit * 4, 20))
                if (c.kind == "boundary") == boundary and c.kind != "security"
            ]
            if not probes:
                reasons.append(f"no {kind.value} probe for '{screen.name}': no constraint is known for its fields yet")
            state_steps = [s for s in process.ordered_steps() if s.screen_id == pstep.screen_id]
            for probe in probes:
                if len(out) >= limit:
                    break
                b = _CaseBuilder(self, process, k, kind)
                b.probe(pstep, probe, state_steps)
                last_step = probe.steps[-1]
                if last_step.assertion is not None:
                    rejected = last_step.assertion.kind.value == "input_rejected"
                else:
                    rejected = "rejected" in (last_step.expected or "")
                outcomes = [probe.steps[-1].expected or probe.title]
                if rejected and any(s.may_change_state for s in state_steps):
                    outcomes.append("The business state does not change: no item is created or moved by this input.")
                out.append(
                    b.finish(
                        title=f"{pstep.name}: {probe.title}",
                        objective=f"Check that '{pstep.name}' handles this input as its rules require.",
                        outcomes=outcomes,
                        points=[f"Field-level check on '{screen.name}' (structured assertion, engine-verifiable)."],
                        risk=(RiskLevel.LOW, ["input validation on a process form"]),
                        refusal=rejected,
                    )
                )
        if not out:
            raise _Skip("; ".join(reasons) or "no probe could be derived")
        return out

    def _role_based(self, process: BusinessProcess, k: _Knowledge, limit: int) -> list[_Built]:
        out: list[_Built] = []
        steps = process.ordered_steps()
        for i, pstep in enumerate(steps):
            for actor in self._not_allowed(process, k, pstep):
                if len(out) >= limit:
                    return out
                if _maker_checker_pair(process, steps, i, actor.id):
                    continue  # covered by the maker-checker scenario
                b = _CaseBuilder(self, process, k, ScenarioKind.ROLE_BASED)
                b.flow([*_segments(steps[:i], k), _Segment(actor, [pstep], attempt=True)])
                out.append(
                    b.finish(
                        title=f"{actor.name} attempts '{pstep.name}'",
                        objective=f"'{pstep.name}' is refused for {actor.name} ({actor.role}).",
                        outcomes=_refusal(pstep, actor),
                        points=[f"After the attempt by {actor.name}: {_unchanged(pstep)}", _REFUSAL_NOTE],
                        risk=(RiskLevel.HIGH, ["a permission boundary on a business step"]),
                        refusal=True,
                    )
                )
        if not out:
            raise _Skip("no actor is forbidden or excluded from any step (declare forbidden actions or actors)")
        return out

    def _maker_checker(self, process: BusinessProcess, k: _Knowledge, limit: int) -> list[_Built]:
        out: list[_Built] = []
        steps = process.ordered_steps()
        for i, pstep in enumerate(steps):
            for actor_id in _forbidden_on(process, pstep):
                if len(out) >= limit:
                    return out
                if not _maker_checker_pair(process, steps, i, actor_id):
                    continue
                actor = k.refs.actors[actor_id]
                b = _CaseBuilder(self, process, k, ScenarioKind.MAKER_CHECKER)
                b.flow([*_segments(steps[:i], k), _Segment(actor, [pstep], attempt=True)])
                out.append(
                    b.finish(
                        title=f"{actor.name} attempts '{pstep.name}' on their own item",
                        objective=(
                            f"Segregation of duties: the actor who did the earlier steps ({actor.name}) cannot also "
                            f"do '{pstep.name}'."
                        ),
                        outcomes=_refusal(pstep, actor),
                        points=[f"After the attempt: {_unchanged(pstep)}", _REFUSAL_NOTE],
                        risk=(RiskLevel.CRITICAL, ["segregation of duties (maker-checker) on a governed step"]),
                        refusal=True,
                    )
                )
        if not out:
            raise _Skip(
                "no transition forbids an actor who performs an earlier step (declare forbidden_actors on the "
                "transition of the checking step)"
            )
        return out

    def _state_transition(self, process: BusinessProcess, k: _Knowledge, limit: int) -> list[_Built]:
        steps = process.ordered_steps()
        if not process.transitions:
            raise _Skip("the process declares no state transitions")
        initial = next((s.name for s in process.states if s.initial), None)
        # the state after each prefix of the steps, shortest prefix first
        reach: dict[str, int] = {}
        state = initial
        if state:  # the item exists in its initial state once the steps before the first transition step are done
            reach[state] = next((i for i, s in enumerate(steps) if s.from_state), len(steps))
        for i, s in enumerate(steps, start=1):
            if s.to_state:
                state = s.to_state
            if state and state not in reach:
                reach[state] = i
        out: list[_Built] = []
        unexecutable: list[str] = []
        by_id = {s.id: s for s in steps}
        tried: set[tuple[str, str]] = set()
        for t in process.transitions:
            pstep = by_id.get(t.step_id or "")
            if pstep is None:
                unexecutable.append(f"{t.from_state} -> {t.to_state} ({t.action}): no process step performs it")
                continue
            starts = {x.from_state for x in _transitions_of(process, pstep)} | {pstep.from_state}
            for current, n in reach.items():
                if current in starts or (pstep.id, current) in tried or len(out) >= limit:
                    continue  # the step is legitimate from any of its own start states
                if n and steps[n - 1].id == pstep.id:
                    continue  # the same step right after itself: the duplicate-submission scenario covers it
                tried.add((pstep.id, current))
                actor = k.refs.actors.get(pstep.actor_id or "")
                b = _CaseBuilder(self, process, k, ScenarioKind.STATE_TRANSITION)
                b.flow([*_segments(steps[:n], k), _Segment(actor, [pstep], attempt=True)])
                b.limit(
                    f"'{pstep.name}' is attempted on its own screen; whether it acts on the item in '{current}' "
                    "depends on the application (the item carries the scenario's test data)."
                )
                out.append(
                    b.finish(
                        title=f"'{pstep.name}' while the item is '{current}'",
                        objective=(
                            f"'{pstep.name}' moves an item from '{t.from_state}' only; it is refused from '{current}'."
                        ),
                        outcomes=[
                            f"'{pstep.name}' is refused while the item is '{current}'.",
                            f"The item stays in '{current}'; it does not move to '{t.to_state}'.",
                        ],
                        points=[f"Business state after the attempt is still '{current}'.", _REFUSAL_NOTE],
                        risk=(RiskLevel.HIGH, ["an invalid business state transition"]),
                        refusal=True,
                    )
                )
        if not out:
            raise _Skip(
                "; ".join(unexecutable)
                or "no state other than each transition's start state is reachable by the process steps"
            )
        if unexecutable:
            for item in out:
                item.scenario.limitations.append("Not covered (no step performs it): " + "; ".join(unexecutable))
        return out

    def _cross_module(self, process: BusinessProcess, k: _Knowledge, positive: _Built | None) -> _Built:
        steps = process.ordered_steps()
        modules = list(dict.fromkeys(m for s in steps if (m := s.module or k.module_of(s))))
        if len(modules) < 2:
            raise _Skip("the process steps run in fewer than two modules")
        handoffs = [
            f"Data entered in '{a.module or k.module_of(a)}' ({a.name}) is what '{b.name}' works on in "
            f"'{b.module or k.module_of(b)}'."
            for a, b in pairwise(steps)
            if (a.module or k.module_of(a)) != (b.module or k.module_of(b))
        ]
        title = f"{process.name}: across modules {', '.join(modules)}"
        objective = "The item and its data stay consistent as the process crosses application modules."
        outcomes = [*handoffs, "Values entered earlier appear unchanged where later steps show them."]
        risk = (RiskLevel.MEDIUM, [f"data handed between {len(modules)} modules"])
        if positive is not None:
            # same steps as the end-to-end scenario: share its cases instead of running the flow twice
            s = positive.scenario
            scenario = BusinessScenario(
                **{
                    **s.model_dump(exclude={"id"}),
                    "kind": ScenarioKind.CROSS_MODULE,
                    "title": _clip(title),
                    "objective": objective,
                    "expected_outcomes": outcomes,
                    "verification_points": handoffs,
                    "risk": risk[0],
                    "risk_reasons": risk[1],
                    "limitations": [*s.limitations, f"Shares the test cases of the end-to-end scenario {s.id}."],
                }
            )
            for tc in positive.cases:
                tc.context.setdefault("shared_scenarios", []).append(
                    {"scenario_id": scenario.id, "scenario_kind": scenario.kind.value}
                )
            return _Built(scenario)
        b = _CaseBuilder(self, process, k, ScenarioKind.CROSS_MODULE)
        b.flow(_segments(steps, k))
        return b.finish(title=title, objective=objective, outcomes=outcomes, points=handoffs, risk=risk)

    def _duplicate(self, process: BusinessProcess, k: _Knowledge, limit: int) -> list[_Built]:
        steps = process.ordered_steps()
        out: list[_Built] = []
        for i, pstep in enumerate(steps):
            if len(out) >= limit:
                break
            if not (pstep.may_change_state and k.controls_of(pstep) and pstep.screen_id):
                continue
            actor = k.refs.actors.get(pstep.actor_id or "")
            b = _CaseBuilder(self, process, k, ScenarioKind.DUPLICATE_SUBMISSION)
            b.flow([*_segments(steps[: i + 1], k)], repeat_last=True)
            out.append(
                b.finish(
                    title=f"'{pstep.name}' sent twice with the same data",
                    objective=f"Sending '{pstep.name}' again with the same data creates or moves no second item.",
                    outcomes=[
                        "The second attempt is refused or recognised as a duplicate.",
                        "Exactly one item carries this scenario's test data, in the state the first attempt left it.",
                    ],
                    points=[
                        f"Count of items with the scenario's test data after '{pstep.name}' twice is 1.",
                        _REFUSAL_NOTE,
                    ],
                    risk=(
                        RiskLevel.HIGH,
                        ["a repeated state-changing operation (an explicit scenario, never a retry)"],
                    ),
                    refusal=True,
                    actor=actor,
                )
            )
        if not out:
            raise _Skip("no state-changing step has an observed control to send twice")
        return out

    def _recovery(self, process: BusinessProcess, k: _Knowledge, limit: int) -> list[_Built]:
        steps = process.ordered_steps()
        out: list[_Built] = []
        for i, pstep in enumerate(steps):
            if len(out) >= limit:
                break
            screen = k.refs.screens.get(pstep.screen_id or "")
            if not (screen and pstep.may_change_state and k.controls_of(pstep) and k.has_form(screen)):
                continue
            b = _CaseBuilder(self, process, k, ScenarioKind.FAILURE_RECOVERY)
            b.flow([*_segments(steps[: i + 1], k)], abandon_last=True)
            out.append(
                b.finish(
                    title=f"'{pstep.name}' abandoned part-way, then completed",
                    objective=(
                        f"Leaving '{screen.name}' before '{pstep.name}' is sent leaves no partial item, and the step "
                        "can be completed afterwards."
                    ),
                    outcomes=[
                        "The abandoned attempt creates or changes nothing.",
                        "After the step is done again, exactly one item carries this scenario's test data.",
                        *_postconditions([pstep]),
                    ],
                    points=[
                        f"No item with the scenario's test data exists after leaving '{screen.name}'.",
                        _point(pstep),
                    ],
                    risk=(RiskLevel.MEDIUM, ["an interrupted state-changing step"]),
                )
            )
        if not out:
            raise _Skip("no state-changing step has a form to abandon part-way")
        return out

    def _authorization(self, process: BusinessProcess, k: _Knowledge, limit: int) -> list[_Built]:
        out: list[_Built] = []
        for pstep in process.ordered_steps():
            if len(out) >= limit:
                break
            if not (pstep.may_change_state and pstep.screen_id and k.controls_of(pstep)):
                continue
            b = _CaseBuilder(self, process, k, ScenarioKind.AUTHORIZATION)
            b.flow([_Segment(None, [pstep], attempt=True)], anonymous=True)
            out.append(
                b.finish(
                    title=f"'{pstep.name}' without signing in",
                    objective=f"'{pstep.name}' needs an authenticated, permitted user.",
                    outcomes=[
                        "The screen is refused or redirects to sign-in; the step cannot be performed.",
                        "No business state changes.",
                    ],
                    points=["No item changes state; no request of the step succeeds (HAR).", _REFUSAL_NOTE],
                    risk=(RiskLevel.HIGH, ["unauthenticated access to a state-changing step"]),
                    refusal=True,
                )
            )
        if not out:
            raise _Skip("no state-changing step has a screen and an observed control")
        return out

    # ------------------------------------------------------------------ helpers
    def _not_allowed(self, process: BusinessProcess, k: _Knowledge, pstep: ProcessStep) -> list[BusinessActor]:
        """Process actors (other than the step's own) that the knowledge says may not take this step."""
        transitions = _transitions_of(process, pstep)
        text = _words(f"{pstep.name} {pstep.action}")
        out: list[BusinessActor] = []
        for actor_id in process.actor_ids:
            actor = k.refs.actors.get(actor_id)
            if actor is None or actor_id == pstep.actor_id:
                continue
            forbidden_action = any(_words(f.replace("_", " ")) <= text for f in actor.forbidden if _words(f))
            # forbidden by any of the step's transitions, or allowed by none of them
            excluded = any(actor_id in t.forbidden_actor_ids for t in transitions) or (
                bool(transitions)
                and all(t.allowed_actor_ids and actor_id not in t.allowed_actor_ids for t in transitions)
            )
            if forbidden_action or excluded:
                out.append(actor)
        return out


# ----------------------------------------------------------------------------- knowledge and case building
class _Knowledge:
    """Application knowledge for one process, with the lookups scenario building needs."""

    def __init__(self, refs: _AppRefs) -> None:
        self.refs = refs
        self.rules = list(refs.rules.values())
        self.login: Screen | None = next(
            (s for s in refs.screens.values() if s.last_observation.fields and is_login_like(s.last_observation)),
            None,
        )

    def comps(self, pstep: ProcessStep) -> list[Component]:
        return [self.refs.components[c] for c in pstep.component_ids if c in self.refs.components]

    def fields_of(self, pstep: ProcessStep) -> list[Component]:
        return [c for c in self.comps(pstep) if c.kind == "field"]

    def controls_of(self, pstep: ProcessStep) -> list[Component]:
        return [c for c in self.comps(pstep) if c.kind == "control"]

    def form_values(self, screen: Screen, token: str) -> list[tuple[FieldObservation, str]]:
        return build_form_values(self.rules, screen, token=token)

    @staticmethod
    def has_form(screen: Screen) -> bool:
        return any(f.visible and f.enabled for f in screen.last_observation.fields)

    def marker(self, screen: Screen, values: list[tuple[FieldObservation, str]]) -> str | None:
        """The first generated value that is unique to this scenario (it changes with the token)."""
        other = dict((f.name, v) for f, v in self.form_values(screen, "0f0f0f"))
        return next((v for f, v in values if other.get(f.name) != v and f.type != "password"), None)

    def module_of(self, pstep: ProcessStep) -> str | None:
        screen = self.refs.screens.get(pstep.screen_id or "")
        if screen is None:
            return None
        first = urlsplit(screen.url).path.strip("/").split("/")[0]
        return first or None

    def after_click(self, screen_id: str, label: str) -> str | None:
        """The screen an observed navigation edge says this click leads to."""
        for e in self.refs.edges.values():
            if e.from_screen_id == screen_id and label and label.lower() in e.action.lower():
                return e.to_screen_id
        return None

    def edge_label(self, from_id: str, to_id: str) -> str | None:
        """The control label in an observed edge's action (e.g. ``click 'Open'``)."""
        for e in self.refs.edges.values():
            if e.from_screen_id == from_id and e.to_screen_id == to_id and (m := re.search(r"'([^']+)'", e.action)):
                return m.group(1)
        return None

    def entry_to(self, screen_id: str) -> str | None:
        """A screen with an observed edge into ``screen_id`` (where its items are listed or opened from)."""
        return next(
            (
                e.from_screen_id
                for e in self.refs.edges.values()
                if e.to_screen_id == screen_id
                and e.from_screen_id != screen_id
                and e.from_screen_id != (self.login.id if self.login else None)
            ),
            None,
        )


_OBSERVES = {"source", "ui", "query", "params", "db_path", "database", "when", "har", "api", "log", "expect"}


def _check_key(check: OutcomeCheck) -> str:
    """What a check observes, without its identity or wording."""
    return json.dumps(check.model_dump(mode="json", include=_OBSERVES), sort_keys=True)


class _CaseBuilder:
    """Builds one scenario's cases. Holds the scenario's unique test data token and its limitations."""

    def __init__(self, planner: ScenarioPlanner, process: BusinessProcess, k: _Knowledge, kind: ScenarioKind) -> None:
        self.planner = planner
        self.process = process
        self.k = k
        self.kind = kind
        self.scenario_id = new_id("scn")
        self.token = new_id("t")[-6:]
        self.cases: list[TestCase] = []
        self.limitations: list[str] = []
        self.actors: list[BusinessActor] = []
        self.step_ids: list[str] = []
        self.preconditions: list[str] = [_ENVIRONMENT]
        self.secrets: list[str] = []
        self.state_changing = False
        self.values: dict[str, list[tuple[FieldObservation, str]]] = {}
        self.marker: str | None = None
        self.check_count = 0
        self.established: set[str] = set()  # checks an earlier case of this scenario already asserts

    def limit(self, text: str) -> None:
        if text not in self.limitations:
            self.limitations.append(text)

    # ---------------------------------------------------------------- flows
    def flow(
        self,
        segments: list[_Segment],
        *,
        repeat_last: bool = False,
        abandon_last: bool = False,
        anonymous: bool = False,
    ) -> None:
        for n, seg in enumerate(segments):
            last = n == len(segments) - 1
            steps, start_url, loc = self._start(seg.actor, anonymous=anonymous)
            if n:  # a fresh browser context: the item an earlier segment made has to be found first
                steps += self._locate(seg.steps[0])
                loc = seg.steps[0].screen_id
            first = len(steps)
            attempt_from: int | None = None
            for j, pstep in enumerate(seg.steps):
                final = last and j == len(seg.steps) - 1
                if seg.attempt and j == len(seg.steps) - 1:
                    attempt_from = len(steps)
                if final and abandon_last:
                    steps += self._abandon(pstep, loc)
                    loc = None
                new, loc = self._actions(pstep, loc, reuse=final and abandon_last)
                steps += new
                if final and repeat_last:
                    attempt_from = len(steps)
                    again_at = None
                    if n and pstep.screen_id not in self.values:  # no form to refill: find the same item again
                        steps += self._locate(pstep)
                        again_at = pstep.screen_id
                    again, loc = self._actions(pstep, again_at, reuse=True)
                    steps += again
            if seg.attempt and not any(st.destructive for st in steps[first:]):
                self.limit(
                    f"The attempted step '{seg.steps[-1].name}' has no state-changing control, so the attempt only "
                    "opens its screen and fills it; a refusal shows only if the application blocks the screen."
                )
            attempt = [st.id for st in steps[attempt_from:]] if attempt_from is not None else []
            self._case(
                seg,
                steps,
                start_url,
                attempt=attempt,
                expects_refusal=seg.attempt or (last and repeat_last),
                proves_one_item=last and (repeat_last or abandon_last),
            )

    def probe(self, pstep: ProcessStep, probe: TestCase, same_screen: list[ProcessStep]) -> None:
        """A negative/boundary probe from the bug hunter, signed in as the step's actor."""
        actor = self.k.refs.actors.get(pstep.actor_id or "")
        steps, start_url, loc = self._start(actor)
        screen = self.k.refs.screens[pstep.screen_id or ""]
        if loc != screen.id:
            steps.append(_navigate(screen))
        state_labels = {c.name.lower() for s in same_screen if s.may_change_state for c in self.k.controls_of(s)}
        sent: TestStep | None = None  # the click that submits the input
        for st in probe.steps:
            copy = st.model_copy(update={"id": new_id("step")})
            if copy.action is StepAction.CLICK:
                sent = copy
                if (copy.target or "").lower() in state_labels:
                    copy.destructive = True
                    self.state_changing = True
            steps.append(copy)
        if pstep.depends_on:
            self.limit(
                f"The probe opens '{screen.name}' directly; it does not first perform the steps '{pstep.name}' "
                "depends on."
            )
        self.step_ids.append(pstep.id)
        judged = {"assert_step_id": steps[-1].id, "accepts": probe.context["probe"]["accepts"]}
        checks = self._probe_checks(screen, probe.context["probe"], same_screen, sent, steps)
        self._case(
            _Segment(actor, [pstep]),
            steps,
            start_url,
            title=probe.title,
            tags=probe.tags,
            checks=checks,
            context={"input_probe": judged},
        )

    def _probe_checks(
        self,
        screen: Screen,
        data: dict[str, Any],
        same_screen: list[ProcessStep],
        sent: TestStep | None,
        steps: list[TestStep],
    ) -> list[OutcomeCheck]:
        """The postcondition checks that can judge this input, filled with what this case alone types."""
        typed, probed, accepts = data["values"], data["field"], data["accepts"]
        fields = {f.name: f for f in screen.last_observation.fields}
        self.token = data["token"]
        self.values[screen.id] = [(fields[name], value) for name, value in typed.items()]
        other = {f.name: v for f, v in self.k.form_values(screen, "0f0f0f")}
        own = [
            name
            for name, value in typed.items()
            if name != probed and name in other and other[name] != value and fields[name].type != "password"
        ]
        self.marker = typed[own[0]] if own else None
        unique = {f"field:{name}" for name in own}
        unique |= {"marker"} if own else set()
        unique |= {"token"} if any(self.token in typed[name] for name in own) else set()

        label = (sent.target or "").lower() if sent else None
        sources = [
            s for s in same_screen if s.may_change_state and label in {c.name.lower() for c in self.k.controls_of(s)}
        ]
        if not sources:
            why = (
                f"No state-changing process step references '{sent.target}', the control that sends this input"
                if sent
                else "This input is not submitted (the browser cuts it while typing, or no submit control is known)"
            )
            self.limit(f"{why}, so no outcome check applies and the business verdict will be 'unverified'.")
            return []
        declared = [(s, c.check) for s in sources for c in s.postconditions if c.check is not None]
        if not declared:
            self.limit(
                "No outcome check is defined for the step this input is sent to, so the business verdict will be "
                "'unverified'. Add a database or API check to its postconditions."
            )
        out: dict[str, OutcomeCheck] = {}
        for pstep, check in declared:
            judged, why = _for_probe(check, probed=probed, unique=unique, accepts=accepts)
            if judged is None:
                self.limit(f"Check '{check.description}' of '{pstep.name}' is not used for this input: it {why}.")
                continue
            if (filled := self._fill(judged, pstep)) is not None:
                out.setdefault(_check_key(filled), self._attach(filled, pstep, steps))
        return list(out.values())

    # ---------------------------------------------------------------- pieces
    def _start(self, actor: BusinessActor | None, *, anonymous: bool = False) -> tuple[list[TestStep], str, str | None]:
        """Sign-in steps for ``actor`` from the observed login screen, the start URL and where they leave the user."""
        login = self.k.login
        base = self.k.refs.app.base_url
        if anonymous:
            self.preconditions.append("No user is signed in (a fresh browser context).")
            return [], base, None
        if actor is not None and actor not in self.actors:
            self.actors.append(actor)
        if actor is None:
            self.limit("A step has no actor, so its case does not sign in.")
            return [], login.url if login else base, None
        if not actor.login_ref:
            self.limit(f"{actor.name} has no login reference (register_business_actor login_ref); not signed in.")
            return [], login.url if login else base, None
        if login is None:
            self.limit("No login screen was observed, so no case signs in; record the login screen first.")
            return [], base, None
        name = re.sub(r"[^A-Za-z0-9_]", "_", actor.login_ref)
        if name != actor.login_ref:
            self.limit(f"Login reference '{actor.login_ref}' is used as secret name '{name}'.")
        user_ref, pass_ref = f"${{secret:{name}_USERNAME}}", f"${{secret:{name}_PASSWORD}}"
        if not (SECRET_REF.fullmatch(user_ref) and len(name) + len("_USERNAME") <= _SECRET_NAME_MAX):
            self.limit(f"Login reference '{actor.login_ref}' is too long for a secret name; not signed in.")
            return [], login.url, None
        obs = login.last_observation
        user = next((f for f in obs.fields if f.visible and f.type not in ("password", "checkbox", "radio")), None)
        password = next((f for f in obs.fields if f.type == "password"), None)
        submit = find_submit(obs)
        steps = [st for f, v in ((user, user_ref), (password, pass_ref)) if f and (st := value_step(f, v))]
        if submit:
            steps.append(click_step(submit))
        else:
            self.limit(f"No sign-in control was observed on '{login.name}'.")
        secret = f"Secret references {name}_USERNAME and {name}_PASSWORD for {actor.name} (names only)."
        if secret not in self.secrets:
            self.secrets.append(secret)
            self.preconditions.append(f"{actor.name} ({actor.role}) can sign in with the {name} secrets.")
        return steps, login.url, self.k.after_click(login.id, submit.label) if submit else None

    def _locate(self, pstep: ProcessStep) -> list[TestStep]:
        """A later actor finds the item an earlier actor made (decision: unique test data, then search)."""
        screen = self.k.refs.screens.get(pstep.screen_id or "")
        if screen is None:
            return []
        entry = self.k.refs.screens.get(self.k.entry_to(screen.id) or "")  # never the login screen
        if entry is not None and self.marker and (found := self._search(entry, screen)):
            return found
        steps = [_navigate(entry)] if entry else []
        marker = f" (it carries '{self.marker}')" if self.marker else ""
        steps.append(
            TestStep(
                action=StepAction.AI_ACTION,
                target=_clip(
                    f"Find the item created earlier in this scenario{marker} and open it on '{screen.name}'", 500
                ),
            )
        )
        self.limit(_LOCATE_NOTE)
        if not self.marker:
            self.limit("No generated value carries the scenario's test data token, so the item is hard to find.")
        return steps

    def _search(self, entry: Screen, screen: Screen) -> list[TestStep] | None:
        """Search the entry screen for the scenario's unique value, then open the item with the observed control
        that leads to ``screen``. None when the entry screen has no search field or that control is unknown."""
        obs = entry.last_observation
        field_ = next(
            (
                f
                for f in obs.fields
                if f.visible
                and f.enabled
                and f.type not in ("password", "checkbox", "radio", "select")
                and (f.type == "search" or _SEARCH.search(f.name) or _SEARCH.search(f.label or ""))
            ),
            None,
        )
        open_label = self.k.edge_label(entry.id, screen.id)
        opener = next((c for c in obs.controls if open_label and c.label == open_label), None)
        if field_ is None or opener is None or self.marker is None:
            return None
        steps = [_navigate(entry)]
        if (typed := value_step(field_, self.marker)) is None:
            return None
        steps.append(typed)
        submit = find_submit(obs)
        if submit is not None and submit.label != opener.label:
            steps.append(click_step(submit))
        steps.append(click_step(opener))
        return steps

    def _actions(
        self, pstep: ProcessStep, loc: str | None, *, reuse: bool = False
    ) -> tuple[list[TestStep], str | None]:
        """The UI steps of one process step, from its observed components."""
        if pstep.id not in self.step_ids:
            self.step_ids.append(pstep.id)
        screen = self.k.refs.screens.get(pstep.screen_id or "")
        steps: list[TestStep] = []
        if screen and loc != screen.id:
            steps.append(_navigate(screen))
            loc = screen.id
        fields, controls = self.k.fields_of(pstep), self.k.controls_of(pstep)
        if screen and (fields or (reuse and screen.id in self.values)):
            values = self.values.get(screen.id) if reuse else None
            if values is None:
                values = self.k.form_values(screen, self.token)
                self.values[screen.id] = values
                self.marker = self.marker or self.k.marker(screen, values)
            steps += form_steps(values)
        for c in controls:
            st = click_step(ControlObservation.model_validate(c.data))
            if pstep.may_change_state:
                st.destructive = True
                self.state_changing = True
            steps.append(st)
            loc = self.k.after_click(c.screen_id, c.name)
        if not (fields or controls):
            steps.append(
                TestStep(
                    action=StepAction.AI_ACTION, target=_clip(pstep.action, 500), destructive=pstep.may_change_state
                )
            )
            self.state_changing = self.state_changing or pstep.may_change_state
            self.limit(
                f"Step '{pstep.name}' references no observed component, so it is a free-form step (direct engines "
                "report it blocked). Link its fields and controls to make it executable."
            )
            loc = None
        return steps, loc

    def _abandon(self, pstep: ProcessStep, loc: str | None) -> list[TestStep]:
        """Fill the step's form, then leave before sending it."""
        screen = self.k.refs.screens[pstep.screen_id or ""]
        filled = loc == screen.id and screen.id in self.values  # an earlier step of this case filled the form
        steps = [] if loc == screen.id else [_navigate(screen)]
        if not filled:
            values = self.values.setdefault(screen.id, self.k.form_values(screen, self.token))
            self.marker = self.marker or self.k.marker(screen, values)
            steps += form_steps(values)
        login = self.k.login.id if self.k.login else None
        process_screens = [
            self.k.refs.screens[i] for s in self.process.steps if (i := s.screen_id or "") in self.k.refs.screens
        ]
        # leave to a screen outside the process first (it is the least likely to act on the item)
        rest = [s for s in self.k.refs.screens.values() if s not in process_screens]
        others = [s for s in [*rest, *process_screens] if s.id not in (screen.id, login)]
        target = others[0] if others else None
        if target is None:
            self.limit("No other screen is known to leave to; the abandon step reloads the same screen.")
            target = screen
        steps.append(_navigate(target))
        return steps

    def _case(
        self,
        seg: _Segment,
        steps: list[TestStep],
        start_url: str,
        *,
        title: str | None = None,
        tags: list[str] | None = None,
        attempt: list[str] | None = None,
        expects_refusal: bool | None = None,
        checks: list[OutcomeCheck] | None = None,
        context: dict[str, Any] | None = None,
        proves_one_item: bool = False,
    ) -> None:
        if not steps:
            self.limit("A segment produced no steps.")
            return
        refusal = seg.attempt if expects_refusal is None else expects_refusal
        checks = self._checks(seg, steps) if checks is None else checks
        self.check_count += len(checks)
        if proves_one_item and checks and not any(c.required and c.counts_items() for c in checks):
            self.limit(
                f"No check of '{seg.steps[-1].name}' can tell one item from two, so this scenario's business verdict "
                "will be 'unverified' even if every check holds. Add one, for example SELECT COUNT(*) ... "
                "equals_number 1."
            )
        kinds = sorted({_EVIDENCE_OF[c.source] for c in checks if c.source in _EVIDENCE_OF})
        who = seg.actor.name if seg.actor else "anonymous"
        names = ", ".join(s.name for s in seg.steps)
        prefix = "[expects refusal] " if seg.attempt else ""
        tc = TestCase(
            app_id=self.process.app_id,
            title=_clip(f"{prefix}{self.process.name} / {self.kind.value} / {who}: {title or names}"),
            kind=self.kind.value,
            origin="business_process",
            priority=2 if refusal or self.state_changing else 3,
            start_url=start_url,
            preconditions=[c.description for s in seg.steps for c in s.preconditions],
            steps=steps,
            tags=["business", self.kind.value, *(tags or [])],
            context={
                "scenario_id": self.scenario_id,
                "scenario_kind": self.kind.value,
                "process_id": self.process.id,
                "process_version": self.process.version,
                "process_step_ids": [s.id for s in seg.steps],
                "actor_id": seg.actor.id if seg.actor else None,
                "expects_refusal": refusal,
                "proves_one_item": proves_one_item,
                "test_data_token": self.token,
                "depends_on_case_ids": [c.id for c in self.cases],
                "outcome_checks": [c.model_dump(mode="json") for c in checks],
                "outcome_evidence_kinds": kinds,
                "attempt_step_ids": list(attempt or []),
                "attempt_process_step_id": seg.steps[-1].id if refusal else None,
                **(context or {}),
            },
        )
        self.cases.append(tc)

    # ---------------------------------------------------------------- outcome checks
    def _checks(self, seg: _Segment, steps: list[TestStep]) -> list[OutcomeCheck]:
        """The declared postcondition checks of the segment's steps, ready to run: placeholders filled in, inverted
        for a step the business expects to be refused, UI checks given their own assertion step."""
        out: list[OutcomeCheck] = []
        for pstep in seg.steps:
            refused = seg.attempt and pstep is seg.steps[-1]
            for cond in pstep.postconditions:
                if cond.check is None:
                    continue
                check = self._fill(cond.check, pstep)
                if check is not None:
                    key = _check_key(check)
                    if not refused:
                        self.established.add(key)
                    elif key in self.established:
                        # An earlier case already makes it hold; its opposite would reject a correct refusal.
                        self.limit(
                            f"Check '{check.description}' of '{pstep.name}' is not used for the refusal: an earlier "
                            "case of this scenario already establishes it."
                        )
                        check = None
                    else:
                        check = self._invert(check, pstep)
                if check is not None:
                    out.append(self._attach(check, pstep, steps))
        return out

    @staticmethod
    def _attach(check: OutcomeCheck, pstep: ProcessStep, steps: list[TestStep]) -> OutcomeCheck:
        """The check tied to the step it decides; a UI check gets its own assertion step."""
        check = check.model_copy(update={"process_step_id": pstep.id})
        if check.source is OutcomeSource.UI and check.ui is not None:
            assert_step = TestStep(action=StepAction.ASSERT, target=_clip(check.description, 500), assertion=check.ui)
            steps.append(assert_step)
            check = check.model_copy(update={"step_id": assert_step.id})
        return check

    def _fill(self, check: OutcomeCheck, pstep: ProcessStep) -> OutcomeCheck | None:
        values = {f.name: v for vals in self.values.values() for f, v in vals}

        def sub(text: str, *, escape_regex: bool = False, url_encode: bool = False) -> str:
            def one(m: re.Match[str]) -> str:
                key = m.group(1)
                if key == "token":
                    val = self.token
                elif key == "marker":
                    if self.marker is None:
                        raise LookupError("{marker} (no generated value identifies the item)")
                    val = self.marker
                else:
                    name = key.split(":", 1)[1]
                    if name not in values:
                        raise LookupError(f"{{field:{name}}} (the scenario fills no field '{name}')")
                    val = values[name]
                if url_encode:
                    return quote(val, safe="")
                return re.escape(val) if escape_regex else val

            return _PLACEHOLDER.sub(one, text)

        data = check.model_dump(mode="json")
        is_regex = bool(data.get("expect") and data["expect"].get("op") in ("matches", "not_matches"))
        try:
            data["params"] = [sub(p) if isinstance(p, str) else p for p in data["params"]]
            for outer, inner in (
                ("har", "url_contains"),
                ("api", "url"),
                ("log", "contains"),
                ("ui", "value"),
                ("expect", "value"),
            ):
                if data.get(outer) and isinstance(data[outer].get(inner), str):
                    data[outer][inner] = sub(
                        data[outer][inner],
                        escape_regex=is_regex and outer == "expect",
                        url_encode=outer == "api" and inner == "url",
                    )
            return OutcomeCheck.model_validate(data)
        except (LookupError, ValidationError) as missing:
            self.limit(f"Check '{check.description}' of '{pstep.name}' is left out: it uses {missing}.")
            return None

    def _invert(self, check: OutcomeCheck, pstep: ProcessStep) -> OutcomeCheck | None:
        """The check that holds when the attempted step was refused: its postcondition must not hold."""
        why = None
        if check.source is OutcomeSource.UI:
            why = "UI checks are not inverted"
        elif check.expect is not None and check.expect.op not in INVERSE_OP:
            why = f"'{check.expect.op.value}' has no opposite"
        if why:
            self.limit(f"Check '{check.description}' of '{pstep.name}' is not used for the refusal: {why}.")
            return None
        update: dict[str, Any] = {"description": _clip(f"Not: {check.description}", 1000)}
        if check.expect is not None:
            update["expect"] = check.expect.model_copy(update={"op": INVERSE_OP[check.expect.op]})
        if check.source is OutcomeSource.API_GET and check.api is not None and check.api.expected_status != 404:
            update["api"] = check.api.model_copy(update={"expected_status": None, "not_found_as_absent": True})
        return OutcomeCheck.model_validate(check.model_copy(update=update).model_dump())

    def finish(
        self,
        *,
        title: str,
        objective: str,
        outcomes: list[str],
        points: list[str],
        risk: tuple[RiskLevel, list[str]],
        refusal: bool = False,
        actor: BusinessActor | None = None,
    ) -> _Built:
        if not self.cases:
            raise _Skip(f"'{title}' produced no test case: " + "; ".join(self.limitations))
        if not self.check_count and self.kind not in (ScenarioKind.NEGATIVE, ScenarioKind.BOUNDARY):
            self.limit(
                "No outcome check is defined for these steps' postconditions, so the business outcome will be "
                "'unverified' whatever the steps do. Add a check to the postconditions of the process steps."
            )
        level, reasons = risk
        reasons = list(reasons)
        if self.state_changing:
            reasons.append("changes business state (needs approval to run)")
        multi = len({a.id for a in self.actors}) > 1
        if multi:
            reasons.append(f"{len({a.id for a in self.actors})} actors hand the item over")
        level = _risk(level, self.state_changing and level is RiskLevel.LOW)
        evidence = [_SCREENSHOTS]
        if self.state_changing or refusal:
            evidence.append(_OUTCOME_EVIDENCE)
        test_data = [
            *self.secrets,
            f"Unique test data token '{self.token}' in this scenario's generated values"
            + (f" (e.g. '{self.marker}')." if self.marker else "."),
        ]
        actors = list(dict.fromkeys([*(a.id for a in self.actors), *([actor.id] if actor else [])]))
        return _Built(
            BusinessScenario(
                id=self.scenario_id,
                process_id=self.process.id,
                process_version=self.process.version,
                kind=self.kind,
                title=_clip(title),
                objective=_clip(objective, 2000),
                actor_ids=actors,
                roles=list(dict.fromkeys(self.k.refs.actors[a].role for a in actors if a in self.k.refs.actors)),
                preconditions=list(dict.fromkeys(self.preconditions)),
                test_data=test_data,
                test_data_token=self.token,
                test_case_ids=[c.id for c in self.cases],
                process_step_ids=list(self.step_ids),
                expected_outcomes=outcomes,
                expects_refusal=refusal,
                verification_points=points,
                required_evidence=evidence,
                state_changing=self.state_changing,
                outcome_check_count=self.check_count,
                risk=level,
                risk_reasons=reasons,
                limitations=list(self.limitations),
            ),
            list(self.cases),
        )


# ----------------------------------------------------------------------------- small functions
def _for_probe(check: OutcomeCheck, *, probed: str, unique: set[str], accepts: bool) -> tuple[OutcomeCheck | None, str]:
    """The check that can judge one input probe, or why this one cannot.

    A valid edge value is judged by the check as declared. A rejected input must leave nothing behind, which only a
    plain look-up of the record by values this case alone typed can show."""
    state = check.source in (OutcomeSource.DATABASE, OutcomeSource.API_GET)
    if not state:
        if accepts:
            return check.model_copy(update={"when": "end_of_run"}), ""
        return None, "describes a successful submission, and a request or a page appears even when input is refused"
    looked_up = (
        check.params if check.source is OutcomeSource.DATABASE else [check.api.url if check.api is not None else ""]
    )
    refs = {ref for text in looked_up if isinstance(text, str) for ref in _PLACEHOLDER.findall(text)}
    if not accepts and f"field:{probed}" in refs:
        return None, "looks the record up by the value under test, which the application may have changed or dropped"
    if not refs & unique:
        return None, "does not look the record up by a value that only this case typed"
    judged = check.model_copy(update={"when": "end_of_run"})
    if accepts:
        return judged, ""
    expect = check.expect
    assert expect is not None  # required for database and API checks
    if expect.op not in _STORED_OPS or (expect.op is ExpectOp.COUNT_EQUALS and expect.value == "0"):
        return None, "does not describe a stored record"
    nothing = Expectation(op=ExpectOp.ABSENT)
    update: dict[str, Any] = {"description": _clip(f"Not stored: {check.description}", 1000)}
    if check.source is OutcomeSource.DATABASE:
        found = _LOOKUP.match(check.query or "")
        bound = all(isinstance(p, str) and _PLACEHOLDER.fullmatch(p) for p in check.params)
        if found is None or not bound:
            return None, (
                "is not a plain look-up by the typed values (SELECT ... FROM table WHERE column = ?), so 'no row' "
                "would not show that nothing was stored"
            )
        what, grouped = found["what"].strip(), "group" in (found["tail"] or "").lower()
        if _AGGREGATE.search(what) and not grouped:
            if not _PLAIN_COUNT.fullmatch(what):
                return None, "aggregates, which returns a row even when nothing is stored"
            nothing = Expectation(op=ExpectOp.EQUALS_NUMBER, value="0")
    else:
        assert check.api is not None
        last = (check.api.json_path or "").split(".")[-1]
        if expect.op is ExpectOp.COUNT_EQUALS:
            nothing = Expectation(op=ExpectOp.COUNT_EQUALS, value="0")
        elif _COUNTED_PATH.search(last):
            return None, f"reads '{last}', where 0 is a value and not an absence"
        if check.api.expected_status != 404:
            update["api"] = check.api.model_copy(update={"expected_status": None, "not_found_as_absent": True})
    update["expect"] = nothing
    return OutcomeCheck.model_validate(judged.model_copy(update=update).model_dump()), ""


def _navigate(screen: Screen) -> TestStep:
    return TestStep(action=StepAction.NAVIGATE, target=screen.url, value=screen.url)


def _segments(steps: list[ProcessStep], k: _Knowledge) -> list[_Segment]:
    """Consecutive steps of the same actor form one segment (one browser context)."""
    out: list[_Segment] = []
    for s in steps:
        actor = k.refs.actors.get(s.actor_id or "")
        if out and (out[-1].actor.id if out[-1].actor else None) == (actor.id if actor else None):
            out[-1].steps.append(s)
        else:
            out.append(_Segment(actor, [s]))
    return out


def _transitions_of(process: BusinessProcess, pstep: ProcessStep) -> list[StateTransition]:
    return [t for t in process.transitions if t.step_id == pstep.id]


def _forbidden_on(process: BusinessProcess, pstep: ProcessStep) -> list[str]:
    return list(dict.fromkeys(aid for t in _transitions_of(process, pstep) for aid in t.forbidden_actor_ids))


def _maker_checker_pair(process: BusinessProcess, steps: list[ProcessStep], i: int, actor_id: str) -> bool:
    """The actor is forbidden on step ``i``'s transition and performed an earlier step of the process."""
    return actor_id in _forbidden_on(process, steps[i]) and any(s.actor_id == actor_id for s in steps[:i])


def _postconditions(steps: list[ProcessStep]) -> list[str]:
    return [c.description for s in steps for c in s.postconditions]


def _point(s: ProcessStep) -> str:
    after = [c.description for c in s.postconditions]
    if s.to_state:
        after.append(f"state '{s.to_state}'")
    return f"After '{s.name}': " + ("; ".join(after) if after else "the step completed for its actor.")


def _unchanged(s: ProcessStep) -> str:
    return f"the item is still '{s.from_state}'." if s.from_state else "no business state changed."


def _refusal(pstep: ProcessStep, actor: BusinessActor) -> list[str]:
    out = [f"{actor.name} cannot complete '{pstep.name}': the application refuses it or does not offer it."]
    if pstep.from_state and pstep.to_state:
        out.append(f"The item stays in '{pstep.from_state}'; it does not move to '{pstep.to_state}'.")
    else:
        out.append("No business state changes.")
    return out
