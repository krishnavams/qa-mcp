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
    BusinessRule,
    ControlObservation,
    ElementTarget,
    FieldObservation,
    RuleStatus,
    RuleType,
    Screen,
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
        element=ElementTarget(css=c.selector, name=c.label, role="link" if c.kind == "link" or c.href else "button"),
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


# ---------------------------------------------------------------------------
# valid data
# ---------------------------------------------------------------------------
# A made-up password for forms that create one (registration, applications). Never used on a login form.
GENERATED_PASSWORD = "QaGen#2025-pass"
LOGIN_SUBMIT = re.compile(r"sign ?in|log ?in|login", re.I)
_PLACEHOLDER_OPTION = re.compile(r"^\s*(--.*|select\b.*|choose\b.*|please\b.*|-+|none)?\s*$", re.I)


def is_login_like(obs: ScreenObservation) -> bool:
    """A login form: its password is a credential (secret store), not data the test invents."""
    submit = find_submit(obs)
    fields = [f for f in obs.fields if f.visible and f.type not in ("checkbox", "radio")]
    passwords = [f for f in fields if f.type == "password"]
    return bool(submit and LOGIN_SUBMIT.search(submit.label)) or (len(passwords) == 1 and len(fields) <= 2)


def _class_first(body: str) -> str | None:
    """First character a simple [...] class accepts; None for negated classes."""
    if body.startswith("^"):
        return None
    for shorthand, char in (("\\d", "1"), ("\\w", "a"), ("\\s", " ")):
        if body.startswith(shorthand):
            return char
    body = body.replace("\\-", "-").replace("\\.", ".")
    return body[0] if body else None


def pattern_value(pattern: str | None, length_hint: int = 4) -> str | None:
    """A string that matches a simple pattern (literals, classes, \\d \\w, quantifiers), or None if unsupported.

    Covers the patterns forms use for codes and IDs (``[A-Z]{5}[0-9]{4}[A-Z]``, ``LN[0-9]{6}``, ``\\d{6}``).
    Alternation and groups are not generated; the result is always checked against the pattern."""
    if not pattern:
        return None
    p = pattern.removeprefix("^").removesuffix("$")
    if any(ch in p for ch in "|()"):
        return None
    out, i = [], 0
    while i < len(p):
        ch = p[i]
        if ch == "[":
            j = p.find("]", i + 1)
            if j < 0:
                return None
            atom, i = _class_first(p[i + 1 : j]), j + 1
        elif ch == "\\" and i + 1 < len(p):
            atom = {"d": "1", "w": "a", "s": " "}.get(p[i + 1], p[i + 1])
            i += 2
        elif ch == ".":
            atom, i = "a", i + 1
        else:
            atom, i = ch, i + 1
        if atom is None:
            return None
        count = 1
        if i < len(p) and p[i] == "{":
            j = p.find("}", i)
            nums = p[i + 1 : j].split(",")
            lo = int(nums[0] or 0)
            hi = int(nums[1]) if len(nums) > 1 and nums[1] else lo
            count, i = max(lo, min(hi, length_hint)) if len(nums) > 1 else lo, j + 1
        elif i < len(p) and p[i] in "+*?":
            count = {"+": length_hint, "*": length_hint, "?": 1}[p[i]]
            i += 1
        out.append(atom * count)
    value = "".join(out)
    try:
        return value if re.fullmatch(pattern, value) else None
    except re.error:
        return None


def _bounded(base: str, lo: int | None, hi: int | None) -> str:
    if lo and len(base) < lo:
        base = base + "a" * (lo - len(base))
    return base[:hi] if hi else base


def _letters(token: str) -> str:
    return "".join(chr(ord("a") + int(c, 16) % 26) for c in token)[:6].capitalize()


