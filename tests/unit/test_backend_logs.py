"""File-based backend log provider: opt-in, path-guarded, filtered by correlation id and time window."""

from __future__ import annotations

import pytest

from coded_autonomous_qa.config import EvidenceSettings
from coded_autonomous_qa.evidence.backend_logs import collect_backend_logs, parse_timestamp
from coded_autonomous_qa.safety.guards import SafetyError
from tests.conftest import make_settings

START, END = "2026-01-01T10:00:10+00:00", "2026-01-01T10:00:20+00:00"
LOG = """\
2026-01-01T09:00:00Z INFO unrelated hour-old line
2026-01-01 10:00:12,500 ERROR payment failed trace=req-77 password=hunter22
Traceback (most recent call last):
  File "svc.py", line 3, in pay
2026-01-01T10:00:30Z INFO after the window
2026-01-01T11:00:00Z WARN other request req-77 later, same correlation id
"""


def settings(tmp_path, workspace, path=None, **kw):
    return make_settings(tmp_path, workspace, evidence=EvidenceSettings(backend_log_file=path, **kw))


def test_not_configured_means_nothing_is_read(tmp_path, workspace):
    assert collect_backend_logs(settings(tmp_path, workspace), START, END, ["req-77"]) is None


def test_filters_by_window_and_correlation_id_and_keeps_stack_traces(tmp_path, workspace):
    log = workspace / "app.log"
    log.write_text(LOG)
    res = collect_backend_logs(settings(tmp_path, workspace, log, backend_log_window_s=2), START, END, ["req-77"])
    assert res is not None
    text = "\n".join(res.lines)
    assert "payment failed" in text and "Traceback" in text and "line 3, in pay" in text  # window + continuation
    assert "later, same correlation id" in text  # correlation id wins outside the window
    assert "hour-old" not in text and "after the window" not in text
    assert (res.matched_by_id, res.matched_by_time) == (2, 2)


def test_no_match_is_reported_not_invented(tmp_path, workspace):
    log = workspace / "app.log"
    log.write_text("2026-01-01T09:00:00Z INFO nothing here\n")
    res = collect_backend_logs(settings(tmp_path, workspace, log), START, END, [])
    assert res is not None and res.lines == [] and "no matching" in res.note


def test_line_cap(tmp_path, workspace):
    log = workspace / "app.log"
    log.write_text("".join(f"2026-01-01T10:00:15Z line {i}\n" for i in range(50)))
    res = collect_backend_logs(settings(tmp_path, workspace, log, backend_log_max_lines=5), START, END, [])
    assert res is not None and len(res.lines) == 5 and res.lines[-1].endswith("line 49") and "truncated" in res.note


def test_file_outside_allowed_roots_is_refused(tmp_path, workspace):
    outside = tmp_path / "elsewhere.log"
    outside.write_text("2026-01-01T10:00:15Z secret\n")
    with pytest.raises(SafetyError) as exc:
        collect_backend_logs(settings(tmp_path, workspace, outside), START, END, [])
    assert exc.value.code == "path_not_allowed"


def test_timestamp_parsing():
    assert parse_timestamp("2026-01-01 10:00:12,500 x").isoformat() == "2026-01-01T10:00:12.500000+00:00"
    assert parse_timestamp("[2026-01-01T10:00:12+02:00] x").utcoffset().total_seconds() == 7200
    assert parse_timestamp("no timestamp") is None
