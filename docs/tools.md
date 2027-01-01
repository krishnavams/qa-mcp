# MCP tool reference

_Generated from the running server by `scripts/gen_tool_docs.py`._

Every tool returns `execution_state` and `message`. Tier `discovery` tools never act on the application; `execution` tools need `CODED_QA_PERMISSION_MODE=execution`.

## Engine 16 — Zero-Touch Application Learning

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `register_application` | discovery | `name`*, `base_url`*, `environment`, `description` | Register (or update) an application under test. Refuses production-looking or non-allow-listed hosts. |
| `list_applications` | discovery | — | List registered applications. |
| `explore_application` | discovery | `app_id`*, `start_url`, `max_screens`, `include_form_submissions` | Start zero-touch exploration. Returns observation action requests for the host's browser/vision tools; report each screen with record_screen_observation. Destructive controls are never followed. |
| `record_screen_observation` | discovery | `app_id`*, `observation`*, `run_id`, `pending_id`, `from_screen_id`, `via_action` | Store what a host tool observed on one screen (fields, controls, messages, screenshot path). Within an exploration run, returns the next action requests. Also report, when visible: each field's and button's form or section (`form`), header/nav/footer placement (`region`), `tables`, `dialogs` and `messages`; the feature graph is built from them. |
| `record_navigation` | discovery | `app_id`*, `from_screen_id`*, `to_screen_id`*, `action`*, `source_tool`*, `evidence_path` | Record an observed transition between two known screens. |
| `get_application_map` | discovery | `app_id`* | Navigation map (screens, edges, Mermaid diagram) built from observed transitions. |
| `discover_workflows` | discovery | `app_id`*, `max_depth` | Derive end-to-end workflows from the navigation graph (status 'inferred' until executed). |
| `get_application_inventory` | discovery | `app_id`* | Inventory of screens, fields, controls, workflows, rules and linked POMs. |
| `index_existing_poms` | discovery | `directories` | Read existing Page Object classes (ast, read-only) and link them to observed screens. |
| `generate_component_definitions` | discovery | `app_id`*, `screen_id` | Structured component definitions (locators, vision descriptions, constraints, existing POM members) and a hand-off request to the existing POM generator skill for screens without a POM. |

## Engine 17 — AI Business Logic Discovery

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `discover_business_rules` | discovery | `app_id`*, `screen_id` | Derive mandatory/length/format/range/allowed-value/transition rules from observations, each with evidence, confidence and status (observed or inferred — never verified without an executed probe). |
| `propose_business_rule` | discovery | `app_id`*, `statement`*, `rule_type`*, `rationale`*, `confidence`*, `screen_id`, `fields` | Store a rule hypothesised by the host AI. Always stored as 'inferred' with confidence capped at 0.6. |
| `analyze_field_dependencies` | discovery | `app_id`*, `screen_id`*, `max_probes` | Plan probes that change one controlling field (no submit) and re-observe, to find dependencies. |
| `record_dependency_probe` | discovery | `app_id`*, `screen_id`*, `field`*, `value`*, `observation`* | Report the observation after a dependency probe; differences become observed dependency rules. |
| `analyze_input_combinations` | discovery | `app_id`*, `screen_id`* | Allowed and invalid input combinations for a form, derived from observed constraints and rules. |
| `verify_business_rules` | execution | `app_id`*, `rule_ids`, `approval_id` | Build executable probes for rules and start a run (execution mode). Rules become verified/refuted only when the host reports the probe steps. |
| `list_business_rules` | discovery | `app_id`*, `status` | List business rules with evidence, confidence and verification status. |
| `map_workflow_transitions` | discovery | `app_id`* | Screen state machine from observed navigation, with the rule status of each transition. |

