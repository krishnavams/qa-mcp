"""Every package module must import first in a fresh interpreter (no hidden import-order dependency)."""

from __future__ import annotations

import subprocess
import sys

import pytest

MODULES = (
    "business.models",
    "business",
    "business.process",
    "business.scenarios",
    "business.outcomes",
    "business.report",
    "adapters.database",
    "investigation.models",
    "investigation",
    "investigation.orchestrator",
    "investigation.signals",
    "knowledge.models",
    "knowledge",
    "knowledge.repository",
    "knowledge.sqlite_repo",
    "server",
)


@pytest.mark.parametrize("module", MODULES)
def test_module_imports_first_in_a_fresh_interpreter(module):
    done = subprocess.run(
        [sys.executable, "-c", f"import coded_autonomous_qa.{module}"], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr[-500:]
