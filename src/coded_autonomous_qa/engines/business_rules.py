"""Engine 17 — AI Business Logic Discovery.

Rule provenance is explicit:

* constraints the host *observed* (required attribute/marker, max length,
  options, validation message, state change after a probe) → ``observed``;
* guesses (hidden field "probably depends on" something, AI proposals) →
  ``inferred``;
* only an executed probe run moves a rule to ``verified`` / ``refuted``
  (see :meth:`ExecutionEngine._update_rules`).
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from coded_autonomous_qa.engines.context import EngineContext, file_evidence, result
from coded_autonomous_qa.engines.execution import ExecutionEngine
from coded_autonomous_qa.engines.forms import (
    build_form_values,
    click_step,
    field_target,
    find_submit,
    form_steps,
    is_login_like,
    message_limits,
    pattern_from_example,
    truncated_by_browser,
    value_step,
)
from coded_autonomous_qa.engines.values import Probe, probes_for, valid_value
from coded_autonomous_qa.knowledge.models import (
    Assertion,
    AssertionKind,
    BusinessRule,
    ElementTarget,
    Evidence,
    EvidenceKind,
    ExecutionState,
    FieldObservation,
    RuleStatus,
    RuleType,
    Screen,
    ScreenObservation,
    StepAction,
    TestCase,
    TestStep,
    new_id,
)
from coded_autonomous_qa.safety.guards import SafetyError, destructive_terms
from coded_autonomous_qa.safety.masking import mask_text

# Order matters: the most specific wording first. "Please enter a valid email" is a format rule, not a mandatory
# one, and "Please enter a number between 1 and 10" is a range rule — so MANDATORY is checked last.
MESSAGE_KINDS = [
    (
        RuleType.INPUT_COMBINATION,
        re.compile(
            r"(do(es)?n'?t|do(es)? not|must) match|must be (the same|identical)|"
            r"must (be|come|fall) (after|before|later than|earlier than|on or after|on or before)",
            re.I,
        ),
    ),
    (
        RuleType.CUSTOM,
        re.compile(r"already (exists|registered|taken|in use|used)|is (already )?taken|not available|duplicate", re.I),
    ),
    (
        RuleType.LENGTH,
        re.compile(
            r"(at most|at least|maximum|minimum|up to|max|min)\b.*\b(char|character|digit|"
            r"letter)s?|too (long|short)|length",
            re.I,
        ),
    ),
    (
        RuleType.RANGE,
        re.compile(r"(greater|less|more|fewer) than|between .* and|out of range|must be (at least|at most)", re.I),
    ),
    (
        RuleType.FORMAT,
        re.compile(
            r"\binvalid\b|not valid|\bvalid\b|format|must (be|contain) (a |an )?(valid|number|digit|letter)|"
            r"only (numbers|digits|letters|alphabets?)|numeric|alphanumeric",
            re.I,
        ),
    ),
    (
        RuleType.MANDATORY,
        re.compile(
            r"required|mandatory|cannot be (empty|blank)|must not be (empty|blank)|can'?t be (empty|blank)|"
            r"please (enter|provide|select|fill|choose)|must (accept|agree|select|choose|provide|enter)",
            re.I,
        ),
    ),
]


def classify_message(msg: str) -> RuleType | None:
    for kind, pattern in MESSAGE_KINDS:
        if pattern.search(msg or ""):
            return kind
    return None


class BusinessRuleEngine:
    def __init__(self, ctx: EngineContext, execution: ExecutionEngine) -> None:
        self.ctx = ctx
        self.execution = execution

    # ------------------------------------------------------------------
    def _obs_evidence(self, screen: Screen, summary: str) -> Evidence:
        return Evidence(
            kind=EvidenceKind.OBSERVATION,
            summary=summary[:4000],
            ref=f"screen:{screen.id}",
            source_tool=screen.last_observation.source_tool,
        )

    def _rule(
        self,
        screen: Screen,
        rule_type: RuleType,
        statement: str,
        fields: list[str],
        condition: dict[str, Any],
        status: RuleStatus,
        confidence: float,
        source: str,
        evidence: list[Evidence],
        key_suffix: str,
    ) -> BusinessRule:
        return BusinessRule(
            app_id=screen.app_id,
            screen_id=screen.id,
            rule_type=rule_type,
            statement=statement,
            fields=fields,
            condition=condition,
            status=status,
            confidence=confidence,
            source=source,
            evidence=evidence,
            key=f"{rule_type.value}:{screen.fingerprint}:{key_suffix}",
        )

    def _field_rules(self, screen: Screen, f: FieldObservation) -> list[BusinessRule]:
        rules: list[BusinessRule] = []
        label = f.label or f.name
        obs = lambda s: [self._obs_evidence(screen, s)]  # noqa: E731
        if f.required or f.required_marker:
            how = "required attribute" if f.required else "visible required marker"
            rules.append(
                self._rule(
                    screen,
                    RuleType.MANDATORY,
                    f"'{label}' is mandatory on {screen.name}.",
                    [f.name],
                    {"required": True},
                    RuleStatus.OBSERVED,
                    0.85 if f.required else 0.6,
                    "observation",
                    obs(f"Host reported {how} on '{label}'."),
                    f.name,
                )
            )
        if f.max_length or f.min_length:
            rules.append(
                self._rule(
                    screen,
                    RuleType.LENGTH,
                    f"'{label}' length must be between {f.min_length or 0} and {f.max_length or '∞'} characters.",
                    [f.name],
                    {"min_length": f.min_length, "max_length": f.max_length},
                    RuleStatus.OBSERVED,
                    0.8,
                    "observation",
                    obs(f"Host reported length limits min={f.min_length} max={f.max_length}."),
                    f.name,
                )
            )
        if f.min is not None or f.max is not None:
            rules.append(
                self._rule(
                    screen,
                    RuleType.RANGE,
                    f"'{label}' must be within [{f.min}, {f.max}].",
                    [f.name],
                    {"min": f.min, "max": f.max},
                    RuleStatus.OBSERVED,
                    0.8,
                    "observation",
                    obs(f"Host reported numeric range min={f.min} max={f.max}."),
                    f.name,
                )
            )
        if f.pattern:
            rules.append(
                self._rule(
                    screen,
                    RuleType.FORMAT,
                    f"'{label}' must match pattern {f.pattern}.",
                    [f.name],
                    {"pattern": f.pattern},
                    RuleStatus.OBSERVED,
                    0.75,
                    "observation",
                    obs(f"Host reported pattern {f.pattern}."),
                    f"{f.name}:pattern",
                )
            )
        if f.type in ("email", "number", "tel", "url", "date"):
            rules.append(
                self._rule(
                    screen,
                    RuleType.FORMAT,
                    f"'{label}' must be a valid {f.type}.",
                    [f.name],
                    {"type": f.type},
                    RuleStatus.OBSERVED,
                    0.6,
                    "observation",
                    obs(f"Host reported input type '{f.type}'."),
                    f"{f.name}:type",
                )
            )
        if f.options:
            rules.append(
                self._rule(
                    screen,
                    RuleType.ALLOWED_VALUES,
                    f"'{label}' accepts only: {', '.join(f.options[:20])}.",
                    [f.name],
                    {"options": f.options},
                    RuleStatus.OBSERVED,
                    0.7,
                    "observation",
                    obs(f"Host reported {len(f.options)} options."),
                    f.name,
                )
            )
        texts = [(msg, "message") for msg in f.validation_messages] + ([(f.hint, "hint")] if f.hint else [])
        for msg, origin in texts:
            kind = classify_message(msg)
            if kind is None and origin == "hint" and pattern_from_example(msg):
                kind = RuleType.FORMAT
            if kind is None:
                continue
            masked = mask_text(msg)
            condition: dict[str, Any] = {origin: masked}
            if kind is RuleType.LENGTH:
                condition.update(message_limits(msg, "length"))
            elif kind is RuleType.RANGE:
                condition.update(message_limits(msg, "range"))
            elif kind is RuleType.FORMAT and (ex := pattern_from_example(msg)):
                condition.update(example=ex[0], pattern_guess=ex[1])
            elif kind is RuleType.CUSTOM:
                condition["constraint"] = "unique"
            seen = "Validation message seen" if origin == "message" else "Help text shown for the field"
            rules.append(
                self._rule(
                    screen,
                    kind,
                    f"'{label}': {masked}",
                    [f.name],
                    condition,
                    RuleStatus.OBSERVED,
                    0.7 if origin == "message" else 0.6,
                    "observation" if origin == "message" else "hint",
                    obs(f"{seen}: {masked!r}"),
                    f.name if kind in (RuleType.MANDATORY, RuleType.LENGTH, RuleType.RANGE) else f"{f.name}:{origin}",
                )
            )
        if not f.visible or not f.enabled:
            state = "hidden" if not f.visible else "disabled"
            rules.append(
                self._rule(
                    screen,
                    RuleType.DEPENDENCY,
                    f"'{label}' is initially {state}; it probably depends on another field (unconfirmed).",
                    [f.name],
                    {"initial_state": state},
                    RuleStatus.INFERRED,
                    0.35,
                    "heuristic",
                    [
                        Evidence(
                            kind=EvidenceKind.OBSERVATION,
                            summary=f"'{label}' observed {state}",
                            ref=f"screen:{screen.id}",
                        ),
                        Evidence(
                            kind=EvidenceKind.AI_INFERENCE,
                            summary="Heuristic: hidden/disabled fields are usually "
                            "controlled by another input. Run analyze_field_dependencies to confirm.",
                        ),
                    ],
                    f"{f.name}:initial",
                )
            )
        return rules

    def _cross_field_rules(self, screen: Screen) -> list[BusinessRule]:
        """Rules that relate two fields, inferred from field pairs every form designer uses.

        * a confirmation field (``confirm_password``, ``email_confirmation``, ``repeat …``) must equal its base;
        * an end/to date must come after its start/from date (fields sharing a prefix, or the only pair);
        * a max/to number must not be below its min/from number.

        These are guesses from names, so they are ``inferred``; a probe that submits a violating pair decides."""
        fields = [f for f in screen.last_observation.fields if f.visible and f.enabled]
        rules: list[BusinessRule] = []

        def key(f: FieldObservation) -> str:
            return re.sub(r"[^a-z0-9]", "", f"{f.name} {f.label or ''}".lower())

        def add(relation: str, a: FieldObservation, b: FieldObservation, statement: str, why: str) -> None:
            rules.append(
                self._rule(
                    screen,
                    RuleType.INPUT_COMBINATION,
                    statement,
                    [a.name, b.name],
                    {"relation": relation, "fields": [a.name, b.name], "field_types": [a.type, b.type]},
                    RuleStatus.INFERRED,
                    0.5,
                    "heuristic",
                    [
                        self._obs_evidence(screen, f"Fields '{a.label or a.name}' and '{b.label or b.name}' observed."),
                        Evidence(kind=EvidenceKind.AI_INFERENCE, summary=why),
                    ],
                    f"{relation}:{a.name}:{b.name}",
                )
            )

        confirm = re.compile(r"confirm|repeat|retype|reenter|again|verify|confirmation")
        for b in fields:
            if not confirm.search(key(b)):
                continue
            stem = confirm.sub("", re.sub(r"[^a-z]", "", b.name.lower()))
            base = next(
                (
                    a
                    for a in fields
                    if a is not b
                    and a.type == b.type
                    and not confirm.search(key(a))
                    and (stem and stem in re.sub(r"[^a-z]", "", a.name.lower()))
                ),
                None,
            ) or next((a for a in fields if a is not b and a.type == b.type and not confirm.search(key(a))), None)
            if base is not None:
                add(
                    "equals",
                    base,
                    b,
                    f"'{b.label or b.name}' must equal '{base.label or base.name}'.",
                    "Heuristic: a confirmation field must repeat its base field exactly.",
                )

        start = re.compile(r"start|from|begin|checkin|validfrom|issue|departure|open")
        end = re.compile(r"end|to(date)?$|until|till|finish|checkout|expir|validto|return|close|due")
        for kind, relation in (("date", "after"), ("number", "not_below")):
            group = [f for f in fields if f.type == kind or (kind == "date" and f.type in ("datetime-local", "month"))]
            if kind == "number":
                lows = [f for f in group if re.search(r"min|from|low|start", key(f))]
                highs = [f for f in group if re.search(r"max|to$|high|end", key(f))]
            else:
                lows = [f for f in group if start.search(key(f))]
                highs = [f for f in group if end.search(key(f)) and f not in lows]
            for hi in highs:
                prefix = re.split(r"_?(end|to|until|max|high|expir|checkout|return)", hi.name.lower())[0]
                lo = next((f for f in lows if prefix and f.name.lower().startswith(prefix)), None)
                if lo is None and len(lows) == 1 and len(highs) == 1:
                    lo = lows[0]
                if lo is not None and lo is not hi:
                    verb = "must be after" if relation == "after" else "must not be below"
                    add(
                        relation,
                        lo,
                        hi,
                        f"'{hi.label or hi.name}' {verb} '{lo.label or lo.name}'.",
                        f"Heuristic: a {kind} range's upper field {verb.replace('must ', '')} its lower field.",
                    )
        return rules

    def discover_business_rules(self, app_id: str, screen_id: str | None = None) -> dict[str, Any]:
        app = self.ctx.repo.get_application(app_id)
        screens = [self.ctx.repo.get_screen(screen_id)] if screen_id else self.ctx.repo.list_screens(app.id)
        if not screens:
            return result(
                ExecutionState.NOT_CONFIGURED, "No screens observed yet; run explore_application first.", rules=[]
            )
        created = updated = 0
        out = []
        for s in screens:
            candidates = [r for f in s.last_observation.fields for r in self._field_rules(s, f)]
            candidates += self._cross_field_rules(s)
            for rule in candidates:
                saved, is_new = self.ctx.repo.upsert_rule(rule)
                created += is_new
                updated += not is_new
                out.append(saved)
        names = {s.id: s.name for s in self.ctx.repo.list_screens(app.id)}
        for e in self.ctx.repo.list_edges(app.id):
            if screen_id and e.from_screen_id != screen_id:
                continue
            src = self.ctx.repo.get_screen(e.from_screen_id)
            rule = self._rule(
                src,
                RuleType.WORKFLOW_TRANSITION,
                f"From {names.get(e.from_screen_id)}, {e.action} leads to {names.get(e.to_screen_id)}.",
                [],
                {"from": e.from_screen_id, "to": e.to_screen_id, "action": e.action},
                RuleStatus.OBSERVED,
                0.85,
                "observation",
                e.evidence[:3] or [self._obs_evidence(src, e.action)],
                f"{e.from_screen_id}->{e.to_screen_id}:{e.action}",
            )
            saved, is_new = self.ctx.repo.upsert_rule(rule)
            created += is_new
            updated += not is_new
            out.append(saved)
        return result(
            ExecutionState.ANALYZED,
            f"{created} new and {updated} updated rule(s) from stored observations. None are verified: "
            "use verify_business_rules to execute probes.",
            rules=[self._brief(r) for r in out],
        )

    def propose_business_rule(
        self,
        app_id: str,
        statement: str,
        rule_type: RuleType,
        rationale: str,
        confidence: float,
        screen_id: str | None = None,
        fields: list[str] | None = None,
        condition: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Store a rule hypothesised by the host's AI. Always ``inferred``, capped confidence."""
        app = self.ctx.repo.get_application(app_id)
        screen = self.ctx.repo.get_screen(screen_id) if screen_id else None
        slug = re.sub(r"\W+", "_", statement.lower())[:80]
        key = f"{rule_type.value}:{screen.fingerprint if screen else app.id}:ai:{slug}"
        rule = BusinessRule(
            app_id=app.id,
            screen_id=screen.id if screen else None,
            rule_type=rule_type,
            statement=mask_text(statement),
            fields=fields or [],
            condition=condition or {},
            status=RuleStatus.INFERRED,
            confidence=min(confidence, 0.6),
            source="ai",
            key=key,
            evidence=[Evidence(kind=EvidenceKind.AI_INFERENCE, summary=mask_text(rationale)[:4000])],
        )
        saved, _ = self.ctx.repo.upsert_rule(rule)
        return result(
            ExecutionState.RECORDED,
            "Stored as an inferred rule (AI reasoning is never treated as verified; confidence capped at 0.6).",
            rule=self._brief(saved),
        )

    # ------------------------------------------------------------------
    # dependencies
    # ------------------------------------------------------------------
    def analyze_field_dependencies(self, app_id: str, screen_id: str, max_probes: int = 20) -> dict[str, Any]:
        screen = self.ctx.repo.get_screen(screen_id)
        if screen.app_id != self.ctx.repo.get_application(app_id).id:
            raise SafetyError("Screen belongs to another application.", code="foreign_screen")
        probes = []
        for f in screen.last_observation.fields:
            if not f.visible or not f.enabled:
                continue
            if f.type == "checkbox":
                values = ["checked"]
            elif f.type in ("select", "radio") and f.options:
                # every choice but the one already shown: re-selecting the default changes nothing
                values = [o for o in f.options if o != f.default_value][:5]
            else:
                continue
            for v in values:
                probes.append((f, v))
        probes = probes[:max_probes]
        planned: list[tuple[FieldObservation, str, TestStep]] = []
        for f, v in probes:
            if destructive_terms(f"{f.label or f.name} {v}", self.ctx.settings):
                continue
            if f.type == "radio":
                step = TestStep(action=StepAction.CHECK, target=v)
            else:
                step = TestStep(
                    action=StepAction.CHECK if f.type == "checkbox" else StepAction.SELECT,
                    target=f.label or f.name,
                    value=None if f.type == "checkbox" else v,
                    selector=f.selector,
                )
            planned.append((f, v, step))
        if planned and self.ctx.engine().mode == "direct":
            return self._dependencies_direct(app_id, screen, planned)
        actions = []
        for f, v, step in planned:
            hint = {"app_id": app_id, "screen_id": screen.id, "field": f.name, "value": v}
            actions += [
                r.model_dump()
                for r in self.ctx.planner.observe_after(
                    screen.url,
                    [step],
                    purpose=f"Set '{f.label or f.name}' to '{v}' (no submit) and observe the form.",
                    report_with="record_dependency_probe",
                    report_hint=hint,
                )
            ]
        dependency_rules = [
            self._brief(r)
            for r in self.ctx.repo.list_rules(app_id)
            if r.screen_id == screen.id and r.rule_type in (RuleType.DEPENDENCY, RuleType.CONDITIONAL_VALIDATION)
        ]
        if not actions:
            return result(
                ExecutionState.ANALYZED,
                "No controlling fields (select/radio/checkbox) on this screen.",
                known_dependency_rules=dependency_rules,
            )
        return result(
            ExecutionState.AWAITING_HOST_EXECUTION,
            f"{len(probes)} probe(s) planned. Each changes one controlling field without submitting and re-observes; "
            "report each with record_dependency_probe. No dependency is claimed until probes are reported.",
            action_requests=actions,
            known_dependency_rules=dependency_rules,
        )

    def _dependencies_direct(
        self, app_id: str, screen: Screen, planned: list[tuple[FieldObservation, str, TestStep]]
    ) -> dict[str, Any]:
        """Run dependency probes with the direct engine: fresh page, change one controlling field, observe, diff.

        Nothing is submitted. Each probe's observation goes through :meth:`record_dependency_probe`, exactly as a
        host report would."""
        from coded_autonomous_qa.knowledge.models import ControlObservation, StepStatus, new_id

        engine = self.ctx.engine().name
        adapter = self.ctx.direct_adapter(new_id("deps"))
        rules: list[dict[str, Any]] = []
        problems: list[dict[str, str]] = []
        with adapter.session():
            for i, (f, v, step) in enumerate(planned):
                try:
                    adapter.reset()
                    adapter.navigate(screen.url)
                    out = adapter.run_step(
                        step,
                        base_url=screen.url,
                        resolve_url=lambda t: self.ctx.resolve_url(t, screen.url),
                        shot_name=f"deps_{i:02d}",
                    )
                    if out.status is not StepStatus.PASSED:
                        problems.append({"field": f.name, "value": v, "reason": out.error or out.status.value})
                        continue
                    data = adapter.observe()
                except Exception as exc:  # one failed probe never stops the others
                    problems.append({"field": f.name, "value": v, "reason": str(exc).splitlines()[0][:300]})
                    continue
                observation = ScreenObservation(
                    url=data["url"],
                    title=data.get("title") or None,
                    headings=data.get("headings", []),
                    fields=[FieldObservation(**x) for x in data.get("fields", [])],
                    controls=[ControlObservation(**c) for c in data.get("controls", [])],
                    messages=data.get("messages", []),
                    screenshot_path=out.screenshot_path,
                    source_tool=engine,
                )
                rules += self.record_dependency_probe(app_id, screen.id, f.name, v, observation)["rules"]
        return result(
            ExecutionState.RECORDED,
            f"{len(planned) - len(problems)} of {len(planned)} dependency probe(s) executed by {engine} "
            f"(nothing submitted); {len(rules)} rule(s) observed from before/after diffs.",
            rules=rules,
            problems=problems,
        )

    def record_dependency_probe(
        self, app_id: str, screen_id: str, field: str, value: str, observation: ScreenObservation
    ) -> dict[str, Any]:
        screen = self.ctx.repo.get_screen(screen_id)
        if screen.app_id != self.ctx.repo.get_application(app_id).id:
            raise SafetyError("Screen belongs to another application.", code="foreign_screen")
        base = {f.name: f for f in screen.last_observation.fields}
        after = {f.name: f for f in observation.fields}
        shot = file_evidence(
            self.ctx,
            observation.screenshot_path,
            kind=EvidenceKind.SCREENSHOT,
            summary=f"after setting {field}={value}",
            source_tool=observation.source_tool,
        )
        changes: list[tuple[RuleType, str, str, dict[str, Any]]] = []
        for name, f in after.items():
            b = base.get(name)
            label = f.label or name
            appeared = (b is None or not b.visible) and f.visible
            if b is None:
                changes.append(
                    (
                        RuleType.DEPENDENCY,
                        name,
                        f"'{label}' appears when '{field}' = '{value}'.",
                        {"then": {"visible": True}},
                    )
                )
            elif b.visible != f.visible:
                changes.append(
                    (
                        RuleType.DEPENDENCY,
                        name,
                        f"'{label}' becomes {'visible' if f.visible else 'hidden'} when '{field}' = '{value}'.",
                        {"then": {"visible": f.visible}},
                    )
                )
            if appeared and (f.required or f.required_marker):
                # A field that only shows up for this choice and is marked mandatory is mandatory *for this choice*.
                changes.append(
                    (
                        RuleType.CONDITIONAL_VALIDATION,
                        name,
                        f"'{label}' is mandatory when '{field}' = '{value}'.",
                        {"then": {"required": True}},
                    )
                )
            if b is None:
                continue
            if b.enabled != f.enabled:
                changes.append(
                    (
                        RuleType.DEPENDENCY,
                        name,
                        f"'{label}' becomes {'enabled' if f.enabled else 'disabled'} when '{field}' = '{value}'.",
                        {"then": {"enabled": f.enabled}},
                    )
                )
            if not appeared and bool(b.required or b.required_marker) != bool(f.required or f.required_marker):
                req = bool(f.required or f.required_marker)
                changes.append(
                    (
                        RuleType.CONDITIONAL_VALIDATION,
                        name,
                        f"'{label}' becomes {'mandatory' if req else 'optional'} when '{field}' = '{value}'.",
                        {"then": {"required": req}},
                    )
                )
            if b.options != f.options and f.options:
                changes.append(
                    (
                        RuleType.DEPENDENCY,
                        name,
                        f"'{label}' options change when '{field}' = '{value}'.",
                        {"then": {"options": f.options[:30]}},
                    )
                )
        for name, b in base.items():
            if name not in after and name != field:
                changes.append(
                    (
                        RuleType.DEPENDENCY,
                        name,
                        f"'{b.label or name}' disappears when '{field}' = '{value}'.",
                        {"then": {"visible": False}},
                    )
                )
        saved = []
        for rtype, dependent, statement, cond in changes:
            ev = [
                Evidence(
                    kind=EvidenceKind.OBSERVATION,
                    ref=f"screen:{screen.id}",
                    source_tool=observation.source_tool,
                    summary=f"Before/after observation diff: {statement}",
                )
            ]
            if shot:
                ev.append(shot)
            rule = self._rule(
                screen,
                rtype,
                statement,
                [field, dependent],
                {"when": {field: value}, **cond},
                RuleStatus.OBSERVED,
                0.8,
                "observation",
                ev,
                f"{field}={value}->{dependent}",
            )
            saved.append(self._brief(self.ctx.repo.upsert_rule(rule)[0]))
        self.ctx.repo.save_screen_state(
            screen.id,
            f"probe:{field}={value}",
            {
                "field": field,
                "value": value,
                "changes": len(changes),
                "observation": observation.model_dump(exclude={"visible_text_excerpt"}),
            },
        )
        return result(ExecutionState.RECORDED, f"Probe recorded: {len(changes)} state change(s) observed.", rules=saved)

    # ------------------------------------------------------------------
    # combinations and verification
    # ------------------------------------------------------------------
    def analyze_input_combinations(self, app_id: str, screen_id: str) -> dict[str, Any]:
        screen = self.ctx.repo.get_screen(screen_id)
        fields = [f.model_dump() for f in screen.last_observation.fields if f.visible and f.enabled]
        baseline = {f["name"]: valid_value(f) for f in fields}
        combos = [
            {"name": "all fields valid", "values": baseline, "expect": "accepted", "basis": "observed constraints"}
        ]
        for f in fields:
            for p in probes_for(f, include_security=False):
                if p.expect_accept:
                    continue
                combos.append(
                    {
                        "name": f"{f['name']}: {p.reason}",
                        "values": {**baseline, f["name"]: p.value},
                        "expect": "rejected",
                        "basis": p.category,
                    }
                )
        for r in self.ctx.repo.list_rules(app_id):
            if r.screen_id == screen.id and r.rule_type is RuleType.CONDITIONAL_VALIDATION:
                ((ctrl, val),) = r.condition.get("when", {"?": "?"}).items()
                dep = next((x for x in r.fields if x != ctrl), None)
                if dep and r.condition.get("then", {}).get("required"):
                    combos.append(
                        {
                            "name": f"{dep} empty while {ctrl}={val}",
                            "values": {**baseline, ctrl: val, dep: ""},
                            "expect": "rejected",
                            "basis": f"rule {r.id} ({r.status.value})",
                        }
                    )
        return result(
            ExecutionState.PLANNED, f"{len(combos)} input combination(s) derived; none executed.", combinations=combos
        )

    def verify_business_rules(
        self, app_id: str, rule_ids: list[str] | None = None, approval_id: str | None = None
    ) -> dict[str, Any]:
        rules = (
            [self.ctx.repo.get_rule(r) for r in rule_ids]
            if rule_ids
            else [r for r in self.ctx.repo.list_rules(app_id) if r.status in (RuleStatus.INFERRED, RuleStatus.OBSERVED)]
        )
        cases, skipped = [], []
        for rule in rules[:50]:
            tc = self._probe_case(rule)
            if tc is None:
                skipped.append(
                    {
                        "rule_id": rule.id,
                        "reason": "no machine-checkable probe for this rule type/screen "
                        "(it can only be confirmed by a person or a host report)",
                    }
                )
            else:
                cases.append(tc)
        if not cases:
            return result(ExecutionState.ANALYZED, "No probes could be built.", skipped=skipped)
        plan = self.execution.create_plan(app_id, f"Verify {len(cases)} business rule(s)", cases)
        try:
            started = self.execution.start_run(plan.id, approval_id=approval_id)
        except SafetyError as exc:
            if exc.code != "discovery_only":
                raise
            return result(
                ExecutionState.PLANNED,
                f"Probe plan {plan.id} created but not executed: {exc}",
                plan_id=plan.id,
                skipped=skipped,
            )
        started.update(
            plan_id=plan.id,
            skipped=skipped,
            message=started["message"] + " Rules are updated automatically when the run finishes.",
        )
        return started

    @staticmethod
    def _field_target(f: FieldObservation | None, fallback: str) -> ElementTarget:
        return field_target(f, fallback)

    @staticmethod
    def rule_probe(rule: BusinessRule, f: FieldObservation) -> Probe | None:
        """The one invalid value that tests *this* rule, or None.

        A probe must exercise the constraint the rule states: a length rule is decided by a length - 1 / + 1 value,
        never by an empty value that only proves the field is mandatory. Limits come from the rule's condition
        (attributes, or numbers read from its message/hint), so message-only rules get a real probe too."""
        cond = rule.condition or {}
        spec = {"type": f.type, **{k: v for k, v in cond.items() if v is not None}}
        if rule.rule_type is RuleType.MANDATORY:
            return Probe("", "empty_required", False, "mandatory field left empty")
        wanted = {
            RuleType.LENGTH: ("boundary_invalid",),
            RuleType.RANGE: ("range_invalid",),
            RuleType.FORMAT: ("format_invalid",),
        }.get(rule.rule_type)
        if wanted is None:
            return None
        if rule.rule_type is RuleType.FORMAT:
            # A rule about the input *type* is probed with that type's invalid values; a pattern rule with the
            # pattern probe; a rule seen only in text with a value no format accepts.
            spec = {"type": cond.get("type") or f.type, "pattern": cond.get("pattern") or cond.get("pattern_guess")}
            if cond.get("type") == "number" or (not cond.get("type") and f.type == "number"):
                return None  # browsers refuse non-numeric typing into number inputs: not decidable by typing
            if cond.get("type") == "date" or (not spec["pattern"] and f.type == "date"):
                return None  # date inputs refuse malformed values the same way
        for p in probes_for(spec, include_security=False):
            if p.category in wanted and not p.expect_accept:
                return p
        if rule.rule_type is RuleType.FORMAT and (cond.get("message") or cond.get("hint")):
            return Probe("@@invalid@@", "format_invalid", False, "value no format accepts")
        return None

    def _submit_probe(
        self,
        rule: BusinessRule,
        setup: list[TestStep],
        target: ElementTarget,
        value: str | None,
        expected: str,
        probed: set[str] | None = None,
        choice: dict[str, str] | None = None,
    ) -> tuple[list[TestStep], Assertion, str]:
        """Submit with the probed field(s) set by ``setup`` and every other field valid.

        Filling the rest makes the probe change one variable: without it, a confirmation field left empty next to
        an empty password is "accepted" only because the two still match. ``choice`` sets a controlling field first
        (and fills what it reveals) for conditional rules. Login forms are not pre-filled: their password is a
        credential the secret store may not hold, and a blocked probe decides nothing."""
        screen = self.ctx.repo.get_screen(rule.screen_id)  # type: ignore[arg-type]
        obs = screen.last_observation
        submit = find_submit(obs)
        baseline: list[TestStep] = []
        if not is_login_like(obs):
            values = build_form_values(
                self.ctx.repo.list_rules(rule.app_id), screen, token=new_id("t")[-6:], choice=choice
            )
            baseline = form_steps(values, skip=probed or set())
        steps = [*baseline, *setup] + ([click_step(submit)] if submit else [])
        return steps, Assertion(kind=AssertionKind.INPUT_REJECTED, target=target, value=value), expected

    def _probe_case(self, rule: BusinessRule) -> TestCase | None:
        """A probe whose decisive step carries a structured assertion mapped to the rule (rule_assertions).

        Rules whose expectation cannot be expressed as a machine-checkable assertion get no probe: they can be
        confirmed only by a person or a host report, never verified automatically. Field-level rejection is judged
        from native constraints *and* the error text the application renders next to the field, so rules enforced
        in JavaScript or on the server are decided as well."""
        if not rule.screen_id:
            return None
        screen = self.ctx.repo.get_screen(rule.screen_id)
        obs = screen.last_observation
        fields = {f.name: f for f in obs.fields}
        submit = find_submit(obs)
        title = f"Probe: {rule.statement}"[:300]
        steps: list[TestStep] = []
        assertion: Assertion | None = None
        expected = rule.statement
        if rule.rule_type in (RuleType.MANDATORY, RuleType.LENGTH, RuleType.RANGE, RuleType.FORMAT) and rule.fields:
            f = fields.get(rule.fields[0])
            if f is None or submit is None or not f.visible or not f.enabled or f.type in ("select", "radio"):
                return None
            target = field_target(f, f.name)
            if f.type == "checkbox":
                if rule.rule_type is not RuleType.MANDATORY:
                    return None
                steps, assertion, expected = self._submit_probe(
                    rule,
                    [],
                    target,
                    None,
                    f"Submitting with '{f.label or f.name}' unchecked is rejected for it.",
                    probed={f.name},
                )
            else:
                bad = self.rule_probe(rule, f)
                if bad is None:
                    return None
                fill = value_step(f, bad.value)
                if truncated_by_browser(f, bad.value) and fill is not None:
                    steps = [fill]
                    expected = f"'{f.label or f.name}' keeps at most {f.max_length} characters ({bad.reason})."
                    assertion = Assertion(kind=AssertionKind.INPUT_REJECTED, target=target, value=bad.value)
                else:
                    steps, assertion, expected = self._submit_probe(
                        rule,
                        [fill] if fill else [],
                        target,
                        bad.value,
                        f"The input is rejected ({bad.reason}) for '{f.label or f.name}': a browser constraint, "
                        "aria-invalid, an error shown next to the field, or a value the page changed.",
                        probed={f.name},
                    )
        elif rule.rule_type is RuleType.INPUT_COMBINATION and rule.condition.get("relation") and submit:
            a_name, b_name = (rule.condition.get("fields") or rule.fields)[:2]
            a, b = fields.get(a_name), fields.get(b_name)
            if a is None or b is None:
                return None
            relation = rule.condition["relation"]
            if relation == "equals":
                va, vb = (
                    ("QaValue#2025a", "QaValue#2025b")
                    if a.type != "email"
                    else ("qa.a@example.test", "qa.b@example.test")
                )
                why = f"'{b.label or b.name}' differs from '{a.label or a.name}'"
            elif relation == "after":
                va, vb = "2025-06-15", "2025-06-10"
                why = f"'{b.label or b.name}' is before '{a.label or a.name}'"
            elif relation == "not_below":
                va, vb = "100", "10"
                why = f"'{b.label or b.name}' is below '{a.label or a.name}'"
            else:
                return None
            setup = [s for s in (value_step(a, va), value_step(b, vb)) if s]
            steps, assertion, expected = self._submit_probe(
                rule, setup, field_target(b, b.name), None, f"The pair is rejected: {why}.", probed={a.name, b.name}
            )
        elif rule.rule_type in (RuleType.DEPENDENCY, RuleType.CONDITIONAL_VALIDATION) and rule.condition.get("when"):
            ((ctrl, val),) = rule.condition["when"].items()
            cf = fields.get(ctrl)
            dependent = next((x for x in rule.fields if x != ctrl), None)
            then = rule.condition.get("then", {})
            if dependent is None:
                return None
            if cf is not None and cf.type == "radio":
                set_ctrl = TestStep(action=StepAction.CHECK, target=val)
            elif cf is not None and cf.type == "checkbox":
                set_ctrl = TestStep(
                    action=StepAction.CHECK,
                    target=cf.label or ctrl,
                    selector=cf.selector,
                    element=field_target(cf, ctrl),
                )
            else:
                set_ctrl = TestStep(
                    action=StepAction.SELECT,
                    target=(cf.label if cf else None) or ctrl,
                    value=val,
                    selector=cf.selector if cf else None,
                    element=field_target(cf, ctrl),
                )
            dep_target = field_target(fields.get(dependent), dependent)
            if then.get("required") is True and submit is not None:
                # Server-side apps rarely toggle the required attribute: submit with the dependent left empty.
                screen_obs = self.ctx.repo.get_screen(rule.screen_id).last_observation
                steps, assertion, expected = self._submit_probe(
                    rule,
                    [] if not is_login_like(screen_obs) else [set_ctrl],  # the baseline sets the choice itself
                    dep_target,
                    None,
                    f"With '{ctrl}' = '{val}', submitting with '{dependent}' empty is rejected for it.",
                    probed={dependent},
                    choice={ctrl: val},
                )
            else:
                kind = None
                if "visible" in then:
                    kind = AssertionKind.ELEMENT_VISIBLE if then["visible"] else AssertionKind.ELEMENT_HIDDEN
                elif "enabled" in then:
                    kind = AssertionKind.ELEMENT_ENABLED if then["enabled"] else AssertionKind.ELEMENT_DISABLED
                elif "required" in then:
                    kind = AssertionKind.FIELD_REQUIRED if then["required"] else AssertionKind.FIELD_OPTIONAL
                if kind is None:
                    return None
                steps.append(set_ctrl)
                assertion = Assertion(kind=kind, target=dep_target)
        elif rule.rule_type is RuleType.WORKFLOW_TRANSITION and rule.condition.get("to"):
            dest = self.ctx.repo.get_screen(rule.condition["to"])
            label = re.sub(r"^click '|'$", "", rule.condition.get("action", ""))
            steps.append(TestStep(action=StepAction.CLICK, target=label))
            expected = f"The '{dest.name}' screen ({dest.url}) is shown."
            assertion = Assertion(kind=AssertionKind.URL_CONTAINS, value=urlsplit(dest.url).path or "/")
        else:
            return None
        check = TestStep(
            action=StepAction.ASSERT,
            target=rule.fields[-1] if rule.fields else None,
            expected=expected,
            assertion=assertion,
        )
        steps.append(check)
        return TestCase(
            app_id=rule.app_id,
            title=title,
            kind="negative"
            if rule.rule_type not in (RuleType.DEPENDENCY, RuleType.WORKFLOW_TRANSITION)
            else "positive",
            origin="business_rule",
            start_url=screen.url,
            steps=steps,
            rule_ids=[rule.id],
            rule_assertions={rule.id: check.id},
            tags=["rule-probe", rule.rule_type.value],
        )

    def list_rules(self, app_id: str, status: str | None = None) -> dict[str, Any]:
        rules = self.ctx.repo.list_rules(app_id, status)
        return result(ExecutionState.ANALYZED, f"{len(rules)} rule(s).", rules=[r.model_dump() for r in rules])

    def workflow_transitions(self, app_id: str) -> dict[str, Any]:
        screens = {s.id: s.name for s in self.ctx.repo.list_screens(app_id)}
        rules = {
            r.condition.get("from", "") + r.condition.get("to", "") + r.condition.get("action", ""): r
            for r in self.ctx.repo.list_rules(app_id)
            if r.rule_type is RuleType.WORKFLOW_TRANSITION
        }
        states: dict[str, list[dict[str, Any]]] = {}
        for e in self.ctx.repo.list_edges(app_id):
            r = rules.get(e.from_screen_id + e.to_screen_id + e.action)
            states.setdefault(screens.get(e.from_screen_id, e.from_screen_id), []).append(
                {
                    "event": e.action,
                    "to": screens.get(e.to_screen_id, e.to_screen_id),
                    "rule_status": r.status.value if r else "not yet a rule (run discover_business_rules)",
                }
            )
        return result(
            ExecutionState.ANALYZED,
            f"State machine over {len(states)} screen(s) from observed navigation.",
            transitions=states,
        )

    @staticmethod
    def _brief(r: BusinessRule) -> dict[str, Any]:
        return {
            "id": r.id,
            "type": r.rule_type.value,
            "statement": r.statement,
            "status": r.status.value,
            "confidence": r.confidence,
            "source": r.source,
            "evidence_count": len(r.evidence),
            "screen_id": r.screen_id,
        }