## Engine 18 — Autonomous Bug Hunter

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `generate_exploratory_scenarios` | discovery | `app_id`*, `limit` | Risk-ranked exploratory charters (double submit, validation exploration, mid-flow back/refresh) as a plan. |
| `generate_negative_scenarios` | discovery | `app_id`*, `screen_id`*, `include_security`, `limit`, `execute`, `approval_id` | Negative and boundary test cases from observed field constraints. execute=true also starts a run (requires execution mode). |
| `generate_valid_submission_tests` | discovery | `app_id`*, `screen_id`*, `variants`, `max_cases`, `execute`, `approval_id` | Full valid-form submissions built from everything known about the screen (attributes, discovered rules, cross-field and dependency rules), asserting the form is accepted. Variants: full (every field), minimal (mandatory only), choice (one per dependency choice, revealed fields filled), boundary (largest allowed values). When the run finishes, an accepted form verifies the submit transition; a rejected one turns its messages into observed rules (e.g. an unmarked mandatory field, a uniqueness check). execute=true also starts a run (execution mode; destructive submits need approval). |
| `detect_ui_anomalies` | discovery | `app_id`*, `screen_id`, `observation`, `record_defects` | Detect console errors, failed requests, technical error text, label problems and inconsistent validation messages in observations. Findings are suspected, not confirmed. |
| `analyze_test_failures` | discovery | `run_id`, `app_id` | Classify and cluster failures (locator, timeout, environment, assertion, application error…) and flag flaky tests from history. |
| `create_defect_report` | discovery | `run_id`*, `step_id` | Reproducible defect report (steps, expected, actual, screenshots, logs) from a failed executed step. Status becomes 'reproduced' only when a second run fails with the same signature. |
| `list_defects` | discovery | `app_id` | List defects with status (suspected/reproduced/…) and report paths. |

## Engine 19 — Natural Language Testing

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `understand_test_instruction` | discovery | `instruction`*, `app_id` | Parse a natural-language test into steps, matched fields/POM members, ambiguities and destructive terms. |
| `generate_test_plan` | discovery | `app_id`*, `instruction`*, `steps`, `include_negative`, `include_security` | Generate a plan with positive and negative/boundary cases, mapped to host tools and existing POM members. Returns state 'planned' — nothing is executed. |
| `execute_test_plan` | execution | `plan_id`*, `test_case_ids`, `approval_id`, `change_id` | Start a run for a plan (execution mode only). Returns host action requests; destructive plans return 'requires_approval' until a person approves locally. |
| `record_step_result` | execution (reporting) | `run_id`*, `step_id`*, `status`*, `source_tool`*, `actual`, `error`, `screenshot_path`, `log_excerpt` | Report the real outcome of one executed step. The run becomes 'executed' when every step is reported. |
| `get_run_status` | discovery | `run_id`* | Current state of a run and per-step statuses. |
| `generate_execution_report` | discovery | `run_id`* | Markdown + JSON execution report (pending steps are shown as pending, never as passed). |
| `run_existing_tests` | execution | `test_ids`*, `change_id` | Prepare a run of existing automated tests through the host's execution tool (the project's own runner). |
| `ingest_test_results` | execution (reporting) | `run_id`*, `junit_path` | Ingest JUnit XML written by the project's runner; updates test history for regression learning. |

## Engine 20 — Autonomous Regression Brain

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `analyze_git_changes` | discovery | `repo_path`*, `base`, `head` | Read-only git diff analysis (files, churn, renames, commits). |
| `map_test_dependencies` | discovery | `repo_path`* | Static import graph of the repo: test→module, test→POM and POM→screen dependencies. |
| `identify_impacted_components` | discovery | `change_id`* | Modules, POMs, screens, test files and stored UI test cases affected by a change set. |
| `calculate_regression_risk` | discovery | `change_id`* | Per-file and overall regression risk with explained factors. |
| `recommend_regression_tests` | discovery | `change_id`*, `max_tests`, `time_budget_s` | Select and prioritise tests using impact, history and failure associations learned from past runs. |
| `generate_regression_report` | discovery | `change_id`* | Markdown regression report: risk, recommendations and executions linked to the change. |

