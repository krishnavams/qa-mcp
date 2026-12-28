"""Workspace storage layout and human-readable memory snapshots under ``.qa-mcp/`` (or ``data_dir``).

All runtime proofs (HAR, screenshots, videos, traces, DOM snapshots, backend logs), SQLite memory (``knowledge.db``),
feature taxonomy graphs (``graph/``), reports, visual baselines, and locator-heal logs live under one folder.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.knowledge.models import ExecutionState, utcnow
from coded_autonomous_qa.safety.guards import data_path
from coded_autonomous_qa.safety.masking import mask_value


def _dir_stats(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"path": str(path), "exists": False, "files": 0, "bytes": 0}
    files = 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            files += 1
            try:
                total += p.stat().st_size
            except OSError:
                continue
    return {"path": str(path), "exists": True, "files": files, "bytes": total}


class WorkspaceMemoryEngine:
    """Exports masked memory snapshots and reports the ``.qa-mcp`` proof & memory layout."""

    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx

    def storage_layout(self) -> dict[str, Any]:
        s = self.ctx.settings
        gi = s.data_dir / ".gitignore"
        folders = {
            "evidence": _dir_stats(s.evidence_dir),
            "memory": _dir_stats(s.memory_dir),
            "graph": _dir_stats(s.graph_dir),
            "reports": _dir_stats(s.reports_dir),
            "exports": _dir_stats(s.exports_dir),
            "results": _dir_stats(s.results_dir),
            "visual_baselines": _dir_stats(s.visual_baselines_dir),
            "healing": _dir_stats(s.healing_dir),
            "logs": _dir_stats(s.audit_log_path.parent),
        }
        db_bytes = s.db_path.stat().st_size if s.db_path.is_file() else 0
        total_bytes = db_bytes + sum(v["bytes"] for v in folders.values())
        return result(
            ExecutionState.ANALYZED,
            f"Workspace storage at {s.data_dir} ({total_bytes} bytes across proofs, memory, graph and reports).",
            data_dir=str(s.data_dir),
            local_storage=s.local_storage,
            is_dot_qa_mcp=s.data_dir.name == ".qa-mcp",
            knowledge_db={"path": str(s.db_path), "exists": s.db_path.is_file(), "bytes": db_bytes},
            gitignore={"path": str(gi), "exists": gi.is_file()},
            total_bytes=total_bytes,
            folders=folders,
        )

    def export_memory_snapshot(self, app_id: str) -> dict[str, Any]:
        """Write a masked JSON + Markdown memory snapshot of an application into ``<data_dir>/memory/``."""
        repo = self.ctx.repo
        app = repo.get_application(app_id)
        screens = repo.list_screens(app.id)
        components = repo.list_components(app.id)
        edges = repo.list_edges(app.id)
        rules = repo.list_rules(app.id)
        workflows = repo.list_workflows(app.id)
        processes = repo.list_processes(app.id)
        defects = repo.list_defects(app.id)
        runs = repo.list_runs(app.id, limit=25)
        graph_file = data_path(self.ctx.settings, "graph", f"feature-graph-{app.id}.json")
        feature_graph = None
        if graph_file.is_file():
            try:
                raw = json.loads(graph_file.read_text(encoding="utf-8"))
                feature_graph = {
                    "version": raw.get("version"),
                    "updated_at": raw.get("updated_at"),
                    "home_screen_id": raw.get("home_screen_id"),
                    "summary": raw.get("summary"),
                }
            except (OSError, ValueError):
                feature_graph = None

        snapshot = mask_value(
            {
                "schema": "coded-qa-memory/1",
                "exported_at": utcnow(),
                "storage_root": str(self.ctx.settings.data_dir),
                "application": app.model_dump(mode="json"),
                "counts": {
                    "screens": len(screens),
                    "components": len(components),
                    "edges": len(edges),
                    "workflows": len(workflows),
                    "rules": len(rules),
                    "processes": len(processes),
                    "defects": len(defects),
                    "recent_runs": len(runs),
                },
                "screens": [
                    {
                        "id": sc.id,
                        "name": sc.name,
                        "url": sc.url,
                        "title": sc.title,
                        "observations": sc.observation_count,
                        "last_seen": sc.last_seen,
                    }
                    for sc in screens
                ],
                "rules": [
                    {"id": r.id, "type": r.rule_type.value, "status": r.status.value, "statement": r.statement}
                    for r in rules
                ],
                "processes": [
                    {"id": p.id, "name": p.name, "version": p.version, "status": p.status.value} for p in processes
                ],
                "defects": [
                    {
                        "id": d.id,
                        "title": d.title,
                        "severity": d.severity,
                        "status": d.status.value,
                        "category": d.category,
                    }
                    for d in defects
                ],
                "recent_runs": [
                    {"id": r.id, "state": r.state.value, "outcome": r.outcome, "created_at": r.created_at} for r in runs
                ],
                "feature_graph": feature_graph,
            }
        )
        json_path = data_path(self.ctx.settings, "memory", f"memory-{app.id}.json")
        md_path = json_path.with_suffix(".md")
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(snapshot, indent=2, default=str), encoding="utf-8")
        md_lines = [
            f"# QA Memory Snapshot — {snapshot['application']['name']}",
            "",
            f"- Exported: `{snapshot['exported_at']}`",
            f"- Storage root: `{snapshot['storage_root']}`",
            f"- Knowledge DB: `{self.ctx.settings.db_path}`",
            "",
            "## Counts",
            "",
            *[f"- **{k}:** {v}" for k, v in snapshot["counts"].items()],
        ]
        if feature_graph:
            md_lines += [
                "",
                "## Feature Graph",
                "",
                f"- Version: `v{feature_graph.get('version')}` (updated `{feature_graph.get('updated_at')}`)",
                f"- Summary: `{json.dumps(feature_graph.get('summary') or {})}`",
            ]
        md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
        return result(
            ExecutionState.RECORDED,
            f"Memory snapshot saved for '{app.name}' under {json_path.parent}.",
            app_id=app.id,
            json_path=str(json_path),
            markdown_path=str(md_path),
            counts=snapshot["counts"],
        )