def valid_for(spec: dict[str, Any], token: str = "a1b2c3", boundary: bool = False) -> str:
    """A value that satisfies every known constraint of a field. ``spec`` is the field plus discovered limits.

    ``token`` makes free-text and email values unique per test case (a second valid submission must not collide
    with the first); ``boundary`` picks the largest allowed value instead of a typical one."""
    ftype = (spec.get("type") or "text").lower()
    lo_len, hi_len = spec.get("min_length"), spec.get("max_length")
    name = f"{spec.get('name', '')} {spec.get('label') or ''}".lower()
    if spec.get("options"):
        real = [o for o in spec["options"] if not _PLACEHOLDER_OPTION.match(str(o))] or spec["options"]
        default = spec.get("default_value")
        return str(default if default in real else real[0])
    if ftype == "checkbox":
        return "true" if spec.get("required") else ""
    if ftype == "password":
        return _bounded(GENERATED_PASSWORD, lo_len, hi_len)
    if value := pattern_value(spec.get("pattern") or spec.get("pattern_guess"), hi_len if boundary and hi_len else 4):
        return value
    if ftype == "date":
        return "2025-06-10"
    vmin, vmax = spec.get("min"), spec.get("max")
    if ftype in ("number", "range") or vmin is not None or vmax is not None:
        if boundary and vmax is not None:
            x = vmax
        elif vmin is not None and vmax is not None:
            x = vmin + (vmax - vmin) / 2
            x = int(x) if float(vmin).is_integer() and float(vmax).is_integer() else x
        else:
            x = vmin if vmin is not None else (vmax if vmax is not None else 1)
        return str(int(x)) if float(x).is_integer() else f"{x:.2f}"
    if ftype == "email" or "email" in name:
        return _bounded(f"qa.{token}@example.test", None, hi_len)
    if ftype == "tel" or re.search(r"phone|mobile|tel\b", name):
        return "9876543210"
    if ftype == "url" or re.search(r"website|url\b", name):
        return "https://example.test"
    if re.search(r"zip|postal|pin ?code|pincode", name):
        base = "411001"
    elif re.search(r"user ?name|login|handle", name):
        base = f"qatester{token}"
    elif re.search(r"address|street", name):
        base = "12 Test Street"
    elif re.search(r"\bcity\b|town", name):
        base = "Pune"
    elif re.search(r"name", name):
        base = f"Qa Tester {_letters(token)}"
    else:
        base = f"QaValue {_letters(token)}"
    if boundary and hi_len:
        return _bounded(base.replace(" ", "") + "a" * hi_len, None, hi_len)
    return _bounded(base, lo_len, hi_len)


# ---------------------------------------------------------------------------
# a whole valid form
# ---------------------------------------------------------------------------
SECRET_PASSWORD = "${secret:TEST_PASSWORD}"


def field_specs(rules: list[BusinessRule], screen_id: str, fields: list[FieldObservation]) -> dict[str, dict[str, Any]]:
    """Each field's constraints: its attributes plus what discovered rules add (a mandatory marker, limits read
    from a hint or a message, a pattern guessed from an example). Refuted rules add nothing."""
    specs = {f.name: f.model_dump() for f in fields}
    for r in rules:
        if r.screen_id != screen_id or not r.fields or r.status is RuleStatus.REFUTED or r.fields[0] not in specs:
            continue
        if len(r.fields) > 1 and r.rule_type is not RuleType.MANDATORY:
            continue  # a cross-field or dependency rule says nothing about one field alone
        spec, cond = specs[r.fields[0]], r.condition or {}
        if r.rule_type is RuleType.MANDATORY and r.status in (RuleStatus.OBSERVED, RuleStatus.VERIFIED):
            spec["required"] = True
        for k in ("min_length", "max_length", "min", "max"):
            if r.rule_type in (RuleType.LENGTH, RuleType.RANGE) and spec.get(k) is None and cond.get(k) is not None:
                spec[k] = cond[k]
        if r.rule_type is RuleType.FORMAT and not spec.get("pattern") and cond.get("pattern_guess"):
            spec["pattern"] = cond["pattern_guess"]
    return specs