## Defect evidence

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `get_defect_evidence` | discovery | `defect_id`*, `kinds`, `run_id`, `include_text`, `max_chars` | Evidence of a defect across all its executions: artifact metadata (kind, SHA-256, size, path, captured by, re-verified status) grouped by run. `include_text` adds masked text of logs/DOM/metadata. |
| `get_artifact_manifest` | discovery | `run_id`*, `test_case_id`, `verify` | Manifest of the stored artifacts of a run (or one test case): hashes, sizes, MIME types, provenance, capture issues and, unless `verify` is false, a fresh integrity check of every file. |
| `export_defect_evidence_zip` | discovery | `defect_id`*, `kinds` | Write a ZIP (artifacts of every execution, manifest, defect report, completeness) to the data directory's exports folder. Files are re-verified first; nothing is uploaded anywhere. |
| `ingest_evidence` | execution (reporting) | `run_id`*, `test_case_id`*, `items`*, `defect_id` | Report evidence the host produced (video, trace, screenshot, logs, HAR...) for a test case of a run. Files must be under an allowed root; each is copied, hashed, type- and size-checked (text/HAR/traces are redacted) and stored with provenance 'host'. Give `defect_id` to attach them to an existing defect. |
| `check_evidence_completeness` | discovery | `run_id`, `test_case_id`, `defect_id` | Which evidence kinds were captured for a defect, run or test case, and why each other kind is absent (unsupported by the engine, disabled by configuration, not supplied by the host, or genuinely missing). |
| `get_evidence_storage_report` | discovery | — | Evidence storage usage (indexed and on-disk bytes, quota, per kind and run) and the retention settings. |
| `cleanup_evidence` | discovery | `dry_run` | Apply the retention policy (heavy artifacts of passing tests, expired failed-test evidence). Dry run by default. Never removes evidence referenced by a defect; reports bytes freed and what was protected. |

