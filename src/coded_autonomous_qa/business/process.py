"""Business Process Intelligence: actors and end-to-end processes built on discovered application knowledge.

The engine only records and links knowledge. It never runs anything, and nothing it stores is ``verified``: a process
is decided by an executed scenario whose business outcome the server checks (a later phase). Every reference a
proposal makes (screen, component, navigation edge, workflow, rule, actor) must exist in the same application, so a
process cannot point at invented things.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from coded_autonomous_qa.business.models import (
    DECLARED_CONFIDENCE_CAP,
    HOST_CONFIDENCE_CAP,
    BusinessActor,
    BusinessProcess,
    KnowledgeOrigin,
    ProcessProposal,
    ProcessStep,
    StateTransition,
)
from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.knowledge.models import (
    Application,
    BusinessRule,
    Evidence,
    EvidenceKind,
    ExecutionState,
    RuleStatus,
    RuleType,
    Screen,
    Workflow,
    new_id,
    stable_hash,
    utcnow,
)
from coded_autonomous_qa.logging_setup import get_logger
from coded_autonomous_qa.safety.guards import SafetyError
from coded_autonomous_qa.safety.masking import mask_text

log = get_logger("business")

#: Confidence of a process derived from navigation alone: the path was seen, its business meaning was not.
DERIVED_PROCESS_CONFIDENCE = 0.4
DERIVED_STEP_CONFIDENCE = 0.5

_PROPOSAL_ORIGINS = (KnowledgeOrigin.HOST_INFERRED, KnowledgeOrigin.HUMAN_DECLARED)


def _cap(origin: KnowledgeOrigin, confidence: float) -> float:
    cap = HOST_CONFIDENCE_CAP if origin is KnowledgeOrigin.HOST_INFERRED else DECLARED_CONFIDENCE_CAP
    return round(min(confidence, cap), 2)


def _claim(origin: KnowledgeOrigin, tool: str, summary: str) -> Evidence:
    """Evidence that records *who claimed* something. It is never an observation of the application."""
    kind = EvidenceKind.AI_INFERENCE if origin is KnowledgeOrigin.HOST_INFERRED else EvidenceKind.HUMAN
    return Evidence(
        kind=kind,
        summary=mask_text(summary)[:4000],
        source_tool=f"mcp:{tool}",
        provenance={"claimed_origin": origin.value, "reporter": "host"},
    )


def _module_of(url: str) -> str | None:
    first = urlsplit(url).path.strip("/").split("/")[0]
    return first or None


class BusinessProcessEngine:
    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx

    # ------------------------------------------------------------------ actors
    def register_actor(
        self,
        app_id: str,
        name: str,
        role: str,
        origin: KnowledgeOrigin,
        confidence: float,
        description: str = "",
        permissions: list[str] | None = None,
        forbidden: list[str] | None = None,
        login_ref: str | None = None,
    ) -> dict[str, Any]:
        app = self.ctx.repo.get_application(app_id)
        origin = self._proposal_origin(origin)
        actor = BusinessActor(
            app_id=app.id,
            name=name.strip(),
            role=role.strip(),
            description=mask_text(description),
            permissions=sorted({p.strip() for p in permissions or [] if p.strip()}),
            forbidden=sorted({p.strip() for p in forbidden or [] if p.strip()}),
            login_ref=login_ref,
            origin=origin,
            confidence=_cap(origin, confidence),
            evidence=[_claim(origin, "register_business_actor", f"Actor '{name}' ({role}) {origin.value}")],
        )
        actor = self.ctx.repo.save_actor(actor)
        log.info("actor saved", extra={"ctx": {"app": app.id, "actor": actor.id, "origin": origin.value}})
        return result(
            ExecutionState.RECORDED,
            f"Actor '{actor.name}' stored as {actor.status.value} ({origin.value}). Its permissions are expectations "
            "until an executed scenario shows the application enforcing them.",
            actor=actor.model_dump(),
        )

    def list_actors(self, app_id: str) -> dict[str, Any]:
        app = self.ctx.repo.get_application(app_id)
        actors = self.ctx.repo.list_actors(app.id)
        return result(ExecutionState.ANALYZED, f"{len(actors)} actor(s).", actors=[a.model_dump() for a in actors])

    # ------------------------------------------------------------------ processes: proposals
    def propose_process(
        self,
        app_id: str,
        proposal: ProcessProposal,
        origin: KnowledgeOrigin,
        confidence: float,
        rationale: str,
        process_id: str | None = None,
    ) -> dict[str, Any]:
        """Store a process the host proposes (from requirements or its own reasoning). Always ``inferred``."""
        app = self.ctx.repo.get_application(app_id)
        origin = self._proposal_origin(origin)
        refs = _AppRefs(self.ctx, app)
        conf = _cap(origin, confidence)
        tool = "propose_business_process"

        keys = [s.key for s in proposal.steps]
        if len(set(keys)) != len(keys):
            raise SafetyError("Step keys must be unique within a proposal.", code="invalid_process")
        step_ids = {s.key: new_id("pstep") for s in proposal.steps}
        actor_ids = {refs.actor(a) for a in proposal.actors}
        steps: list[ProcessStep] = []
        for order, s in enumerate(proposal.steps, start=1):
            actor_id = refs.actor(s.actor) if s.actor else None
            if actor_id:
                actor_ids.add(actor_id)
            if unknown := [d for d in s.depends_on if d not in step_ids]:
                raise SafetyError(f"Step '{s.key}' depends on unknown step key(s): {unknown}.", code="invalid_process")
            grounding = refs.check_step(s.screen_id, s.component_ids, s.edge_ids, s.workflow_id, s.rule_ids)
            steps.append(
                ProcessStep(
                    id=step_ids[s.key],
                    order=order,
                    name=s.name,
                    actor_id=actor_id,
                    action=mask_text(s.action),
                    module=s.module or (_module_of(refs.screen(s.screen_id).url) if s.screen_id else None),
                    screen_id=s.screen_id,
                    component_ids=s.component_ids,
                    edge_ids=s.edge_ids,
                    workflow_id=s.workflow_id,
                    rule_ids=s.rule_ids,
                    preconditions=s.preconditions,
                    postconditions=s.postconditions,
                    from_state=s.from_state,
                    to_state=s.to_state,
                    depends_on=[step_ids[d] for d in s.depends_on],
                    changes_business_state=s.changes_business_state,
                    origin=origin,
                    confidence=conf,
                    evidence=[_claim(origin, tool, f"Step '{s.name}': {s.action}"), *grounding],
                )
            )
        transitions = [
            StateTransition(
                from_state=t.from_state,
                to_state=t.to_state,
                action=mask_text(t.action),
                allowed_actor_ids=[refs.actor(a) for a in t.allowed_actors],
                forbidden_actor_ids=[refs.actor(a) for a in t.forbidden_actors],
                rule_ids=refs.check_rules(t.rule_ids),
                step_id=self._step_for(t.step, step_ids),
                origin=origin,
                confidence=conf,
                evidence=[_claim(origin, tool, f"Transition {t.from_state} -> {t.to_state}: {t.action}")],
            )
            for t in proposal.transitions
        ]
        for t in transitions:
            actor_ids.update(t.allowed_actor_ids)
            actor_ids.update(t.forbidden_actor_ids)
        process = BusinessProcess(
            app_id=app.id,
            name=proposal.name.strip(),
            objective=mask_text(proposal.objective),
            requirement_refs=proposal.requirement_refs,
            actor_ids=sorted(actor_ids),
            steps=steps,
            states=proposal.states,
            transitions=transitions,
            modules=sorted({s.module for s in steps if s.module}),
            cleanup_procedure=mask_text(proposal.cleanup_procedure),
            origin=origin,
            confidence=conf,
            evidence=[_claim(origin, tool, f"Process '{proposal.name}': {rationale}")],
        )
        return self._store(process, process_id)

    # ------------------------------------------------------------------ processes: derived from navigation
    def derive_from_workflow(
        self, app_id: str, workflow_id: str, name: str | None = None, actor: str | None = None
    ) -> dict[str, Any]:
        """One step per observed transition of a discovered workflow. The result is a *candidate* process: the
        navigation was observed; the business meaning (actor, states, outcome) is not established."""
        app = self.ctx.repo.get_application(app_id)
        refs = _AppRefs(self.ctx, app)
        wf = refs.workflow(workflow_id)
        actor_id = refs.actor(actor) if actor else None
        transition_rules = [r for r in refs.rules.values() if r.rule_type is RuleType.WORKFLOW_TRANSITION]
        steps: list[ProcessStep] = []
        unmatched: list[str] = []
        for i, (src, dst) in enumerate(zip(wf.screen_ids, wf.screen_ids[1:], strict=False)):
            action = wf.actions[i] if i < len(wf.actions) else f"go to {refs.screen(dst).name}"
            edges = [
                e for e in refs.edges.values() if (e.from_screen_id, e.to_screen_id, e.action) == (src, dst, action)
            ]
            if not edges:
                unmatched.append(action)
            components = [
                c.id
                for c in refs.components.values()
                if c.screen_id == src and c.kind == "control" and c.name and c.name.lower() in action.lower()
            ]
            rules = [r.id for r in refs.rules.values() if r.screen_id == src]
            rules += [r.id for r in transition_rules if (r.condition.get("from"), r.condition.get("to")) == (src, dst)]
            screen = refs.screen(src)
            evidence = [e for edge in edges for e in edge.evidence][:5] or [refs.screen_evidence(screen)]
            steps.append(
                ProcessStep(
                    order=i + 1,
                    name=action[:300],
                    actor_id=actor_id,
                    action=action,
                    module=_module_of(refs.screen(dst).url),
                    screen_id=src,
                    component_ids=components,
                    edge_ids=[e.id for e in edges],
                    workflow_id=wf.id,
                    rule_ids=list(dict.fromkeys(rules)),
                    depends_on=[steps[-1].id] if steps else [],
                    origin=KnowledgeOrigin.DISCOVERED,
                    confidence=DERIVED_STEP_CONFIDENCE,
                    evidence=evidence,
                )
            )
        if not steps:
            raise SafetyError(
                "The workflow has fewer than two screens; there is no step to derive.", code="invalid_process"
            )
        process = BusinessProcess(
            app_id=app.id,
            name=(name or f"Process: {wf.name}")[:200],
            objective="",
            actor_ids=[actor_id] if actor_id else [],
            steps=steps,
            modules=sorted({s.module for s in steps if s.module}),
            origin=KnowledgeOrigin.DISCOVERED,
            confidence=DERIVED_PROCESS_CONFIDENCE,
            evidence=[
                Evidence(
                    kind=EvidenceKind.OBSERVATION,
                    summary=f"Derived from workflow '{wf.name}' ({wf.id}), assembled from observed navigation edges.",
                    ref=wf.id,
                    source_tool="discover_workflows",
                )
            ],
        )
        out = self._store(process, None)
        out["unknowns"] = [
            "Business actor of each step" if not actor_id else None,
            "Business states and transitions (not visible in navigation)",
            "Whether each step changes business data (treated as state-changing until stated)",
            "The business outcome: no scenario has verified it",
            *(f"No stored navigation edge matches action {a!r}" for a in unmatched),
        ]
        out["unknowns"] = [u for u in out["unknowns"] if u]
        return out

    # ------------------------------------------------------------------ reads
    def get_process(self, process_id: str, version: int | None = None) -> dict[str, Any]:
        process = self.ctx.repo.get_process(process_id, version)
        app = self.ctx.repo.get_application(process.app_id)
        return result(
            ExecutionState.ANALYZED,
            f"Process '{process.name}' v{process.version}: {process.status.value}. " + self._status_sentence(process),
            process=process.model_dump(),
            knowledge=self.knowledge_summary(process, _AppRefs(self.ctx, app)),
            versions=[v.version for v in self.ctx.repo.list_process_versions(process.id)],
            mermaid_flow=self._mermaid_flow(process),
            mermaid_states=self._mermaid_states(process),
        )

    def list_processes(self, app_id: str, status: RuleStatus | None = None) -> dict[str, Any]:
        app = self.ctx.repo.get_application(app_id)
        processes = self.ctx.repo.list_processes(app.id, status.value if status else None)
        return result(
            ExecutionState.ANALYZED,
            f"{len(processes)} process(es).",
            processes=[
                {
                    "id": p.id,
                    "name": p.name,
                    "version": p.version,
                    "status": p.status.value,
                    "origin": p.origin.value,
                    "confidence": p.confidence,
                    "steps": len(p.steps),
                    "actors": len(p.actor_ids),
                    "modules": p.modules,
                }
                for p in processes
            ],
        )

    def knowledge_summary(self, process: BusinessProcess, refs: _AppRefs) -> dict[str, Any]:
        """Observed facts (the referenced application knowledge, with its own status) kept apart from the process's
        claims (steps, actors, transitions), and the open questions."""
        facts: list[dict[str, Any]] = []
        dangling: list[str] = []
        for s in process.ordered_steps():
            for kind, ids in (
                ("screen", [s.screen_id] if s.screen_id else []),
                ("component", s.component_ids),
                ("navigation_edge", s.edge_ids),
                ("workflow", [s.workflow_id] if s.workflow_id else []),
                ("rule", s.rule_ids),
            ):
                for ref_id in ids:
                    fact = refs.describe(kind, ref_id)
                    if fact is None:
                        dangling.append(f"step {s.order}: {kind} {ref_id} no longer exists")
                    else:
                        facts.append({"step": s.order, **fact})
        claims: list[dict[str, Any]] = [
            {"type": "process", "id": process.id, "status": process.status.value, "origin": process.origin.value},
            *(
                {"type": "step", "id": s.id, "order": s.order, "status": s.status.value, "origin": s.origin.value}
                for s in process.ordered_steps()
            ),
            *(
                {"type": "transition", "id": t.id, "status": t.status.value, "origin": t.origin.value}
                for t in process.transitions
            ),
        ]
        open_questions = [f"step {s.order} '{s.name}': actor unknown" for s in process.steps if not s.actor_id]
        open_questions += [
            f"step {s.order} '{s.name}': not stated whether it changes business data (treated as state-changing)"
            for s in process.steps
            if s.changes_business_state is None
        ]
        open_questions += [
            f"step {s.order} '{s.name}': not linked to any observed screen" for s in process.steps if not s.screen_id
        ]
        if not process.states:
            open_questions.append("no business states declared")
        verified = sum(1 for c in claims if c["status"] == RuleStatus.VERIFIED.value)
        return {
            "observed_facts": facts,
            "claims": claims,
            "claims_verified": verified,
            "claims_unverified": len(claims) - verified,
            "open_questions": open_questions,
            "dangling_references": dangling,
        }

    # ------------------------------------------------------------------ helpers
    def _store(self, process: BusinessProcess, process_id: str | None) -> dict[str, Any]:
        """Version by id (or by name when no id is given). Unchanged content returns the stored version."""
        previous: BusinessProcess | None
        if process_id:
            previous = self.ctx.repo.get_process(process_id)
            if previous.app_id != process.app_id:
                raise SafetyError("That process belongs to another application.", code="foreign_process")
        else:
            previous = self.ctx.repo.find_process_by_name(process.app_id, process.name)
        content_hash = stable_hash(self._content(process))
        if previous is not None and previous.content_hash == content_hash:
            return result(
                ExecutionState.RECORDED,
                f"Process '{previous.name}' is unchanged; v{previous.version} kept.",
                process=previous.model_dump(),
                created=False,
            )
        process = process.model_copy(
            update={
                "id": previous.id if previous else process.id,
                "version": previous.version + 1 if previous else 1,
                "created_at": previous.created_at if previous else process.created_at,
                "updated_at": utcnow(),
                "content_hash": content_hash,
            }
        )
        process = self.ctx.repo.save_process(process)
        log.info(
            "process saved",
            extra={"ctx": {"process": process.id, "version": process.version, "origin": process.origin.value}},
        )
        return result(
            ExecutionState.RECORDED,
            f"Process '{process.name}' stored as v{process.version} ({process.origin.value}, "
            f"{process.status.value}). " + self._status_sentence(process),
            process=process.model_dump(),
            created=True,
        )

    @staticmethod
    def _content(process: BusinessProcess) -> dict[str, Any]:
        """What a version is: the definition, without ids, timestamps or evidence wording."""
        order = {s.id: s.order for s in process.steps}
        steps = [
            _without_new_defaults(s.model_dump(exclude={"id", "evidence", "depends_on"}))
            | {"depends_on": sorted(order[d] for d in s.depends_on)}
            for s in process.ordered_steps()
        ]
        transitions = [
            t.model_dump(exclude={"id", "evidence", "step_id"}) | {"step": order.get(t.step_id or "")}
            for t in process.transitions
        ]
        return process.model_dump(
            include={
                "name",
                "objective",
                "requirement_refs",
                "actor_ids",
                "states",
                "modules",
                "cleanup_procedure",
                "origin",
                "confidence",
            }
        ) | {"steps": steps, "transitions": transitions}

    @staticmethod
    def _status_sentence(process: BusinessProcess) -> str:
        if process.status is RuleStatus.VERIFIED:
            return "Its business outcome was verified by an executed scenario."
        return (
            "It is a hypothesis until an executed scenario verifies its business outcome; a navigation path or a "
            "stated requirement is not proof that the application implements it."
        )

    @staticmethod
    def _proposal_origin(origin: KnowledgeOrigin) -> KnowledgeOrigin:
        if origin not in _PROPOSAL_ORIGINS:
            raise SafetyError(
                "Only the server derives 'discovered' knowledge (derive_business_process); a proposal is "
                "'host_inferred' or 'human_declared'.",
                code="invalid_origin",
            )
        return origin

    @staticmethod
    def _step_for(key: str | None, step_ids: dict[str, str]) -> str | None:
        if key is None:
            return None
        if key not in step_ids:
            raise SafetyError(f"Transition names unknown step key {key!r}.", code="invalid_process")
        return step_ids[key]

    @staticmethod
    def _label(text: str, limit: int = 40) -> str:
        cleaned = re.sub(r"[\r\n\t]+", " ", text)
        cleaned = "".join(" " if ch in ";:" else ch for ch in cleaned if ch not in '"|[]{}<>`')
        return " ".join(cleaned.split())[:limit]

    def _mermaid_flow(self, process: BusinessProcess) -> str:
        lines = ["flowchart LR"]
        all_actors = {a.id: a.name for a in self.ctx.repo.list_actors(process.app_id)}
        actors = {a: all_actors.get(a, a) for a in process.actor_ids}
        ids = {s.id: f"P{s.order}" for s in process.steps}
        for s in process.ordered_steps():
            who = actors.get(s.actor_id or "", "actor unknown")
            lines.append(f'  {ids[s.id]}["{s.order}. {self._label(s.name)}<br/>({self._label(who, 30)})"]')
        for s in process.ordered_steps():
            for d in s.depends_on:
                lines.append(f"  {ids[d]} --> {ids[s.id]}")
        return "\n".join(lines)

    def _mermaid_states(self, process: BusinessProcess) -> str | None:
        if not process.states:
            return None
        names = {s.name: f"S{i}" for i, s in enumerate(process.states)}
        lines = ["stateDiagram-v2"]
        lines += [f'  state "{self._label(s.name, 60)}" as {names[s.name]}' for s in process.states]
        lines += [f"  [*] --> {names[s.name]}" for s in process.states if s.initial]
        lines += [
            f"  {names[t.from_state]} --> {names[t.to_state]} : {self._label(t.action)}" for t in process.transitions
        ]
        lines += [f"  {names[s.name]} --> [*]" for s in process.states if s.terminal]
        return "\n".join(lines)


#: Outcome-check fields added after processes were first stored, with their defaults. A check at its default is hashed
#: without the key, so adding a field does not change the content hash of earlier processes (re-proposing an unchanged
#: process would otherwise make a new version).
_LATER_CHECK_DEFAULTS: dict[str, Any] = {"database": None, "when": "end_of_run", "api": None}


def _without_new_defaults(step: dict[str, Any]) -> dict[str, Any]:
    for cond in [*step.get("preconditions", []), *step.get("postconditions", [])]:
        check = cond.get("check")
        if check is None:
            continue
        for key, default in _LATER_CHECK_DEFAULTS.items():
            if key in check and check[key] == default:
                del check[key]
    return step


class _AppRefs:
    """Every piece of application knowledge a process may reference, loaded once and checked by id."""

    def __init__(self, ctx: EngineContext, app: Application) -> None:
        repo = ctx.repo
        self.app = app
        self.screens: dict[str, Screen] = {s.id: s for s in repo.list_screens(app.id)}
        self.components = {c.id: c for c in repo.list_components(app.id)}
        self.edges = {e.id: e for e in repo.list_edges(app.id)}
        self.workflows: dict[str, Workflow] = {w.id: w for w in repo.list_workflows(app.id)}
        self.rules: dict[str, BusinessRule] = {r.id: r for r in repo.list_rules(app.id)}
        self.actors = {a.id: a for a in repo.list_actors(app.id)}

    def _refuse(self, kind: str, ref_id: str) -> SafetyError:
        return SafetyError(f"Unknown {kind} {ref_id!r} in application '{self.app.name}'.", code="invalid_reference")

    def actor(self, ref: str) -> str:
        if ref in self.actors:
            return ref
        named = [a.id for a in self.actors.values() if a.name.lower() == ref.strip().lower()]
        if not named:
            raise SafetyError(
                f"Unknown actor {ref!r}; register it with register_business_actor first.", code="invalid_reference"
            )
        return named[0]

    def screen(self, screen_id: str) -> Screen:
        if screen_id not in self.screens:
            raise self._refuse("screen", screen_id)
        return self.screens[screen_id]

    def workflow(self, workflow_id: str) -> Workflow:
        if workflow_id not in self.workflows:
            raise self._refuse("workflow", workflow_id)
        return self.workflows[workflow_id]

    def check_rules(self, rule_ids: list[str]) -> list[str]:
        for r in rule_ids:
            if r not in self.rules:
                raise self._refuse("rule", r)
        return rule_ids

    def check_step(
        self,
        screen_id: str | None,
        component_ids: list[str],
        edge_ids: list[str],
        workflow_id: str | None,
        rule_ids: list[str],
    ) -> list[Evidence]:
        """Validate a step's references; return evidence of what was observed (navigation, screen)."""
        evidence: list[Evidence] = []
        if screen_id:
            evidence.append(self.screen_evidence(self.screen(screen_id)))
        for c in component_ids:
            comp = self.components.get(c)
            if comp is None:
                raise self._refuse("component", c)
            if screen_id and comp.screen_id != screen_id:
                raise SafetyError(f"Component {c} is not on screen {screen_id}.", code="invalid_reference")
        for e in edge_ids:
            if e not in self.edges:
                raise self._refuse("navigation edge", e)
            evidence += self.edges[e].evidence[:2]
        if workflow_id:
            self.workflow(workflow_id)
        self.check_rules(rule_ids)
        return evidence

    def screen_evidence(self, screen: Screen) -> Evidence:
        return Evidence(
            kind=EvidenceKind.OBSERVATION,
            summary=f"Screen '{screen.name}' observed {screen.observation_count} time(s), last {screen.last_seen}.",
            ref=screen.id,
            source_tool=screen.last_observation.source_tool,
        )

    def describe(self, kind: str, ref_id: str) -> dict[str, Any] | None:
        if kind == "screen" and (s := self.screens.get(ref_id)):
            return {
                "kind": kind,
                "id": ref_id,
                "name": s.name,
                "url": s.url,
                "status": "observed",
                "observations": s.observation_count,
            }
        if kind == "component" and (c := self.components.get(ref_id)):
            return {"kind": kind, "id": ref_id, "name": c.name, "component_kind": c.kind, "status": "observed"}
        if kind == "navigation_edge" and (e := self.edges.get(ref_id)):
            return {"kind": kind, "id": ref_id, "action": e.action, "status": "observed", "evidence": len(e.evidence)}
        if kind == "workflow" and (w := self.workflows.get(ref_id)):
            return {"kind": kind, "id": ref_id, "name": w.name, "status": w.status}
        if kind == "rule" and (r := self.rules.get(ref_id)):
            return {
                "kind": kind,
                "id": ref_id,
                "statement": r.statement,
                "status": r.status.value,
                "confidence": r.confidence,
            }
        return None
