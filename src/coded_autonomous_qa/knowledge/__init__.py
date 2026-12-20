"""Knowledge base: models (always importable) and the repository, loaded on first use.

The repository modules import ``investigation.models``, which itself builds on ``knowledge.models``. Importing them
eagerly here made ``import coded_autonomous_qa.investigation.models`` circular, so they are resolved lazily.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from coded_autonomous_qa.knowledge.repository import KnowledgeRepository
    from coded_autonomous_qa.knowledge.sqlite_repo import (
        ArtifactInUse,
        NotFound,
        SQLiteKnowledgeRepository,
        StaleInvestigation,
    )

_LAZY = {
    "KnowledgeRepository": "repository",
    "ArtifactInUse": "sqlite_repo",
    "NotFound": "sqlite_repo",
    "SQLiteKnowledgeRepository": "sqlite_repo",
    "StaleInvestigation": "sqlite_repo",
}

__all__ = ["ArtifactInUse", "KnowledgeRepository", "NotFound", "SQLiteKnowledgeRepository", "StaleInvestigation"]


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        return getattr(import_module(f"{__name__}.{_LAZY[name]}"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
