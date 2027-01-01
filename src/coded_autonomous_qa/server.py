"""MCP server: tools, resources and prompts for the five engines.

Every tool is wrapped so that it (1) is audited with masked arguments,
(2) returns an explicit ``execution_state``, and (3) turns policy refusals and
missing records into structured results instead of stack traces.
"""

from __future__ import annotations

import functools
import inspect
import json
import time
from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from coded_autonomous_qa import __version__
from coded_autonomous_qa.adapters.browser import engine_names, get_engine
from coded_autonomous_qa.adapters.database import resolve_database, run_readonly_postgres
from coded_autonomous_qa.adapters.framework import ReadOnlyQueryError, locate_skill, run_readonly_query
from coded_autonomous_qa.adapters.host_tools import ProfileError, load_profile
from coded_autonomous_qa.business.models import AcceptanceVerdict, KnowledgeOrigin, ProcessProposal, ScenarioKind
from coded_autonomous_qa.business.outcomes import OutcomeValidator
from coded_autonomous_qa.business.process import BusinessProcessEngine
from coded_autonomous_qa.business.report import BusinessReporter
from coded_autonomous_qa.business.scenarios import ScenarioPlanner
from coded_autonomous_qa.config import PermissionMode, Settings, get_settings
from coded_autonomous_qa.engines.bug_hunter import BugHunterEngine
from coded_autonomous_qa.engines.business_rules import BusinessRuleEngine
from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.engines.evidence import EvidenceEngine, HostEvidenceItem
from coded_autonomous_qa.engines.execution import ExecutionEngine
from coded_autonomous_qa.engines.explorer import ExplorerEngine
from coded_autonomous_qa.engines.feature_graph import FeatureGraphEngine
from coded_autonomous_qa.engines.healing import LocatorHealingEngine
from coded_autonomous_qa.engines.nl_testing import NaturalLanguageTestingEngine
from coded_autonomous_qa.engines.regression import RegressionEngine
from coded_autonomous_qa.engines.release_gate import ReleaseGateEngine
from coded_autonomous_qa.engines.submission import SubmissionEngine
from coded_autonomous_qa.engines.visual_a11y import VisualA11yEngine
from coded_autonomous_qa.engines.workspace_memory import WorkspaceMemoryEngine
from coded_autonomous_qa.investigation.fix_brief import FixBriefBuilder
from coded_autonomous_qa.investigation.models import RecordKind, ReproductionPlan
from coded_autonomous_qa.investigation.orchestrator import InvestigationEngine
from coded_autonomous_qa.investigation.signals import FailureSignalRegistry
from coded_autonomous_qa.knowledge import KnowledgeRepository, NotFound, SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import (
    ApprovalStatus,
    EvidenceKind,
    ExecutionState,
    RuleStatus,
    RuleType,
    ScreenObservation,
    StepStatus,
    TestStep,
)
from coded_autonomous_qa.logging_setup import configure_logging, get_logger
from coded_autonomous_qa.safety.guards import SafetyError, resolve_readable_path
from coded_autonomous_qa.safety.masking import mask_value

try:  # official MCP Python SDK v2
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # pragma: no cover - SDK v1
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[attr-defined,no-redef]
from mcp.types import ToolAnnotations

log = get_logger("server")

INSTRUCTIONS = """Coded Autonomous QA plans, validates and remembers; it does not drive the UI itself.
Tools that need the application return `action_requests`: call the named host tool (e.g. Coded's `browser`,
`view_image`, PyMidsense vision tools, `skill`, `bash`) and report what happened with the tool named in
`report_with`. Every result has `execution_state`; only host reports move work past `awaiting_host_execution`.
Destructive plans need a local human approval (`coded-qa approve <id>`); it cannot be granted through MCP."""


def _annotations(**hints: bool) -> ToolAnnotations:
    """The protocol's camelCase names, which SDK v1 and v2 both accept."""
    return ToolAnnotations.model_validate(hints)


READ_ONLY = _annotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
RECORDING = _annotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
EXECUTION = _annotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
LOCAL_DELETE = _annotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

AppId = Annotated[str, Field(description="Application id or registered name.")]
ProposalOrigin = Annotated[
    Literal["host_inferred", "human_declared"],
    Field(
        description="host_inferred: your own reasoning (confidence capped at 0.6). human_declared: a requirement "
        "a person stated (capped at 0.8). Either way it is stored 'inferred' until execution decides it."
    ),
]


def engine_status(svc: Services) -> dict[str, Any]:
    """Selected engine and the readiness of every registered engine (never substitutes one for another)."""
    selected: dict[str, Any] = {"configured": svc.settings.automation_engine or "(from host profile)"}
    try:
        spec = svc.ctx.engine()
        selected.update(name=spec.name, mode=spec.mode, ready=True)
    except SafetyError as exc:
        selected.update(ready=False, error=str(exc), error_code=exc.code)
    engines = {}
    for name in engine_names():
        spec = get_engine(name)
        engines[name] = {
            "mode": spec.mode,
            "description": spec.description,
            "missing_dependencies": spec.missing_dependencies(),
            "install": spec.install or None,
        }
    return {"selected": selected, "registered": engines}


class Services:
    def __init__(self, settings: Settings, repo: KnowledgeRepository) -> None:
        self.settings = settings
        self.repo = repo
        self.profile_error: str | None = None
        profile = None
        try:
            profile = load_profile(settings.host_profile, settings.readable_roots())
        except ProfileError as exc:  # fail closed: never substitute another profile
            self.profile_error = str(exc)
            log.error("host profile invalid; host-mediated work is disabled", extra={"ctx": {"error": str(exc)}})
        self.ctx = EngineContext(settings=settings, repo=repo, profile=profile, profile_error=self.profile_error)
        self.execution = ExecutionEngine(self.ctx)
        self.explorer = ExplorerEngine(self.ctx)
        self.rules = BusinessRuleEngine(self.ctx, self.execution)
        self.bugs = BugHunterEngine(self.ctx, self.execution)
        self.submissions = SubmissionEngine(self.ctx, self.execution)
        self.evidence = EvidenceEngine(self.ctx, self.bugs)
        self.investigator = InvestigationEngine(self.ctx, self.execution)
        self.signals = FailureSignalRegistry(self.ctx)
        self.nl = NaturalLanguageTestingEngine(self.ctx, self.execution)
        self.regression = RegressionEngine(self.ctx, self.execution)
        self.processes = BusinessProcessEngine(self.ctx)
        self.scenarios = ScenarioPlanner(self.ctx, self.execution, self.bugs)
        self.outcomes = OutcomeValidator(self.ctx, self.execution)
        self.reports = BusinessReporter(self.ctx, self.processes)
        self.healing = LocatorHealingEngine(self.ctx)
        self.visual_a11y = VisualA11yEngine(self.ctx)
        self.release_gate = ReleaseGateEngine(self.ctx, self.regression, self.reports)
        self.fix_brief = FixBriefBuilder(self.ctx)
        self.feature_graph = FeatureGraphEngine(self.ctx)
        self.workspace_memory = WorkspaceMemoryEngine(self.ctx)
        self.execution.finish_hooks.append(self._on_run_finished)

    def sync_knowledge(self, app_id: str) -> None:
        """Bring the feature graph and memory snapshot up to date. Never changes the calling tool's outcome."""
        try:
            self.feature_graph.build(app_id)
            self.workspace_memory.export_memory_snapshot(app_id)
        except Exception:
            log.exception("knowledge sync failed", extra={"ctx": {"app": app_id}})

    def sync_all(self) -> None:
        """After results or a dependency map arrive, which are not tied to one application."""
        for app in self.repo.list_applications():
            self.sync_knowledge(app.id)

    def _on_run_finished(self, run: Any, results: list[Any]) -> dict[str, Any]:
        tested = self.feature_graph.record_run(run, results)
        if run.app_id:
            self.workspace_memory.export_memory_snapshot(run.app_id)
        return {"features_tested": tested} if tested else {}


def _postgres_status(settings: Settings) -> list[dict[str, Any]]:
    out = []
    for name in sorted(settings.app_databases):
        try:
            out.append(resolve_database(name, settings).describe() | {"usable": True})
        except SafetyError as exc:
            out.append({"name": name, "kind": "postgresql", "usable": False, "problem": str(exc)})
    return out


def _mask_output(out: dict[str, Any]) -> dict[str, Any]:
    """Mask results, except action requests: they are instructions the host must execute verbatim
    (synthetic test data and ${secret:...} references), and masking them would change what gets typed."""
    actions = out.get("action_requests")
    masked = mask_value({k: v for k, v in out.items() if k != "action_requests"})
    if actions is not None:
        masked["action_requests"] = actions
    return masked