## Bug investigation

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `start_bug_investigation` | discovery | `defect_id`*, `run_id`, `test_case_id` | Start (or resume the open) investigation of a defect and analyse its stored evidence: verified inventory, chronological timeline and findings classified as observed_fact / inference / unknown, plus missing evidence and its impact. Read-only: nothing is executed. Defaults to the defect's latest occurrence. Evidence content is never treated as a root cause. For a defect raised from a rejected business outcome, `business_context` gives the process, scenario, actor and rejected checks. |
| `get_investigation` | discovery | `investigation_id`*, `include_findings` | An investigation's state, resume point, event history and (optionally) its latest analysis: findings with their evidence references, missing evidence, occurrence comparison. |
| `get_investigation_timeline` | discovery | `investigation_id`*, `offset`, `limit` | The chronological timeline of the latest analysis (steps, HAR requests, backend log lines, capture issues). Entries from sources with no trustworthy time are listed separately as `untimed`, never guessed into the order. |
| `plan_bug_reproduction` | discovery | `investigation_id`*, `new_attempt` | Plan a safe reproduction of the defect (nothing runs): preconditions, environment and test-data requirements, ordered actions, expected result, failure indicators, evidence to collect, and a per-step assessment of whether it could change business state. Anything not demonstrably read-only requires a person's approval (`coded-qa approve <id>`); there is no tool that approves. |
| `run_bug_reproduction` | execution | `investigation_id`*, `approval_id` | Execute the planned reproduction (execution mode, test environments only) as a separate run with a fresh browser context and its own evidence package. Steps that are not demonstrably read-only need `approval_id`. Outcome: reproduced | not_reproduced | inconclusive | blocked | setup_failed. Never retried automatically; calling again resumes or returns the recorded result. |
| `declare_failure_signals` | discovery | `app_id`*, `classification`*, `phrases`, `codes`, `note`, `remove_ids` | Declare what one application's messages or error codes mean, for applications whose wording the built-in signal rules do not know (other words, other languages, own error codes). Root-cause analysis then raises its permission_signal / test_data_signal / environment_signal rule when trusted evidence contains one; HTTP status codes from the HAR are read as numbers and need no declaration. A signal never classifies a failure by itself and never outranks a defect classification. Returns every signal declared for the application. |
| `analyse_root_cause` | discovery | `investigation_id`*, `host_hypotheses` | Rank evidence-backed root-cause hypotheses for an investigation. Read-only and deterministic (no model is called). Each hypothesis has supporting and contradicting evidence references, missing evidence, a confidence with its explanation, a next diagnostic action and a status (unverified | supported | rejected | confirmed). `confirmed` needs every explicit criterion (reproduced in an isolated run, two independent evidence kinds, correlation with the failing step, no contradiction) and is never given to a host-proposed hypothesis. `host_hypotheses` (max 10) is optional untrusted input: each item is {description, supporting_refs[], contradicting_refs[], next_action?}; every reference is validated, quoted identifiers must literally appear in the cited evidence, and status/confidence cannot be set by the host. The result also classifies the failure (confirmed_defect | probable_defect | environmental | test_data | permission | unverified_hypothesis) from the strongest server hypothesis; host hypotheses never set it. |
| `generate_regression_test` | discovery | `investigation_id`*, `host_test` | Propose a Python/Pytest regression test for a diagnosed investigation. Proposal-only: it is stored, never written into a repository, committed or overwritten. Code uses only names discovered in the configured POM/test directories (POM classes, locator keys, conftest fixtures); anything that cannot be grounded is listed under `limitations` and left as `# NOT GENERATED`; literal and secret values are never emitted. A ready proposal needs a person's approval (`coded-qa approve <approval_id>`), bound to its content hash. `host_test` ({code, title?}, max 20 KB) is optional untrusted input: it must parse, may not import os/sys/subprocess/network modules or call eval/exec/open, may not contain secret-like text, and any POM/fixture name that was not discovered keeps it from approval. |
| `verify_regression_test` | execution | `investigation_id`*, `approval_id`*, `run_approval_id`, `new_attempt` | After the operator changed the system under test (outside QA-MCP), replay the recorded recipe through the existing engine (execution mode, test environments only) and compare the ORIGINAL, REPRODUCTION and VERIFICATION executions. Needs `approval_id`: the approved test proposal (hash must still match). If a step is not demonstrably read-only, the verification run's plan needs its own approval (`run_approval_id`). Verdict: still_reproducible | not_reproducible_after_change | inconclusive | blocked. A pass only counts as not_reproducible_after_change when the same recipe was shown to fail first and the server itself established the pass. The approved test code is not executed; the application is never modified. `new_attempt` starts another verification after a previous one finished. |
| `export_investigation_report` | discovery | `investigation_id`* | Export the developer report for an investigation as Markdown and structured JSON, with these sections: defect, investigation, environment, original failure, evidence inventory, chronological timeline, reproduction outcome, root-cause hypotheses, supporting and contradicting evidence, regression-test proposal, verification outcome, remaining risks and unanswered questions. Built only from stored records; it shows each hypothesis, proposal and verdict at its recorded status and says what is still unknown. Both files are stored through the evidence store (hashed, linked to the defect); a changed investigation gets a new version and earlier exports are kept. The investigation itself is not changed. |
| `export_fix_brief` | discovery | `investigation_id`* | Export a masked Markdown + JSON fix brief for any coding agent: classification, expected vs actual, server-observed facts, unknowns, proposed regression test, and the red -> fix -> green verify_regression_test loop. |

## Self-healing locators

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `propose_locator_heal` | discovery | `app_id`*, `screen_id`*, `broken_selector`*, `target_description`*, `expected_role`, `expected_label`, `limit` | Propose self-healing locator replacements from observed screen components with read-only POM patch previews. Never edits your repository; proposals start 'inferred' (confidence capped at 0.6) until verified. |
| `record_locator_heal_outcome` | discovery | `app_id`*, `proposal_id`*, `status`*, `note` | Record the outcome of a locator-heal proposal. Host reports stay 'host_reported' and never promote a proposal to 'verified' without independent server execution. |
| `verify_locator_heal` | execution | `app_id`*, `proposal_id`* | Independently verify a proposed replacement locator on the live page using a direct browser engine (execution mode, test environments only; requires playwright or selenium). |
| `list_locator_heal_history` | discovery | `app_id`*, `limit` | Audit trail of locator-heal proposals and outcomes for an application. |

