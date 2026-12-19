# Autonomous Bug Investigator - design

Status: **implemented** (stages 2-8; see [README.md](README.md) for the user guide). This document is the original
design, verified against the source at `dd564ef`. Where the implementation differs: tests are *proposed* and
verification replays the recorded recipe through the existing engine rather than executing approved pytest code;
the target test repository is found through the existing `CODED_QA_POM_DIRS` / `CODED_QA_TEST_DIRS` settings and the
POM index; verification takes two approvals (the test proposal, and the run's plan when a step is state-changing).

Product principle: QA-MCP never pretends to know what the evidence does not establish.

## 1. Verified starting point

### 1.1 What exists and will be reused

| Need | Existing component (verified) | Notes |
|---|---|---|
| Defects, occurrences | `knowledge/models.py: Defect, DefectOccurrence` (run, test case, step, artifact ids per execution) | Duplicate executions are already separate occurrences. |
| Runs and step results | `TestRun`, `StepResult`, `TestPlan`, `TestCase`, `TestStep`; `ExecutionEngine.create_plan/start_run` | `start_run` already enforces execution permission, plan tamper hash, destructive-step approval, URL guard. |
| Evidence store | `evidence/store.py: ArtifactStore` (`evidence_for`, `verify`, `open_path`, `manifest`) + `evidence_index`/`defect_artifacts`/`capture_issues` tables | The single evidence store. Investigations reference artifacts by `art_...` id only. |
| Evidence retrieval | `engines/evidence.py: EvidenceEngine.defect_evidence / manifest / completeness / export_zip` | Reused for inventory and export. |
| Completeness | `evidence/completeness.py: case_completeness` | Source of "missing evidence and its impact". |
| Redaction | `evidence/redaction.py: Redactor`, `safety/masking.py: mask_text/mask_value` | Applied again to every text excerpt an investigation stores or returns. |
| Browser execution | `adapters/browser/*` (`begin_case/end_case`, capture capabilities), `EngineContext.direct_adapter`, `CaseSession` | A reproduction is an ordinary run of a generated one-case plan, so it gets its own run id, fresh context and evidence package for free. |
| Safety gates | `safety/guards.py: require_test_environment, require_execution_permission, validate_app_url, destructive_terms, data_path, resolve_readable_path`; approvals (`Approval`, CLI-only `coded-qa approve`) | No MCP tool can approve; this stays true. |
| Backend logs | `evidence/backend_logs.py` (opt-in file provider) | Already correlation-id/time-window filtered. |
| POM/test conventions | `PomReference` (class_name, file_path, methods, locators, screen_id), `adapters/code_index.py`, `adapters/framework.py`, `engines/nl_testing.py` POM matching | Source for regression-test generation without invention. |
| Tool registration | `server.py: tool(tier, annotations)` + `_tool_wrapper` (audit log, masking, structured errors), `scripts/gen_tool_docs.py` | New tools use the same decorator and tiers. |
| Persistence pattern | JSON `data` column + key columns, `KnowledgeRepository` Protocol, `SCHEMA_VERSION` + idempotent `_migrate()` | New tables follow it; schema goes 2 -> 3. |

### 1.2 Findings that shape the design

1. **There is no LLM/provider abstraction.** No client, no MCP sampling call, no API key handling exists in `src/`. The host's LLM reasons and calls tools. Therefore the investigator is **deterministic by default** (rule-based correlation and ranking over stored evidence) and accepts **host-proposed hypotheses and tests as untrusted input** (`origin=host`). The server does not call an external model, so nothing is sent to an external service (this also satisfies "no raw screenshots/recordings to external services"). If a provider is added later it must go behind a new `ReasoningProvider` Protocol with an explicit config opt-in; it is out of scope for the first release.
2. **Pixels are never analysed.** Screenshots and video are inventoried (hash, size, step link) but not interpreted. Findings that depend on them are `unknown` unless the host supplies a description (stored as `host_reported`).
3. **Artifacts are not all text.** Text-like kinds (console, network, DOM, backend log, reproduction steps, environment metadata) can be excerpted after re-redaction; HAR and trace are parsed structurally (request/response status, timing) with bodies already omitted at capture.
4. **Host-mediated runs have thin evidence.** Analysis must degrade gracefully and say so.
5. **State-changing detection exists only as `TestStep.destructive` + keywords** (`destructive_terms`). The reproduction planner reuses it and adds a conservative rule: an unclassifiable step in a reproduction is treated as state-changing.
6. **Regression-test generation has real inputs only when POMs are indexed** (`list_poms`) and the repository has a test layout the code index can see. If not, the proposal is emitted as a structured specification with `code=None` and a stated limitation.

### 1.3 Reasoning model (confirmed with the operator)

The operator's coding agent has its own LLMs. QA-MCP therefore stays deterministic and **never calls a model**:
the host LLM reads the stored findings and proposes hypotheses, reproduction refinements and test code through the
investigation tools; the server validates every proposal against stored evidence (cited artifacts exist and are
verified, quoted identifiers occur in the cited text, safety gates apply) and records it with `origin=host`.

## 2. Architecture

New package `src/coded_autonomous_qa/investigation/`, wired into `Services` as `svc.investigator`. It **coordinates** existing engines; it contains no capture, storage or execution logic of its own.

```
investigation/
  models.py        pydantic models (Strict) - see section 3
  states.py        state machine: allowed transitions, event recording
  orchestrator.py  InvestigationEngine: start/resume/advance, idempotency, the only writer of state
  analysis.py      EvidenceAnalyzer: inventory, timeline, findings, missing-evidence impact
  reproduction.py  ReproductionPlanner (plan) + ReproductionRunner (executes through ExecutionEngine)
  rootcause.py     RootCauseAnalyzer: correlation, hypothesis ranking, confirmation criteria
  testgen.py       RegressionTestGenerator: convention discovery + proposal (never writes into the repo)
  verification.py  Verifier: approved proposal -> run -> three-way comparison
  report.py        Markdown + JSON report builder (stored via ArtifactStore)
```

Rules: one module per responsibility; modules receive `EngineContext` and the engines they need; only `orchestrator.py` changes investigation state; every other module returns values. No new abstraction is introduced without a call site (no provider interface until a provider exists).

### 2.1 Lifecycle

States: `pending, analysing, awaiting_approval, reproducing, diagnosing, generating_test, awaiting_test_approval, verifying, completed, failed, blocked, inconclusive`.

```
pending -> analysing -> awaiting_approval -> reproducing -> diagnosing -> generating_test
        -> awaiting_test_approval -> verifying -> completed
analysing -> diagnosing                       (reproduction skipped by operator or not needed)
any non-terminal -> failed | blocked | inconclusive
awaiting_* -> blocked                         (approval denied/expired)
```

- Terminal: `completed, failed, blocked, inconclusive`. `failed` = a step raised or timed out; `blocked` = a safety gate refused; `inconclusive` = ran but evidence cannot decide. None is ever rewritten to `completed`.
- Every transition appends an `InvestigationEvent` (state from/to, actor, tool, outcome, error code) in the same transaction as the state change. Illegal transitions raise `invalid_transition`.
- **Resumable**: the current state plus the last completed *stage record* are persisted; `start_bug_investigation` on an existing non-terminal investigation for the same defect (+run/test case) returns it and resumes at the first incomplete stage; stages are idempotent (re-running analysis replaces nothing, it appends a new `AnalysisSnapshot` keyed by an input hash and returns the existing one when the hash is unchanged). A process that died while `reproducing` resumes by checking whether the linked reproduction run finished; it never re-executes automatically.

## 3. Data model and relationships

New tables (schema v3, created with `CREATE TABLE IF NOT EXISTS`, no existing table altered):

| Table | Key columns | `data` JSON |
|---|---|---|
| `investigations` | `id`, `defect_id`, `run_id`, `test_case_id`, `state`, `created_at` | `Investigation` |
| `investigation_events` | `id`, `investigation_id`, `seq`, `at` | `InvestigationEvent` (append-only) |
| `investigation_records` | `id`, `investigation_id`, `kind` (`analysis`/`reproduction_plan`/`reproduction`/`hypotheses`/`test_proposal`/`verification`/`report`), `input_hash`, `created_at` | Kind-specific model |

Relationships (all by stable id, no copied evidence):

```
Defect ─1:N─ DefectOccurrence ─► (run_id, test_case_id, step_id, artifact_ids)
Investigation ─► defect_id, original_run_id, test_case_id
Investigation ─1:N─ records:
   analysis        ─► findings[ evidence_refs: art_id | step_id | issue_id ]
   reproduction    ─► reproduction_run_id (a normal TestRun with its own evidence package)
   hypotheses      ─► supporting/contradicting evidence_refs, missing_evidence
   test_proposal   ─► source defect, POM/locator refs (PomReference.id)
   verification    ─► verification_run_id, comparison(original, reproduction, verification)
   report          ─► ArtifactStore artifact (markdown + json), kind `investigation_report`
```

Records are immutable and historical: a new analysis/hypothesis set is appended, never overwritten. Evidence references are validated on write (`ArtifactStore.verify`, run/test-case membership, defect link) and again on read; a dangling reference is reported, not dropped.

Models: `Investigation`, `InvestigationEvent`, `Finding(kind: observed_fact|inference|hypothesis|unknown, statement, evidence_refs[], derived_from[])`, `TimelineEntry(at, source, kind, ref, summary)`, `MissingEvidence(kind, status, impact)`, `ReproductionPlan`, `ReproductionResult(outcome: reproduced|not_reproduced|inconclusive|blocked|setup_failed)`, `Hypothesis(status: unverified|supported|rejected|confirmed, confidence, confidence_reason, supporting[], contradicting[], missing[], next_action, origin: server|host)`, `TestProposal(status: proposed|approved|rejected, ...)`, `VerificationResult`. An invariant (validator) rejects a finding of kind `observed_fact` with no evidence reference, and a hypothesis `confirmed` without satisfied confirmation criteria.

Existing models change only additively: `EvidenceKind.INVESTIGATION_REPORT` (new artifact kind, allowlist `.md`, `.json`).

## 4. Stage contracts

### 4.1 Evidence intelligence (read-only, runs automatically)

Inputs: `defect_id` (required), optional `run_id`, `test_case_id`. Defaults: the defect's latest occurrence. Duplicate occurrences are analysed as a set and compared (same failing step? same error text? differing evidence?).

Steps: resolve occurrences -> inventory artifacts (verify hash) -> `case_completeness` -> build **timeline** (step results with timestamps, console/network log lines with their embedded order/time, HAR entry start times, backend log timestamps, capture issues, run start/finish) ordered by timestamp with a stable tiebreak (source rank, sequence); entries without a trustworthy time are listed separately as `untimed`, never guessed into the order -> derive **findings**:

- `observed_fact`: directly present in an artifact or record (step X failed with message M; request R returned 500; console error E), each with refs.
- `inference`: a deterministic rule over facts (HTTP 5xx within the failing step's window is related to it); lists the rule id and the facts it used.
- `hypothesis`: only produced in stage 4.3, or supplied by the host.
- `unknown`: things the evidence cannot establish (no backend log, no HAR, video not analysed), each with the impact on the investigation.

Excerpts are re-redacted and size-bounded (default 8 KB per excerpt, 200 timeline entries per page).

### 4.2 Reproduction

`ReproductionPlanner` builds a `ReproductionPlan` from the original test case steps and the analysis: preconditions, environment requirements (application, base URL, engine, `CODED_QA_ENVIRONMENT`), test-data requirements (secret names only, never values), ordered actions, expected result, failure indicators (the original error/step), evidence to collect, and a **state-change assessment** (list of steps classified `read_only | state_changing | unknown` with the reason).

`ReproductionRunner` executes through the existing path: create a one-case `TestPlan` (new case copied from the original, new ids), then `ExecutionEngine.start_run`. This gives a separate run id, fresh browser context per case, isolated evidence package, URL/environment guards, secret resolution and capture, with **no duplicated execution code**. Gates before running, in order: investigation state allows it; `require_test_environment`; `require_execution_permission`; every start URL through `resolve_navigation_url`; state-change assessment - any `state_changing` or `unknown` step needs a person's approval via the existing approval record (`coded-qa approve <id>`, content-hash bound); plan tamper check (existing). **No automatic retries** of a failed run. Host-mediated engines return `action_requests` and the investigation waits (`reproducing`) for the host's `record_step_result` calls; it never claims a result the host has not reported.

Outcome mapping: failed with the same failing step/signature -> `reproduced`; passed -> `not_reproduced`; different failure or mixed -> `inconclusive`; refused by a gate or approval pending/denied -> `blocked`; navigation/login/setup step failed before the original failing step -> `setup_failed`.

### 4.3 Root-cause intelligence

Deterministic rules over the correlated timeline produce candidate hypotheses with an explicit rule id, e.g. "HTTP 5xx on the request preceding the failing step", "console error naming the same element as the failed locator", "assertion mismatch with no network or console anomaly (UI state/data issue)", "intermittent: not reproduced and previous occurrence differs". Ranking = weighted evidence score (supporting count and independence, presence of timing correlation, reproduction outcome, historical recurrence across `DefectOccurrence`), minus contradicting evidence; the score and its inputs are stored and returned as the confidence explanation (`low | medium | high`).

Rules that keep it honest:
- A hypothesis never mentions an endpoint, exception, class or component that does not literally appear in a referenced artifact (validated: quoted identifiers must be found in the cited excerpt).
- `confirmed` requires **all** of: reproduction outcome `reproduced` at least once in an isolated run, >= 2 independent supporting evidence kinds, no unresolved contradiction, and (when a fix check exists) the regression verification result; otherwise at most `supported`. Host-proposed hypotheses enter as `unverified`, `origin=host`, and are evaluated by the same criteria; a host cannot set status.
- Missing evidence and "suggested next diagnostic action" are mandatory fields.

### 4.4 Regression-test generation

`RegressionTestGenerator` first runs **convention discovery** with existing tools: `list_poms`, code index, locator maps, existing test files/fixtures/naming from the configured test repository roots (read-only, `resolve_readable_path`). It produces a `TestProposal` with objective, preconditions, steps, expected results, assertions, required fixtures, evidence requirements, source defect id, and the conventions used (each cited to a file path/`PomReference.id`).

- Pytest code is generated **only** from discovered names: POM class and method names from `PomReference.methods`, locator keys from `PomReference.locators`, fixtures found by scanning `conftest.py`. If a needed POM member, locator or fixture is not found, that part is listed under `limitations` and the code body is omitted or marked `# NOT GENERATED: <reason>`. No invented names.
- The proposal is stored as an `investigation_records` row (`status=proposed`). It is **never written into the repository, never committed, never overwrites a file**. An optional "write to scratch export" puts it in the data dir `exports/`.
- Approval of a proposal is a person's action (CLI), reusing `Approval` with `subject_type="test_proposal"` and a content hash; changing the proposal invalidates the approval.

### 4.5 Verification

Requires: an approved proposal (hash matches), non-production environment, existing execution gates, test-data isolation (secrets by reference; the proposal must declare data it creates and the verification refuses state-changing steps without the approval from 4.2). Execution reuses `ExecutionEngine` and evidence capture. `VerificationResult` compares the **original**, **reproduction** and **verification** executions (outcome, failing step, signature, error text, evidence kinds present) and states one of `still_reproducible`, `not_reproducible_after_change`, `inconclusive`. The server never modifies the application or data to fix anything; "after change" only means the operator changed the system under test outside QA-MCP.

### 4.6 Reports

`export_investigation_report` builds Markdown + JSON with the 12 sections requested, stores both through `ArtifactStore` (kind `investigation_report`, SHA-256, manifest, redacted) and returns paths + hashes; reports are versioned (each export is a new artifact; history preserved). The ZIP export of a defect (`export_defect_evidence_zip`) is unchanged; a report is included in it when linked to the defect.

## 5. MCP tools

Existing tools checked: no equivalent exists (`create_defect_report`, `get_defect_evidence`, `check_evidence_completeness`, `export_defect_evidence_zip` are building blocks, not duplicated). New tools, same conventions (`ToolAnnotations`, `_tool_wrapper` audit + masking, `result(state, message, ...)`, structured error codes):

| Tool | Tier | Annotations | Summary |
|---|---|---|---|
| `start_bug_investigation(defect_id, run_id?, test_case_id?)` | analysis | idempotent | Creates or resumes; runs evidence analysis automatically (read-only). |
| `get_investigation(investigation_id)` | read | read-only | State, stage records, findings, hypotheses, open approvals. |
| `get_investigation_timeline(investigation_id, offset?, limit?)` | read | read-only | Paged chronological timeline plus `untimed` entries. |
| `plan_bug_reproduction(investigation_id)` | analysis | idempotent | Builds the plan and the state-change assessment; may open an approval. |
| `run_bug_reproduction(investigation_id, approval_id?)` | execution | not read-only, not destructive | Executes via the existing engine after all gates. |
| `analyse_root_cause(investigation_id, host_hypotheses?)` | analysis | idempotent | Ranks hypotheses; accepts untrusted host hypotheses. |
| `generate_regression_test(investigation_id)` | analysis | idempotent | Proposal only; nothing written to the repository. |
| `verify_regression_test(investigation_id, proposal_id, approval_id)` | execution | not read-only | Runs an approved proposal; three-way comparison. |
| `export_investigation_report(investigation_id, format?)` | analysis | writes only the data dir | Markdown + JSON artifacts. |

Approvals remain terminal-only; none of these tools can approve. Model/host-supplied arguments are validated by the same pydantic schemas and cannot select tools or bypass gates. `scripts/gen_tool_docs.py` gets an "Investigation" group.

## 6. Safety boundaries (summary)

- Read-only analysis runs automatically; reproduction/verification only after the gates in 4.2, with approval for any state-changing or unclassifiable step.
- Never automatic: payments, submissions, approvals, deletions, irreversible actions, production changes, retries of business transactions. The environment guard (`require_test_environment`, allow-listed non-production hosts) applies to every execution.
- No arbitrary shell, no new network access, no external model calls; reads are limited to the evidence store and `resolve_readable_path` roots; artifact ids are validated (`[A-Za-z0-9._-]`), hashes verified before use.
- Host-supplied evidence is data: its text is re-redacted and bounded before it appears in any finding; host assertions never raise a finding above `inference` without server-side artifacts.
- Redaction is applied on write and again on every read/return/export. Excerpts are size-capped; operations have timeouts (per-run timeout from existing browser settings, analysis wall-clock cap).
- Failures are recorded as events with error codes and are distinguishable: tool failure (`failed`), gate refusal (`blocked`), evidence-capture failure (existing `capture_issues`).

## 7. Implementation sequence (stages, each with tests before the next starts)

1. Discovery + this document (done).
2. Models, state machine, schema v3 + repository methods (`save_investigation`, `get_investigation`, `list_investigations`, `append_event`, `list_events`, `save_record`, `list_records`), Protocol additions, migration test.
3. `EvidenceAnalyzer` (inventory, timeline, findings, missing evidence) + tools `start_bug_investigation`, `get_investigation`, `get_investigation_timeline`.
4. Reproduction planner/runner + gates + `plan_bug_reproduction`, `run_bug_reproduction`.
5. Root-cause analyzer + `analyse_root_cause`.
6. Test proposal generator + proposal approval + `generate_regression_test`.
7. Verifier + `verify_regression_test`.
8. Report builder, `export_investigation_report`, docs (`docs/autonomous-bug-investigator/*.md`, tool docs, README/architecture/security).
9. Full regression: whole suite + Ruff + browser integration; synthetic end-to-end investigation.

Each stage ends with a report (files, interfaces, reused interfaces, DB changes, tests, results, security implications, limitations, remaining work); local commit only after that stage's tests and Ruff pass.

## 8. Migration

Schema v2 -> v3 adds three tables with `CREATE TABLE IF NOT EXISTS` plus indexes; `_migrate()` stays idempotent; no data rewrite; v2 databases open and work unchanged; downgrade is not supported (new tables are ignored by older code). `stats()` gains the new counts. `EvidenceKind` and `ALLOWED_TYPES` gain `investigation_report` additively.

## 9. Risks and unresolved decisions

| # | Item | Proposed resolution (needs your confirmation) |
|---|---|---|
| 1 | No LLM provider exists. | Deterministic analysis + untrusted host-supplied hypotheses; no external model calls in v1. |
| 2 | Pixel evidence (video, screenshots) cannot be interpreted server-side. | Inventory only; host may add descriptions stored as `host_reported`. |
| 3 | Where do existing tests/POM conventions come from? Only POMs registered in the knowledge base are structured. | Use `list_poms` + scan of `CODED_QA_ALLOWED_ROOTS`/configured repo for `conftest.py` and test naming; otherwise report limitation. Need to know the target test repository path convention. |
| 4 | State-change classification is keyword-based and can miss verbs. | Treat `unknown` as state-changing; extendable via the existing `CODED_QA_DESTRUCTIVE_KEYWORDS`. |
| 5 | Host-mediated reproduction depends on the host reporting back. | Investigation parks in `reproducing`; resumable; timeout moves it to `blocked` with a clear message, never to success. |
| 6 | "Confirmed" criteria are strict and rarely met. | Intentional; `supported` is the normal top status. Criteria are configurable only to be stricter. |
| 7 | Timestamps in console/network logs are mostly absent. | Order by step windows and capture sequence; list untimed items separately. |
| 8 | Should proposals approvals reuse `Approval`? | Yes (`subject_type="test_proposal"`), so CLI approval keeps working unchanged. |
| 9 | Concurrency: two callers advancing one investigation. | Single-writer orchestrator with `state` compare-and-set in the repository transaction. |

## 10. Test plan (mapped)

Lifecycle/transitions/resume, evidence correlation, missing evidence, duplicate occurrences, timeline ordering (incl. untimed), hypothesis generation, contradictions, confirmation criteria, reproduction success/failure/setup_failed, environment and approval gates (state-changing and unknown steps), POM-based generation and the "no fabricated names" property, verification three-way comparison, redaction (secrets in artifacts never reach findings/reports), persistence and schema v2->v3 migration, MCP schema/execution/audit/masking, report generation. All with synthetic data; browser tests reuse `tests/integration/evidence_support.py`.