def _tool_wrapper(
    services: Services, tier: str
) -> Callable[[Callable[..., dict[str, Any]]], Callable[..., dict[str, Any]]]:
    def deco(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
            start = time.monotonic()
            bound = sig.bind_partial(*args, **kwargs)
            arguments = {
                k: (
                    v.model_dump()
                    if hasattr(v, "model_dump")
                    else [x.model_dump() if hasattr(x, "model_dump") else x for x in v]
                    if isinstance(v, list)
                    else v
                )
                for k, v in bound.arguments.items()
            }
            error = None
            try:
                out = fn(*args, **kwargs)
            except SafetyError as exc:
                out = result(ExecutionState.BLOCKED, str(exc), error_code=exc.code)
                error = exc.code
            except NotFound as exc:
                out = result(ExecutionState.FAILED, str(exc).strip("'\""), error_code="not_found")
                error = "not_found"
            except ValidationError as exc:
                out = result(
                    ExecutionState.FAILED,
                    f"Invalid input: {exc.errors(include_url=False)}",
                    error_code="validation_error",
                )
                error = "validation_error"
            except Exception as exc:
                log.exception("tool failed", extra={"ctx": {"tool": fn.__name__}})
                out = result(
                    ExecutionState.FAILED,
                    f"Internal error in {fn.__name__}: {type(exc).__name__}: {exc}",
                    error_code="internal_error",
                )
                error = "internal_error"
            duration = int((time.monotonic() - start) * 1000)
            try:
                services.repo.write_audit(
                    tool=fn.__name__,
                    tier=tier,
                    arguments=arguments,
                    outcome="error" if error else "ok",
                    execution_state=out.get("execution_state"),
                    duration_ms=duration,
                    error=error,
                )
                with services.settings.audit_log_path.open("a", encoding="utf-8") as fh:
                    fh.write(
                        json.dumps(
                            {
                                "ts": time.time(),
                                "tool": fn.__name__,
                                "tier": tier,
                                "state": out.get("execution_state"),
                                "error": error,
                                "ms": duration,
                                "args": mask_value(arguments),
                            },
                            default=str,
                        )[:20000]
                        + "\n"
                    )
            except Exception:
                log.exception("audit write failed")
            return _mask_output(out)

        return wrapper

    return deco


def create_server(settings: Settings | None = None, repo: KnowledgeRepository | None = None) -> tuple[Any, Services]:
    settings = settings or get_settings()
    settings.ensure_dirs()
    configure_logging(settings.log_level)
    repo = repo or SQLiteKnowledgeRepository(settings.db_path)
    svc = Services(settings, repo)
    mcp = _MCPServer(name="coded-autonomous-qa", instructions=INSTRUCTIONS)

    def tool(tier: str, annotations: ToolAnnotations) -> Callable[[Callable[..., dict[str, Any]]], Any]:
        def deco(fn: Callable[..., dict[str, Any]]) -> Any:
            wrapped = _tool_wrapper(svc, tier)(fn)
            mcp.tool(annotations=annotations)(wrapped)
            return wrapped

        return deco

    # ======================================================================
    # Engine 16 — Zero-Touch Application Learning
    # ======================================================================
    @tool("discovery", RECORDING)
    def register_application(
        name: Annotated[str, Field(min_length=1, max_length=120)],
        base_url: Annotated[str, Field(description="Test-environment URL (allow-listed host).")],
        environment: Annotated[str | None, Field(description="dev/test/qa/sit/uat/staging/local")] = None,
        description: str = "",
    ) -> dict[str, Any]:
        """Register (or update) an application under test. Refuses production-looking or non-allow-listed hosts."""
        return svc.explorer.register_application(name, base_url, environment, description)

    @tool("discovery", READ_ONLY)
    def list_applications() -> dict[str, Any]:
        """List registered applications."""
        apps = svc.repo.list_applications()
        return result(
            ExecutionState.ANALYZED, f"{len(apps)} application(s).", applications=[a.model_dump() for a in apps]
        )

    @tool("discovery", RECORDING)
    def explore_application(
        app_id: AppId,
        start_url: str | None = None,
        max_screens: Annotated[int | None, Field(ge=1, le=500)] = None,
        include_form_submissions: bool = False,
    ) -> dict[str, Any]:
        """Start zero-touch exploration. Returns observation action requests for the host's browser/vision tools;
        report each screen with record_screen_observation. Destructive controls are never followed."""
        out = svc.explorer.explore_application(app_id, start_url, max_screens, include_form_submissions)
        svc.sync_knowledge(app_id)
        return out

    @tool("discovery", RECORDING)
    def record_screen_observation(
        app_id: AppId,
        observation: ScreenObservation,
        run_id: str | None = None,
        pending_id: str | None = None,
        from_screen_id: str | None = None,
        via_action: str | None = None,
    ) -> dict[str, Any]:
        """Store what a host tool observed on one screen (fields, controls, messages, screenshot path). Within an
        exploration run, returns the next action requests. Also report, when visible: each field's and button's form
        or section (`form`), header/nav/footer placement (`region`), `tables`, `dialogs` and `messages`; the feature
        graph is built from them."""
        out = svc.explorer.record_screen_observation(
            app_id, observation, run_id, pending_id, from_screen_id, via_action
        )
        svc.sync_knowledge(app_id)
        return out

    @tool("discovery", RECORDING)
    def record_navigation(
        app_id: AppId,
        from_screen_id: str,
        to_screen_id: str,
        action: str,
        source_tool: str,
        evidence_path: str | None = None,
    ) -> dict[str, Any]:
        """Record an observed transition between two known screens."""
        out = svc.explorer.record_navigation(app_id, from_screen_id, to_screen_id, action, source_tool, evidence_path)
        svc.sync_knowledge(app_id)
        return out

    @tool("discovery", READ_ONLY)
    def get_application_map(app_id: AppId) -> dict[str, Any]:
        """Navigation map (screens, edges, Mermaid diagram) built from observed transitions."""
        return svc.explorer.application_map(app_id)

    @tool("discovery", RECORDING)
    def discover_workflows(app_id: AppId, max_depth: Annotated[int, Field(ge=2, le=20)] = 8) -> dict[str, Any]:
        """Derive end-to-end workflows from the navigation graph (status 'inferred' until executed)."""
        return svc.explorer.discover_workflows(app_id, max_depth)

    @tool("discovery", READ_ONLY)
    def get_application_inventory(app_id: AppId) -> dict[str, Any]:
        """Inventory of screens, fields, controls, workflows, rules and linked POMs."""
        return svc.explorer.inventory(app_id)

    @tool("discovery", RECORDING)
    def index_existing_poms(directories: list[str] | None = None) -> dict[str, Any]:
        """Read existing Page Object classes (ast, read-only) and link them to observed screens."""
        return svc.explorer.index_existing_poms(directories)

    @tool("discovery", READ_ONLY)
    def generate_component_definitions(app_id: AppId, screen_id: str | None = None) -> dict[str, Any]:
        """Structured component definitions (locators, vision descriptions, constraints, existing POM members) and a
        hand-off request to the existing POM generator skill for screens without a POM."""
        return svc.explorer.generate_component_definitions(app_id, screen_id)

    # ======================================================================
    # Engine 17 — AI Business Logic Discovery
    # ======================================================================
    @tool("discovery", RECORDING)
    def discover_business_rules(app_id: AppId, screen_id: str | None = None) -> dict[str, Any]:
        """Derive mandatory/length/format/range/allowed-value/transition rules from observations, each with evidence,
        confidence and status (observed or inferred — never verified without an executed probe)."""
        return svc.rules.discover_business_rules(app_id, screen_id)

    @tool("discovery", RECORDING)
    def propose_business_rule(
        app_id: AppId,
        statement: str,
        rule_type: RuleType,
        rationale: str,
        confidence: Annotated[float, Field(ge=0, le=1)],
        screen_id: str | None = None,
        fields: list[str] | None = None,
    ) -> dict[str, Any]:
        """Store a rule hypothesised by the host AI. Always stored as 'inferred' with confidence capped at 0.6."""
        return svc.rules.propose_business_rule(app_id, statement, rule_type, rationale, confidence, screen_id, fields)

    @tool("discovery", READ_ONLY)
    def analyze_field_dependencies(
        app_id: AppId, screen_id: str, max_probes: Annotated[int, Field(ge=1, le=50)] = 20
    ) -> dict[str, Any]:
        """Plan probes that change one controlling field (no submit) and re-observe, to find dependencies."""
        return svc.rules.analyze_field_dependencies(app_id, screen_id, max_probes)

    @tool("discovery", RECORDING)
    def record_dependency_probe(
        app_id: AppId, screen_id: str, field: str, value: str, observation: ScreenObservation
    ) -> dict[str, Any]:
        """Report the observation after a dependency probe; differences become observed dependency rules."""
        return svc.rules.record_dependency_probe(app_id, screen_id, field, value, observation)

    @tool("discovery", READ_ONLY)
    def analyze_input_combinations(app_id: AppId, screen_id: str) -> dict[str, Any]:
        """Allowed and invalid input combinations for a form, derived from observed constraints and rules."""
        return svc.rules.analyze_input_combinations(app_id, screen_id)

    @tool("execution", EXECUTION)
    def verify_business_rules(
        app_id: AppId, rule_ids: list[str] | None = None, approval_id: str | None = None
    ) -> dict[str, Any]:
        """Build executable probes for rules and start a run (execution mode). Rules become verified/refuted only
        when the host reports the probe steps."""
        return svc.rules.verify_business_rules(app_id, rule_ids, approval_id)

    @tool("discovery", READ_ONLY)
    def list_business_rules(
        app_id: AppId,
        status: Annotated[
            str | None, Field(description="inferred | observed | verified | refuted | deprecated")
        ] = None,
    ) -> dict[str, Any]:
        """List business rules with evidence, confidence and verification status."""
        return svc.rules.list_rules(app_id, status)

    @tool("discovery", READ_ONLY)
    def map_workflow_transitions(app_id: AppId) -> dict[str, Any]:
        """Screen state machine from observed navigation, with the rule status of each transition."""
        return svc.rules.workflow_transitions(app_id)

    # ======================================================================
    # Engine 18 — Autonomous Bug Hunter
    # ======================================================================
    @tool("discovery", RECORDING)
    def generate_exploratory_scenarios(
        app_id: AppId, limit: Annotated[int, Field(ge=1, le=100)] = 20
    ) -> dict[str, Any]:
        """Risk-ranked exploratory charters (double submit, validation exploration, mid-flow back/refresh) as a plan."""
        return svc.bugs.generate_exploratory_scenarios(app_id, limit)

    @tool("discovery", RECORDING)
    def generate_negative_scenarios(
        app_id: AppId,
        screen_id: str,
        include_security: bool = False,
        limit: Annotated[int, Field(ge=1, le=200)] = 30,
        execute: bool = False,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Negative and boundary test cases from observed field constraints. execute=true also starts a run
        (requires execution mode)."""
        return svc.bugs.generate_negative_scenarios(app_id, screen_id, include_security, limit, execute, approval_id)

    @tool("discovery", RECORDING)
    def generate_valid_submission_tests(
        app_id: AppId,
        screen_id: str,
        variants: list[Literal["full", "minimal", "choice", "boundary"]] | None = None,
        max_cases: Annotated[int, Field(ge=1, le=50)] = 8,
        execute: bool = False,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Full valid-form submissions built from everything known about the screen (attributes, discovered
        rules, cross-field and dependency rules), asserting the form is accepted. Variants: full (every field),
        minimal (mandatory only), choice (one per dependency choice, revealed fields filled), boundary (largest
        allowed values). When the run finishes, an accepted form verifies the submit transition; a rejected one
        turns its messages into observed rules (e.g. an unmarked mandatory field, a uniqueness check).
        execute=true also starts a run (execution mode; destructive submits need approval)."""
        return svc.submissions.generate_valid_submission_tests(
            app_id, screen_id, variants, max_cases, execute, approval_id
        )

    @tool("discovery", READ_ONLY)
    def detect_ui_anomalies(
        app_id: AppId,
        screen_id: str | None = None,
        observation: ScreenObservation | None = None,
        record_defects: bool = False,
    ) -> dict[str, Any]:
        """Detect console errors, failed requests, technical error text, label problems and inconsistent validation
        messages in observations. Findings are suspected, not confirmed."""
        return svc.bugs.detect_ui_anomalies(app_id, screen_id, observation, record_defects)

    @tool("discovery", READ_ONLY)
    def analyze_test_failures(run_id: str | None = None, app_id: str | None = None) -> dict[str, Any]:
        """Classify and cluster failures (locator, timeout, environment, assertion, application error…) and flag flaky
        tests from history."""
        return svc.bugs.analyze_test_failures(run_id, app_id)

    @tool("discovery", RECORDING)
    def create_defect_report(run_id: str, step_id: str | None = None) -> dict[str, Any]:
        """Reproducible defect report (steps, expected, actual, screenshots, logs) from a failed executed step.
        Status becomes 'reproduced' only when a second run fails with the same signature."""
        return svc.bugs.create_defect_report(run_id, step_id)

    @tool("discovery", READ_ONLY)
    def list_defects(app_id: str | None = None) -> dict[str, Any]:
        """List defects with status (suspected/reproduced/…) and report paths."""
        ds = svc.repo.list_defects(app_id)
        return result(ExecutionState.ANALYZED, f"{len(ds)} defect(s).", defects=[d.model_dump() for d in ds])

    # ======================================================================
    # Defect evidence — artifacts, manifests, export, host ingestion, completeness
    # ======================================================================
    @tool("discovery", READ_ONLY)
    def get_defect_evidence(
        defect_id: str,
        kinds: list[EvidenceKind] | None = None,
        run_id: str | None = None,
        include_text: bool = False,
        max_chars: Annotated[int, Field(ge=100, le=100000)] = 20000,
    ) -> dict[str, Any]:
        """Evidence of a defect across all its executions: artifact metadata (kind, SHA-256, size, path, captured
        by, re-verified status) grouped by run. `include_text` adds masked text of logs/DOM/metadata."""
        return svc.evidence.defect_evidence(defect_id, kinds, run_id, include_text, max_chars)

    @tool("discovery", READ_ONLY)
    def get_artifact_manifest(run_id: str, test_case_id: str | None = None, verify: bool = True) -> dict[str, Any]:
        """Manifest of the stored artifacts of a run (or one test case): hashes, sizes, MIME types, provenance,
        capture issues and, unless `verify` is false, a fresh integrity check of every file."""
        return svc.evidence.manifest(run_id, test_case_id, verify)

    @tool("discovery", RECORDING)
    def export_defect_evidence_zip(defect_id: str, kinds: list[EvidenceKind] | None = None) -> dict[str, Any]:
        """Write a ZIP (artifacts of every execution, manifest, defect report, completeness) to the data
        directory's exports folder. Files are re-verified first; nothing is uploaded anywhere."""
        return svc.evidence.export_zip(defect_id, kinds)

    @tool("execution", RECORDING)
    def ingest_evidence(
        run_id: str,
        test_case_id: str,
        items: Annotated[list[HostEvidenceItem], Field(min_length=1, max_length=25)],
        defect_id: str | None = None,
    ) -> dict[str, Any]:
        """Report evidence the host produced (video, trace, screenshot, logs, HAR...) for a test case of a run.
        Files must be under an allowed root; each is copied, hashed, type- and size-checked (text/HAR/traces are
        redacted) and stored with provenance 'host'. Give `defect_id` to attach them to an existing defect."""
        return svc.evidence.ingest(run_id, test_case_id, items, defect_id)

    @tool("discovery", READ_ONLY)
    def check_evidence_completeness(
        run_id: str | None = None, test_case_id: str | None = None, defect_id: str | None = None
    ) -> dict[str, Any]:
        """Which evidence kinds were captured for a defect, run or test case, and why each other kind is absent
        (unsupported by the engine, disabled by configuration, not supplied by the host, or genuinely missing)."""
        return svc.evidence.completeness(run_id, test_case_id, defect_id)

    @tool("discovery", READ_ONLY)
    def get_evidence_storage_report() -> dict[str, Any]:
        """Evidence storage usage (indexed and on-disk bytes, quota, per kind and run) and the retention settings."""
        return svc.evidence.storage_report()

    @tool("discovery", LOCAL_DELETE)
    def cleanup_evidence(dry_run: bool = True) -> dict[str, Any]:
        """Apply the retention policy (heavy artifacts of passing tests, expired failed-test evidence). Dry run by
        default. Never removes evidence referenced by a defect; reports bytes freed and what was protected."""
        return svc.evidence.cleanup(dry_run)

    # ======================================================================
    # Engine 19 — Natural Language Testing
    # ======================================================================
    @tool("discovery", READ_ONLY)
    def understand_test_instruction(
        instruction: Annotated[str, Field(max_length=8000)], app_id: str | None = None
    ) -> dict[str, Any]:
        """Parse a natural-language test into steps, matched fields/POM members, ambiguities and destructive terms."""
        return svc.nl.understand(instruction, app_id)

    @tool("discovery", RECORDING)
    def generate_test_plan(
        app_id: AppId,
        instruction: Annotated[str, Field(max_length=8000)],
        steps: Annotated[
            list[TestStep] | None,
            Field(description="Optional structured steps (e.g. from the host LLM); parsed if omitted."),
        ] = None,
        include_negative: bool = True,
        include_security: bool = False,
    ) -> dict[str, Any]:
        """Generate a plan with positive and negative/boundary cases, mapped to host tools and existing POM members.
        Returns state 'planned' — nothing is executed."""
        return svc.nl.generate_test_plan(app_id, instruction, steps, include_negative, include_security)

    @tool("execution", EXECUTION)
    def execute_test_plan(
        plan_id: str,
        test_case_ids: list[str] | None = None,
        approval_id: str | None = None,
        change_id: str | None = None,
    ) -> dict[str, Any]:
        """Start a run for a plan (execution mode only). Returns host action requests; destructive plans return
        'requires_approval' until a person approves locally."""
        return svc.execution.start_run(plan_id, test_case_ids, approval_id, change_id)

    @tool("execution", RECORDING)
    def record_step_result(
        run_id: str,
        step_id: str,
        status: StepStatus,
        source_tool: str,
        actual: str | None = None,
        error: str | None = None,
        screenshot_path: str | None = None,
        log_excerpt: Annotated[str | None, Field(max_length=8000)] = None,
    ) -> dict[str, Any]:
        """Report the real outcome of one executed step. The run becomes 'executed' when every step is reported."""
        return svc.execution.record_step_result(
            run_id, step_id, status, source_tool, actual, error, screenshot_path, log_excerpt
        )

    @tool("discovery", READ_ONLY)
    def get_run_status(run_id: str) -> dict[str, Any]:
        """Current state of a run and per-step statuses."""
        run = svc.repo.get_run(run_id)
        steps = [r.model_dump(exclude={"evidence"}) for r in svc.repo.list_step_results(run_id)]
        return result(
            ExecutionState(run.state.value), f"Run {run_id} is {run.state.value}.", run=run.model_dump(), steps=steps
        )

    @tool("discovery", RECORDING)
    def generate_execution_report(run_id: str) -> dict[str, Any]:
        """Markdown + JSON execution report (pending steps are shown as pending, never as passed)."""
        return svc.nl.generate_execution_report(run_id)

    @tool("execution", EXECUTION)
    def run_existing_tests(test_ids: list[str], change_id: str | None = None) -> dict[str, Any]:
        """Prepare a run of existing automated tests through the host's execution tool (the project's own runner)."""
        return svc.execution.run_existing_tests(test_ids, change_id)

    @tool("execution", RECORDING)
    def ingest_test_results(run_id: str, junit_path: str | None = None) -> dict[str, Any]:
        """Ingest JUnit XML written by the project's runner; updates test history for regression learning."""
        out = svc.execution.ingest_test_results(run_id, junit_path)
        svc.sync_all()
        return out

    # ======================================================================
    # Engine 20 — Autonomous Regression Brain
    # ======================================================================
    @tool("discovery", RECORDING)
    def analyze_git_changes(
        repo_path: str,
        base: str = "HEAD~1",
        head: Annotated[str | None, Field(description="Omit/null for the working tree.")] = "HEAD",
    ) -> dict[str, Any]:
        """Read-only git diff analysis (files, churn, renames, commits)."""
        return svc.regression.analyze_git_changes(repo_path, base, head)

    @tool("discovery", RECORDING)
    def map_test_dependencies(repo_path: str) -> dict[str, Any]:
        """Static import graph of the repo: test→module, test→POM and POM→screen dependencies."""
        out = svc.regression.map_test_dependencies(repo_path)
        svc.sync_all()
        return out

    @tool("discovery", READ_ONLY)
    def identify_impacted_components(change_id: str) -> dict[str, Any]:
        """Modules, POMs, screens, test files and stored UI test cases affected by a change set."""
        return svc.regression.identify_impacted_components(change_id)

    @tool("discovery", READ_ONLY)
    def calculate_regression_risk(change_id: str) -> dict[str, Any]:
        """Per-file and overall regression risk with explained factors."""
        return svc.regression.calculate_regression_risk(change_id)

    @tool("discovery", READ_ONLY)
    def recommend_regression_tests(
        change_id: str,
        max_tests: Annotated[int | None, Field(ge=1)] = None,
        time_budget_s: Annotated[float | None, Field(gt=0)] = None,
    ) -> dict[str, Any]:
        """Select and prioritise tests using impact, history and failure associations learned from past runs."""
        return svc.regression.recommend_regression_tests(change_id, max_tests, time_budget_s)

    @tool("discovery", RECORDING)
    def generate_regression_report(change_id: str) -> dict[str, Any]:
        """Markdown regression report: risk, recommendations and executions linked to the change."""
        return svc.regression.generate_regression_report(change_id)

    # ======================================================================
    # Administration
    # ======================================================================
    # ======================================================================
    # Autonomous Bug Investigator (docs/autonomous-bug-investigator/design.md)
    # ======================================================================
    def _investigation_view(inv: Any) -> dict[str, Any]:
        return {
            "investigation_id": inv.id,
            "defect_id": inv.defect_id,
            "run_id": inv.run_id,
            "test_case_id": inv.test_case_id,
            "investigation_state": inv.state.value,
            "environment": inv.environment,
            "error_code": inv.error_code,
            "status_message": inv.message,
            "summary": inv.summary,
        }

    @tool("discovery", RECORDING)
    def start_bug_investigation(
        defect_id: str, run_id: str | None = None, test_case_id: str | None = None
    ) -> dict[str, Any]:
        """Start (or resume the open) investigation of a defect and analyse its stored evidence: verified
        inventory, chronological timeline and findings classified as observed_fact / inference / unknown, plus
        missing evidence and its impact. Read-only: nothing is executed. Defaults to the defect's latest
        occurrence. Evidence content is never treated as a root cause. For a defect raised from a rejected
        business outcome, `business_context` gives the process, scenario, actor and rejected checks."""
        inv, created = svc.investigator.start(defect_id, run_id, test_case_id)
        out = svc.investigator.analyse(inv.id)
        inv, rec = out["investigation"], out["record"]
        payload = rec.payload if rec else {}
        return result(
            ExecutionState.ANALYZED if inv.state.value != "inconclusive" else ExecutionState.FAILED,
            f"Investigation {inv.id} {'started' if created else 'resumed'}: {inv.state.value}. "
            + (inv.message or "Evidence analysed; no root cause is established at this stage."),
            **_investigation_view(inv),
            created=created,
            analysis_record_id=rec.id if rec else None,
            analysis_summary=payload.get("summary"),
            missing_evidence=payload.get("missing_evidence", []),
            business_context=payload.get("business"),
        )

    @tool("discovery", READ_ONLY)
    def get_investigation(investigation_id: str, include_findings: bool = True) -> dict[str, Any]:
        """An investigation's state, resume point, event history and (optionally) its latest analysis: findings
        with their evidence references, missing evidence, occurrence comparison."""
        inv = svc.investigator.get(investigation_id)
        rec = svc.investigator.last_record(inv.id, RecordKind.ANALYSIS)
        analysis = None
        if rec is not None:
            analysis = {k: v for k, v in rec.payload.items() if k not in ("timeline", "untimed")}
            if not include_findings:
                analysis.pop("findings", None)
        return result(
            ExecutionState.ANALYZED,
            f"Investigation {inv.id} is {inv.state.value}.",
            **_investigation_view(inv),
            resume_point=svc.investigator.resume_point(inv.id),
            events=[e.model_dump(mode="json") for e in svc.investigator.events(inv.id)],
            analysis=analysis,
        )

    @tool("discovery", READ_ONLY)
    def get_investigation_timeline(
        investigation_id: str,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=500)] = 100,
    ) -> dict[str, Any]:
        """The chronological timeline of the latest analysis (steps, HAR requests, backend log lines, capture
        issues). Entries from sources with no trustworthy time are listed separately as `untimed`, never guessed
        into the order."""
        out = svc.investigator.timeline(investigation_id, offset, limit)
        return result(
            ExecutionState.ANALYZED,
            f"{len(out['entries'])} of {out['total']} timeline entries.",
            investigation_id=investigation_id,
            **{k: v for k, v in out.items() if k != "investigation"},
        )

    @tool("discovery", RECORDING)
    def plan_bug_reproduction(investigation_id: str, new_attempt: bool = False) -> dict[str, Any]:
        """Plan a safe reproduction of the defect (nothing runs): preconditions, environment and test-data
        requirements, ordered actions, expected result, failure indicators, evidence to collect, and a per-step
        assessment of whether it could change business state. Anything not demonstrably read-only requires a
        person's approval (`coded-qa approve <id>`); there is no tool that approves."""
        out = svc.investigator.plan_reproduction(investigation_id, new_attempt=new_attempt)
        inv, rec = out["investigation"], out["record"]
        plan = ReproductionPlan.model_validate(rec.payload)
        if plan.blockers:
            state, note = ExecutionState.BLOCKED, "The reproduction is blocked: " + "; ".join(plan.blockers)
        elif plan.requires_approval:
            state = ExecutionState.REQUIRES_APPROVAL
            note = (
                f"Planned. {sum(a.classification != 'read_only' for a in plan.assessments)} step(s) may change "
                f"state; a person must run `coded-qa approve {plan.approval_id}` before run_bug_reproduction."
            )
        else:
            state, note = ExecutionState.PLANNED, "Planned. Every step is read-only; no approval is needed."
        return result(
            state,
            note,
            **_investigation_view(inv),
            plan_record_id=rec.id,
            reproduction_plan=rec.payload,
            approval_id=plan.approval_id,
        )

    @tool("execution", EXECUTION)
    def run_bug_reproduction(investigation_id: str, approval_id: str | None = None) -> dict[str, Any]:
        """Execute the planned reproduction (execution mode, test environments only) as a separate run with a
        fresh browser context and its own evidence package. Steps that are not demonstrably read-only need
        `approval_id`. Outcome: reproduced | not_reproduced | inconclusive | blocked | setup_failed. Never retried
        automatically; calling again resumes or returns the recorded result."""
        out = svc.investigator.run_reproduction(investigation_id, approval_id)
        inv = out["investigation"]
        if out.get("awaiting_approval"):
            return result(
                ExecutionState.REQUIRES_APPROVAL,
                f"Nothing was executed. A person must approve locally: `coded-qa approve {out['approval_id']}`, then "
                "call run_bug_reproduction again with approval_id.",
                **_investigation_view(inv),
                approval_id=out["approval_id"],
            )
        if out.get("awaiting_host"):
            return result(
                ExecutionState.AWAITING_HOST_EXECUTION,
                f"Reproduction run {out['run_id']} awaits the host's step reports (record_step_result); call "
                "run_bug_reproduction again once every step is reported.",
                **_investigation_view(inv),
                reproduction_run_id=out["run_id"],
            )
        rec = out["record"]
        return result(
            ExecutionState.EXECUTED if rec.payload["outcome"] != "blocked" else ExecutionState.BLOCKED,
            f"Reproduction outcome: {rec.payload['outcome']}. {rec.payload.get('reason', '')}",
            **_investigation_view(inv),
            reproduction=rec.payload,
        )

    @tool("discovery", RECORDING)
    def declare_failure_signals(
        app_id: AppId,
        classification: Annotated[
            Literal["permission", "test_data", "environmental"],
            Field(description="What the phrases and codes mean when they appear in a failure's evidence."),
        ],
        phrases: Annotated[
            list[str] | None, Field(description="Messages, any letter case, matched as whole words (3-200 chars).")
        ] = None,
        codes: Annotated[
            list[str] | None, Field(description="Error codes, exact letter case, matched as whole tokens.")
        ] = None,
        note: Annotated[str, Field(max_length=500, description="Why they mean this, e.g. where documented.")] = "",
        remove_ids: Annotated[list[str] | None, Field(description="Ids of declared signals to remove.")] = None,
    ) -> dict[str, Any]:
        """Declare what one application's messages or error codes mean, for applications whose wording the built-in
        signal rules do not know (other words, other languages, own error codes). Root-cause analysis then raises its
        permission_signal / test_data_signal / environment_signal rule when trusted evidence contains one; HTTP
        status codes from the HAR are read as numbers and need no declaration. A signal never classifies a failure by
        itself and never outranks a defect classification. Returns every signal declared for the application."""
        return svc.signals.declare(app_id, classification, phrases, codes, note, remove_ids)

    @tool("discovery", RECORDING)
    def analyse_root_cause(
        investigation_id: str, host_hypotheses: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """Rank evidence-backed root-cause hypotheses for an investigation. Read-only and deterministic (no model
        is called). Each hypothesis has supporting and contradicting evidence references, missing evidence, a
        confidence with its explanation, a next diagnostic action and a status (unverified | supported | rejected |
        confirmed). `confirmed` needs every explicit criterion (reproduced in an isolated run, two independent
        evidence kinds, correlation with the failing step, no contradiction) and is never given to a host-proposed
        hypothesis. `host_hypotheses` (max 10) is optional untrusted input: each item is
        {description, supporting_refs[], contradicting_refs[], next_action?}; every reference is validated, quoted
        identifiers must literally appear in the cited evidence, and status/confidence cannot be set by the host.
        The result also classifies the failure (confirmed_defect | probable_defect | environmental | test_data |
        permission | unverified_hypothesis) from the strongest server hypothesis; host hypotheses never set it."""
        out = svc.investigator.analyse_root_cause(investigation_id, host_hypotheses)
        rec = out["record"]
        established = rec.payload["root_cause_established"]
        return result(
            ExecutionState.ANALYZED,
            rec.payload["statement"],
            **_investigation_view(out["investigation"]),
            created=out["created"],
            hypotheses_record_id=rec.id,
            root_cause_established=established,
            classification=rec.payload.get("classification", "unverified_hypothesis"),
            classification_basis=rec.payload.get("classification_basis", []),
            competing_classifications=rec.payload.get("competing_classifications", []),
            hypotheses=rec.payload["hypotheses"],
            rejected_host_input=rec.payload["rejected_host_input"],
            reproduction_outcome=rec.payload["reproduction_outcome"],
            missing_evidence=rec.payload["missing_evidence"],
        )

    @tool("discovery", RECORDING)
    def generate_regression_test(investigation_id: str, host_test: dict[str, Any] | None = None) -> dict[str, Any]:
        """Propose a Python/Pytest regression test for a diagnosed investigation. Proposal-only: it is stored,
        never written into a repository, committed or overwritten. Code uses only names discovered in the
        configured POM/test directories (POM classes, locator keys, conftest fixtures); anything that cannot be
        grounded is listed under `limitations` and left as `# NOT GENERATED`; literal and secret values are never
        emitted. A ready proposal needs a person's approval (`coded-qa approve <approval_id>`), bound to its
        content hash. `host_test` ({code, title?}, max 20 KB) is optional untrusted input: it must parse, may not
        import os/sys/subprocess/network modules or call eval/exec/open, may not contain secret-like text, and
        any POM/fixture name that was not discovered keeps it from approval."""
        out = svc.investigator.generate_regression_test(investigation_id, host_test)
        rec, approval = out["record"], out["approval"]
        p = rec.payload
        if approval is not None and approval.status.value == "pending":
            state = ExecutionState.REQUIRES_APPROVAL
            note = f"Proposal stored; nothing was written. A person must approve: `coded-qa approve {approval.id}`."
        elif approval is not None and approval.status.value == "approved":
            state, note = ExecutionState.ANALYZED, "The proposal is approved. It still has not been written anywhere."
        elif not p["ready_for_approval"]:
            state = ExecutionState.ANALYZED
            note = "Proposal stored but not ready for approval: see limitations (undiscovered names)."
        else:
            state, note = ExecutionState.ANALYZED, f"Proposal {approval.status.value if approval else 'stored'}."
        return result(
            state,
            note,
            **_investigation_view(out["investigation"]),
            created=out["created"],
            proposal_record_id=rec.id,
            approval_id=approval.id if approval else None,
            approval_status=approval.status.value if approval else None,
            proposal=p,
        )

    @tool("execution", EXECUTION)
    def verify_regression_test(
        investigation_id: str,
        approval_id: str,
        run_approval_id: str | None = None,
        new_attempt: bool = False,
    ) -> dict[str, Any]:
        """After the operator changed the system under test (outside QA-MCP), replay the recorded recipe through
        the existing engine (execution mode, test environments only) and compare the ORIGINAL, REPRODUCTION and
        VERIFICATION executions. Needs `approval_id`: the approved test proposal (hash must still match). If a
        step is not demonstrably read-only, the verification run's plan needs its own approval
        (`run_approval_id`). Verdict: still_reproducible | not_reproducible_after_change | inconclusive | blocked.
        A pass only counts as not_reproducible_after_change when the same recipe was shown to fail first and the
        server itself established the pass. The approved test code is not executed; the application is never
        modified. `new_attempt` starts another verification after a previous one finished."""
        out = svc.investigator.verify_regression_test(
            investigation_id, approval_id, run_approval_id, new_attempt=new_attempt
        )
        inv = out["investigation"]
        if out.get("awaiting_approval"):
            return result(
                ExecutionState.REQUIRES_APPROVAL,
                f"Nothing was executed. A person must approve the verification run: "
                f"`coded-qa approve {out['approval_id']}`, then call verify_regression_test again with "
                "run_approval_id.",
                **_investigation_view(inv),
                run_approval_id=out["approval_id"],
            )
        if out.get("awaiting_host"):
            return result(
                ExecutionState.AWAITING_HOST_EXECUTION,
                f"Verification run {out['run_id']} awaits the host's step reports (record_step_result); call "
                "verify_regression_test again once every step is reported.",
                **_investigation_view(inv),
                verification_run_id=out["run_id"],
            )
        rec = out["record"]
        p = rec.payload
        return result(
            ExecutionState.BLOCKED if p["verdict"] == "blocked" else ExecutionState.EXECUTED,
            f"Verification verdict: {p['verdict']}. {p['reason']}",
            **_investigation_view(inv),
            verification=p,
        )

    @tool("discovery", RECORDING)
    def export_investigation_report(investigation_id: str) -> dict[str, Any]:
        """Export the developer report for an investigation as Markdown and structured JSON, with these sections:
        defect, investigation, environment, original failure, evidence inventory, chronological timeline,
        reproduction outcome, root-cause hypotheses, supporting and contradicting evidence, regression-test
        proposal, verification outcome, remaining risks and unanswered questions. Built only from stored records;
        it shows each hypothesis, proposal and verdict at its recorded status and says what is still unknown.
        Both files are stored through the evidence store (hashed, linked to the defect); a changed investigation
        gets a new version and earlier exports are kept. The investigation itself is not changed."""
        out = svc.investigator.export_report(investigation_id)
        rec, report = out["record"], out["report"]
        p = rec.payload
        return result(
            ExecutionState.ANALYZED,
            (
                f"Report v{p['version']} exported ({'new' if out['created'] else 'unchanged'})."
                if p["stored"]
                else "Report built but not stored: the investigation has no execution to store it under."
            ),
            **_investigation_view(out["investigation"]),
            created=out["created"],
            report_record_id=rec.id,
            report_version=p["version"],
            content_hash=p["content_hash"],
            artifacts=p["artifacts"],
            sections=list(report["sections"]),
            markdown=out["markdown"],
        )

    # ======================================================================
    # Business Process Intelligence
    # ======================================================================
    @tool("discovery", RECORDING)
    def register_business_actor(
        app_id: AppId,
        name: Annotated[str, Field(min_length=1, max_length=120, description="e.g. 'Maker'.")],
        role: Annotated[str, Field(min_length=1, max_length=120, description="Business role, e.g. 'Loan officer'.")],
        origin: ProposalOrigin,
        confidence: Annotated[float, Field(ge=0, le=1)],
        description: str = "",
        permissions: list[str] | None = None,
        forbidden: list[str] | None = None,
        login_ref: Annotated[
            str | None, Field(description="NAME of the ${secret:NAME} holding the actor's login; never a value.")
        ] = None,
    ) -> dict[str, Any]:
        """Register (or update, by name) a business actor with the actions they may and must not take. Stored as
        'inferred': permissions are expectations until a scenario shows the application enforcing them."""
        return svc.processes.register_actor(
            app_id, name, role, KnowledgeOrigin(origin), confidence, description, permissions, forbidden, login_ref
        )

    @tool("discovery", READ_ONLY)
    def list_business_actors(app_id: AppId) -> dict[str, Any]:
        """Business actors of an application, with permissions, forbidden actions and status."""
        return svc.processes.list_actors(app_id)

    @tool("discovery", RECORDING)
    def propose_business_process(
        app_id: AppId,
        process: ProcessProposal,
        origin: ProposalOrigin,
        confidence: Annotated[float, Field(ge=0, le=1)],
        rationale: Annotated[str, Field(min_length=3, max_length=2000)],
        process_id: Annotated[str | None, Field(description="Store as a new version of this process.")] = None,
    ) -> dict[str, Any]:
        """Store an end-to-end business process: actors, ordered steps (linked to observed screens, components,
        navigation edges, workflows and rules by id), pre/postconditions, business states and transitions. Every
        reference must exist in the application. Stored 'inferred'; a new version is kept when the content changes."""
        return svc.processes.propose_process(
            app_id, process, KnowledgeOrigin(origin), confidence, rationale, process_id
        )

    @tool("discovery", RECORDING)
    def derive_business_process(
        app_id: AppId,
        workflow_id: Annotated[str, Field(description="A workflow from discover_workflows.")],
        name: str | None = None,
        actor: Annotated[str | None, Field(description="Actor id or name performing every step.")] = None,
    ) -> dict[str, Any]:
        """Turn a discovered workflow into a candidate business process: one step per observed transition, linked to
        its screen, controls, edge and rules. The navigation is observed; actors, states and the business outcome are
        not, and are listed as unknowns. Refine it with propose_business_process."""
        return svc.processes.derive_from_workflow(app_id, workflow_id, name, actor)

    @tool("discovery", READ_ONLY)
    def get_business_process(process_id: str, version: Annotated[int | None, Field(ge=1)] = None) -> dict[str, Any]:
        """A process (latest or given version) with observed facts kept apart from unverified claims, open questions,
        dangling references, and Mermaid flow and state diagrams."""
        return svc.processes.get_process(process_id, version)

    @tool("discovery", READ_ONLY)
    def list_business_processes(app_id: AppId, status: RuleStatus | None = None) -> dict[str, Any]:
        """Business processes of an application (latest versions)."""
        return svc.processes.list_processes(app_id, status)

    @tool("discovery", RECORDING)
    def generate_business_scenarios(
        process_id: str,
        kinds: Annotated[
            list[ScenarioKind] | None, Field(description="Scenario kinds to generate; all kinds when omitted.")
        ] = None,
        max_per_kind: Annotated[int, Field(ge=1, le=20)] = 5,
        version: Annotated[int | None, Field(ge=1, description="Process version; the latest when omitted.")] = None,
    ) -> dict[str, Any]:
        """Plan business test scenarios from a stored process: positive, negative, boundary, role-based,
        maker-checker, state transition, cross-module, duplicate submission, failure/recovery and authorization.
        Each actor segment is its own test case, and later segments depend on earlier ones. State-changing steps are
        flagged, so running the plan needs a person's approval. Returns a planned plan id and the scenarios (objective,
        actors, preconditions, test data needs by secret name, expected outcomes, verification points, evidence, risk,
        limitations) plus the kinds that could not be built and why. The planning and its reasons are stored for the
        business report, also when nothing could be built. Nothing is executed."""
        return svc.scenarios.generate(process_id, kinds, max_per_kind, version)

    @tool("discovery", RECORDING)
    def verify_business_outcome(run_id: str) -> dict[str, Any]:
        """Decide (again) the business outcome of a finished run from its outcome checks: read-only queries of an
        allow-listed SQLite file or configured PostgreSQL database, the captured HAR and backend log, UI assertions
        and host checks. Each case is accepted (every required check independently verified), rejected, unverified
        (no check, source not configured, evidence missing, only host-reported) or blocked (the step under test was
        never reached). The execution outcome is reported separately and is never taken as acceptance. Updates the
        process, step and transition status from independently verified evidence only."""
        return svc.outcomes.verify(run_id)

    @tool("discovery", RECORDING)
    def record_business_check_result(
        run_id: str,
        test_case_id: str,
        check_id: Annotated[str, Field(description="An outcome check with source 'host'.")],
        verdict: Annotated[Literal["accepted", "rejected"], Field(description="What the host observed.")],
        observed: Annotated[str | None, Field(max_length=1000)] = None,
        note: Annotated[str, Field(max_length=1000)] = "",
    ) -> dict[str, Any]:
        """Report the result of a 'host' outcome check (one the server cannot observe itself). Stored as
        host_reported: a rejection rejects the case; an acceptance leaves it unverified, never accepted."""
        return svc.outcomes.record_host_check(
            run_id, test_case_id, check_id, AcceptanceVerdict(verdict), observed, note
        )

    @tool("discovery", READ_ONLY)
    def get_business_acceptance(run_id: str) -> dict[str, Any]:
        """The execution outcome and the business acceptance of a run, side by side, with every check's expected and
        observed value, verification level, reason and evidence."""
        return svc.outcomes.acceptance(run_id)

    @tool("discovery", RECORDING)
    def export_business_report(
        app_id: str,
        html: Annotated[bool, Field(description="Also write a self-contained static HTML page (no script).")] = False,
        run_limit: Annotated[int, Field(ge=1, le=500, description="How many of the most recent runs to read.")] = 50,
    ) -> dict[str, Any]:
        """Application-wide business QA report, written to the server's data directory as Markdown and JSON (and
        optionally static HTML): each process with its status and verified claims, scenario coverage by kind
        (planned, evaluated, the latest stored verdicts, kinds never evaluated, and kinds not planned with the
        planner's stored reason or "never requested"), and the business
        defects with their investigation classification, and what changed since the previous export (counts,
        latest verdicts, process statuses). Each export also keeps a small snapshot under reports/history (the newest
        100 per application). Reads stored records only; nothing is executed or re-evaluated."""
        return svc.reports.export(app_id, html, run_limit)

    # ======================================================================
    # Hero capabilities: healing, visual/a11y, release gate, fix-brief loop
    # ======================================================================
    @tool("discovery", RECORDING)
    def propose_locator_heal(
        app_id: AppId,
        screen_id: str,
        broken_selector: str,
        target_description: str,
        expected_role: str | None = None,
        expected_label: str | None = None,
        limit: Annotated[int, Field(ge=1, le=20)] = 5,
    ) -> dict[str, Any]:
        """Propose self-healing locator replacements from observed screen components with read-only POM patch
        previews. Never edits your repository; proposals start 'inferred' (confidence capped at 0.6) until verified."""
        return svc.healing.propose(
            app_id,
            screen_id,
            broken_selector,
            target_description,
            expected_role=expected_role,
            expected_label=expected_label,
            limit=limit,
        )

    @tool("discovery", RECORDING)
    def record_locator_heal_outcome(
        app_id: AppId,
        proposal_id: str,
        status: Literal["verified", "rejected"],
        note: Annotated[str, Field(max_length=500)] = "",
    ) -> dict[str, Any]:
        """Record the outcome of a locator-heal proposal. Host reports stay 'host_reported' and never promote a
        proposal to 'verified' without independent server execution."""
        return svc.healing.record_outcome(app_id, proposal_id, status, verification="host_reported", note=note)

    @tool("execution", EXECUTION)
    def verify_locator_heal(app_id: AppId, proposal_id: str) -> dict[str, Any]:
        """Independently verify a proposed replacement locator on the live page using a direct browser engine
        (execution mode, test environments only; requires playwright or selenium)."""
        return svc.healing.verify_proposal(app_id, proposal_id)

    @tool("discovery", READ_ONLY)
    def list_locator_heal_history(app_id: AppId, limit: Annotated[int, Field(ge=1, le=200)] = 50) -> dict[str, Any]:
        """Audit trail of locator-heal proposals and outcomes for an application."""
        return svc.healing.history(app_id, limit)

    @tool("discovery", RECORDING)
    def compare_visual_baseline(
        app_id: AppId,
        screen_id: str,
        image_path: str,
        threshold: Annotated[float, Field(ge=0.0, le=1.0)] = 0.02,
        save_baseline: bool = False,
        mask_regions: list[dict[str, int]] | None = None,
    ) -> dict[str, Any]:
        """Compare a screen PNG against its stored visual baseline (pure-Python pixel diff with optional rectangular
        mask_regions for dynamic content; SHA-256 fallback for unsupported PNG encodings). Set save_baseline=true to
        store or replace the baseline explicitly."""
        return svc.visual_a11y.compare_visual_baseline(
            app_id, screen_id, image_path, threshold=threshold, save_baseline=save_baseline, mask_regions=mask_regions
        )

    @tool("discovery", READ_ONLY)
    def audit_accessibility(app_id: AppId, screen_id: str) -> dict[str, Any]:
        """Run a deterministic static WCAG audit on a screen's stored observation (labels, accessible names,
        duplicate field names, headings, document title). Clearly distinguished from a live axe-core browser scan."""
        return svc.visual_a11y.audit_accessibility(app_id, screen_id)

    @tool("discovery", RECORDING)
    def assess_release_readiness(
        repo_path: str,
        base: str = "HEAD~1",
        head: str | None = "HEAD",
        app_id: AppId | None = None,
        run_limit: Annotated[int, Field(ge=1, le=500)] = 50,
    ) -> dict[str, Any]:
        """PR / diff-driven Release Readiness Gate. Combines read-only git diff, regression risk, impacted screens
        and business processes, latest scenario verdicts and blocking defects into a Go / Conditional Go / No-Go /
        Insufficient Evidence card (Markdown + JSON)."""
        return svc.release_gate.assess(repo_path, base=base, head=head, app_id=app_id, run_limit=run_limit)

    @tool("discovery", RECORDING)
    def export_fix_brief(investigation_id: str) -> dict[str, Any]:
        """Export a masked Markdown + JSON fix brief for any coding agent: classification, expected vs actual,
        server-observed facts, unknowns, proposed regression test, and the red -> fix -> green
        verify_regression_test loop."""
        inv = svc.repo.get_investigation(investigation_id)
        return svc.fix_brief.export(inv)

    # ======================================================================
    # Feature taxonomy & incremental graph, workspace storage & memory
    # ======================================================================
    @tool("discovery", RECORDING)
    def build_feature_graph(
        app_id: AppId,
        home_screen_id: str | None = None,
        feature_hints: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Build or incrementally update the app's feature taxonomy & Home->Feature graph under <data_dir>/graph/
        (e.g. .qa-mcp/graph/). Untouched modules, features, screens and components are preserved verbatim; removed
        items are marked 'stale' instead of deleted; every change bumps the version and saves JSON/MD/Mermaid."""
        return svc.feature_graph.build(app_id, home_screen_id=home_screen_id, feature_hints=feature_hints)

    @tool("discovery", RECORDING)
    def upsert_feature_node(
        app_id: AppId,
        feature_name: str,
        module: str | None = None,
        screen_ids: list[str] | None = None,
        component_ids: list[str] | None = None,
        description: str = "",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Add or update a single feature node in the incremental feature graph without changing any untouched
        module, feature, screen, or component."""
        return svc.feature_graph.upsert_feature(
            app_id,
            feature_name,
            module=module,
            screen_ids=screen_ids,
            component_ids=component_ids,
            description=description,
            tags=tags,
        )

    @tool("discovery", RECORDING)
    def get_feature_path(app_id: AppId, feature_query: str) -> dict[str, Any]:
        """Return a feature's taxonomy breadcrumb, shortest observed navigation path from Home, and every linked
        component's full definition plus how to get/locate it (locators, page URL, POM ref, Home path). Refreshes the
        graph first and writes this feature's own JSON/Markdown/Mermaid graph under <data_dir>/graph/features/."""
        return svc.feature_graph.get_feature_path(app_id, feature_query)

    @tool("discovery", READ_ONLY)
    def get_storage_layout() -> dict[str, Any]:
        """Report the .qa-mcp (or configured data_dir) folder layout: sizes/counts for proofs (HAR, screenshots,
        videos, traces, logs), SQLite memory, memory snapshots, feature graph, reports, and .gitignore status."""
        return svc.workspace_memory.storage_layout()

    @tool("discovery", RECORDING)
    def export_memory_snapshot(app_id: AppId) -> dict[str, Any]:
        """Write a masked JSON + Markdown memory snapshot of an application into <data_dir>/memory/."""
        return svc.workspace_memory.export_memory_snapshot(app_id)

    @tool("discovery", READ_ONLY)
    def get_server_status() -> dict[str, Any]:
        """Configuration, integration readiness (host profile, skills, POM dirs) and knowledge-base counts."""
        s = svc.settings
        profile = svc.ctx.profile
        skills = {
            name: locate_skill(name, s.allowed_roots).__dict__
            for name in {s.script_generator_skill, s.pom_generator_skill}
        }
        integrations = {
            "host_profile": {
                "configured": s.host_profile,
                "loaded": profile is not None,
                "name": profile.name if profile else None,
                "engine": profile.engine if profile else None,
                "source": profile.source if profile else None,
                "verified": profile.verified if profile else False,
                "error": svc.profile_error,
                "placeholder_capabilities": [c for c in profile.capabilities if profile.tool_is_placeholder(c)]
                if profile
                else [],
            },
            "automation_engine": engine_status(svc),
            "skills": skills,
            "pom_dirs": [{"path": str(p), "exists": p.is_dir()} for p in s.pom_dirs],
            "test_runner": " ".join(s.test_runner_cmd),
            "read_only_databases": [str(p) for p in s.app_db_paths],
            "read_only_postgres": _postgres_status(s),
        }
        return result(
            ExecutionState.ANALYZED,
            "Server status.",
            version=__version__,
            environment=s.environment,
            test_environment=s.is_test_environment,
            permission_mode=s.permission_mode.value,
            data_dir=str(s.data_dir),
            allowed_hosts=s.allowed_hosts,
            allowed_roots=[str(r) for r in s.allowed_roots],
            integrations=integrations,
            knowledge_base=svc.repo.stats(),
            evidence=svc.ctx.artifacts.usage(),
        )

    @tool("discovery", READ_ONLY)
    def list_pending_approvals() -> dict[str, Any]:
        """Approvals waiting for a person. Approve locally with `coded-qa approve <id>` (not possible via MCP)."""
        items = svc.repo.list_approvals(ApprovalStatus.PENDING)
        return result(
            ExecutionState.ANALYZED, f"{len(items)} pending approval(s).", approvals=[a.model_dump() for a in items]
        )

    @tool("discovery", READ_ONLY)
    def get_audit_log(limit: Annotated[int, Field(ge=1, le=500)] = 50, tool_name: str | None = None) -> dict[str, Any]:
        """Recent tool executions (arguments masked)."""
        return result(ExecutionState.ANALYZED, "Audit entries.", entries=svc.repo.list_audit(limit, tool_name))

    @tool("discovery", READ_ONLY)
    def query_application_data(
        sql: str,
        db_path: Annotated[str | None, Field(description="A SQLite file listed in CODED_QA_APP_DB_PATHS.")] = None,
        database: Annotated[
            str | None, Field(description="A PostgreSQL database named in CODED_QA_APP_DATABASES (%s placeholders).")
        ] = None,
        params: list[Any] | None = None,
        max_rows: Annotated[int, Field(ge=1, le=1000)] = 200,
    ) -> dict[str, Any]:
        """Read-only SELECT against a configured application database: a SQLite file (CODED_QA_APP_DB_PATHS) or a
        PostgreSQL database by name (CODED_QA_APP_DATABASES; read-only transaction, always rolled back). Name exactly
        one. Masked."""
        if (db_path is None) == (database is None):
            raise SafetyError("Name exactly one of db_path (SQLite) or database (PostgreSQL).", code="invalid_input")
        try:
            if database is not None:
                data = run_readonly_postgres(resolve_database(database, svc.settings), sql, params, max_rows)
            else:
                path = resolve_readable_path(db_path or "", svc.settings)
                if path not in [p.resolve() for p in svc.settings.app_db_paths]:
                    raise SafetyError("Database is not listed in CODED_QA_APP_DB_PATHS.", code="db_not_allowed")
                data = run_readonly_query(path, sql, params, max_rows)
        except ReadOnlyQueryError as exc:
            raise SafetyError(str(exc), code="query_refused") from exc
        return result(ExecutionState.ANALYZED, f"{len(data['rows'])} row(s) (read-only).", **data)

    # ======================================================================
    # Resources
    # ======================================================================
    @mcp.resource("qa://status", mime_type="application/json", description="Server status and readiness.")
    def status_resource() -> str:
        return json.dumps(get_server_status(), default=str, indent=2)

    @mcp.resource("qa://applications", mime_type="application/json", description="Registered applications.")
    def applications_resource() -> str:
        return json.dumps([a.model_dump() for a in svc.repo.list_applications()], indent=2)

    @mcp.resource(
        "qa://applications/{app_id}/inventory", mime_type="application/json", description="Application inventory."
    )
    def inventory_resource(app_id: str) -> str:
        return json.dumps(mask_value(svc.explorer.inventory(app_id)), default=str, indent=2)

    @mcp.resource("qa://applications/{app_id}/map", mime_type="application/json", description="Navigation map.")
    def map_resource(app_id: str) -> str:
        return json.dumps(mask_value(svc.explorer.application_map(app_id)), default=str, indent=2)

    @mcp.resource("qa://applications/{app_id}/rules", mime_type="application/json", description="Business rules.")
    def rules_resource(app_id: str) -> str:
        return json.dumps(mask_value([r.model_dump() for r in svc.repo.list_rules(app_id)]), default=str, indent=2)

    @mcp.resource(
        "qa://applications/{app_id}/processes", mime_type="application/json", description="Business processes."
    )
    def processes_resource(app_id: str) -> str:
        return json.dumps(mask_value(svc.processes.list_processes(app_id)), default=str, indent=2)

    @mcp.resource("qa://runs/{run_id}/report", mime_type="text/markdown", description="Execution report.")
    def run_report_resource(run_id: str) -> str:
        return svc.nl.generate_execution_report(run_id)["markdown"]

    @mcp.resource(
        "qa://processes/{process_id}",
        mime_type="text/markdown",
        description="A business process: steps, actors, Mermaid flow and state diagrams, facts vs claims.",
    )
    def process_resource(process_id: str) -> str:
        return svc.reports.process_markdown(process_id)

    @mcp.resource(
        "qa://runs/{run_id}/acceptance",
        mime_type="text/markdown",
        description="A run's execution outcome and business acceptance, with every outcome check.",
    )
    def acceptance_resource(run_id: str) -> str:
        return svc.reports.acceptance_markdown(run_id)

    @mcp.resource(
        "qa://applications/{app_id}/business-report",
        mime_type="text/markdown",
        description="Business QA report: process status, scenario coverage, latest verdicts, classified defects.",
    )
    def business_report_resource(app_id: str) -> str:
        return svc.reports.report(app_id)["markdown"]

    @mcp.resource(
        "qa://applications/{app_id}/feature-graph",
        mime_type="text/markdown",
        description="Feature taxonomy, Home->Feature shortest paths, component definitions & Mermaid graph.",
    )
    def feature_graph_resource(app_id: str) -> str:
        return svc.feature_graph.markdown(app_id)

    # ======================================================================
    # Prompts
    # ======================================================================
    @mcp.prompt(description="Learn an application end to end with zero manual mapping.")
    def explore_application_workflow(app_name: str, base_url: str) -> str:
        return (
            f"Use the coded-autonomous-qa tools to learn '{app_name}' at {base_url}.\n"
            "1. register_application, then explore_application.\n"
            "2. For each action request, call the named host tool (browser → view_image for vision). Build a "
            "ScreenObservation with every field (name, label, type, required/marker, limits, options, messages) "
            "and control (label, kind, href), then call record_screen_observation with run_id and pending_id.\n"
            "3. Continue until execution_state is 'recorded' (exploration completed).\n"
            "4. discover_workflows, discover_business_rules, index_existing_poms, generate_component_definitions.\n"
            "Report only what tools returned; never claim a screen was explored unless it was recorded."
        )

    @mcp.prompt(description="Turn a plain-English test into an executed, reported test.")
    def natural_language_test(app_id: str, instruction: str) -> str:
        return (
            f'Test application {app_id}: "{instruction}".\n'
            "1. understand_test_instruction and resolve ambiguities with the user.\n"
            "2. generate_test_plan; show the cases. 3. execute_test_plan (if requires_approval, ask the user to run "
            "`coded-qa approve <id>` locally). 4. Perform each action request with the host tool and call "
            "record_step_result for EVERY step with the real outcome and screenshot path. "
            "5. generate_execution_report. Failed steps → create_defect_report."
        )

    @mcp.prompt(description="Pick and run the right regression tests for a change.")
    def regression_triage(repo_path: str, base: str = "origin/main", head: str = "HEAD") -> str:
        return (
            f"Regression triage for {repo_path} ({base}..{head}).\n"
            "1. analyze_git_changes. 2. map_test_dependencies (once per repo or after large refactors). "
            "3. identify_impacted_components, calculate_regression_risk, recommend_regression_tests. "
            "4. run_existing_tests with the recommended ids and change_id; run the returned command with the host's "
            "execution tool; ingest_test_results. 5. analyze_test_failures and generate_regression_report."
        )

    @mcp.prompt(description="Hunt for bugs on a learned application.")
    def bug_hunt(app_id: str) -> str:
        return (
            f"Bug hunt on {app_id}.\n1. detect_ui_anomalies on all screens. 2. generate_exploratory_scenarios and "
            "generate_negative_scenarios for form screens. 3. Execute the plans, reporting every step. "
            "4. analyze_test_failures; create_defect_report for product failures; re-run to reproduce before "
            "calling a defect confirmed."
        )

    @mcp.prompt(description="Model an application's business processes from what was discovered.")
    def business_process_discovery(app_id: str) -> str:
        return (
            f"Model the business processes of application {app_id}.\n"
            "1. get_application_inventory, get_application_map, discover_workflows and list_business_rules: know what "
            "was observed.\n"
            "2. register_business_actor for each business role (permissions and forbidden actions as stated by the "
            "user or the requirements; ask when unknown).\n"
            "3. derive_business_process from a discovered workflow, or propose_business_process from requirements the "
            "user gave. Mark every state-changing step (changes_business_state) and declare outcome checks on "
            "postconditions where the result can be observed (database, HAR, backend log, UI).\n"
            "4. get_business_process; read qa://processes/<process_id>. Report observed facts and claims separately: "
            "a process stays a hypothesis until an executed scenario verifies it. Never invent screens, fields or "
            "actors that no tool returned."
        )

    @mcp.prompt(description="Plan, run and judge business scenarios for a process.")
    def business_scenario_testing(process_id: str) -> str:
        return (
            f"Test business process {process_id}.\n"
            "1. generate_business_scenarios; show the scenarios, their risks, limitations and which steps need "
            "approval. Run only in UAT or another approved test environment.\n"
            "2. execute_test_plan. If it requires approval, ask the user to run `coded-qa approve <id>` locally; never "
            "approve on their behalf. Perform each action request with the host tool and call record_step_result for "
            "EVERY step with the real outcome. Never retry a submission, payment or approval step and never reverse "
            "a transaction as cleanup.\n"
            "3. For each outcome check with source 'host', observe it and call record_business_check_result.\n"
            "4. get_business_acceptance (or read qa://runs/<run_id>/acceptance). Report the execution outcome and the "
            "business acceptance separately: passing steps are not an acceptance, and unverified is not accepted.\n"
            "5. Rejected cases: follow the business_failure_investigation prompt."
        )

    @mcp.prompt(description="Investigate a rejected business outcome down to a classified failure.")
    def business_failure_investigation(run_id: str) -> str:
        return (
            f"Investigate the business failures of run {run_id}.\n"
            "1. get_business_acceptance; list the rejected cases and their rejected checks.\n"
            "2. create_defect_report(run_id) for each failure, then start_bug_investigation(defect_id) and "
            "get_investigation_timeline.\n"
            "3. plan_bug_reproduction; if it needs approval, ask the user to run `coded-qa approve <id>`; then "
            "run_bug_reproduction.\n"
            "4. analyse_root_cause. Report the classification and its basis exactly as returned, with the competing "
            "classifications; say 'no root cause is established' unless root_cause_established is true.\n"
            "5. export_investigation_report, then export_business_report for the application overview."
        )

    @mcp.prompt(description="Fix an investigated defect using its brief and prove red -> fix -> green.")
    def fix_and_verify_defect(investigation_id: str) -> str:
        return (
            f"Fix and verify investigation {investigation_id}.\n"
            "1. Call export_fix_brief(investigation_id) to read the classification, expected vs actual, observed "
            "facts, unknowns and proposed regression test.\n"
            "2. Fix the root cause in the application repository without weakening tests or checks.\n"
            "3. Ensure the failure was reproduced first (red): plan_bug_reproduction -> approve if needed -> "
            "run_bug_reproduction.\n"
            "4. After deploying/restarting the fixed test environment, call verify_regression_test(investigation_id, "
            "...). Only report the defect fixed when verify_regression_test returns 'not_reproducible_after_change'."
        )

    if svc.settings.permission_mode is PermissionMode.DISCOVERY:
        log.info("discovery mode: execution tools will return 'blocked'")
    if not svc.settings.is_test_environment:
        log.warning("environment %s is not a test environment; UI work will be refused", svc.settings.environment)
    return mcp, svc


def main() -> None:
    mcp, _ = create_server()
    mcp.run()


__all__ = ["Services", "create_server", "main"]