## Visual and accessibility audits

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `compare_visual_baseline` | discovery | `app_id`*, `screen_id`*, `image_path`*, `threshold`, `save_baseline`, `mask_regions` | Compare a screen PNG against its stored visual baseline (pure-Python pixel diff with optional rectangular mask_regions for dynamic content; SHA-256 fallback for unsupported PNG encodings). Set save_baseline=true to store or replace the baseline explicitly. |
| `audit_accessibility` | discovery | `app_id`*, `screen_id`* | Run a deterministic static WCAG audit on a screen's stored observation (labels, accessible names, duplicate field names, headings, document title). Clearly distinguished from a live axe-core browser scan. |

## Release readiness gate

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `assess_release_readiness` | discovery | `repo_path`*, `base`, `head`, `app_id`, `run_limit` | PR / diff-driven Release Readiness Gate. Combines read-only git diff, regression risk, impacted screens and business processes, latest scenario verdicts and blocking defects into a Go / Conditional Go / No-Go / Insufficient Evidence card (Markdown + JSON). |

## Feature taxonomy and incremental graph

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `build_feature_graph` | discovery | `app_id`*, `home_screen_id`, `feature_hints` | Build or incrementally update the app's feature taxonomy & Home->Feature graph under <data_dir>/graph/ (e.g. .qa-mcp/graph/). Untouched modules, features, screens and components are preserved verbatim; removed items are marked 'stale' instead of deleted; every change bumps the version and saves JSON/MD/Mermaid. |
| `upsert_feature_node` | discovery | `app_id`*, `feature_name`*, `module`, `screen_ids`, `component_ids`, `description`, `tags` | Add or update a single feature node in the incremental feature graph without changing any untouched module, feature, screen, or component. |
| `get_feature_path` | discovery | `app_id`*, `feature_query`* | Return a feature's taxonomy breadcrumb, shortest observed navigation path from Home, and every linked component's full definition plus how to get/locate it (locators, page URL, POM ref, Home path). Refreshes the graph first and writes this feature's own JSON/Markdown/Mermaid graph under <data_dir>/graph/features/. |

## Workspace storage and memory

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `get_storage_layout` | discovery | — | Report the .qa-mcp (or configured data_dir) folder layout: sizes/counts for proofs (HAR, screenshots, videos, traces, logs), SQLite memory, memory snapshots, feature graph, reports, and .gitignore status. |
| `export_memory_snapshot` | discovery | `app_id`* | Write a masked JSON + Markdown memory snapshot of an application into <data_dir>/memory/. |

## Business process intelligence

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `register_business_actor` | discovery | `app_id`*, `name`*, `role`*, `origin`*, `confidence`*, `description`, `permissions`, `forbidden`, `login_ref` | Register (or update, by name) a business actor with the actions they may and must not take. Stored as 'inferred': permissions are expectations until a scenario shows the application enforcing them. |
| `list_business_actors` | discovery | `app_id`* | Business actors of an application, with permissions, forbidden actions and status. |
| `propose_business_process` | discovery | `app_id`*, `process`*, `origin`*, `confidence`*, `rationale`*, `process_id` | Store an end-to-end business process: actors, ordered steps (linked to observed screens, components, navigation edges, workflows and rules by id), pre/postconditions, business states and transitions. Every reference must exist in the application. Stored 'inferred'; a new version is kept when the content changes. |
| `derive_business_process` | discovery | `app_id`*, `workflow_id`*, `name`, `actor` | Turn a discovered workflow into a candidate business process: one step per observed transition, linked to its screen, controls, edge and rules. The navigation is observed; actors, states and the business outcome are not, and are listed as unknowns. Refine it with propose_business_process. |
| `get_business_process` | discovery | `process_id`*, `version` | A process (latest or given version) with observed facts kept apart from unverified claims, open questions, dangling references, and Mermaid flow and state diagrams. |
| `list_business_processes` | discovery | `app_id`*, `status` | Business processes of an application (latest versions). |

## Business scenario intelligence

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `generate_business_scenarios` | discovery | `process_id`*, `kinds`, `max_per_kind`, `version` | Plan business test scenarios from a stored process: positive, negative, boundary, role-based, maker-checker, state transition, cross-module, duplicate submission, failure/recovery and authorization. Each actor segment is its own test case, and later segments depend on earlier ones. State-changing steps are flagged, so running the plan needs a person's approval. Returns a planned plan id and the scenarios (objective, actors, preconditions, test data needs by secret name, expected outcomes, verification points, evidence, risk, limitations) plus the kinds that could not be built and why. The planning and its reasons are stored for the business report, also when nothing could be built. Nothing is executed. |

