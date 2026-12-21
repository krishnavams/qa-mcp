# Business Intelligence & Business Outcome Validation: Phase 0 design

Status: **Phase 0 approved (decisions Q1–Q6 as recommended). Phases 1–5 implemented**, see [README.md](README.md).

Phase 1 differences from this design: the actor's login is `login_ref` (a secret *name*), because a field named `credential_ref` is masked by the output masking; the process content hash excludes ids, timestamps and evidence wording so that re-proposing the same definition is idempotent; `Condition.check` waits for Phase 3 (`OutcomeCheck`).

Guiding principle: do not only verify that the application performed an action. Verify that it produced the
correct business result, and say so only when the evidence shows it.

## 0. Baseline (verified on `claude/optimistic-goldberg-5yx90z` at `0220636`, working tree clean)

| Check | Result |
|---|---|
| `uv sync --all-extras` | ok |
| `ruff check .` / `ruff format --check .` | all passed, 116 files formatted |
| `pytest -q -rs` (full suite, real Chromium) | **479 passed, 14 failed, 2 skipped** in 264 s |
| Skipped | `test_coded_browser_e2e.py`, `test_coded_host.py`: they need a Coded checkout (`CODED_REPO`) |
| Failed | All 14 are **video capture in this container**. The locked Playwright 1.65.2 wants `ffmpeg-1013`, but `/opt/pw-browsers` only has `ffmpeg-1011`. With a scratch `PLAYWRIGHT_BROWSERS_PATH` that points `ffmpeg-1013` at the existing binary, the error goes away but video is still not produced. Every failure asserts on `video` artifacts (evidence capture, defect evidence, investigation evidence, adapter lifecycle). No code was changed. CI runs `playwright install` and is the authority for these tests. |

Gate rule for every later phase: the same 479 must keep passing, and the 14 video tests must fail only for the
same environmental reason (or pass where video works).

## 1. Existing architecture assessment

QA-MCP is a stdio MCP server (`server.py`, **59 tools**; `docs/architecture.md` still says 42, which is stale). It
**plans, validates and remembers**. Either the host acts (action requests) or a direct engine (Playwright,
Selenium) acts in-process. The main strengths to build on:

1. **Truthfulness is in the types.** `ExecutionState`, `VerificationLevel` (`independently_verified` >
   `engine_confirmed` > `host_reported` > `unverified`), the `BusinessRule` validator (`verified`/`refuted` need
   independently verified execution evidence; AI-sourced rules start `inferred`), `Finding` and `Hypothesis`
   validators in `investigation/models.py`.
2. **One execution path.** `ExecutionEngine.create_plan` / `start_run` (permission, test-environment check, plan
   tamper hash, destructive-term approval, URL guard, engine selection) / `_finish_run` (outcome, `pass_basis`).
   It also has an extension point: `ExecutionEngine.case_hooks`, which `SubmissionEngine.learn` already uses.
3. **One evidence store.** `ArtifactStore` + `EvidenceRecorder` + per-case HAR/trace/console/DOM/backend-log
   capture, redaction, completeness.
4. **Persistence pattern.** A pydantic record as JSON plus key columns, `KnowledgeRepository` Protocol,
   `SCHEMA_VERSION` (now 3) and an idempotent additive `_migrate()` with migration tests.
5. **Approvals are CLI-only** (`coded-qa approve`) and content-hash bound. No MCP tool can approve.

## 2. Capability inventory (what exists vs. what this initiative needs)

