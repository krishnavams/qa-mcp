"""The artifact store: files under ``<data_dir>/evidence/<run_id>/<test_case_id>/`` plus their index rows.

Layout::

    evidence/<run_id>/<test_case_id>/<kind>-<artifact_id><ext>   the stored artifacts
    evidence/<run_id>/<test_case_id>/manifest.json               regenerated from the index (not an artifact)

Every file enters through :meth:`ArtifactStore.add_file`, which resolves the source with the server's path
guard, streams it into the store while hashing it, enforces the size limits and content type, and registers
it in the SQLite evidence index. What is hashed is what was stored, so later verification is meaningful.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any

from coded_autonomous_qa.config import Settings
from coded_autonomous_qa.evidence.formats import ARTIFACT_KINDS, EvidenceError, check_file_type
from coded_autonomous_qa.knowledge.models import Artifact, ArtifactSource, EvidenceKind, new_id, utcnow
from coded_autonomous_qa.knowledge.repository import KnowledgeRepository
from coded_autonomous_qa.safety.guards import data_path, resolve_readable_path
from coded_autonomous_qa.safety.masking import mask_text

MANIFEST_NAME = "manifest.json"
MANIFEST_SCHEMA = "coded-qa-evidence-manifest/1"
_CHUNK = 1024 * 1024


def sha256_file(path: Path) -> tuple[str, int]:
    """Streaming SHA-256 and size of a file (videos are never read into memory)."""
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


class ArtifactStore:
    def __init__(self, settings: Settings, repo: KnowledgeRepository) -> None:
        self.settings = settings
        self.repo = repo

    @property
    def root(self) -> Path:
        return self.settings.evidence_dir

    # ------------------------------------------------------------------ locations
    def case_dir(self, run_id: str, test_case_id: str) -> Path:
        """``evidence/<run>/<test case>``; ids must be plain file names (no separators, no ``..``)."""
        return data_path(self.settings, "evidence", run_id, test_case_id)

    def resolve(self, artifact: Artifact) -> Path:
        """The artifact's file, guaranteed to live inside the evidence directory."""
        root = self.root.resolve()
        path = (root / artifact.relpath).resolve()
        if not path.is_relative_to(root):
            raise EvidenceError("Artifact path escapes the evidence directory.", code="path_not_allowed")
        return path

    # ------------------------------------------------------------------ writing
    def add_file(
        self,
        src: str | Path,
        *,
        run_id: str,
        test_case_id: str,
        kind: EvidenceKind,
        source: ArtifactSource,
        capture_engine: str,
        step_id: str | None = None,
        redacted: bool = False,
        summary: str = "",
        metadata: dict[str, Any] | None = None,
        move: bool = False,
    ) -> Artifact:
        """Copy (or move) ``src`` into the store and index it. Raises :class:`EvidenceError` on any refusal.

        ``src`` must lie under the server's allowed roots or its data directory (the same guard as every other
        file the server reads). The stored copy is what gets hashed.
        """
        if kind not in ARTIFACT_KINDS:
            raise EvidenceError(f"Evidence kind {kind.value!r} is not a file artifact.", code="unsupported_kind")
        path = resolve_readable_path(src, self.settings)
        if not path.is_file():
            raise EvidenceError(f"{path.name} is not a regular file.", code="invalid_artifact")
        limits = self.settings.evidence
        size = path.stat().st_size
        if size > limits.max_artifact_bytes:
            raise EvidenceError(
                f"Artifact is {size} bytes; the limit is {limits.max_artifact_bytes} "
                "(CODED_QA_EVIDENCE_MAX_ARTIFACT_MB).",
                code="artifact_too_large",
            )
        self._check_quota(size)
        art_id = new_id("art")
        directory = self.case_dir(run_id, test_case_id)
        directory.mkdir(parents=True, exist_ok=True)
        final = directory / f"{kind.value}-{art_id}{path.suffix.lower()}"
        tmp = directory / f".incoming-{uuid.uuid4().hex}"
        try:
            digest, copied = self._copy_hashing(path, tmp, limits.max_artifact_bytes)
            mime = check_file_type(tmp, kind, suffix=path.suffix)
            os.replace(tmp, final)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        artifact = Artifact(
            id=art_id,
            run_id=run_id,
            test_case_id=test_case_id,
            step_id=step_id,
            kind=kind,
            relpath=final.relative_to(self.root.resolve()).as_posix(),
            sha256=digest,
            size_bytes=copied,
            mime_type=mime,
            source=source,
            capture_engine=capture_engine,
            redacted=redacted,
            summary=mask_text(summary)[:1000],
            metadata=metadata or {},
        )
        try:
            self.repo.save_artifact(artifact)
        except BaseException:
            with contextlib.suppress(OSError):
                final.unlink()
            raise
        if move:
            with contextlib.suppress(OSError):
                path.unlink()
        return artifact

    def add_bytes(
        self, data: bytes, *, suffix: str, run_id: str, test_case_id: str, kind: EvidenceKind, **kwargs: Any
    ) -> Artifact:
        """Store in-memory content (a generated log, manifest of steps, DOM) through the same pipeline."""
        directory = self.case_dir(run_id, test_case_id)
        directory.mkdir(parents=True, exist_ok=True)
        tmp = directory / f".pending-{uuid.uuid4().hex}{suffix}"
        tmp.write_bytes(data)
        try:
            return self.add_file(tmp, run_id=run_id, test_case_id=test_case_id, kind=kind, move=True, **kwargs)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()

    @staticmethod
    def _copy_hashing(src: Path, dst: Path, limit: int) -> tuple[str, int]:
        digest, total = hashlib.sha256(), 0
        with src.open("rb") as fin, dst.open("wb") as fout:
            while chunk := fin.read(_CHUNK):
                total += len(chunk)
                if total > limit:  # the file grew while it was being copied
                    raise EvidenceError(
                        "Artifact exceeded the size limit while being copied.", code="artifact_too_large"
                    )
                digest.update(chunk)
                fout.write(chunk)
        return digest.hexdigest(), total

    def _check_quota(self, incoming: int) -> None:
        quota = self.settings.evidence.max_total_bytes
        if quota and (used := self.repo.artifact_usage()["total_bytes"]) + incoming > quota:
            raise EvidenceError(
                f"Evidence store quota exceeded ({used} + {incoming} > {quota} bytes). Run cleanup_evidence or raise "
                "CODED_QA_EVIDENCE_MAX_TOTAL_MB.",
                code="storage_quota_exceeded",
            )

    # ------------------------------------------------------------------ reading
    def verify(self, artifact: Artifact) -> dict[str, Any]:
        """Re-hash the stored file: ``ok``, ``missing``, ``size_mismatch``, ``hash_mismatch`` or ``outside_store``."""
        try:
            path = self.resolve(artifact)
        except EvidenceError:
            return {"status": "outside_store"}
        if not path.is_file():
            return {"status": "missing"}
        digest, size = sha256_file(path)
        if size != artifact.size_bytes:
            return {"status": "size_mismatch", "actual_size": size}
        if digest != artifact.sha256:
            return {"status": "hash_mismatch", "actual_sha256": digest}
        return {"status": "ok"}

    def open_path(self, artifact_id: str, *, verify: bool = True) -> tuple[Artifact, Path]:
        """Safe retrieval: the path of a stored artifact, re-verified unless ``verify`` is false."""
        artifact = self.repo.get_artifact(artifact_id)
        if verify and (check := self.verify(artifact))["status"] != "ok":
            raise EvidenceError(
                f"Artifact {artifact_id} failed verification ({check['status']}); it is not served.",
                code="artifact_corrupt",
            )
        return artifact, self.resolve(artifact)

    def evidence_for(self, artifact: Artifact, summary: str | None = None):
        """The :class:`Evidence` reference for a stored artifact (``ref`` is the absolute path)."""
        return artifact.to_evidence(str(self.resolve(artifact)), summary=summary)

    # ------------------------------------------------------------------ manifests
    def manifest(self, run_id: str, test_case_id: str | None = None, *, verify: bool = True) -> dict[str, Any]:
        artifacts = self.repo.list_artifacts(run_id=run_id, test_case_id=test_case_id)
        entries = []
        for a in artifacts:
            entry = {k: v for k, v in a.model_dump(mode="json").items() if k != "metadata"}
            entry["metadata"] = a.metadata
            if verify:
                entry["verification"] = self.verify(a)["status"]
            entries.append(entry)
        by_kind: dict[str, int] = {}
        for a in artifacts:
            by_kind[a.kind.value] = by_kind.get(a.kind.value, 0) + 1
        return {
            "schema": MANIFEST_SCHEMA,
            "run_id": run_id,
            "test_case_id": test_case_id,
            "generated_at": utcnow(),
            "artifacts": entries,
            "capture_issues": [i.model_dump(mode="json") for i in self.repo.list_capture_issues(run_id, test_case_id)],
            "totals": {"count": len(artifacts), "bytes": sum(a.size_bytes for a in artifacts), "by_kind": by_kind},
        }

    def write_manifest(self, run_id: str, test_case_id: str) -> Path:
        """(Re)write ``manifest.json`` in the test case directory, atomically."""
        directory = self.case_dir(run_id, test_case_id)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / MANIFEST_NAME
        tmp = directory / f".manifest-{uuid.uuid4().hex}"
        tmp.write_text(json.dumps(self.manifest(run_id, test_case_id), indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, target)
        return target

    # ------------------------------------------------------------------ removal
    def delete(self, artifact: Artifact) -> int:
        """Remove an artifact's index row and file. Refused (``ArtifactInUse``) while a defect references it.

        Returns the bytes freed."""
        self.repo.delete_artifact(artifact.id)  # raises ArtifactInUse first: nothing is touched in that case
        freed = 0
        with contextlib.suppress(OSError, EvidenceError):
            path = self.resolve(artifact)
            freed = path.stat().st_size
            path.unlink()
        return freed

    # ------------------------------------------------------------------ usage
    def disk_bytes(self) -> int:
        total = 0
        for dirpath, _dirs, files in os.walk(self.root):
            for name in files:
                with contextlib.suppress(OSError):
                    total += (Path(dirpath) / name).stat().st_size
        return total

    def usage(self) -> dict[str, Any]:
        indexed = self.repo.artifact_usage()
        quota = self.settings.evidence.max_total_bytes
        return {
            "artifacts": indexed["count"],
            "indexed_bytes": indexed["total_bytes"],
            "disk_bytes": self.disk_bytes(),
            "quota_bytes": quota or None,
            "quota_remaining_bytes": max(quota - indexed["total_bytes"], 0) if quota else None,
            "by_kind": indexed["by_kind"],
            "by_run": indexed["by_run"],
        }
