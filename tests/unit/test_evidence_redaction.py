"""Redaction of secrets and sensitive data from logs, HAR files and trace archives."""

from __future__ import annotations

import json
import zipfile
from urllib.parse import quote_plus

import pytest

from coded_autonomous_qa.evidence import EvidenceError
from coded_autonomous_qa.evidence.redaction import Redactor

SECRET = "Zx9-s3cret-pw-Q7"
BEARER = "abc123tokenvalue"
COOKIE = "SESSIONVALUE123456"


def har(**extra):
    entry = {
        "request": {
            "method": "POST",
            "url": f"http://localhost/login?page=2&token=tok_{BEARER}",
            "headers": [
                {"name": "Authorization", "value": f"Bearer {BEARER}"},
                {"name": "Cookie", "value": f"session={COOKIE}"},
                {"name": "X-Api-Key", "value": "key-123456"},
                {"name": "Accept", "value": "application/json"},
            ],
            "cookies": [{"name": "session", "value": COOKIE}],
            "postData": {"mimeType": "application/x-www-form-urlencoded", "text": f"user=qa&pw={quote_plus(SECRET)}"},
        },
        "response": {
            "status": 200,
            "headers": [
                {"name": "Set-Cookie", "value": f"session={COOKIE}; Path=/"},
                {"name": "X-Request-Id", "value": "r1"},
            ],
        },
        "time": 12.5,
        **extra,
    }
    return {"log": {"version": "1.2", "entries": [entry]}}


class TestRedactor:
    def test_secret_variants_are_replaced(self):
        r = Redactor([SECRET])
        for form in (SECRET, quote_plus(SECRET), json.dumps(SECRET)[1:-1]):
            assert SECRET not in r.text(f"typed {form} here") and "***" in r.text(f"typed {form} here")

    def test_short_secrets_are_not_substituted_but_patterns_still_apply(self):
        r = Redactor(["ab"])
        assert r.text("about the lab") == "about the lab"
        assert "hunter22" not in r.text("password=hunter22")

    def test_sensitive_names_and_url_query_values(self):
        r = Redactor()
        out = r.scrub(
            {"headers": [{"name": "Authorization", "value": "Bearer x1y2z3w4v5"}, {"name": "Accept", "value": "a"}]}
        )
        assert out["headers"][0]["value"] == "***" and out["headers"][1]["value"] == "a"
        assert "tok123" not in r.text("GET /x?access_token=tok123&ok=1") and "ok=1" in r.text(
            "GET /x?access_token=tok123&ok=1"
        )

    def test_text_file(self, tmp_path):
        src, dst = tmp_path / "c.log", tmp_path / "out.log"
        src.write_text(f"error: login failed for qa@bank.test with {SECRET}\nok line\n")
        Redactor([SECRET]).sanitize_text_file(src, dst)
        text = dst.read_text()
        assert SECRET not in text and "qa@bank.test" not in text and "ok line" in text

    def test_har_is_valid_json_with_headers_cookies_and_bodies_scrubbed(self, tmp_path):
        src, dst = tmp_path / "n.har", tmp_path / "out.har"
        src.write_text(json.dumps(har()))
        Redactor([SECRET]).sanitize_har(src, dst)
        raw = dst.read_text()
        for leaked in (SECRET, quote_plus(SECRET), BEARER, COOKIE, "key-123456"):
            assert leaked not in raw
        entry = json.loads(raw)["log"]["entries"][0]
        headers = {h["name"]: h["value"] for h in entry["request"]["headers"]}
        assert headers["Accept"] == "application/json" and headers["Authorization"] == "***"
        assert entry["response"]["status"] == 200 and entry["time"] == 12.5 and "page=2" in entry["request"]["url"]

    def test_trace_archive_text_entries_are_rewritten_and_binary_entries_untouched(self, tmp_path):
        src, dst = tmp_path / "t.zip", tmp_path / "out.zip"
        events = [
            {"type": "before", "method": "fill", "params": {"selector": "#pw", "value": SECRET}},
            {"type": "resource-snapshot", "snapshot": {"request": {"headers": [{"name": "Cookie", "value": COOKIE}]}}},
        ]
        png = b"\x89PNG\r\n\x1a\n" + SECRET.encode()  # binary image bytes are not text-scrubbed
        with zipfile.ZipFile(src, "w") as z:
            z.writestr("trace.trace", "\n".join(json.dumps(e) for e in events))
            z.writestr("trace.network", json.dumps(events[1]))
            z.writestr("resources/page.html", f"<input value='{SECRET}'>")
            z.writestr("resources/shot.png", png)
        Redactor([SECRET]).sanitize_trace_zip(src, dst)
        with zipfile.ZipFile(dst) as z:
            assert z.read("resources/shot.png") == png
            for name in ("trace.trace", "trace.network", "resources/page.html"):
                data = z.read(name).decode()
                assert SECRET not in data and COOKIE not in data
            first = json.loads(z.read("trace.trace").decode().splitlines()[0])
            assert first["method"] == "fill" and first["params"]["selector"] == "#pw"

    @pytest.mark.parametrize("content", ["not json at all", "{truncated"])
    def test_unparseable_har_fails_closed(self, tmp_path, content):
        src = tmp_path / "bad.har"
        src.write_text(content)
        with pytest.raises(EvidenceError) as exc:
            Redactor([SECRET]).sanitize_har(src, tmp_path / "out.har")
        assert exc.value.code == "redaction_failed" and not (tmp_path / "out.har").exists()

    def test_corrupt_trace_fails_closed(self, tmp_path):
        src = tmp_path / "bad.zip"
        src.write_bytes(b"PK\x03\x04 truncated")
        with pytest.raises(EvidenceError) as exc:
            Redactor([SECRET]).sanitize_trace_zip(src, tmp_path / "out.zip")
        assert exc.value.code == "redaction_failed"

    def test_leak_postcondition_catches_what_substitution_missed(self):
        r = Redactor([SECRET])
        assert r.leaks(f"x {SECRET} y".encode()) and not r.leaks(b"clean")
        with pytest.raises(EvidenceError):
            r._verify(f"still {SECRET}".encode(), "thing")