| Need | Existing component | Verdict |
|---|---|---|
| Screens, fields, controls, navigation | `Screen`, `Component`, `NavigationEdge`, `ExplorerEngine` | Reuse: process steps reference these ids. |
| Multi-screen paths | `Workflow` (screen_ids, actions, `status="inferred"`) from `discover_workflows` | Reuse as **input** to a process. A workflow is a navigation path, **not** a business process (stays separate). |
| Business rules incl. transitions | `BusinessRule`, `RuleType.WORKFLOW_TRANSITION`, `workflow_transitions()` (screen-level state machine) | Reuse: process steps/transitions link rule ids. Screen states ≠ business-entity states (e.g. *Pending Approval*). |
| Fact vs inference, confidence, evidence | `RuleStatus` (inferred/observed/verified/refuted), `Evidence`, `confidence`, `source` | Reuse the same semantics and validator logic for processes. |
| Actors, roles, permissions | **None.** Only `${secret:NAME}` credential references. | **Gap.** |
| Business states / transitions of an entity | **None** (only screen transitions). | **Gap.** |
| Pre/postconditions | `TestCase.preconditions: list[str]` (free text) | Partial; need structured conditions on process steps. |
| Scenario generation | `NaturalLanguageTestingEngine` (positive + negatives, POM mapping), `BugHunterEngine` (exploratory, negative/boundary/security probes), `SubmissionEngine` (full/minimal/choice/boundary valid submissions), `forms.build_form_values`, `values` | Reuse all of them as generators inside a process-aware planner. |
| Multi-actor execution | Fresh browser context per **test case** (`reset`) | Reuse: one actor segment = one test case; context switch = actor switch. |
| Cross-case dependency | **None.** A failure blocks only the rest of its own case; later cases still run. | **Gap** (needed for maker → checker). |
| Passing data between cases (e.g. the created application no.) | **None.** Unique per-case tokens exist (`values`). | **Gap / decision** (see §9, Q3). |
| Business outcome validation | UI assertions (`Assertion`, evaluated by direct engines); read-only SQLite (`run_readonly_query`, `CODED_QA_APP_DB_PATHS`); backend-log file provider; HAR per case | Building blocks exist; **no notion of a business acceptance outcome**. `_finish_run` only knows step outcomes. |
| Defect investigation | `investigation/` (findings, timeline, reproduction, ranked hypotheses, report) | Reuse and extend with business context and a classification. |
| UI | **None** (MCP tools, resources, prompts, CLI, Markdown/JSON reports, Mermaid in `get_application_map`) | Extend this surface; don't build a second interface (§7). |

### Findings that shape the design

1. **Safety gap (existing behaviour).** `start_run` asks for approval only for steps whose text matches a
   destructive keyword. A step explicitly flagged `destructive=True` without a matching keyword (possible through
   `generate_test_plan(steps=...)`) runs **without approval**. Also, a checker's **"Approve"** button does not match
   any default keyword (`approve loan` does, `approve` alone does not). Business-process steps that change state
   must not rely on keywords. Proposed fix in Phase 2 (§5): an explicitly flagged step always needs approval.
2. **Navigation is not process.** `discover_workflows` already labels paths `inferred` and says they were never run
   end to end. Business processes keep that discipline: a process derived from navigation is `inferred` until an
   executed scenario independently verifies its business outcome.
3. **No LLM in the server** (settled in the investigator design). Processes and scenarios from the host's LLM (for
   example, read from requirement documents) are **untrusted proposals** (`origin=host`, status `inferred`). The
   server validates every reference (screen, component, rule, actor) before storing.
4. **Only SQLite** application databases can be queried, read-only (SQLite authorizer). Other databases are
   unsupported today. A check against one must come out `unverified: source_not_configured`, never pass.
5. **The host-mediated engines** (`coded-browser`, `pymidsense`) can only produce `host_reported` results, so with
   them business acceptance can never reach `verified` from UI evidence alone (only from server-side DB/log/HAR
   checks).

## 3. Current data and execution flow (relevant part)

