"""Optional backend log provider: a log file the operator explicitly configured.

Nothing is read unless ``CODED_QA_EVIDENCE_BACKEND_LOG_FILE`` is set. The file must be under an allowed root, is
read locally only (never uploaded), and is filtered to the lines that belong to one test case: lines that carry one
of the case's correlation IDs, plus lines whose timestamp falls inside the execution window (± a configured margin).
The result is returned raw; the recorder redacts it before it is stored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from coded_autonomous_qa.config import Settings
from coded_autonomous_qa.safety.guards import SafetyError, resolve_readable_path

MAX_READ_BYTES = 64 * 1024 * 1024  # only the tail of a huge log is scanned
_TS = re.compile(r"^\[?(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2}(?:[.,]\d+)?)(Z|[+-]\d{2}:?\d{2})?")


@dataclass
class BackendLogResult:
    lines: list[str] = field(default_factory=list)
    note: str = ""  # why there are no lines, or a truncation warning
    matched_by_id: int = 0
    matched_by_time: int = 0


def parse_timestamp(line: str) -> datetime | None:
    """ISO-8601-like timestamp at the start of a line; timezone-less values are taken as UTC."""
    m = _TS.match(line)
    if not m:
        return None
    day, clock, tz = m.groups()
    clock = clock.replace(",", ".")
    try:
        ts = datetime.fromisoformat(f"{day}T{clock}{'+00:00' if tz in (None, 'Z') else tz}")
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _read_tail(path: Path) -> tuple[list[str], bool]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        truncated = size > MAX_READ_BYTES
        if truncated:
            fh.seek(size - MAX_READ_BYTES)
            fh.readline()  # drop the partial first line
        return fh.read().decode("utf-8", errors="replace").splitlines(), truncated


def collect_backend_logs(
    settings: Settings, started_at: str, ended_at: str, correlation_ids: list[str]
) -> BackendLogResult | None:
    """``None`` when no provider is configured. Raises ``SafetyError`` if the file is outside the allowed roots."""
    cfg = settings.evidence
    if cfg.backend_log_file is None:
        return None
    path = resolve_readable_path(cfg.backend_log_file, settings)
    if not path.is_file():
        raise SafetyError(f"Backend log {path} is not a file.", code="path_missing")
    start = datetime.fromisoformat(started_at) - timedelta(seconds=cfg.backend_log_window_s)
    end = datetime.fromisoformat(ended_at) + timedelta(seconds=cfg.backend_log_window_s)
    ids = [i for i in dict.fromkeys(correlation_ids) if i]
    raw, truncated = _read_tail(path)
    res = BackendLogResult()
    in_window = False  # continuation lines (stack traces) inherit the previous timestamped line's verdict
    for line in raw:
        ts = parse_timestamp(line)
        if ts is not None:
            in_window = start <= ts <= end
        by_id = any(i in line for i in ids)
        if by_id:
            res.matched_by_id += 1
        elif in_window:
            res.matched_by_time += 1
        else:
            continue
        res.lines.append(line)
    if len(res.lines) > cfg.backend_log_max_lines:
        res.note = f"truncated to the last {cfg.backend_log_max_lines} of {len(res.lines)} matching lines"
        res.lines = res.lines[-cfg.backend_log_max_lines :]
    if not res.lines:
        res.note = "no matching backend log lines for the test case window or correlation ids"
    elif truncated:
        res.note = (res.note + "; " if res.note else "") + "only the tail of the log file was scanned"
    return res
