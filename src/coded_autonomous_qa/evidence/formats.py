"""Allowed file types per evidence kind, and content sniffing.

A file is accepted only when its extension is allowed for the kind *and* its first bytes look like that
type, so a renamed executable or an HTML page cannot be stored as a screenshot.
"""

from __future__ import annotations

from pathlib import Path

from coded_autonomous_qa.knowledge.models import EvidenceKind
from coded_autonomous_qa.safety.guards import SafetyError


class EvidenceError(SafetyError):
    """An artifact was refused or could not be handled (tool results report ``error_code``)."""


_TEXT = {".log": "text/plain", ".txt": "text/plain", ".jsonl": "application/x-ndjson", ".json": "application/json"}

#: kind -> {extension: mime type}. Kinds that are not here are not file artifacts.
ALLOWED_TYPES: dict[EvidenceKind, dict[str, str]] = {
    EvidenceKind.SCREENSHOT: {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"},
    EvidenceKind.VIDEO: {".webm": "video/webm", ".mp4": "video/mp4"},
    EvidenceKind.PLAYWRIGHT_TRACE: {".zip": "application/zip"},
    EvidenceKind.CONSOLE_LOG: _TEXT,
    EvidenceKind.NETWORK_LOG: _TEXT,
    EvidenceKind.BACKEND_LOG: _TEXT,
    EvidenceKind.HAR: {".har": "application/json", ".json": "application/json"},
    EvidenceKind.DOM_SNAPSHOT: {".html": "text/html", ".htm": "text/html", ".txt": "text/plain"},
    EvidenceKind.ENVIRONMENT_METADATA: {".json": "application/json"},
    EvidenceKind.REPRODUCTION_STEPS: {".md": "text/markdown", ".txt": "text/plain", ".json": "application/json"},
    EvidenceKind.INVESTIGATION_REPORT: {".md": "text/markdown", ".json": "application/json"},
}
#: Kinds only the server produces. A host can neither ingest nor attach them, so a forged report cannot exist.
SERVER_ONLY_KINDS = frozenset({EvidenceKind.INVESTIGATION_REPORT})
ARTIFACT_KINDS = frozenset(ALLOWED_TYPES)

#: Kinds that are large binary captures; passing tests drop these unless ``keep_passed='all'``.
HEAVY_KINDS = frozenset({EvidenceKind.VIDEO, EvidenceKind.PLAYWRIGHT_TRACE, EvidenceKind.HAR})

_SNIFF_BYTES = 64 * 1024


def _is_text(head: bytes) -> bool:
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A multi-byte character cut by the sniff window is fine; anything earlier is not text.
        if exc.start < len(head) - 4:
            return False
    return True


def _looks_like(ext: str, head: bytes) -> bool:
    if ext == ".png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    if ext == ".webm":
        return head.startswith(b"\x1a\x45\xdf\xa3")
    if ext == ".mp4":
        return head[4:8] == b"ftyp"
    if ext == ".zip":
        return head.startswith(b"PK\x03\x04")
    if ext in (".json", ".har"):
        return _is_text(head) and head.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] in (b"{", b"[")
    return _is_text(head)


def check_file_type(path: Path, kind: EvidenceKind, suffix: str | None = None) -> str:
    """Return the MIME type of ``path`` for ``kind`` or raise :class:`EvidenceError`.

    ``suffix`` is the extension to judge when ``path`` is a temporary copy without one."""
    allowed = ALLOWED_TYPES.get(kind)
    if allowed is None:
        raise EvidenceError(f"Evidence kind {kind.value!r} is not a file artifact.", code="unsupported_kind")
    ext = (suffix if suffix is not None else path.suffix).lower()
    if ext not in allowed:
        raise EvidenceError(
            f"File type {ext or '(none)'!r} is not allowed for {kind.value} (allowed: {', '.join(sorted(allowed))}).",
            code="invalid_artifact_type",
        )
    with path.open("rb") as fh:
        head = fh.read(_SNIFF_BYTES)
    if not head or not _looks_like(ext, head):
        raise EvidenceError(
            f"File content does not look like a {ext} {kind.value} (extension and content disagree).",
            code="invalid_artifact_type",
        )
    return allowed[ext]
