"""Defect-evidence collection: stored artifacts, manifests, redaction, retention and capture.

* :mod:`~coded_autonomous_qa.evidence.store`      the artifact store (hashing, validation, manifests, retrieval)
* :mod:`~coded_autonomous_qa.evidence.formats`    which file types each evidence kind may be, and content sniffing
* :mod:`~coded_autonomous_qa.evidence.redaction`  scrubbing of logs, HAR files and traces before they are stored
* :mod:`~coded_autonomous_qa.evidence.retention`  cleanup of passing-test artifacts, quota and usage reporting
"""

from coded_autonomous_qa.evidence.formats import ARTIFACT_KINDS, EvidenceError
from coded_autonomous_qa.evidence.store import ArtifactStore

__all__ = ["ARTIFACT_KINDS", "ArtifactStore", "EvidenceError"]