```
explore/record_screen_observation ─▶ Screen, Component, NavigationEdge ─▶ discover_workflows ─▶ Workflow (inferred)
discover_business_rules / probes ──▶ BusinessRule (inferred → observed → verified/refuted)
generate_test_plan / generate_*_scenarios / generate_valid_submission_tests ─▶ TestCase[] ─▶ create_plan ─▶ TestPlan
execute_test_plan ─▶ start_run (gates) ─▶ direct: _execute_direct │ host: action_requests → record_step_result
                  ─▶ _finish_run: outcome (passed/failed/incomplete), pass_basis, _update_rules, case_hooks
create_defect_report ─▶ Defect + DefectOccurrence + evidence package ─▶ start_bug_investigation ─▶ … report
```

Proposed additions, shown as `+`:

```
+ BusinessActor ─┐
+ BusinessProcess (steps → screen/component/rule/workflow refs, states, transitions, conditions, actors)
        ─▶ + ScenarioPlanner (reuses NL / BugHunter / Submission / forms) ─▶ TestCase[] (+ outcome_checks) ─▶ create_plan
start_run … _finish_run ─▶ + OutcomeValidator (a case hook) ─▶ + BusinessOutcome per case + run.summary.business_acceptance
create_defect_report (+ process/step context) ─▶ investigation (+ business rules, + classification)
```

## 4. Proposed model (data model impact)

New package `src/coded_autonomous_qa/business/`, which mirrors `investigation/`: `models.py`, `process.py`,
`scenarios.py`, `outcomes.py`. Models import only `knowledge.models` (this avoids the circular import fixed in
`9d5a67b`). Nothing loan-specific appears in `src/`.

### 4.1 New models (Phase 1 and Phase 3)

```python
class KnowledgeOrigin(StrEnum):    discovered | host_inferred | human_declared
# status reuses RuleStatus semantics: inferred | observed | verified | refuted | deprecated

class BusinessActor(Strict):        id "act_", app_id, name ("Maker"), role, description,
                                    permissions: list[str]   # allowed business actions, e.g. "create_application"
                                    forbidden: list[str]     # e.g. "approve_own_application"
                                    credential_ref: str|None # "${secret:MAKER}", name only, never a value
                                    origin, status, evidence: list[Evidence]

class Condition(Strict):            description, kind: "state"|"data"|"role"|"record"|"free_text",
                                    entity|None, state|None, check: OutcomeCheck|None

class BusinessState(Strict):        name ("Pending Approval"), entity ("application"), terminal: bool
class StateTransition(Strict):      from_state, to_state, action, allowed_actor_ids, forbidden_actor_ids,
                                    rule_ids (e.g. WORKFLOW_TRANSITION), origin, status, evidence

class ProcessStep(Strict):          id "pstep_", order, name, actor_id, action, module|None,
                                    screen_id|None, component_ids, workflow_id|None, rule_ids,
                                    preconditions: list[Condition], postconditions: list[Condition],
                                    transition: (from_state, to_state)|None, depends_on: list[step id],
                                    changes_business_state: bool|None   # None = unknown → treated as True
                                    origin, status, confidence, evidence

class BusinessProcess(Strict):      id "proc_", app_id, name, objective, requirement_refs: list[str],
                                    actor_ids, steps, states, transitions, modules: list[str],
                                    cleanup_procedure: str  # documentation only, never executed
                                    origin, status, confidence, version, content_hash, evidence

# Phase 3
class OutcomeCheck(Strict):         id "chk_", description, source: "ui"|"database"|"api_har"|"backend_log"|"host",
                                    ui: Assertion|None              # reuses the existing Assertion
                                    query: str|None, params, db_path|None   # read-only, allow-listed db
                                    har: {url_contains, method, status}|None
                                    log: {must_contain|must_not_contain}|None
                                    expect: {op: equals|not_equals|equals_number|count_equals|exists|absent|
                                             matches, value, tolerance}   # Decimal compare, no eval
                                    required: bool = True

class AcceptanceVerdict(StrEnum):   accepted | rejected | unverified | blocked
class BusinessOutcome(Strict):      id "bout_", run_id, test_case_id, scenario_id|None, process_id|None,
                                    execution_outcome (copied from the run), verdict: AcceptanceVerdict,
                                    checks: [{check_id, source, verdict, verification: VerificationLevel,
                                              observed (redacted), expected, reason, evidence_refs}],
                                    reason, created_at
```

