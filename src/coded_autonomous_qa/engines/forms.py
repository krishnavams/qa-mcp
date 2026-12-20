"""Form helpers shared by the rule and bug-hunting engines.

* :func:`find_submit` picks the control that submits a form: a button, never a navigation link (a link labelled
  "Apply" or "Continue" moves away from the form and would turn every probe into a navigation test).
* :func:`value_step` sets one field the way its type needs (a radio group is set by checking the option's label).
* :func:`message_limits` / :func:`pattern_from_example` turn validation and help text into machine-usable limits,
  so a rule seen only as a message ("at most 60 characters") still gets a probe that tests *that* limit.
"""

from __future__ import annotations

import re
from typing import Any

from coded_autonomous_qa.engines.explorer import SUBMIT_WORDS
from coded_autonomous_qa.knowledge.models import (
    ControlObservation,
    ElementTarget,
    FieldObservation,
    ScreenObservation,
    StepAction,
    TestStep,
)

# Buttons that run a form's action without being "submit" words (search/check/calculate forms).
ACTION_WORDS = re.compile(r"\b(check|search|find|go|verify|validate|calculate|request|book|add|get)\b", re.I)
TEXT_LIKE = {"text", "textarea", "search", "email", "url", "tel", "number", "password", "date"}
_NAME_OK = re.compile(r"[A-Za-z_][\w.\-]*")


def find_submit(obs: ScreenObservation) -> ControlObservation | None:
    """The control that submits the screen's form, or None. Links are never chosen."""
    buttons = [c for c in obs.controls if c.enabled and c.kind not in ("link", "tab", "menu_item") and not c.href]
    for pattern in (SUBMIT_WORDS, ACTION_WORDS):
        hit = next((c for c in buttons if pattern.search(c.label)), None)
        if hit:
            return hit
    return buttons[0] if len(buttons) == 1 else None


def field_target(f: FieldObservation | None, fallback: str) -> ElementTarget:
    if f is None:
        return ElementTarget(field_name=fallback if _NAME_OK.fullmatch(fallback) else None, label=fallback)
    if f.type == "radio":  # the group has no single element; its name addresses the first radio
        return ElementTarget(field_name=f.name if _NAME_OK.fullmatch(f.name) else None, label=f.label)
    return ElementTarget(
        css=f.selector,
        field_name=f.name if _NAME_OK.fullmatch(f.name) else None,
        label=f.label,
        description=f.vision_description,
    )


def value_step(f: FieldObservation, value: str) -> TestStep | None:
    """A step that puts ``value`` into ``f``; None when the type cannot take it (an unchecked checkbox)."""
    if f.type == "radio":
        return TestStep(action=StepAction.CHECK, target=value, value=None)
    if f.type == "checkbox":
        if str(value).lower() in ("", "false", "0", "off", "no"):
            return None
        return TestStep(
            action=StepAction.CHECK, target=f.label or f.name, selector=f.selector, element=field_target(f, f.name)
        )
    action = StepAction.SELECT if f.type == "select" else StepAction.FILL
    return TestStep(
        action=action, target=f.label or f.name, value=value, selector=f.selector, element=field_target(f, f.name)
    )


def click_step(c: ControlObservation) -> TestStep:
    return TestStep(
        action=StepAction.CLICK,
        target=c.label,
        selector=c.selector,
        element=ElementTarget(css=c.selector, name=c.label, role="button"),
    )


def _numbers(text: str) -> list[float]:
    """Numbers in text; thousands separators (1,000 / 1,00,000) are removed."""
    out = []
    for raw in re.findall(r"-?\d[\d,]*(?:\.\d+)?", text):
        try:
            out.append(float(raw.replace(",", "")))
        except ValueError:
            continue
    return out


def _num(x: float) -> float | int:
    return int(x) if float(x).is_integer() else x


def message_limits(text: str, kind: str) -> dict[str, Any]:
    """Limits stated in a message or hint. ``kind`` is 'length' or 'range'; unknown wording returns {}."""
    t = (text or "").lower()
    nums = _numbers(t)
    if not nums:
        return {}
    lo_key, hi_key = ("min_length", "max_length") if kind == "length" else ("min", "max")
    if re.search(r"\bbetween\b", t) and len(nums) >= 2:
        return {lo_key: _num(min(nums[:2])), hi_key: _num(max(nums[:2]))}
    if m := re.search(r"(\d[\d,]*(?:\.\d+)?)\s*(?:-|\u2013|to)\s*(\d[\d,]*(?:\.\d+)?)", t):
        a, b = _numbers(m.group(1))[0], _numbers(m.group(2))[0]
        return {lo_key: _num(min(a, b)), hi_key: _num(max(a, b))}
    if re.search(r"at most|maximum|max\b|up to|no more than|not exceed|or (less|fewer)|less than or equal", t):
        return {hi_key: _num(nums[0])}
    if re.search(r"at least|minimum|min\b|no less than|or more|greater than or equal", t):
        return {lo_key: _num(nums[0])}
    if kind == "length" and re.search(r"exactly|must be \d+ (char|digit)", t):
        return {lo_key: _num(nums[0]), hi_key: _num(nums[0])}
    if kind == "range" and (m := re.search(r"(greater|more) than", t)):
        return {lo_key: _num(nums[0])}
    if kind == "range" and re.search(r"(less|fewer) than", t):
        return {hi_key: _num(nums[0])}
    return {}


def pattern_from_example(text: str) -> tuple[str, str] | None:
    """('ABCDE1234F', '[A-Z]{5}[0-9]{4}[A-Z]') from a hint such as 'Format: ABCDE1234F' or 'e.g. LN123456'."""
    m = re.search(r"(?:format|e\.?g\.?|example|like)\s*[:\-]?\s*([A-Za-z0-9][A-Za-z0-9\-/]{3,40})", text or "", re.I)
    if not m:
        return None
    example = m.group(1)
    parts: list[str] = []
    for run in re.finditer(r"[A-Z]+|[a-z]+|[0-9]+|.", example):
        s = run.group(0)
        cls = "[A-Z]" if s.isupper() else "[a-z]" if s.islower() else "[0-9]" if s.isdigit() else re.escape(s)
        parts.append(cls + (f"{{{len(s)}}}" if len(s) > 1 and cls.startswith("[") else ""))
    return example, "".join(parts)