## Business outcome validation

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `verify_business_outcome` | discovery | `run_id`* | Decide (again) the business outcome of a finished run from its outcome checks: read-only queries of an allow-listed SQLite file or configured PostgreSQL database, the captured HAR and backend log, UI assertions and host checks. Each case is accepted (every required check independently verified), rejected, unverified (no check, source not configured, evidence missing, only host-reported) or blocked (the step under test was never reached). The execution outcome is reported separately and is never taken as acceptance. Updates the process, step and transition status from independently verified evidence only. |
| `record_business_check_result` | discovery | `run_id`*, `test_case_id`*, `check_id`*, `verdict`*, `observed`, `note` | Report the result of a 'host' outcome check (one the server cannot observe itself). Stored as host_reported: a rejection rejects the case; an acceptance leaves it unverified, never accepted. |
| `get_business_acceptance` | discovery | `run_id`* | The execution outcome and the business acceptance of a run, side by side, with every check's expected and observed value, verification level, reason and evidence. |

## Business QA reports

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `export_business_report` | discovery | `app_id`*, `html`, `run_limit` | Application-wide business QA report, written to the server's data directory as Markdown and JSON (and optionally static HTML): each process with its status and verified claims, scenario coverage by kind (planned, evaluated, the latest stored verdicts, kinds never evaluated, and kinds not planned with the planner's stored reason or "never requested"), and the business defects with their investigation classification, and what changed since the previous export (counts, latest verdicts, process statuses). Each export also keeps a small snapshot under reports/history (the newest 100 per application). Reads stored records only; nothing is executed or re-evaluated. |

## Administration

| Tool | Tier | Parameters | Description |
|---|---|---|---|
| `get_server_status` | discovery | — | Configuration, integration readiness (host profile, skills, POM dirs) and knowledge-base counts. |
| `list_pending_approvals` | discovery | — | Approvals waiting for a person. Approve locally with `coded-qa approve <id>` (not possible via MCP). |
| `get_audit_log` | discovery | `limit`, `tool_name` | Recent tool executions (arguments masked). |
| `query_application_data` | discovery | `sql`*, `db_path`, `database`, `params`, `max_rows` | Read-only SELECT against a configured application database: a SQLite file (CODED_QA_APP_DB_PATHS) or a PostgreSQL database by name (CODED_QA_APP_DATABASES; read-only transaction, always rolled back). Name exactly one. Masked. |

`*` = required.

## Resources

- `qa://status` — Server status and readiness.
- `qa://applications` — Registered applications.
- `qa://applications/{app_id}/inventory` — Application inventory.
- `qa://applications/{app_id}/map` — Navigation map.
- `qa://applications/{app_id}/rules` — Business rules.
- `qa://applications/{app_id}/processes` — Business processes.
- `qa://runs/{run_id}/report` — Execution report.
- `qa://processes/{process_id}` — A business process: steps, actors, Mermaid flow and state diagrams, facts vs claims.
- `qa://runs/{run_id}/acceptance` — A run's execution outcome and business acceptance, with every outcome check.
- `qa://applications/{app_id}/business-report` — Business QA report: process status, scenario coverage, latest verdicts, classified defects.
- `qa://applications/{app_id}/feature-graph` — Feature taxonomy, Home->Feature shortest paths, component definitions & Mermaid graph.

## Prompts

- `explore_application_workflow` — Learn an application end to end with zero manual mapping.
- `natural_language_test` — Turn a plain-English test into an executed, reported test.
- `regression_triage` — Pick and run the right regression tests for a change.
- `bug_hunt` — Hunt for bugs on a learned application.
- `business_process_discovery` — Model an application's business processes from what was discovered.
- `business_scenario_testing` — Plan, run and judge business scenarios for a process.
- `business_failure_investigation` — Investigate a rejected business outcome down to a classified failure.
- `fix_and_verify_defect` — Fix an investigated defect using its brief and prove red -> fix -> green.
