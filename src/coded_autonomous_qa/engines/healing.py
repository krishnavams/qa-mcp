"""Self-healing locator proposals with audit proof.

Never edits the user's repository or silently replaces selectors. When a selector breaks, the engine scores every
observed component (fields and controls) on the screen by semantic similarity, previews a read-only POM patch when a
linked Page Object matches the broken selector, and stores the proposal as ``inferred`` under ``<data_dir>/healing/``.
A proposal only records verification when the caller supplies a real direct-engine check or verified result; it never
claims a selector works just because it scored well.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from coded_autonomous_qa.adapters.code_index import name_similarity
from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.knowledge.models import (
    Assertion,
    AssertionKind,
    Component,
    ElementTarget,
    ExecutionState,
    new_id,
    utcnow,
)
from coded_autonomous_qa.safety.guards import SafetyError, data_path, require_execution_permission
from coded_autonomous_qa.safety.masking import mask_text, mask_value

PROPOSAL_CONFIDENCE_CAP = 0.6


def _tokens(text: str | None) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _component_selector(comp: Component) -> str | None:
    d = comp.data or {}
    if sel := d.get("selector"):
        return str(sel)
    if test_id := d.get("test_id"):
        return f'[data-testid="{test_id}"]'
    if name := d.get("name"):
        tag = "input" if comp.kind == "field" else "*"
        return f'{tag}[name="{name}"]'
    if label := d.get("label"):
        return f"text={label}"
    return None


def _score_component(
    comp: Component,
    *,
    broken_selector: str,
    target_description: str,
    expected_role: str | None,
    expected_label: str | None,
) -> tuple[float, list[str]]:
    d = comp.data or {}
    reasons: list[str] = []
    label = str(d.get("label") or comp.name or "")
    role = str(d.get("role") or d.get("kind") or comp.kind or "")
    placeholder = str(d.get("placeholder") or "")
    test_id = str(d.get("test_id") or "")
    name_attr = str(d.get("name") or "")
    selector = _component_selector(comp) or ""

    query = expected_label or target_description
    score = 0.0

    # Exact / high-similarity label or name match
    label_sim = max(
        name_similarity(query, label),
        name_similarity(query, name_attr),
        name_similarity(query, test_id),
    )
    if label_sim > 0:
        score += 0.45 * label_sim
        reasons.append(f"name/label similarity {label_sim:.2f}")

    # Token overlap against all visible metadata
    q_tokens = _tokens(target_description) | _tokens(expected_label)
    c_tokens = _tokens(f"{label} {placeholder} {test_id} {name_attr} {comp.name}")
    if q_tokens and c_tokens:
        overlap = len(q_tokens & c_tokens) / len(q_tokens)
        if overlap > 0:
            score += 0.25 * overlap
            reasons.append(f"token overlap {sorted(q_tokens & c_tokens)}")

    # Role / kind alignment
    want_role = (expected_role or "").strip().lower()
    if want_role and (want_role == role.lower() or want_role in role.lower()):
        score += 0.2
        reasons.append(f"role matches '{role}'")
    elif not want_role and comp.kind in ("field", "control"):
        score += 0.05

    # Selector fragment similarity (helps when an id/class was renamed slightly)
    if broken_selector and selector:
        sel_sim = name_similarity(broken_selector, selector)
        if sel_sim >= 0.3:
            score += 0.1 * sel_sim
            reasons.append(f"selector similarity {sel_sim:.2f}")

    # Penalize unchanged exact match with the broken selector
    if selector and broken_selector and selector.strip() == broken_selector.strip():
        score *= 0.25
        reasons.append("matches the broken selector verbatim (deprioritised)")

    return round(min(PROPOSAL_CONFIDENCE_CAP, score), 3), reasons


class LocatorHealingEngine:
    """Proposes, audits and records self-healing locator candidates without touching user repositories."""

    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx

    def _log_path(self, app_id: str) -> Path:
        return data_path(self.ctx.settings, "healing", f"heals-{app_id}.jsonl")

    def _append(self, app_id: str, record: dict[str, Any]) -> None:
        path = self._log_path(app_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(mask_value(record), default=str) + "\n")

    def _pom_previews(self, screen_id: str, broken_selector: str, after_selector: str) -> list[dict[str, str]]:
        previews: list[dict[str, str]] = []
        for pom in self.ctx.repo.list_poms():
            if pom.screen_id != screen_id:
                continue
            for key, loc in pom.locators.items():
                if broken_selector and (broken_selector in loc or loc in broken_selector):
                    previews.append(
                        {
                            "pom_class": pom.class_name,
                            "file_path": pom.file_path,
                            "locator_key": key,
                            "before": loc,
                            "after_suggestion": after_selector,
                            "note": "Read-only proposal; never written to your repository.",
                        }
                    )
        return previews

    def propose(
        self,
        app_id: str,
        screen_id: str,
        broken_selector: str,
        target_description: str,
        *,
        expected_role: str | None = None,
        expected_label: str | None = None,
        limit: int = 5,
    ) -> dict[str, Any]:
        app = self.ctx.repo.get_application(app_id)
        screen = self.ctx.repo.get_screen(screen_id)
        if screen.app_id != app.id:
            raise SafetyError(f"Screen {screen_id} does not belong to application '{app.name}'.", code="foreign_screen")
        comps = [c for c in self.ctx.repo.list_components(app.id) if c.screen_id == screen.id]
        if not comps:
            return result(
                ExecutionState.ANALYZED,
                f"No observed components on screen '{screen.name}'; record a screen observation first.",
                proposals=[],
                status="no_candidates",
            )
        scored: list[dict[str, Any]] = []
        for comp in comps:
            selector = _component_selector(comp)
            if not selector:
                continue
            conf, reasons = _score_component(
                comp,
                broken_selector=broken_selector,
                target_description=target_description,
                expected_role=expected_role,
                expected_label=expected_label,
            )
            if conf <= 0.05:
                continue
            scored.append(
                {
                    "proposal_id": new_id("heal"),
                    "component_id": comp.id,
                    "component_name": comp.name,
                    "component_kind": comp.kind,
                    "before_selector": mask_text(broken_selector)[:300],
                    "after_selector": mask_text(selector)[:300],
                    "confidence": conf,
                    "status": "inferred",
                    "verification": "unverified",
                    "reasons": reasons,
                    "evidence": {
                        "app_id": app.id,
                        "screen_id": screen.id,
                        "screen_name": screen.name,
                        "component_id": comp.id,
                    },
                    "pom_patch_preview": self._pom_previews(screen.id, broken_selector, selector),
                    "created_at": utcnow(),
                }
            )
        scored.sort(key=lambda x: (-x["confidence"], x["component_name"]))
        top = scored[: max(1, min(limit, 20))]
        for item in top:
            self._append(app.id, item)
        return result(
            ExecutionState.ANALYZED,
            (
                f"{len(top)} locator-heal proposal(s) for '{screen.name}' (all inferred, confidence capped at "
                f"{PROPOSAL_CONFIDENCE_CAP}; nothing was modified or verified against the live UI)."
                if top
                else f"No matching observed component found for '{target_description}' on '{screen.name}'."
            ),
            app_id=app.id,
            screen_id=screen.id,
            broken_selector=mask_text(broken_selector)[:300],
            proposals=top,
            audit_log=str(self._log_path(app.id)),
        )

    def _proposals_by_id(self, app_id: str) -> dict[str, dict[str, Any]]:
        path = self._log_path(app_id)
        out: dict[str, dict[str, Any]] = {}
        if not path.is_file():
            return out
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if "event" not in entry and (pid := entry.get("proposal_id")):
                out[pid] = entry
        return out

    def record_outcome(
        self, app_id: str, proposal_id: str, status: str, *, verification: str = "host_reported", note: str = ""
    ) -> dict[str, Any]:
        """Record whether a proposed heal worked. Host reports stay ``host_reported``; only server runs verify."""
        if status not in ("verified", "rejected"):
            raise SafetyError("Status must be 'verified' or 'rejected'.", code="invalid_status")
        app = self.ctx.repo.get_application(app_id)
        if proposal_id not in self._proposals_by_id(app.id):
            raise SafetyError(
                f"Unknown locator-heal proposal '{proposal_id}' for application '{app.name}'. "
                "Run propose_locator_heal first.",
                code="invalid_reference",
            )
        if status == "verified" and verification != "independently_verified":
            # Truthfulness invariant: a host report never promotes a heal to verified.
            effective_status = "inferred"
            msg = "Outcome recorded as host_reported; a heal only becomes 'verified' from a direct-engine check."
        else:
            effective_status = status
            msg = f"Heal proposal {proposal_id} recorded as {effective_status} ({verification})."
        entry = {
            "proposal_id": proposal_id,
            "event": "outcome",
            "status": effective_status,
            "reported_status": status,
            "verification": verification,
            "note": mask_text(note)[:500],
            "recorded_at": utcnow(),
        }
        self._append(app.id, entry)
        return result(ExecutionState.RECORDED, msg, **entry)

    def verify_proposal(self, app_id: str, proposal_id: str) -> dict[str, Any]:
        """Verify a proposed locator live using a direct browser engine (Playwright or Selenium)."""
        require_execution_permission(self.ctx.settings)
        app = self.ctx.repo.get_application(app_id)
        prop = self._proposals_by_id(app.id).get(proposal_id)
        if prop is None:
            raise SafetyError(
                f"Unknown locator-heal proposal '{proposal_id}' for application '{app.name}'. "
                "Run propose_locator_heal first.",
                code="invalid_reference",
            )
        spec = self.ctx.engine()
        if spec.mode != "direct":
            raise SafetyError(
                f"Engine '{spec.name}' is host-mediated; independent locator verification requires a direct "
                "browser engine (set CODED_QA_AUTOMATION_ENGINE=playwright or selenium).",
                code="direct_engine_required",
            )
        screen_id = (prop.get("evidence") or {}).get("screen_id")
        if not screen_id:
            raise SafetyError("Proposal is missing screen reference.", code="invalid_reference")
        screen = self.ctx.repo.get_screen(screen_id)
        if screen.app_id != app.id:
            raise SafetyError(f"Screen {screen_id} does not belong to application '{app.name}'.", code="foreign_screen")
        target_url = self.ctx.resolve_url(screen.url, app.base_url)
        sel = str(prop.get("after_selector") or "").strip()
        if not sel:
            raise SafetyError("Proposal has no replacement selector.", code="invalid_reference")
        target = (
            ElementTarget(text=sel[5:], description=prop.get("component_name"))
            if sel.startswith("text=")
            else ElementTarget(css=sel, description=prop.get("component_name"))
        )
        adapter = self.ctx.direct_adapter(new_id("healchk"))
        with adapter.session():
            adapter.navigate(target_url)
            eval_res = adapter.evaluate(Assertion(kind=AssertionKind.ELEMENT_VISIBLE, target=target))
        passed = bool(eval_res.get("passed"))
        outcome_status = "verified" if passed else "rejected"
        note = (
            f"Direct engine ({spec.name}) confirmed '{sel}' visible on {target_url}."
            if passed
            else f"Direct engine ({spec.name}) did not find '{sel}' visible on {target_url}: "
            f"{eval_res.get('observed', 'not visible')}."
        )
        recorded = self.record_outcome(
            app.id,
            proposal_id,
            outcome_status,
            verification="independently_verified",
            note=note,
        )
        return {
            **recorded,
            "execution_state": ExecutionState.EXECUTED.value,
            "engine": spec.name,
            "after_selector": sel,
            "observed": eval_res.get("observed"),
        }

    def history(self, app_id: str, limit: int = 50) -> dict[str, Any]:
        app = self.ctx.repo.get_application(app_id)
        path = self._log_path(app.id)
        if not path.is_file():
            return result(ExecutionState.ANALYZED, "No locator-heal history yet.", entries=[])
        entries: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
        return result(
            ExecutionState.ANALYZED,
            f"{len(entries[-limit:])} locator-heal record(s).",
            entries=entries[-limit:],
        )
