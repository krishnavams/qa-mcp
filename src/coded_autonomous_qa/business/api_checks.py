"""Read-only HTTP GET and async eventual-consistency polling for business outcome checks.

Safety layers:
1. GET only; no request body, no write verbs.
2. Every URL — including every HTTP redirect target — passes ``validate_app_url`` (allow-listed hosts, no production
   markers, no embedded credentials, no link-local/multicast/unspecified IPs).
3. Response size is bounded (``MAX_API_BYTES``); polling timeout and interval are bounded (``MAX_POLL_TIMEOUT_S``).
4. Optional ``auth_secret_ref`` is resolved inside the server only when ``allow_secret_injection`` is enabled, and
   never persisted, logged or returned.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from coded_autonomous_qa.business.models import (
    COUNT_OPS,
    AcceptanceVerdict,
    ApiCheck,
    Expectation,
    ExpectOp,
    decimal_of,
)
from coded_autonomous_qa.config import Settings
from coded_autonomous_qa.safety.guards import SafetyError, validate_app_url
from coded_autonomous_qa.safety.masking import mask_text
from coded_autonomous_qa.safety.secrets import SecretUnavailable, resolve_secrets

MAX_API_BYTES = 1_000_000
MAX_POLL_TIMEOUT_S = 60.0
MIN_POLL_INTERVAL_S = 0.2
REQUEST_TIMEOUT_S = 10.0

A = AcceptanceVerdict
_MISSING = object()


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    return parts.scheme, (parts.hostname or "").lower(), parts.port or (443 if parts.scheme == "https" else 80)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> urllib.request.Request | None:
        validate_app_url(newurl, self.settings)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and _origin(newurl) != _origin(req.full_url):
            redirected.remove_header("Authorization")  # the token was meant for the first origin only
        return redirected


def extract_json_path(data: Any, path: str | None) -> Any:
    """Safe dotted path lookup over JSON objects/lists (e.g. ``data.items.0.status``). Never uses ``eval``."""
    if not path:
        return data
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and re.fullmatch(r"[0-9]+", part):
            idx = int(part)
            if idx >= len(cur):
                return _MISSING
            cur = cur[idx]
        else:
            return _MISSING
    return cur


def _evaluate_value(expect: Expectation, value: Any) -> tuple[AcceptanceVerdict, str | None, str]:
    if expect.op in COUNT_OPS:
        if value is _MISSING or value is None:
            n = 0
        elif isinstance(value, (list, dict)):
            n = len(value)
        else:
            n = 1
        if expect.op is ExpectOp.EXISTS:
            ok = n > 0
        elif expect.op is ExpectOp.ABSENT:
            ok = n == 0
        else:
            ok = n == int(expect.value or 0)
        shown = f"{n} item(s)"
        return (A.ACCEPTED, shown, "holds") if ok else (A.REJECTED, shown, f"{n} item(s): does not hold")
    if value is _MISSING:
        if expect.op in (ExpectOp.NOT_EQUALS, ExpectOp.NOT_MATCHES):
            return A.UNVERIFIED, "missing", "JSON path did not match any field in the response"
        return A.REJECTED, "missing", "expected JSON path is missing from the response"
    shown = mask_text("NULL" if value is None else str(value))[:200]
    text = "" if value is None else str(value)
    if expect.op is ExpectOp.EQUALS:
        ok = value is not None and text == expect.value
    elif expect.op is ExpectOp.NOT_EQUALS:
        ok = value is None or text != expect.value
    elif expect.op is ExpectOp.MATCHES:
        ok = re.search(expect.value or "", text) is not None
    elif expect.op is ExpectOp.NOT_MATCHES:
        ok = re.search(expect.value or "", text) is None
    else:  # EQUALS_NUMBER
        got, want = decimal_of(value), decimal_of(expect.value)
        if want is None and "{" in (expect.value or ""):
            return A.UNVERIFIED, shown, f"unresolved placeholder in expected value {expect.value!r}"
        if got is None or want is None:
            return A.REJECTED, shown, "the value is not a number"
        tolerance = decimal_of(expect.tolerance) or Decimal(0)
        diff = abs(got - want)
        ok = diff <= tolerance
        if not ok:
            return A.REJECTED, shown, f"differs by {diff} (tolerance {tolerance})"
    return (A.ACCEPTED, shown, "holds") if ok else (A.REJECTED, shown, f"observed {shown!r}")


def _fetch_once(url: str, headers: dict[str, str], settings: Settings) -> tuple[int, bytes]:
    safe_url = validate_app_url(url, settings)
    opener = urllib.request.build_opener(_SafeRedirectHandler(settings))
    req = urllib.request.Request(safe_url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=REQUEST_TIMEOUT_S) as resp:
            status = int(getattr(resp, "status", resp.getcode()))
            body = resp.read(MAX_API_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        body = exc.read(MAX_API_BYTES + 1)
    if len(body) > MAX_API_BYTES:
        raise ValueError(f"response exceeded {MAX_API_BYTES} bytes")
    return status, body


def run_api_check(api: ApiCheck, expect: Expectation, settings: Settings) -> dict[str, Any]:
    """Run a read-only GET check (with optional bounded async polling) and evaluate ``expect``."""
    expected = f"GET {api.url}" + (f" [{api.json_path}]" if api.json_path else "") + f": {expect.describe()}"
    try:
        validate_app_url(api.url, settings)
    except SafetyError as exc:
        return {
            "verdict": A.UNVERIFIED,
            "expected": expected,
            "reason": f"API URL refused ({exc}); nothing was requested",
            "reason_code": "source_not_configured",
        }
    headers: dict[str, str] = {"Accept": "application/json", "User-Agent": "coded-autonomous-qa/0.1"}
    if api.auth_secret_ref:
        if not settings.allow_secret_injection:
            return {
                "verdict": A.UNVERIFIED,
                "expected": expected,
                "reason": "auth_secret_ref requires CODED_QA_ALLOW_SECRET_INJECTION=true; nothing was requested",
                "reason_code": "secret_injection_disabled",
            }
        try:
            token = resolve_secrets(f"${{secret:{api.auth_secret_ref}}}")
        except SecretUnavailable as exc:
            return {
                "verdict": A.UNVERIFIED,
                "expected": expected,
                "reason": f"API auth secret unavailable ({exc}); nothing was requested",
                "reason_code": "secret_unavailable",
            }
        headers["Authorization"] = f"Bearer {token}"

    timeout_s = min(max(0.0, float(api.poll_timeout_s)), MAX_POLL_TIMEOUT_S)
    interval_s = max(MIN_POLL_INTERVAL_S, float(api.poll_interval_s))
    deadline = time.monotonic() + timeout_s
    attempts = 0
    last: dict[str, Any] | None = None

    while True:
        attempts += 1
        try:
            status, body = _fetch_once(api.url, headers, settings)
        except SafetyError as exc:
            return {
                "verdict": A.UNVERIFIED,
                "expected": expected,
                "reason": f"redirect refused ({exc})",
                "reason_code": "redirect_refused",
            }
        except Exception as exc:
            last = {
                "verdict": A.UNVERIFIED,
                "expected": expected,
                "reason": f"GET request failed: {type(exc).__name__}: {mask_text(str(exc))[:300]}",
                "reason_code": "api_error",
            }
        else:
            if status == 404 and api.not_found_as_absent:
                if expect.op in (ExpectOp.ABSENT, ExpectOp.NOT_EQUALS, ExpectOp.NOT_MATCHES) or (
                    expect.op is ExpectOp.COUNT_EQUALS and str(expect.value) == "0"
                ):
                    last = {
                        "verdict": A.ACCEPTED,
                        "expected": expected,
                        "observed": "HTTP 404 (not found)",
                        "reason": "resource is absent (HTTP 404)",
                    }
                else:
                    last = {
                        "verdict": A.REJECTED,
                        "expected": expected,
                        "observed": "HTTP 404 (not found)",
                        "reason": "resource does not exist (HTTP 404)",
                    }
            elif api.expected_status != status and (
                status in (401, 403) or (api.expected_status is None and 400 <= status < 500 and status != 404)
            ):
                # the resource was never read, so nothing is known about it either way
                last = {
                    "verdict": A.UNVERIFIED,
                    "expected": expected,
                    "observed": f"HTTP {status}",
                    "reason": f"the request was refused with HTTP {status}",
                    "reason_code": "api_request_refused",
                }
            elif status >= 500 and api.expected_status != status:
                last = {
                    "verdict": A.UNVERIFIED,
                    "expected": expected,
                    "observed": f"HTTP {status}",
                    "reason": f"server returned HTTP {status}",
                    "reason_code": "api_server_error",
                }
            elif api.expected_status is not None and status != api.expected_status:
                last = {
                    "verdict": A.REJECTED,
                    "expected": f"HTTP {api.expected_status}; {expected}",
                    "observed": f"HTTP {status}",
                    "reason": f"expected HTTP {api.expected_status}, got HTTP {status}",
                }
            else:
                try:
                    parsed = json.loads(body.decode("utf-8", errors="replace"))
                except ValueError as exc:
                    last = {
                        "verdict": A.UNVERIFIED,
                        "expected": expected,
                        "observed": f"HTTP {status}",
                        "reason": f"response is not valid JSON ({exc})",
                        "reason_code": "invalid_json",
                    }
                else:
                    value = extract_json_path(parsed, api.json_path)
                    verdict, observed, reason = _evaluate_value(expect, value)
                    last = {
                        "verdict": verdict,
                        "expected": expected,
                        "observed": f"HTTP {status}: {observed}" if observed is not None else f"HTTP {status}",
                        "reason": reason,
                    }
        if last["verdict"] is A.ACCEPTED or time.monotonic() >= deadline:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval_s, remaining))

    poll_note = f" after {attempts} poll(s)" if attempts > 1 else ""
    last["reason"] = f"{last['reason']} (read-only GET run by the server{poll_note})"
    if last["verdict"] in (A.ACCEPTED, A.REJECTED):
        from coded_autonomous_qa.knowledge.models import VerificationLevel

        last["verification"] = VerificationLevel.INDEPENDENTLY_VERIFIED
    return last
