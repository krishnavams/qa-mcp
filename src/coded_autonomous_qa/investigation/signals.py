"""Failure signals: what in the evidence points at a permission, test data or environment problem.

Two sources, both read from evidence the server holds:

* HTTP status codes from the HAR, read as numbers (``Finding.http_status``), not from wording;
* phrases and error codes, built in (English wording) plus those a person declared for the application with
  ``declare_failure_signals`` (for applications that use other words, other languages or their own error codes).

A signal only lets the server's own rule fire; it never decides a classification by itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, cast

from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.investigation.models import DECLARABLE_CLASSES, FailureSignal
from coded_autonomous_qa.knowledge.models import ExecutionState
from coded_autonomous_qa.safety.guards import SafetyError
from coded_autonomous_qa.safety.masking import mask_text

MAX_SIGNALS_PER_APP = 200

PERMISSION_STATUSES = frozenset({401, 403})
TEST_DATA_STATUSES = frozenset({409, 422})  # Conflict, Unprocessable Content
UNAVAILABLE_STATUSES = frozenset({0, 429, 502, 503, 504})  # no response, rate limited, gateway/service unavailable

BUILT_IN = {
    "permission": re.compile(
        r"\b(?:forbidden|unauthori[sz]ed|not authori[sz]ed|access denied|permission denied|not permitted|"
        r"insufficient (?:rights|privileges|permissions)|you cannot)\b",
        re.I,
    ),
    "test_data": re.compile(
        r"\b(?:duplicate|already exists|already (?:in use|registered|taken)|unique constraint|must be unique|"
        r"not unique|invalid (?:value|format|input|data)|validation (?:failed|error))\b",
        re.I,
    ),
    "environmental": re.compile(
        r"net::ERR_|ECONNREFUSED|ECONNRESET|ETIMEDOUT|connection (?:refused|reset|timed out)|could not start|"
        r"could not open start URL|name not resolved|service unavailable|bad gateway|gateway time-?out",
        re.I,
    ),
}
_STATUS_IN_TEXT = re.compile(r"\breturned HTTP (\d{3})\b")  # findings stored before http_status was recorded
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def http_status(finding: dict[str, Any]) -> int | None:
    """The captured response status of a HAR finding."""
    if isinstance(finding.get("http_status"), int):
        return finding["http_status"]
    m = _STATUS_IN_TEXT.search(finding.get("statement", ""))
    return int(m.group(1)) if m else None


def _pattern(signal: FailureSignal) -> re.Pattern[str]:
    """Whole words only: a word character at either end of the value must not continue into the text."""
    body = r"\s+".join(re.escape(w) for w in signal.value.split())
    left = r"(?<!\w)" if re.match(r"\w", signal.value) else ""
    right = r"(?!\w)" if re.search(r"\w$", signal.value) else ""
    return re.compile(left + body + right, re.I if signal.match == "phrase" else 0)


@dataclass
class Hit:
    finding: dict[str, Any]
    why: list[str] = field(default_factory=list)


class SignalMatcher:
    """Which trusted findings carry a signal of each class, and why."""

    def __init__(self, declared: list[FailureSignal]) -> None:
        self.declared = [(s, _pattern(s)) for s in declared]

    def match(self, findings: list[dict[str, Any]], classification: str) -> list[Hit]:
        hits: list[Hit] = []
        for f in findings:
            why: list[str] = []
            text = f.get("statement", "")
            status = http_status(f)
            if classification == "permission" and status in PERMISSION_STATUSES:
                why.append(f"HTTP {status}")
            if classification == "test_data" and status in TEST_DATA_STATUSES:
                why.append(f"HTTP {status}")
            if classification == "environmental" and status in UNAVAILABLE_STATUSES:
                why.append("no response" if status == 0 else f"HTTP {status}")
            if BUILT_IN[classification].search(text):
                why.append("built-in wording")
            why += [
                f"declared {s.match} '{s.value}' ({s.id})"
                for s, rx in self.declared
                if s.classification == classification and rx.search(text)
            ]
            if why:
                hits.append(Hit(f, why))
        return hits

    @staticmethod
    def server_errors(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """HAR findings with a 5xx status that is not already an unavailable status."""
        return [f for f in findings if (s := http_status(f)) is not None and 500 <= s <= 599]


def explain(hits: list[Hit], limit: int = 3) -> str:
    return "; ".join(f"{h.finding['statement']} [{', '.join(h.why)}]" for h in hits[:limit])


class FailureSignalRegistry:
    """Declared phrases and error codes per application."""

    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx

    def declare(
        self,
        app_id: str,
        classification: str,
        phrases: list[str] | None = None,
        codes: list[str] | None = None,
        note: str = "",
        remove_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        repo = self.ctx.repo
        app = repo.get_application(app_id)
        if classification not in DECLARABLE_CLASSES:
            raise SafetyError(f"classification must be one of {list(DECLARABLE_CLASSES)}.", code="invalid_signal")
        wanted = [("phrase", v) for v in phrases or []] + [("code", v) for v in codes or []]
        if not wanted and not remove_ids:
            raise SafetyError("Give phrases, codes or remove_ids.", code="invalid_signal")
        values: list[tuple[str, str]] = []
        for match, raw in wanted:
            value = " ".join(str(raw).split())
            if not 3 <= len(value) <= 200 or _CONTROL.search(str(raw).replace("\n", " ").replace("\t", " ")):
                raise SafetyError(f"Signal {value[:40]!r}: 3-200 printable characters.", code="invalid_signal")
            if mask_text(value) != value:
                raise SafetyError(
                    "A signal must not look like a secret or personal data (it would be masked).", code="invalid_signal"
                )
            values.append((match, value))
        removed = [i for i in remove_ids or [] if repo.delete_failure_signal(app.id, i)]
        unknown = sorted(set(remove_ids or []) - set(removed))
        existing = repo.list_failure_signals(app.id)
        keys = {(s.classification, s.match, s.value) for s in existing}
        new = [v for v in dict.fromkeys(values) if (classification, *v) not in keys]
        if len(existing) + len(new) > MAX_SIGNALS_PER_APP:
            raise SafetyError(f"At most {MAX_SIGNALS_PER_APP} signals per application.", code="invalid_signal")
        added = [
            repo.save_failure_signal(
                FailureSignal(
                    app_id=app.id, classification=cast(Any, classification), match=cast(Any, m), value=v, note=note
                )
            )
            for m, v in new
        ]
        signals = repo.list_failure_signals(app.id)
        return result(
            ExecutionState.ANALYZED,
            f"{len(added)} signal(s) added, {len(values) - len(added)} already declared, {len(removed)} removed"
            + (f", {len(unknown)} id(s) not found" if unknown else "")
            + f"; {len(signals)} declared for '{app.name}'. They apply to root-cause analyses run from now on; a "
            "signal only lets the server's rule fire on evidence that contains it and never outranks a defect.",
            app_id=app.id,
            added=[s.model_dump() for s in added],
            removed_ids=removed,
            unknown_ids=unknown,
            signals=[s.model_dump() for s in signals],
        )