Validators that keep it honest, in the style of `BusinessRule._truthful_status`:

- A process, step, transition or actor that is `verified`/`refuted` needs `EXECUTION` evidence with
  `verification=independently_verified` that comes from a `BusinessOutcome`, not from navigation.
- `origin=host_inferred` starts `inferred` with confidence ≤ 0.6. `human_declared` means an *expected*
  behaviour (requirement), status `inferred` until execution decides it.
- A step built only from navigation edges can be `observed` (the navigation was seen) but the **process** stays
  `inferred` until one end-to-end scenario is `accepted`.
- `BusinessOutcome.verdict == accepted` requires **every** required check to be `accepted` at
  `independently_verified` **and** an execution outcome of `passed`. A case with no outcome checks is
  `unverified` ("no business assertion"). Host-reported checks can never make it `accepted` (see §9, Q5).

### 4.2 Additive changes to existing models (all optional, so old records load)

| Model | Change | Phase |
|---|---|---|
| `TestCase` | `outcome_checks: list[OutcomeCheck] = []`. Scenario metadata goes in the existing `context` (`scenario_id`, `process_id`, `process_step_ids`, `actor_id`, `scenario_kind`, `depends_on_case_ids`). New `origin` value `business_process`. | 2-3 |
| `TestRun.summary` | `business_acceptance: {accepted, rejected, unverified, blocked, verdict}` (it's a dict, so no schema change) | 3 |
| `Defect` | `process_id`, `process_step_id`, `scenario_id`, `business_outcome_id` (all `None` by default) | 4 |
| `Hypothesis` | `classification: confirmed_defect|probable_defect|environmental|test_data|permission|unverified_hypothesis` (default from status) | 4 |
| `EvidenceKind` | none needed (outcome checks are `EXECUTION` evidence; DB results stay masked records, not artifacts) | — |

Note: `Strict` forbids extra fields, so **older code cannot read records written by the new code** (same as
schema v3: downgrade not supported).

### 4.3 Schema v4 (Phase 1, extended in Phase 3)

`CREATE TABLE IF NOT EXISTS`, nothing existing altered, `_migrate()` stays idempotent, `stats()` gets the counts:

| Table | Key columns | data |
|---|---|---|
| `business_actors` | id, app_id, name (unique per app) | `BusinessActor` |
| `business_processes` | id, app_id, name, status, version | `BusinessProcess` (each version a row, latest by version) |
| `business_outcomes` | id, run_id, test_case_id, verdict | `BusinessOutcome` (Phase 3) |

Repository Protocol gets `save/get/list_actor(s)`, `save/get/list_process(es)` (+ `process_versions`) and
`save/list_business_outcomes(run_id)`. Migration tests cover v3 → v4 and v2 → v4.

## 5. Phase plan with file-level change list

Each phase ends with: full suite + ruff + MCP schema test + a phase report, then a pause for your approval.

### Phase 1: Business Process Intelligence

| File | Change |
|---|---|
| `business/__init__.py`, `business/models.py` | New: models in §4.1 (except outcomes) and validators |
| `business/process.py` | New `BusinessProcessEngine(ctx)`: `register_actor`, `propose_process` (host/human input; validates every screen/component/rule/workflow/actor id against the app; refuses dangling refs; stores a new version with content hash), `derive_from_workflow(workflow_id)` (one step per navigation edge, `screen_id`, `rule_ids` from rules on that screen and matching WORKFLOW_TRANSITION rules; status `inferred`; actor `unknown` unless given; `changes_business_state=None`), `get_process` (includes a Mermaid flowchart + state diagram and a fact/inference breakdown), `list_processes` |
| `knowledge/repository.py`, `knowledge/sqlite_repo.py` | Protocol methods, tables, v4 migration, `stats()` |
| `server.py` | `Services.processes`; tools (below); resource `qa://processes/{app_id}` |
| `scripts/gen_tool_docs.py`, `docs/tools.md` | New "Business processes" group |
| `tests/unit/test_business_process.py` | Models/validators, derive, propose, ref validation, versioning, fact vs inference, migration |
| `tests/integration/test_mcp_server.py` | New tools are registered, have schemas and annotations, and are audited |
| `docs/business-intelligence/README.md`, `docs/architecture.md` | User guide, layer + data model update (and fix the stale tool count) |

Tools: `register_business_actor` (RECORDING), `list_business_actors` (READ_ONLY),
`propose_business_process` (RECORDING), `derive_business_process` (RECORDING, from a workflow),
`get_business_process` (READ_ONLY), `list_business_processes` (READ_ONLY).

### Phase 2: Business Scenario Intelligence

| File | Change |
|---|---|
| `business/scenarios.py` | New `ScenarioPlanner(ctx, execution, nl, bugs, submissions)`. Per kind it **reuses** existing generators: positive = the process steps in order, values from `forms.build_form_values`; negative/boundary = `BugHunterEngine` probes and `SubmissionEngine` boundary variants on the screens of the process steps; role/authorization/maker-checker = from `forbidden` permissions and `forbidden_actor_ids` on transitions (the expectation is a refusal); state transition = every declared transition plus invalid ones (e.g. approve a *Rejected* item); cross-module = steps whose `module` differs; duplicate submission = repeat a submit segment, expecting rejection (explicit scenario, never a retry); failure/recovery = navigate away or reload mid-process, then expect a consistent state. Each scenario carries objective, actor/role, preconditions, test data needs (secret **names** only), steps, expected business outcomes (`outcome_checks`), verification points, required evidence and risk class (from step state change, money/permission rules, transition count). Multi-actor scenarios become **ordered cases in one plan** (one case per actor segment, so a fresh context per actor). |
| `engines/execution.py` | (a) **Safety fix**: an explicitly `destructive` step needs approval even with no keyword match (approval reason "flagged state-changing step"). (b) **Case dependency**: a case whose `context.depends_on_case_ids` contains a case that did not pass is recorded `blocked` ("dependency not met"), never run. For host-mediated runs, the action requests carry the dependency and `record_step_result` refuses PASSED for a case whose dependency failed. |
| `server.py` | Tool `generate_business_scenarios(process_id, kinds?, max_per_kind?)` (RECORDING, returns a `planned` plan id). It runs nothing. |
| `tests/unit/test_business_scenarios.py` | Every scenario kind, required fields, no invented POM names, multi-actor ordering, state-changing → approval, keyword-free "Approve" still needs approval, dependency blocking |
| docs | README section, `workflows.md` example |

Process steps with `changes_business_state` True **or unknown** generate `destructive=True` steps, so any plan
that submits, approves or rejects needs a person's `coded-qa approve`.

As implemented, Phase 2 differs from this plan in these points:

* `ScenarioPlanner(ctx, execution, bugs)`: negative and boundary scenarios reuse `BugHunterEngine.negative_cases`
  (extracted from `generate_negative_scenarios`, behaviour unchanged). `SubmissionEngine` and the NL engine are not
  used: the bug hunter's probes already include boundary-valid values, and process steps map to observed components
  directly.
* `outcome_checks` are not added to `TestCase` yet. Expected outcomes are scenario text (`expected_outcomes`,
  `verification_points`) until Phase 3 adds machine-checkable outcome checks. No business expectation is turned into
  a UI assertion.
* Scenarios are not stored in a table; the plan's cases carry the scenario metadata in `context`.
* State-transition scenarios skip a step attempted right after itself (the duplicate-submission scenario covers that).
* `record_step_result` also refuses a PASSED report while a dependency is still pending (`dependency_pending`), and a
  run selection without its dependencies is refused (`dependency_not_selected`).

### Phase 3: Business Outcome Validation (critical)

| File | Change |
|---|---|
| `business/outcomes.py` | New `OutcomeValidator(ctx)`, registered as an `ExecutionEngine.case_hooks` entry (like `SubmissionEngine.learn`) so it can never change the step outcome. Per check: `ui` → the mapped assertion step result (independently verified only from direct engines); `database` → `run_readonly_query` on an allow-listed `CODED_QA_APP_DB_PATHS` file, compared with `expect` (Decimal, tolerance); `api_har` → the case's stored HAR artifact (verified hash) for request/response status; `backend_log` → the case's backend-log artifact window; `host` → accepted as `host_reported`. Unavailable source → check `blocked`/`unverified` with the reason (`source_not_configured`, `artifact_missing`, `engine_cannot_verify`). Writes one `BusinessOutcome` per case and `run.summary.business_acceptance`; updates process/step/transition status only from `accepted`/`rejected` at `independently_verified`. |
| `engines/execution.py` | `_finish_run` result includes `business_acceptance` next to `outcome`/`pass_basis` (additive: `outcome` and `pass_basis` keep their current meaning, so existing callers and tests are unaffected) |
| `engines/nl_testing.py` | `generate_execution_report` shows *Execution outcome* and *Business acceptance* as separate sections |
| `server.py` | `verify_business_outcome(run_id)` (RECORDING: re-evaluates, for example after a DB became reachable), `record_business_check_result` (RECORDING, host-reported, always `host_reported`), `get_business_acceptance(run_id)` (READ_ONLY) |
| `tests/unit/test_business_outcomes.py` | Each required case below |
| `tests/integration/test_business_maker_checker.py` | Synthetic maker-checker app (`http.server` + SQLite file, inside `tests/`) driven by Playwright |

As implemented, Phase 3 differs from this plan in these points:

* Checks live in `TestCase.context["outcome_checks"]`, not in a new `TestCase` field: a new field would change the
  content hash of every stored plan, and `knowledge.models` would have to import `business.models`.
* Checks are declared once, on the process steps' postconditions (`Condition.check`), filled with the scenario's own
  data (`{field:NAME}`, `{token}`, `{marker}`) and inverted for steps a scenario expects to be refused.
* `OutcomeValidator` is a new `ExecutionEngine.finish_hooks` entry, not a `case_hooks` entry: scenario and run
  verdicts need every case. It runs after the run is saved as executed and cannot change its outcome; a failing hook is
  reported in `finish_hook_errors`.
* An unavailable source makes a check `unverified` (`source_not_configured`, `artifact_missing`, `artifact_corrupt`,
  `query_failed`, `awaiting_host`, `not_independently_verified`); `blocked` is kept for a case that was not reached.
* The schema stays version 4: `business_outcomes` is created when the database is opened (`CREATE TABLE IF NOT
  EXISTS`), with no data migration.
* The evidence recorder keeps a passing case's HAR / backend log when one of its checks needs them.
* To let the direct-engine end-to-end test find the maker's item, Q3's "then search" is implemented: an observed
  search field on the entry screen plus the observed control of the navigation edge. `forms.click_step` now targets a
  link control by role `link` (it always used `button`).
* Checks are evaluated once, after the run, so intermediate states a later case changes can't be checked (documented).

Required tests (from your brief): all steps passed but no business assertion → `unverified`; UI passed but the
expected record is missing in the DB → `rejected`; wrong status transition → `rejected`; wrong financial amount
(Decimal mismatch beyond tolerance) → `rejected`; everything verified → `accepted`; verification source not
configured → `unverified`/`blocked`, never `accepted`; a host-reported check alone → never `accepted`; existing
run results and reports unchanged for cases without outcome checks.

### Phase 4: Evidence-driven Bug Investigation

| File | Change |
|---|---|
| `engines/bug_hunter.py` | `create_defect_report` fills the optional `process_id/process_step_id/scenario_id/business_outcome_id` from the case context and outcome; a `rejected` business outcome with passing steps becomes a defect of category `business` (expected vs actual from the checks) |
| `investigation/analysis.py` | New facts/findings: failed outcome checks (expected vs observed, refs to the outcome record), the process step that failed, linked rules |
| `investigation/rootcause.py` | New deterministic rules: `business_outcome_mismatch`, `permission_signal` (401/403 in HAR, refusal text for an actor), `test_data_signal` (duplicate/unique/validation messages), `environment_signal` (5xx clusters, connection errors, capture issues, setup failure). Classification is derived, never declared: `confirmed_defect` only when the existing `confirmed` criteria hold; `probable_defect` = `supported` with a business mismatch; `environmental`/`test_data`/`permission` = supported by their signal rules; everything else `unverified_hypothesis`. Host hypotheses stay capped at `supported`. |
| `investigation/models.py`, `investigation/report.py` | `classification` field; a report section "Business context" (process, step, actor, expected vs actual business outcome) |
| tests | Classification per category, no confirmed defect without evidence, host input cannot raise classification |

No new tools: `start_bug_investigation` / `analyse_root_cause` / `export_investigation_report` return the
extra data.

As implemented, Phase 4 differs from this plan in these points:

* The four `Defect` fields are optional and stored in the existing JSON column; no migration.
* Analysis findings cite the business outcome through a new `EvidenceRef` type `outcome` (validated: the outcome must
  belong to one of the investigation's runs). An independently verified rejection counts as evidence kind
  `business_<source>`, so a database check and a HAR check are two independent kinds.
* "Business context" is a subsection of report section 4 (original failure), not a 13th section, so the fixed
  12-section report and its consumers are unchanged.
* A business defect has passing steps, so the step-based reproduction verdict would always say "not reproduced". The
  replay therefore carries the case's outcome checks (step ids re-mapped) and is judged on its own business outcome
  (`reproduction.business_evaluation`). The replay omits process/scenario keys so it never moves a process status.
* `probable_defect` is earned only by `business_outcome_mismatch` at `supported`; other rules earn
  `confirmed_defect` only at `confirmed`. When several classifications are earned the strongest wins (order:
  confirmed_defect, probable_defect, permission, test_data, environmental) and the rest are returned as
  `competing_classifications`, which the report lists as a risk.
* `permission_signal` is suppressed for a case that expects a refusal, since the refusal is the expected result.

### Phase 5: Unified QA interface

No UI framework exists. Recommendation: extend the MCP surface and the reports, not a second interface:
resources `qa://processes/{app_id}`, `qa://process/{id}` (Mermaid flow + state diagram), `qa://acceptance/{run_id}`;
prompts `business_process_discovery` and `business_scenario_testing`, which chain the discovery → process →
scenarios → execute → acceptance → investigate tools; optionally one self-contained static HTML dashboard per
application, written to the data dir (no server, no JS dependencies). Decision needed (§9, Q4).

As implemented, Phase 5 differs from this plan in these points:

* Resource URIs: `qa://processes/{process_id}`, `qa://runs/{run_id}/acceptance` and
  `qa://applications/{app_id}/business-report` (the existing `qa://applications/{app_id}/processes` lists processes).
* A third prompt, `business_failure_investigation`, chains the Phase 4 investigation tools.
* One new tool, `export_business_report`, writes the application report (Markdown, JSON, optional HTML); resources
  never write files.
* The run-acceptance Markdown moved from the execution report engine into `business/report.py`
  (`acceptance_lines`) so the execution report and the resource share one implementation; the output is unchanged.
* The HTML page shows tables only; Mermaid needs a script to render, so diagrams stay in the Markdown process view.

## 6. MCP tool impact and backward compatibility

- **New tools:** 6 in Phase 1, 1 in Phase 2, 3 in Phase 3, none in Phase 4, 1 in Phase 5. No existing tool is renamed, removed or changes its
  input schema. Tiers: recording/read tools use `discovery`; nothing new uses `execution` except through the
  existing `execute_test_plan`.
- **Result shapes:** only additive keys (`business_acceptance`, `classification`, business context).
- **Behaviour changes that existing users will notice:** (1) the Phase 2 safety fix: a plan with an explicitly
  flagged destructive step and no keyword match now asks for approval (stricter, intended); (2) case dependency
  blocking applies only to cases that declare `depends_on_case_ids` (none do today).
- **Storage:** schema v4 additive. v2/v3 databases migrate in place; downgrade not supported.
- **Risks:** `Strict` models with new optional fields are fine for reads of old data. The risk is the reverse
  direction (old code, new data). `case_hooks` already swallow and report hook errors, so a validator bug can't
  lose a run outcome. That is the reason for using it.

## 7. Safety and approval design

- Every execution still goes through `start_run`: test environment only (`TEST_ENVIRONMENTS`, includes `uat`),
  execution permission mode, allow-listed hosts, plan tamper hash.
- Steps that change state, or might (`changes_business_state` True **or unknown**), are destructive → CLI approval
  bound to the plan hash. Maker-checker approvals, submissions and duplicate-submission scenarios are never run
  unapproved.
- No automatic retry of any run; duplicate-submission is an explicit, approved scenario. No automatic cleanup or
  reversal: `cleanup_procedure` is documentation for a person.
- DB checks: read-only SQLite authorizer, allow-listed files only, masked output, bounded rows. API checks use
  captured HAR (no new outbound traffic) unless you approve direct GET checks (§9, Q2).
- Credentials only as `${secret:NAME}` references on actors; values never stored, returned or logged.

## 8. Test strategy

| Layer | What |
|---|---|
| Unit | Models/validators (fact vs inference, verified needs evidence), process derive/propose/versioning, ref validation, scenario generation per kind, approval gating, dependency blocking, outcome evaluation per source (Decimal, tolerance, missing source), classification rules, redaction of observed DB values |
| Migration | v2 → v4 and v3 → v4 in place; idempotent re-open; `stats()` |
| Integration | MCP registration, schemas, annotations, audit + masking for every new tool; end-to-end maker-checker with Playwright against a synthetic app (`tests/`), including: happy path accepted; maker approves own → refused and `accepted` as a negative expectation; approve a rejected item → refused; duplicate submission; invalid amount; missing mandatory; unauthorized access; approval succeeds but downstream record missing → `rejected` and a business defect |
| Regression | Full existing suite and ruff after every phase |

The loan scenario lives only in `tests/` fixtures and an `examples/` JSON. Framework code stays domain-neutral.

## 9. Decisions needed from you

| # | Question | Recommendation |
|---|---|---|
| Q1 | Which databases does your UAT use? Only SQLite is readable today. | v1: SQLite read-only + HAR + backend log + UI. Other databases report `unverified: source_not_configured`. Add a driver (e.g. Postgres via `psycopg`, read-only transaction) later as an opt-in extra if you need it. |
| Q2 | Allow the server to make direct **GET** API calls to verify outcomes (allow-listed host, secret-ref auth)? | Not in v1: verify from captured HAR (Playwright) and DB. It adds no new network access. |
| Q3 | How does the checker find the maker's record? | v1: unique per-scenario test data (existing token generator) and search/list by it. Later, if needed, a `capture` step that stores a value for later cases. |
| Q4 | Phase 5 surface | MCP resources + prompts + Markdown/Mermaid reports, optional static HTML. No separate web app. |
| Q5 | Host-reported outcome checks | They count as `unverified` (recorded as `host_reported`), never `accepted`. This matches how rules work today. |
| Q6 | Phase 2 safety fix (explicit `destructive` flag always needs approval) is a behaviour change. | Do it; it closes a real gap. |
