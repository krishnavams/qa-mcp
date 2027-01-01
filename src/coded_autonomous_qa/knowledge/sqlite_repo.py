"""SQLite implementation of the knowledge repository.

Each table keeps the full pydantic record as JSON in ``data`` plus the columns
needed for lookups and uniqueness. Replacing the storage means implementing
:class:`coded_autonomous_qa.knowledge.repository.KnowledgeRepository` again;
no engine touches SQL.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from coded_autonomous_qa.business.models import BusinessActor, BusinessOutcome, BusinessProcess, ScenarioPlanning
from coded_autonomous_qa.investigation.models import (
    FailureSignal,
    Investigation,
    InvestigationEvent,
    InvestigationRecord,
    RecordKind,
)
from coded_autonomous_qa.knowledge.models import (
    Application,
    Approval,
    ApprovalStatus,
    Artifact,
    BusinessRule,
    CaptureIssue,
    ChangeSet,
    CodeDependency,
    Component,
    Defect,
    Evidence,
    NavigationEdge,
    PomReference,
    Screen,
    StepResult,
    TestCase,
    TestHistoryEntry,
    TestPlan,
    TestRun,
    Workflow,
    utcnow,
)
from coded_autonomous_qa.safety.masking import mask_value

M = TypeVar("M", bound=BaseModel)

# 2: artifact columns, defect_artifacts, capture_issues; 3: investigations (+events, records);
# 4: business_actors, business_processes (every version kept), business_outcomes (one per run and test case);
#    scenario_plannings and failure_signals were added later with CREATE TABLE IF NOT EXISTS (no version change)
SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS applications (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS screens (
  id TEXT PRIMARY KEY, app_id TEXT NOT NULL, fingerprint TEXT NOT NULL, data TEXT NOT NULL,
  UNIQUE(app_id, fingerprint));
CREATE TABLE IF NOT EXISTS screen_states (
  id INTEGER PRIMARY KEY AUTOINCREMENT, screen_id TEXT NOT NULL, label TEXT NOT NULL, data TEXT NOT NULL,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS components (
  id TEXT PRIMARY KEY, app_id TEXT NOT NULL, screen_id TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
  data TEXT NOT NULL, UNIQUE(screen_id, kind, name));
CREATE TABLE IF NOT EXISTS navigation_edges (
  id TEXT PRIMARY KEY, app_id TEXT NOT NULL, from_screen TEXT NOT NULL, to_screen TEXT NOT NULL,
  action TEXT NOT NULL, data TEXT NOT NULL, UNIQUE(from_screen, to_screen, action));
CREATE TABLE IF NOT EXISTS workflows (id TEXT PRIMARY KEY, app_id TEXT NOT NULL, name TEXT NOT NULL,
  data TEXT NOT NULL, UNIQUE(app_id, name));
CREATE TABLE IF NOT EXISTS exploration_runs (id TEXT PRIMARY KEY, app_id TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pom_references (
  id TEXT PRIMARY KEY, class_name TEXT NOT NULL, file_path TEXT NOT NULL, screen_id TEXT, data TEXT NOT NULL,
  UNIQUE(file_path, class_name));
CREATE TABLE IF NOT EXISTS business_rules (
  id TEXT PRIMARY KEY, app_id TEXT NOT NULL, key TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL,
  UNIQUE(app_id, key));
CREATE TABLE IF NOT EXISTS test_cases (id TEXT PRIMARY KEY, app_id TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS test_plans (id TEXT PRIMARY KEY, app_id TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS test_runs (id TEXT PRIMARY KEY, app_id TEXT, state TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS step_results (
  run_id TEXT NOT NULL, test_case_id TEXT NOT NULL, step_id TEXT NOT NULL, status TEXT NOT NULL,
  data TEXT NOT NULL, PRIMARY KEY(run_id, test_case_id, step_id));
CREATE TABLE IF NOT EXISTS defects (
  id TEXT PRIMARY KEY, app_id TEXT, signature TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY, subject_id TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS change_sets (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS code_dependencies (
  repo TEXT NOT NULL, source TEXT NOT NULL, source_type TEXT NOT NULL, target TEXT NOT NULL,
  target_type TEXT NOT NULL, relation TEXT NOT NULL, evidence TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(repo, source, target, relation));
CREATE TABLE IF NOT EXISTS test_history (test_id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS failure_associations (
  file_path TEXT NOT NULL, test_id TEXT NOT NULL, failures INTEGER NOT NULL DEFAULT 0,
  runs INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(file_path, test_id));
CREATE TABLE IF NOT EXISTS evidence_index (
  id INTEGER PRIMARY KEY AUTOINCREMENT, owner_type TEXT NOT NULL, owner_id TEXT NOT NULL, kind TEXT NOT NULL,
  ref TEXT, sha256 TEXT, summary TEXT NOT NULL, captured_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS defect_artifacts (
  defect_id TEXT NOT NULL, artifact_id TEXT NOT NULL, run_id TEXT NOT NULL, test_case_id TEXT NOT NULL,
  step_id TEXT, linked_at TEXT NOT NULL, PRIMARY KEY(defect_id, artifact_id));
CREATE TABLE IF NOT EXISTS capture_issues (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, test_case_id TEXT, created_at TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS investigations (
  id TEXT PRIMARY KEY, defect_id TEXT NOT NULL, run_id TEXT, test_case_id TEXT, state TEXT NOT NULL,
  version INTEGER NOT NULL, created_at TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS investigation_events (
  id TEXT PRIMARY KEY, investigation_id TEXT NOT NULL, seq INTEGER NOT NULL, at TEXT NOT NULL, data TEXT NOT NULL,
  UNIQUE(investigation_id, seq));
CREATE TABLE IF NOT EXISTS investigation_records (
  id TEXT PRIMARY KEY, investigation_id TEXT NOT NULL, kind TEXT NOT NULL, input_hash TEXT, created_at TEXT NOT NULL,
  data TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS ux_investigation_record_input
  ON investigation_records(investigation_id, kind, input_hash) WHERE input_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_investigations_defect ON investigations(defect_id, state);
CREATE TABLE IF NOT EXISTS business_actors (
  id TEXT PRIMARY KEY, app_id TEXT NOT NULL, name TEXT NOT NULL, data TEXT NOT NULL, UNIQUE(app_id, name));
CREATE TABLE IF NOT EXISTS business_processes (
  id TEXT NOT NULL, version INTEGER NOT NULL, app_id TEXT NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
  content_hash TEXT NOT NULL, created_at TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(id, version));
CREATE INDEX IF NOT EXISTS ix_business_processes_app ON business_processes(app_id, name);
CREATE TABLE IF NOT EXISTS business_outcomes (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, test_case_id TEXT NOT NULL, verdict TEXT NOT NULL, data TEXT NOT NULL,
  UNIQUE(run_id, test_case_id));
CREATE TABLE IF NOT EXISTS scenario_plannings (
  id TEXT PRIMARY KEY, process_id TEXT NOT NULL, created_at TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_scenario_plannings_process ON scenario_plannings(process_id, created_at);
CREATE TABLE IF NOT EXISTS failure_signals (
  id TEXT PRIMARY KEY, app_id TEXT NOT NULL, classification TEXT NOT NULL, match TEXT NOT NULL, value TEXT NOT NULL,
  data TEXT NOT NULL, UNIQUE(app_id, classification, match, value));
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, tool TEXT NOT NULL, tier TEXT NOT NULL,
  arguments TEXT NOT NULL, outcome TEXT NOT NULL, execution_state TEXT, duration_ms INTEGER NOT NULL,
  error TEXT);
CREATE INDEX IF NOT EXISTS ix_components_app ON components(app_id);
CREATE INDEX IF NOT EXISTS ix_edges_app ON navigation_edges(app_id);
CREATE INDEX IF NOT EXISTS ix_rules_app ON business_rules(app_id, status);
CREATE INDEX IF NOT EXISTS ix_evidence_owner ON evidence_index(owner_type, owner_id);
CREATE INDEX IF NOT EXISTS ix_deps_target ON code_dependencies(repo, target);
"""


