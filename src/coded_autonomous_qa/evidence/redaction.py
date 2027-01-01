"""Scrubbing of secrets and sensitive data from logs, HAR files and Playwright traces *before* they are stored.

What is removed:

* the values of every secret the server resolved for the run (plain, URL-encoded and JSON-escaped forms);
* header values such as ``Authorization``, ``Cookie``, ``Set-Cookie`` and API-key/token headers, and cookie values;
* anything the shared masking rules already catch (bearer tokens, card/PAN/Aadhaar numbers, e-mail addresses,
  ``password=...`` pairs, values under sensitive keys).

Redaction fails closed: a file that cannot be parsed or rewritten is reported as an error and is not stored.
Pixels (video, trace screenshots) cannot be redacted; the recorder switches them off instead (see
``EvidenceSettings.video_when_secrets``).
"""

from __future__ import annotations

import json
import re
import zipfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

from coded_autonomous_qa.evidence.formats import EvidenceError
from coded_autonomous_qa.safety.masking import MASK, is_sensitive_key, mask_text

#: Secrets shorter than this are replaced only as whole words, so that they do not garble ordinary text.
MIN_SECRET_LENGTH = 4
MIN_WORD_SECRET_LENGTH = 3  # a CVV

SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-csrf-token",
        "x-xsrf-token",
        "x-amz-security-token",
        "x-forwarded-client-cert",
    }
)
_HEADER_NAME_HINT = re.compile(r"(token|secret|session|password|api[-_]?key|credential)", re.IGNORECASE)
_URL_QUERY_SECRET = re.compile(
    r"(?i)([?&;](?:[\w.-]*(?:token|secret|password|passwd|pwd|api[-_]?key|apikey|session|otp|code)[\w.-]*)=)[^&#\s\"']*"
)
_TEXT_RESOURCE_EXT = (".html", ".htm", ".css", ".js", ".json", ".txt", ".svg", ".xml", ".trace", ".network", ".stacks")


def _is_sensitive_name(name: str) -> bool:
    low = name.strip().lower()
    return low in SENSITIVE_HEADERS or bool(_HEADER_NAME_HINT.search(low)) or is_sensitive_key(name.strip())


class Redactor:
    """Knows the secret values of one run and scrubs text, JSON, HAR and trace archives with them."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._variants: list[str] = []
        self._words: set[str] = set()
        for value in secrets:
            self.add(value)

    def add(self, value: str | None) -> None:
        if not value or len(value) < MIN_WORD_SECRET_LENGTH:
            return
        if len(value) < MIN_SECRET_LENGTH or (value.isdigit() and len(value) == MIN_SECRET_LENGTH):
            self._words.add(value)  # a PIN or CVV also occurs inside ids and timestamps
            return
        for variant in (value, quote(value, safe=""), quote_plus(value), json.dumps(value)[1:-1]):
            if variant and variant not in self._variants:
                self._variants.append(variant)
        self._variants.sort(key=len, reverse=True)  # longest first, so a variant containing another is replaced whole

    @property
    def has_secrets(self) -> bool:
        return bool(self._variants or self._words)

    # ------------------------------------------------------------------ values
    def text(self, value: str) -> str:
        for variant in self._variants:
            value = value.replace(variant, MASK)
        for word in self._words:
            value = re.sub(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", MASK, value)
        return mask_text(_URL_QUERY_SECRET.sub(lambda m: m.group(1) + MASK, value))

    def scrub(self, value: Any, key: str | None = None) -> Any:
        """Recursively scrub parsed JSON (HAR entries, trace events, metadata)."""
        if isinstance(value, dict):
            # Playwright/HAR header and cookie records look like {"name": "Cookie", "value": "..."}.
            name = value.get("name")
            if isinstance(name, str) and "value" in value and _is_sensitive_name(name):
                return {**{k: self.scrub(v, k) for k, v in value.items() if k != "value"}, "value": MASK}
            return {k: self.scrub(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [self.scrub(v) for v in value]
        if isinstance(value, str):
            if key is not None and _is_sensitive_name(key) and value:
                return MASK
            return self.text(value)
        return value

    def leaks(self, data: bytes) -> bool:
        """True when a known secret value still appears in ``data`` (the post-condition of every sanitizer)."""
        text = data.decode("utf-8", errors="ignore")
        return any(variant in text for variant in self._variants)

    # ------------------------------------------------------------------ files
    def sanitize_text_file(self, src: Path, dst: Path) -> None:
        """Line-wise text redaction (console/network/backend logs, DOM snapshots)."""
        raw = src.read_text(encoding="utf-8", errors="replace")
        dst.write_text(self.text(raw), encoding="utf-8")
        self._verify(dst.read_bytes(), dst.name)

    def sanitize_har(self, src: Path, dst: Path) -> None:
        try:
            har = json.loads(src.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise EvidenceError(f"HAR could not be parsed for redaction: {exc}", code="redaction_failed") from exc
        out = json.dumps(self.scrub(har), ensure_ascii=False).encode("utf-8")
        self._verify(out, "HAR")
        dst.write_bytes(out)

    def sanitize_trace_zip(self, src: Path, dst: Path) -> None:
        """Rewrite a Playwright trace archive with its text entries scrubbed.

        ``trace.trace`` / ``trace.network`` are JSON lines (action parameters such as typed values, request and
        response headers, cookies); resources include page HTML/CSS. Images are copied untouched, which is why
        traces that must not show the page are recorded without screenshots.
        """
        try:
            with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
                for info in zin.infolist():
                    data = zin.read(info.filename)
                    if info.filename.lower().endswith(_TEXT_RESOURCE_EXT) or self._looks_textual(info.filename, data):
                        data = self._scrub_trace_entry(info.filename, data)
                        self._verify(data, info.filename)
                    zout.writestr(info.filename, data)
        except (OSError, zipfile.BadZipFile) as exc:
            raise EvidenceError(f"Trace could not be rewritten for redaction: {exc}", code="redaction_failed") from exc

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _looks_textual(name: str, data: bytes) -> bool:
        if name.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".webm", ".woff", ".woff2", ".ttf")):
            return False
        head = data[:2048]
        return bool(head) and b"\x00" not in head and head.lstrip()[:1] in (b"{", b"[", b"<")

    def _scrub_trace_entry(self, name: str, data: bytes) -> bytes:
        text = data.decode("utf-8", errors="replace")
        if not (name.endswith((".trace", ".network", ".stacks")) or text.lstrip()[:1] in ("{", "[")):
            return self.text(text).encode("utf-8")
        lines = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                lines.append(json.dumps(self.scrub(json.loads(line)), ensure_ascii=False, separators=(",", ":")))
            except ValueError:
                lines.append(self.text(line))
        return ("\n".join(lines) + "\n").encode("utf-8")

    def _verify(self, data: bytes, what: str) -> None:
        if self.leaks(data):
            raise EvidenceError(f"A secret value is still present in {what} after redaction.", code="redaction_failed")