def build_form_values(
    rules: list[BusinessRule],
    screen: Screen,
    *,
    token: str = "a1b2c3",
    mode: str = "full",
    choice: dict[str, str] | None = None,
    boundary: bool = False,
) -> list[tuple[FieldObservation, str]]:
    """Ordered (field, value) pairs that make the screen's form valid by everything known about it.

    * ``mode='full'`` fills every visible field; ``'minimal'`` only mandatory ones (attribute, marker, or a rule).
    * ``choice`` sets controlling fields (``{"employment": "Self-employed"}``); fields that dependency rules say
      appear for that choice are filled right after their controller.
    * cross-field rules are honoured: a confirmation repeats its base, an end date follows its start date, an upper
      number is not below its lower one.
    * on a login form the password is the stored secret reference; elsewhere it is a generated value.
    * unchecked checkboxes are left alone (checking one can reveal more mandatory fields)."""
    obs = screen.last_observation
    choice = dict(choice or {})
    rules = [r for r in rules if r.screen_id == screen.id and r.status is not RuleStatus.REFUTED]
    by_name = {f.name: f for f in obs.fields}
    specs = field_specs(rules, screen.id, list(obs.fields))
    login = is_login_like(obs)

    revealed: dict[str, list[str]] = {}
    required_when: set[str] = set()
    for r in rules:
        when = (r.condition or {}).get("when") or {}
        if not when or not all(choice.get(k) == v for k, v in when.items()):
            continue
        dep = next((x for x in r.fields if x not in when), None)
        then = r.condition.get("then", {})
        if dep in by_name and (then.get("visible") or then.get("required")):
            ctrl = next(iter(when))
            if dep not in revealed.setdefault(ctrl, []):
                revealed[ctrl].append(dep)
            if then.get("required"):
                required_when.add(dep)

    def value_for(f: FieldObservation, extra: dict[str, Any] | None = None) -> str:
        if f.type == "password" and login:
            return SECRET_PASSWORD
        return valid_for({**specs[f.name], **(extra or {})}, token, boundary)

    out: list[tuple[FieldObservation, str]] = []
    for f in obs.fields:
        if not f.visible or not f.enabled:
            continue
        mandatory = bool(specs[f.name].get("required"))
        if f.name in choice:
            value = choice[f.name]
        elif f.type == "radio":
            if f.default_value or not (mandatory or mode == "full") or not f.options:
                continue  # the page's own default choice stands
            value = f.options[0]
        elif mode == "minimal" and not mandatory:
            continue
        else:
            value = value_for(f)
        if f.type == "checkbox" and not value:
            continue
        out.append((f, value))
        for dep in revealed.get(f.name, []):
            d = by_name[dep]
            out.append((d, value_for(d, {"required": True} if dep in required_when else None)))

    index = {f.name: i for i, (f, _) in enumerate(out)}
    for r in rules:
        relation = (r.condition or {}).get("relation")
        names = (r.condition or {}).get("fields") or r.fields
        if r.rule_type is not RuleType.INPUT_COMBINATION or not relation or len(names) < 2:
            continue
        a, b = names[0], names[1]
        if a not in index or b not in index:
            continue
        ia, ib = index[a], index[b]
        if relation == "equals":
            out[ib] = (out[ib][0], out[ia][1])
        elif relation == "after":
            out[ia], out[ib] = (out[ia][0], "2025-06-10"), (out[ib][0], "2025-06-15")
        elif relation == "not_below":
            try:
                if float(out[ib][1]) < float(out[ia][1]):
                    out[ib] = (out[ib][0], out[ia][1])
            except ValueError:
                pass
    return out


def form_steps(values: list[tuple[FieldObservation, str]], skip: set[str] | None = None) -> list[TestStep]:
    return [st for f, v in values if f.name not in (skip or set()) and (st := value_step(f, v)) is not None]


def truncated_by_browser(f: FieldObservation, value: str | None) -> bool:
    """The field's own maxlength attribute cuts this value while it is typed: the browser decides at once.

    Such a probe is judged right after typing. After a submit the evidence may be gone (a valid form navigates
    away), and the browser never sends the extra characters anyway."""
    return bool(f.max_length and value is not None and len(value) > f.max_length)