#: Columns added to ``evidence_index`` by schema version 2 (artifact rows use owner_type='artifact').
_ARTIFACT_COLUMNS = {
    "artifact_id": "TEXT",
    "run_id": "TEXT",
    "test_case_id": "TEXT",
    "step_id": "TEXT",
    "size_bytes": "INTEGER",
    "relpath": "TEXT",
    "data": "TEXT",
}
_ARTIFACT_OWNER = "artifact"


class NotFound(KeyError):
    pass


class StaleInvestigation(Exception):
    """The investigation changed since it was read (another writer advanced it)."""


class ArtifactInUse(Exception):
    """An artifact is referenced by a defect and must not be deleted."""


def _dump(model: BaseModel) -> str:
    return model.model_dump_json()


class SQLiteKnowledgeRepository:
    """Thread-safe (one connection, one lock) SQLite store."""

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)  # runs in its own implicit transaction
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),)
            )
            self._migrate()
        if self.path != ":memory:":
            try:
                Path(self.path).chmod(0o600)
            except OSError:  # pragma: no cover
                pass

    def _migrate(self) -> None:
        """Bring an existing database up to ``SCHEMA_VERSION``. Idempotent; only adds, never rewrites."""
        have = {r["name"] for r in self._conn.execute("PRAGMA table_info(evidence_index)")}
        for name, decl in _ARTIFACT_COLUMNS.items():
            if name not in have:
                self._conn.execute(f"ALTER TABLE evidence_index ADD COLUMN {name} {decl}")
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_evidence_artifact ON evidence_index(artifact_id) "
            "WHERE artifact_id IS NOT NULL"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS ix_evidence_run ON evidence_index(run_id, test_case_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS ix_defect_artifacts_artifact ON defect_artifacts(artifact_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS ix_capture_issues_run ON capture_issues(run_id)")
        self._conn.execute(
            "UPDATE meta SET value=? WHERE key='schema_version' AND CAST(value AS INTEGER) < ?",
            (str(SCHEMA_VERSION), SCHEMA_VERSION),
        )

    def close(self) -> None:
        self._conn.close()

    def backup(self, dest: Path) -> None:
        """A complete, consistent copy of the store (including what is still in the write-ahead log)."""
        with self._lock:
            copy = sqlite3.connect(dest)
            try:
                self._conn.backup(copy)
            finally:
                copy.close()
        try:
            dest.chmod(0o600)
        except OSError:  # pragma: no cover
            pass

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params))

    def _one(self, model: type[M], sql: str, params: tuple) -> M:
        rows = self._rows(sql, params)
        if not rows:
            raise NotFound(f"{model.__name__} not found: {params[0] if params else ''}")
        return model.model_validate_json(rows[0]["data"])

    def _many(self, model: type[M], sql: str, params: tuple = ()) -> list[M]:
        return [model.model_validate_json(r["data"]) for r in self._rows(sql, params)]

    def _index_evidence(self, c: sqlite3.Connection, owner_type: str, owner_id: str, items: list[Evidence]) -> None:
        c.execute("DELETE FROM evidence_index WHERE owner_type=? AND owner_id=?", (owner_type, owner_id))
        for e in items:
            c.execute(
                "INSERT INTO evidence_index(owner_type, owner_id, kind, ref, sha256, summary, captured_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (owner_type, owner_id, e.kind.value, e.ref, e.sha256, e.summary, e.captured_at),
            )

    # --- applications ----------------------------------------------------------
    def save_application(self, app: Application) -> Application:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO applications(id, name, data) VALUES(?,?,?)", (app.id, app.name, _dump(app))
            )
        return app

    def get_application(self, app_id: str) -> Application:
        return self._one(Application, "SELECT data FROM applications WHERE id=? OR name=?", (app_id, app_id))

    def list_applications(self) -> list[Application]:
        return self._many(Application, "SELECT data FROM applications ORDER BY name")

    # --- screens / components / navigation ----------------------------------------
    def find_screen_by_fingerprint(self, app_id: str, fingerprint: str) -> Screen | None:
        rows = self._rows("SELECT data FROM screens WHERE app_id=? AND fingerprint=?", (app_id, fingerprint))
        return Screen.model_validate_json(rows[0]["data"]) if rows else None

    def save_screen(self, screen: Screen, components: list[Component] | None = None) -> Screen:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO screens(id, app_id, fingerprint, data) VALUES(?,?,?,?)",
                (screen.id, screen.app_id, screen.fingerprint, _dump(screen)),
            )
            if components is not None:
                c.execute("DELETE FROM components WHERE screen_id=?", (screen.id,))
                for comp in components:
                    c.execute(
                        "INSERT OR REPLACE INTO components(id, app_id, screen_id, kind, name, data) "
                        "VALUES(?,?,?,?,?,?)",
                        (comp.id, comp.app_id, comp.screen_id, comp.kind, comp.name, _dump(comp)),
                    )
        return screen

    def get_screen(self, screen_id: str) -> Screen:
        return self._one(Screen, "SELECT data FROM screens WHERE id=?", (screen_id,))

    def list_screens(self, app_id: str) -> list[Screen]:
        return self._many(Screen, "SELECT data FROM screens WHERE app_id=? ORDER BY rowid", (app_id,))

    def list_components(self, app_id: str, screen_id: str | None = None) -> list[Component]:
        if screen_id:
            return self._many(Component, "SELECT data FROM components WHERE screen_id=? ORDER BY rowid", (screen_id,))
        return self._many(Component, "SELECT data FROM components WHERE app_id=? ORDER BY rowid", (app_id,))

    def save_screen_state(self, screen_id: str, label: str, data: dict[str, Any]) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO screen_states(screen_id, label, data, created_at) VALUES(?,?,?,?)",
                (screen_id, label, json.dumps(data, default=str), utcnow()),
            )

    def list_screen_states(self, screen_id: str) -> list[dict[str, Any]]:
        return [
            {"label": r["label"], "created_at": r["created_at"], **json.loads(r["data"])}
            for r in self._rows("SELECT * FROM screen_states WHERE screen_id=? ORDER BY id", (screen_id,))
        ]

    def save_edge(self, edge: NavigationEdge) -> NavigationEdge:
        with self._tx() as c:
            existing = list(
                c.execute(
                    "SELECT data FROM navigation_edges WHERE from_screen=? AND to_screen=? AND action=?",
                    (edge.from_screen_id, edge.to_screen_id, edge.action),
                )
            )
            if existing:
                old = NavigationEdge.model_validate_json(existing[0]["data"])
                edge = old.model_copy(update={"evidence": [*old.evidence, *edge.evidence][-10:]})
            c.execute(
                "INSERT OR REPLACE INTO navigation_edges(id, app_id, from_screen, to_screen, action, data) "
                "VALUES(?,?,?,?,?,?)",
                (edge.id, edge.app_id, edge.from_screen_id, edge.to_screen_id, edge.action, _dump(edge)),
            )
        return edge

    def list_edges(self, app_id: str) -> list[NavigationEdge]:
        return self._many(NavigationEdge, "SELECT data FROM navigation_edges WHERE app_id=? ORDER BY rowid", (app_id,))

    def save_workflow(self, wf: Workflow) -> Workflow:
        with self._tx() as c:
            c.execute("DELETE FROM workflows WHERE app_id=? AND name=?", (wf.app_id, wf.name))
            c.execute(
                "INSERT INTO workflows(id, app_id, name, data) VALUES(?,?,?,?)", (wf.id, wf.app_id, wf.name, _dump(wf))
            )
        return wf

    def list_workflows(self, app_id: str) -> list[Workflow]:
        return self._many(Workflow, "SELECT data FROM workflows WHERE app_id=? ORDER BY name", (app_id,))

    # --- exploration runs (free-form progress state) ------------------------------
    def save_exploration_run(self, run_id: str, app_id: str, data: dict[str, Any]) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO exploration_runs(id, app_id, data) VALUES(?,?,?)",
                (run_id, app_id, json.dumps(data, default=str)),
            )

    def get_exploration_run(self, run_id: str) -> dict[str, Any]:
        rows = self._rows("SELECT data FROM exploration_runs WHERE id=?", (run_id,))
        if not rows:
            raise NotFound(f"exploration run not found: {run_id}")
        return json.loads(rows[0]["data"])

    # --- POM references ---------------------------------------------------------
    def save_pom(self, pom: PomReference) -> PomReference:
        with self._tx() as c:
            rows = list(
                c.execute(
                    "SELECT id FROM pom_references WHERE file_path=? AND class_name=?", (pom.file_path, pom.class_name)
                )
            )
            if rows:
                pom = pom.model_copy(update={"id": rows[0]["id"]})
            c.execute(
                "INSERT OR REPLACE INTO pom_references(id, class_name, file_path, screen_id, data) VALUES(?,?,?,?,?)",
                (pom.id, pom.class_name, pom.file_path, pom.screen_id, _dump(pom)),
            )
        return pom

    def list_poms(self) -> list[PomReference]:
        return self._many(PomReference, "SELECT data FROM pom_references ORDER BY class_name")

    # --- business rules ----------------------------------------------------------
    def upsert_rule(self, rule: BusinessRule) -> tuple[BusinessRule, bool]:
        """Insert, or merge into the existing rule with the same key. Returns (rule, created).

        Merging never downgrades: a verified/refuted rule keeps its status; evidence accumulates.
        """
        with self._tx() as c:
            rows = list(c.execute("SELECT data FROM business_rules WHERE app_id=? AND key=?", (rule.app_id, rule.key)))
            created = not rows
            if rows:
                old = BusinessRule.model_validate_json(rows[0]["data"])
                rank = {"inferred": 0, "observed": 1, "verified": 2, "refuted": 2, "deprecated": 3}
                status = old.status if rank[old.status.value] >= rank[rule.status.value] else rule.status
                seen = {(e.kind, e.summary, e.ref) for e in old.evidence}
                evidence = [*old.evidence, *(e for e in rule.evidence if (e.kind, e.summary, e.ref) not in seen)]
                rule = old.model_copy(
                    update={
                        "status": status,
                        "confidence": max(old.confidence, rule.confidence),
                        "evidence": evidence[-25:],
                        "condition": {**old.condition, **rule.condition},
                        "updated_at": utcnow(),
                    }
                )
                BusinessRule.model_validate(rule.model_dump())
            c.execute(
                "INSERT OR REPLACE INTO business_rules(id, app_id, key, status, data) VALUES(?,?,?,?,?)",
                (rule.id, rule.app_id, rule.key, rule.status.value, _dump(rule)),
            )
            self._index_evidence(c, "rule", rule.id, rule.evidence)
        return rule, created

    def save_rule(self, rule: BusinessRule) -> BusinessRule:
        BusinessRule.model_validate(rule.model_dump())
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO business_rules(id, app_id, key, status, data) VALUES(?,?,?,?,?)",
                (rule.id, rule.app_id, rule.key, rule.status.value, _dump(rule)),
            )
            self._index_evidence(c, "rule", rule.id, rule.evidence)
        return rule

    def get_rule(self, rule_id: str) -> BusinessRule:
        return self._one(BusinessRule, "SELECT data FROM business_rules WHERE id=?", (rule_id,))

    def list_rules(self, app_id: str, status: str | None = None) -> list[BusinessRule]:
        if status:
            return self._many(
                BusinessRule,
                "SELECT data FROM business_rules WHERE app_id=? AND status=? ORDER BY rowid",
                (app_id, status),
            )
        return self._many(BusinessRule, "SELECT data FROM business_rules WHERE app_id=? ORDER BY rowid", (app_id,))

    # --- tests / plans / runs ----------------------------------------------------
    def save_test_case(self, tc: TestCase) -> TestCase:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO test_cases(id, app_id, data) VALUES(?,?,?)", (tc.id, tc.app_id, _dump(tc))
            )
        return tc

    def get_test_case(self, tc_id: str) -> TestCase:
        return self._one(TestCase, "SELECT data FROM test_cases WHERE id=?", (tc_id,))

    def list_test_cases(self, app_id: str) -> list[TestCase]:
        return self._many(TestCase, "SELECT data FROM test_cases WHERE app_id=? ORDER BY rowid", (app_id,))

    def save_plan(self, plan: TestPlan) -> TestPlan:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO test_plans(id, app_id, data) VALUES(?,?,?)", (plan.id, plan.app_id, _dump(plan))
            )
        return plan

    def get_plan(self, plan_id: str) -> TestPlan:
        return self._one(TestPlan, "SELECT data FROM test_plans WHERE id=?", (plan_id,))

    def save_run(self, run: TestRun) -> TestRun:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO test_runs(id, app_id, state, data) VALUES(?,?,?,?)",
                (run.id, run.app_id, run.state.value, _dump(run)),
            )
        return run

    def get_run(self, run_id: str) -> TestRun:
        return self._one(TestRun, "SELECT data FROM test_runs WHERE id=?", (run_id,))

    def list_runs(self, app_id: str | None = None, limit: int = 50) -> list[TestRun]:
        if app_id:
            return self._many(
                TestRun, "SELECT data FROM test_runs WHERE app_id=? ORDER BY rowid DESC LIMIT ?", (app_id, limit)
            )
        return self._many(TestRun, "SELECT data FROM test_runs ORDER BY rowid DESC LIMIT ?", (limit,))

    def save_step_result(self, result: StepResult) -> StepResult:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO step_results(run_id, test_case_id, step_id, status, data) VALUES(?,?,?,?,?)",
                (result.run_id, result.test_case_id, result.step_id, result.status.value, _dump(result)),
            )
            if result.evidence:
                self._index_evidence(c, "step", f"{result.run_id}:{result.step_id}", result.evidence)
        return result

    def list_step_results(self, run_id: str) -> list[StepResult]:
        return self._many(StepResult, "SELECT data FROM step_results WHERE run_id=? ORDER BY rowid", (run_id,))

    # --- defects ------------------------------------------------------------------
    def save_defect(self, defect: Defect) -> Defect:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO defects(id, app_id, signature, status, data) VALUES(?,?,?,?,?)",
                (defect.id, defect.app_id, defect.signature, defect.status.value, _dump(defect)),
            )
            self._index_evidence(c, "defect", defect.id, defect.evidence)
            # Stored files a defect points at can never be cleaned up from under it.
            self._link_artifacts(c, defect.id, [e.artifact_id for e in defect.evidence if e.artifact_id])
        return defect

    def get_defect(self, defect_id: str) -> Defect:
        return self._one(Defect, "SELECT data FROM defects WHERE id=?", (defect_id,))

    def find_defects_by_signature(self, signature: str) -> list[Defect]:
        return self._many(Defect, "SELECT data FROM defects WHERE signature=? ORDER BY rowid", (signature,))

    def list_defects(self, app_id: str | None = None) -> list[Defect]:
        if app_id:
            return self._many(Defect, "SELECT data FROM defects WHERE app_id=? ORDER BY rowid DESC", (app_id,))
        return self._many(Defect, "SELECT data FROM defects ORDER BY rowid DESC")

    # --- approvals ----------------------------------------------------------------
    def save_approval(self, approval: Approval) -> Approval:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO approvals(id, subject_id, status, data) VALUES(?,?,?,?)",
                (approval.id, approval.subject_id, approval.status.value, _dump(approval)),
            )
        return approval

    def get_approval(self, approval_id: str) -> Approval:
        return self._one(Approval, "SELECT data FROM approvals WHERE id=?", (approval_id,))

    def list_approvals(self, status: ApprovalStatus | None = None) -> list[Approval]:
        if status:
            return self._many(
                Approval, "SELECT data FROM approvals WHERE status=? ORDER BY rowid DESC", (status.value,)
            )
        return self._many(Approval, "SELECT data FROM approvals ORDER BY rowid DESC")

    # --- regression ---------------------------------------------------------------
    def save_change_set(self, cs: ChangeSet) -> ChangeSet:
        with self._tx() as c:
            c.execute("INSERT OR REPLACE INTO change_sets(id, data) VALUES(?,?)", (cs.id, _dump(cs)))
        return cs

    def get_change_set(self, change_id: str) -> ChangeSet:
        return self._one(ChangeSet, "SELECT data FROM change_sets WHERE id=?", (change_id,))

    def replace_dependencies(self, repo: str, deps: list[CodeDependency], relations: list[str] | None = None) -> int:
        with self._tx() as c:
            if relations:
                c.executemany(
                    "DELETE FROM code_dependencies WHERE repo=? AND relation=?", [(repo, r) for r in relations]
                )
            else:
                c.execute("DELETE FROM code_dependencies WHERE repo=?", (repo,))
            c.executemany(
                "INSERT OR REPLACE INTO code_dependencies(repo, source, source_type, target, target_type, relation, "
                "evidence) VALUES(?,?,?,?,?,?,?)",
                [(repo, d.source, d.source_type, d.target, d.target_type, d.relation, d.evidence) for d in deps],
            )
        return len(deps)

    def list_dependencies(
        self,
        repo: str | None = None,
        *,
        target: str | None = None,
        source: str | None = None,
        relation: str | None = None,
    ) -> list[CodeDependency]:
        sql, params = "SELECT * FROM code_dependencies WHERE 1=1", []
        for col, val in (("repo", repo), ("target", target), ("source", source), ("relation", relation)):
            if val is not None:
                sql += f" AND {col}=?"
                params.append(val)
        return [
            CodeDependency(
                source=r["source"],
                source_type=r["source_type"],
                target=r["target"],
                target_type=r["target_type"],
                relation=r["relation"],
                evidence=r["evidence"],
            )
            for r in self._rows(sql, tuple(params))
        ]

    def get_test_history(self, test_id: str) -> TestHistoryEntry:
        rows = self._rows("SELECT data FROM test_history WHERE test_id=?", (test_id,))
        return TestHistoryEntry.model_validate_json(rows[0]["data"]) if rows else TestHistoryEntry(test_id=test_id)

    def save_test_history(self, entry: TestHistoryEntry) -> None:
        with self._tx() as c:
            c.execute("INSERT OR REPLACE INTO test_history(test_id, data) VALUES(?,?)", (entry.test_id, _dump(entry)))

    def list_test_history(self) -> list[TestHistoryEntry]:
        return self._many(TestHistoryEntry, "SELECT data FROM test_history ORDER BY test_id")

    def record_failure_association(self, file_path: str, test_id: str, failed: bool) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO failure_associations(file_path, test_id, failures, runs) VALUES(?,?,?,1) "
                "ON CONFLICT(file_path, test_id) DO UPDATE SET failures=failures+excluded.failures, runs=runs+1",
                (file_path, test_id, 1 if failed else 0),
            )

    def failure_associations(self, file_paths: list[str]) -> dict[str, dict[str, tuple[int, int]]]:
        """{test_id: {file_path: (failures, runs)}} for the given changed files."""
        out: dict[str, dict[str, tuple[int, int]]] = {}
        if not file_paths:
            return out
        marks = ",".join("?" * len(file_paths))
        for r in self._rows(f"SELECT * FROM failure_associations WHERE file_path IN ({marks})", tuple(file_paths)):
            out.setdefault(r["test_id"], {})[r["file_path"]] = (r["failures"], r["runs"])
        return out

    # --- artifacts (files in the evidence store) ---------------------------------------
    def save_artifact(self, artifact: Artifact) -> Artifact:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO evidence_index(owner_type, owner_id, kind, ref, sha256, summary, captured_at, "
                "artifact_id, run_id, test_case_id, step_id, size_bytes, relpath, data) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _ARTIFACT_OWNER,
                    artifact.run_id,
                    artifact.kind.value,
                    artifact.relpath,
                    artifact.sha256,
                    artifact.summary,
                    artifact.created_at,
                    artifact.id,
                    artifact.run_id,
                    artifact.test_case_id,
                    artifact.step_id,
                    artifact.size_bytes,
                    artifact.relpath,
                    _dump(artifact),
                ),
            )
        return artifact

    def get_artifact(self, artifact_id: str) -> Artifact:
        return self._one(Artifact, "SELECT data FROM evidence_index WHERE artifact_id=?", (artifact_id,))

    def list_artifacts(
        self, run_id: str | None = None, test_case_id: str | None = None, kind: str | None = None
    ) -> list[Artifact]:
        where, params = ["owner_type=?"], [_ARTIFACT_OWNER]
        for column, value in (("run_id", run_id), ("test_case_id", test_case_id), ("kind", kind)):
            if value is not None:
                where.append(f"{column}=?")
                params.append(value)
        sql = f"SELECT data FROM evidence_index WHERE {' AND '.join(where)} ORDER BY id"
        return self._many(Artifact, sql, tuple(params))

    def delete_artifact(self, artifact_id: str) -> None:
        """Remove an artifact's index row. Refused (:class:`ArtifactInUse`) while any defect references it."""
        with self._tx() as c:
            if defects := self._defects_for(c, artifact_id):
                raise ArtifactInUse(f"Artifact {artifact_id} is referenced by defect(s) {', '.join(defects)}.")
            c.execute("DELETE FROM evidence_index WHERE artifact_id=?", (artifact_id,))

    def link_defect_artifacts(self, defect_id: str, artifact_ids: list[str]) -> int:
        """Record that a defect references these artifacts (idempotent). Returns the number of new links."""
        with self._tx() as c:
            return self._link_artifacts(c, defect_id, artifact_ids)

    def _link_artifacts(self, c: sqlite3.Connection, defect_id: str, artifact_ids: list[str]) -> int:
        added = 0
        for aid in dict.fromkeys(artifact_ids):
            row = c.execute(
                "SELECT run_id, test_case_id, step_id FROM evidence_index WHERE artifact_id=?", (aid,)
            ).fetchone()
            if row is None:
                continue
            cur = c.execute(
                "INSERT OR IGNORE INTO defect_artifacts(defect_id, artifact_id, run_id, test_case_id, step_id, "
                "linked_at) VALUES(?,?,?,?,?,?)",
                (defect_id, aid, row["run_id"], row["test_case_id"], row["step_id"], utcnow()),
            )
            added += cur.rowcount
        return added

    def list_defect_artifacts(self, defect_id: str) -> list[Artifact]:
        return self._many(
            Artifact,
            "SELECT e.data FROM defect_artifacts d JOIN evidence_index e ON e.artifact_id = d.artifact_id "
            "WHERE d.defect_id=? ORDER BY d.rowid",
            (defect_id,),
        )

    @staticmethod
    def _defects_for(c: sqlite3.Connection, artifact_id: str) -> list[str]:
        return [
            r["defect_id"]
            for r in c.execute("SELECT defect_id FROM defect_artifacts WHERE artifact_id=?", (artifact_id,))
        ]

    def defects_for_artifact(self, artifact_id: str) -> list[str]:
        return [
            r["defect_id"]
            for r in self._rows("SELECT defect_id FROM defect_artifacts WHERE artifact_id=?", (artifact_id,))
        ]

    def referenced_artifact_ids(self) -> set[str]:
        return {r["artifact_id"] for r in self._rows("SELECT DISTINCT artifact_id FROM defect_artifacts")}

    def artifact_usage(self) -> dict[str, Any]:
        rows = self._rows(
            "SELECT kind, run_id, COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS b FROM evidence_index "
            "WHERE owner_type=? GROUP BY kind, run_id",
            (_ARTIFACT_OWNER,),
        )
        by_kind: dict[str, dict[str, int]] = {}
        by_run: dict[str, dict[str, int]] = {}
        for r in rows:
            for bucket, key in ((by_kind, r["kind"]), (by_run, r["run_id"])):
                entry = bucket.setdefault(key, {"count": 0, "bytes": 0})
                entry["count"] += r["n"]
                entry["bytes"] += r["b"]
        return {
            "count": sum(r["n"] for r in rows),
            "total_bytes": sum(r["b"] for r in rows),
            "by_kind": by_kind,
            "by_run": by_run,
        }

    def save_capture_issue(self, issue: CaptureIssue) -> CaptureIssue:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO capture_issues(id, run_id, test_case_id, created_at, data) VALUES(?,?,?,?,?)",
                (issue.id, issue.run_id, issue.test_case_id, issue.created_at, _dump(issue)),
            )
        return issue

    def list_capture_issues(self, run_id: str, test_case_id: str | None = None) -> list[CaptureIssue]:
        if test_case_id is not None:
            return self._many(
                CaptureIssue,
                "SELECT data FROM capture_issues WHERE run_id=? AND (test_case_id=? OR test_case_id IS NULL) "
                "ORDER BY rowid",
                (run_id, test_case_id),
            )
        return self._many(CaptureIssue, "SELECT data FROM capture_issues WHERE run_id=? ORDER BY rowid", (run_id,))

    # --- investigations -------------------------------------------------------------
    def save_investigation(
        self, inv: Investigation, *, event: InvestigationEvent | None = None, expected_version: int | None = None
    ) -> Investigation:
        """Insert or update with compare-and-set on ``version``; the event is stored in the same transaction, so a
        state change and its history can never diverge. ``expected_version=None`` is only for a new record."""
        with self._tx() as c:
            current = c.execute("SELECT version FROM investigations WHERE id=?", (inv.id,)).fetchone()
            if current is None:
                if expected_version is not None:
                    raise NotFound(f"Investigation not found: {inv.id}")
                saved = inv.model_copy(update={"version": 1})
                c.execute(
                    "INSERT INTO investigations(id, defect_id, run_id, test_case_id, state, version, created_at, data) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        saved.id,
                        saved.defect_id,
                        saved.run_id,
                        saved.test_case_id,
                        saved.state.value,
                        1,
                        saved.created_at,
                        _dump(saved),
                    ),
                )
            else:
                if expected_version is None or current["version"] != expected_version:
                    raise StaleInvestigation(f"Investigation {inv.id} was changed by another writer.")
                saved = inv.model_copy(update={"version": expected_version + 1, "updated_at": utcnow()})
                c.execute(
                    "UPDATE investigations SET state=?, version=?, data=? WHERE id=?",
                    (saved.state.value, saved.version, _dump(saved), saved.id),
                )
            if event is not None:
                self._insert_event(c, event.model_copy(update={"investigation_id": saved.id}))
        return saved

    @staticmethod
    def _insert_event(c: sqlite3.Connection, event: InvestigationEvent) -> InvestigationEvent:
        seq = c.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM investigation_events WHERE investigation_id=?",
            (event.investigation_id,),
        ).fetchone()["n"]
        stored = event.model_copy(update={"seq": seq})
        c.execute(
            "INSERT INTO investigation_events(id, investigation_id, seq, at, data) VALUES(?,?,?,?,?)",
            (stored.id, stored.investigation_id, seq, stored.at, _dump(stored)),
        )
        return stored

    def append_investigation_event(self, event: InvestigationEvent) -> InvestigationEvent:
        with self._tx() as c:
            if c.execute("SELECT 1 FROM investigations WHERE id=?", (event.investigation_id,)).fetchone() is None:
                raise NotFound(f"Investigation not found: {event.investigation_id}")
            return self._insert_event(c, event)

    def get_investigation(self, investigation_id: str) -> Investigation:
        return self._one(Investigation, "SELECT data FROM investigations WHERE id=?", (investigation_id,))

    def list_investigations(self, defect_id: str | None = None, state: str | None = None) -> list[Investigation]:
        where, params = [], []
        if defect_id:
            where.append("defect_id=?")
            params.append(defect_id)
        if state:
            where.append("state=?")
            params.append(state)
        sql = "SELECT data FROM investigations" + (" WHERE " + " AND ".join(where) if where else "")
        return self._many(Investigation, sql + " ORDER BY created_at, rowid", tuple(params))

    def list_investigation_events(self, investigation_id: str) -> list[InvestigationEvent]:
        return self._many(
            InvestigationEvent,
            "SELECT data FROM investigation_events WHERE investigation_id=? ORDER BY seq",
            (investigation_id,),
        )

    def save_investigation_record(self, record: InvestigationRecord) -> tuple[InvestigationRecord, bool]:
        """Append a stage record. With an ``input_hash`` the call is idempotent: an existing record for the same
        (investigation, kind, hash) is returned with ``created=False``."""
        with self._tx() as c:
            if c.execute("SELECT 1 FROM investigations WHERE id=?", (record.investigation_id,)).fetchone() is None:
                raise NotFound(f"Investigation not found: {record.investigation_id}")
            if record.input_hash is not None:
                row = c.execute(
                    "SELECT data FROM investigation_records WHERE investigation_id=? AND kind=? AND input_hash=?",
                    (record.investigation_id, record.kind.value, record.input_hash),
                ).fetchone()
                if row is not None:
                    return InvestigationRecord.model_validate_json(row["data"]), False
            c.execute(
                "INSERT INTO investigation_records(id, investigation_id, kind, input_hash, created_at, data) "
                "VALUES(?,?,?,?,?,?)",
                (
                    record.id,
                    record.investigation_id,
                    record.kind.value,
                    record.input_hash,
                    record.created_at,
                    _dump(record),
                ),
            )
        return record, True

    def get_investigation_record(self, record_id: str) -> InvestigationRecord:
        return self._one(InvestigationRecord, "SELECT data FROM investigation_records WHERE id=?", (record_id,))

    def list_investigation_records(
        self, investigation_id: str, kind: RecordKind | None = None
    ) -> list[InvestigationRecord]:
        if kind is not None:
            return self._many(
                InvestigationRecord,
                "SELECT data FROM investigation_records WHERE investigation_id=? AND kind=? ORDER BY rowid",
                (investigation_id, kind.value),
            )
        return self._many(
            InvestigationRecord,
            "SELECT data FROM investigation_records WHERE investigation_id=? ORDER BY rowid",
            (investigation_id,),
        )

    # --- business processes ------------------------------------------------------------
    def save_actor(self, actor: BusinessActor) -> BusinessActor:
        """Insert, or replace the actor with the same name in the same application (its id is kept)."""
        BusinessActor.model_validate(actor.model_dump())
        with self._tx() as c:
            row = c.execute(
                "SELECT id FROM business_actors WHERE app_id=? AND name=?", (actor.app_id, actor.name)
            ).fetchone()
            if row is not None:
                actor = actor.model_copy(update={"id": row["id"]})
            c.execute(
                "INSERT OR REPLACE INTO business_actors(id, app_id, name, data) VALUES(?,?,?,?)",
                (actor.id, actor.app_id, actor.name, _dump(actor)),
            )
            self._index_evidence(c, "actor", actor.id, actor.evidence)
        return actor

    def get_actor(self, actor_id: str) -> BusinessActor:
        return self._one(BusinessActor, "SELECT data FROM business_actors WHERE id=?", (actor_id,))

    def list_actors(self, app_id: str) -> list[BusinessActor]:
        return self._many(BusinessActor, "SELECT data FROM business_actors WHERE app_id=? ORDER BY name", (app_id,))

    def save_process(self, process: BusinessProcess) -> BusinessProcess:
        """Store one version. A version that already exists is never overwritten (history is append-only)."""
        BusinessProcess.model_validate(process.model_dump())
        with self._tx() as c:
            if c.execute(
                "SELECT 1 FROM business_processes WHERE id=? AND version=?", (process.id, process.version)
            ).fetchone():
                raise ValueError(f"Process {process.id} version {process.version} already exists.")
            c.execute(
                "INSERT INTO business_processes(id, version, app_id, name, status, content_hash, created_at, data) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    process.id,
                    process.version,
                    process.app_id,
                    process.name,
                    process.status.value,
                    process.content_hash,
                    process.created_at,
                    _dump(process),
                ),
            )
            self._index_evidence(c, "process", f"{process.id}@{process.version}", process.evidence)
        return process

    def get_process(self, process_id: str, version: int | None = None) -> BusinessProcess:
        if version is None:
            return self._one(
                BusinessProcess,
                "SELECT data FROM business_processes WHERE id=? ORDER BY version DESC LIMIT 1",
                (process_id,),
            )
        return self._one(
            BusinessProcess, "SELECT data FROM business_processes WHERE id=? AND version=?", (process_id, version)
        )

    def find_process_by_name(self, app_id: str, name: str) -> BusinessProcess | None:
        rows = self._rows(
            "SELECT data FROM business_processes WHERE app_id=? AND name=? ORDER BY version DESC LIMIT 1",
            (app_id, name),
        )
        return BusinessProcess.model_validate_json(rows[0]["data"]) if rows else None

    def list_processes(self, app_id: str, status: str | None = None) -> list[BusinessProcess]:
        latest = (
            "SELECT p.data FROM business_processes p JOIN (SELECT id, MAX(version) AS v FROM business_processes "
            "WHERE app_id=? GROUP BY id) l ON p.id = l.id AND p.version = l.v"
        )
        if status:
            return self._many(BusinessProcess, latest + " WHERE p.status=? ORDER BY p.name", (app_id, status))
        return self._many(BusinessProcess, latest + " ORDER BY p.name", (app_id,))

    def list_process_versions(self, process_id: str) -> list[BusinessProcess]:
        return self._many(
            BusinessProcess, "SELECT data FROM business_processes WHERE id=? ORDER BY version", (process_id,)
        )

    def update_process_status(self, process: BusinessProcess) -> BusinessProcess:
        """Record an execution verdict on an existing version (statuses and evidence). The definition and its
        content hash stay as stored; a changed definition is a new version (``save_process``)."""
        BusinessProcess.model_validate(process.model_dump())
        with self._tx() as c:
            row = c.execute(
                "SELECT content_hash FROM business_processes WHERE id=? AND version=?", (process.id, process.version)
            ).fetchone()
            if row is None:
                raise KeyError(f"process {process.id} v{process.version}")
            stored = process.model_copy(update={"content_hash": row["content_hash"]})
            c.execute(
                "UPDATE business_processes SET status=?, data=? WHERE id=? AND version=?",
                (stored.status.value, _dump(stored), process.id, process.version),
            )
            self._index_evidence(c, "process", f"{process.id}@{process.version}", stored.evidence)
        return stored

    # --- business outcomes --------------------------------------------------------
    def save_business_outcome(self, outcome: BusinessOutcome) -> BusinessOutcome:
        """One outcome per run and test case: a re-evaluation replaces the earlier one (keeping its id)."""
        with self._tx() as c:
            row = c.execute(
                "SELECT id FROM business_outcomes WHERE run_id=? AND test_case_id=?",
                (outcome.run_id, outcome.test_case_id),
            ).fetchone()
            if row is not None:
                outcome = outcome.model_copy(update={"id": row["id"]})
            c.execute(
                "INSERT OR REPLACE INTO business_outcomes(id, run_id, test_case_id, verdict, data) VALUES(?,?,?,?,?)",
                (outcome.id, outcome.run_id, outcome.test_case_id, outcome.verdict.value, _dump(outcome)),
            )
        return outcome

    def get_business_outcome(self, outcome_id: str) -> BusinessOutcome:
        return self._one(BusinessOutcome, "SELECT data FROM business_outcomes WHERE id=?", (outcome_id,))

    def list_business_outcomes(self, run_id: str) -> list[BusinessOutcome]:
        return self._many(
            BusinessOutcome, "SELECT data FROM business_outcomes WHERE run_id=? ORDER BY rowid", (run_id,)
        )

    # --- scenario plannings -------------------------------------------------------
    def save_scenario_planning(self, planning: ScenarioPlanning) -> ScenarioPlanning:
        with self._tx() as c:
            c.execute(
                "INSERT INTO scenario_plannings(id, process_id, created_at, data) VALUES(?,?,?,?)",
                (planning.id, planning.process_id, planning.created_at, _dump(planning)),
            )
        return planning

    def list_scenario_plannings(self, process_id: str) -> list[ScenarioPlanning]:
        """Every planning of the process, oldest first."""
        return self._many(
            ScenarioPlanning,
            "SELECT data FROM scenario_plannings WHERE process_id=? ORDER BY created_at, rowid",
            (process_id,),
        )

    # --- declared failure signals --------------------------------------------------
    def save_failure_signal(self, signal: FailureSignal) -> FailureSignal:
        """Declaring the same signal again returns the stored one unchanged."""
        with self._tx() as c:
            row = c.execute(
                "SELECT data FROM failure_signals WHERE app_id=? AND classification=? AND match=? AND value=?",
                (signal.app_id, signal.classification, signal.match, signal.value),
            ).fetchone()
            if row is not None:
                return FailureSignal.model_validate_json(row["data"])
            c.execute(
                "INSERT INTO failure_signals(id, app_id, classification, match, value, data) VALUES(?,?,?,?,?,?)",
                (signal.id, signal.app_id, signal.classification, signal.match, signal.value, _dump(signal)),
            )
        return signal

    def list_failure_signals(self, app_id: str) -> list[FailureSignal]:
        return self._many(FailureSignal, "SELECT data FROM failure_signals WHERE app_id=? ORDER BY rowid", (app_id,))

    def delete_failure_signal(self, app_id: str, signal_id: str) -> bool:
        with self._tx() as c:
            return c.execute("DELETE FROM failure_signals WHERE app_id=? AND id=?", (app_id, signal_id)).rowcount > 0

    # --- evidence / audit ---------------------------------------------------------
    def list_evidence(self, owner_type: str, owner_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._rows(
                "SELECT kind, ref, sha256, summary, captured_at FROM evidence_index WHERE owner_type=? AND owner_id=?",
                (owner_type, owner_id),
            )
        ]

    def write_audit(
        self,
        *,
        tool: str,
        tier: str,
        arguments: dict[str, Any],
        outcome: str,
        execution_state: str | None,
        duration_ms: int,
        error: str | None,
    ) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO audit_log(ts, tool, tier, arguments, outcome, execution_state, duration_ms, error) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    utcnow(),
                    tool,
                    tier,
                    json.dumps(mask_value(arguments), default=str)[:20000],
                    outcome,
                    execution_state,
                    duration_ms,
                    error,
                ),
            )

    def list_audit(self, limit: int = 100, tool: str | None = None) -> list[dict[str, Any]]:
        if tool:
            rows = self._rows("SELECT * FROM audit_log WHERE tool=? ORDER BY id DESC LIMIT ?", (tool, limit))
        else:
            rows = self._rows("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def stats(self) -> dict[str, int]:
        tables = [
            "applications",
            "screens",
            "components",
            "navigation_edges",
            "workflows",
            "pom_references",
            "business_rules",
            "test_cases",
            "test_plans",
            "test_runs",
            "defects",
            "approvals",
            "change_sets",
            "code_dependencies",
            "test_history",
            "evidence_index",
            "defect_artifacts",
            "capture_issues",
            "investigations",
            "investigation_events",
            "investigation_records",
            "business_actors",
            "business_processes",
            "business_outcomes",
            "scenario_plannings",
            "failure_signals",
            "audit_log",
        ]
        return {t: self._rows(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] for t in tables}
