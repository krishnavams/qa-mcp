# Architecture

## Design constraints

1. **Independent project.** Own repository, environment, dependencies (`mcp`, `pydantic`), configuration, database and tests. It never imports Coded; Coded launches it over stdio like any MCP server.
2. **No server-to-server calls.** MCP gives a server no way to call another MCP server or the host's built-in tools. Everything that touches the application is done by the host agent; the server describes the call and records the result (*host-agent-mediated orchestration*).
3. **No reimplementation.** PyMidsense (vision), POM generation, script generation and test execution stay where they are. The server reads POM source code (read-only), hands work to skills, and ingests runner output.
4. **Truthful states.** The type system makes it impossible to store a verified rule without execution evidence, and every tool result says how far the work actually got.

## Layers

```
src/coded_autonomous_qa/
├── server.py           MCP surface: 71 tools, resources and prompts; audit + error wrapper
├── cli.py              coded-qa serve | approve | reject | approvals | doctor | coded-config | audit
├── config.py           CODED_QA_* settings; data dir under ~/Library/Application Support
├── logging_setup.py    JSON-lines logs to stderr (stdout is the MCP transport), masked
├── safety/             guards.py (env, URL, paths, permission tier, destructive terms),
│                       masking.py (PII/secrets), secrets.py (${secret:NAME} → Keychain)
├── knowledge/          models.py (pydantic), repository.py (Protocol), sqlite_repo.py
├── adapters/browser/   engine registry, BrowserAdapter base, Playwright + Selenium adapters, semantic targeting
├── adapters/           host_tools.py (profiles → action requests), git_adapter.py,
│                       code_index.py (POM scan, import graph), framework.py (skills, JUnit, read-only DB)
├── profiles/           coded.json (verified), pymidsense.json (template)
├── engines/            explorer (16), business_rules (17), bug_hunter (18), nl_testing (19),
│                       regression (20), execution (shared run core), values (test data)
├── investigation/      autonomous bug investigator (see below)
└── business/           business actors, processes, states, transitions, scenarios, outcome validation
│                       (models.py, process.py, scenarios.py, outcomes.py, report.py)
```

Engines depend only on `EngineContext` (settings + `KnowledgeRepository` Protocol + host profile). The MCP layer is thin: it validates input with pydantic, calls one engine method, audits and masks.

## Engines

Host-mediated engines (`coded-browser`, `pymidsense`) hand the host action requests; direct engines (`playwright`, `selenium`) are driven by the server itself through the `BrowserAdapter` interface. Selection is explicit and fails closed; see [engines.md](engines.md). The orchestration loop below applies to host-mediated engines; with a direct engine `execute_test_plan`, `verify_business_rules` and `explore_application` return `executed`/`recorded` results directly.

## The orchestration loop

```
host ──tool call──▶ server: validate, guard, plan
host ◀─────────────  {execution_state: awaiting_host_execution, action_requests: [...]}
host ──host tool──▶ application (browser / PyMidsense / skill / bash)
host ──record_*───▶ server: store with evidence, advance state, maybe new action_requests
```

An **action request** is built only for a capability whose host tool is verified (profile `verified: true`, a real tool name — never a `REPLACE_…` placeholder) and only after every navigation target passed `resolve_navigation_url`:

```json
{
  "capability": "ui.interact", "host_tool": "browser",
  "arguments": {"url": "http://localhost:3000/login", "steps": [{"action": "fill", "selector": "#username", "value": "qa@bank.test"}]},
  "report_with": "record_step_result", "report_hint": {"run_id": "run_…", "test_case_id": "tc_…"},
  "tool_verified": true, "selector_sources": {"step_…": "known"}, "contains_secret_refs": false
}
```

**Host profiles** map capabilities to host tools. `coded` batches all steps of a test case into one `browser` call (that tool starts a fresh browser per call); `pymidsense` emits one call per step with natural-language targets. Profiles are JSON so a team can describe its own Coded tool names without code changes.

## Execution states

| State | Meaning |
|---|---|
| `planned` | Only a plan/definition exists. |
| `awaiting_host_execution` | Action requests were handed out; nothing has been reported. |
| `in_progress` | Some, not all, results reported. |
| `recorded` | Host-reported data stored as reported (e.g. an observation). |
| `executed` | Every step of a run reported; outcome computed from the reports. |
| `verified` | Confirmed by executed evidence. |
| `analyzed` | Pure analysis over stored data. |
| `requires_approval` / `blocked` / `not_configured` / `failed` | Refused or impossible, with the reason. |

Reports list unreported steps as **PENDING**; a run outcome is `passed` only if every step was reported passed.

## Business-rule lifecycle

```
            observation (attribute, marker, message, state change)
 inferred ─────────────────────────────────────────────────▶ observed ──┐ host-reported probe result:
 (heuristic / AI)                                               │       │ status unchanged, confidence ±,
                                                                │       │ provenance recorded
            probe run whose MAPPED assertion step was           ▼       │
            independently verified by a direct engine  ──▶ verified ◀───┘ (never from host reports)
            … and that assertion failed                 ──▶ refuted
```

Every probe test case maps each rule to the one assertion step that decides it (`TestCase.rule_assertions`), and that step carries a structured `Assertion` (e.g. `input_rejected` for a mandatory/length/format rule, `element_visible` for a dependency, `url_contains` for a transition). When the run finishes:

| Mapped assertion result | Rule |
|---|---|
| `independently_verified` + passed, all earlier probe steps passed | `verified`, confidence ≥ 0.95 |
| `independently_verified` + failed, all earlier probe steps passed | `refuted` |
| `host_reported` passed / failed | status unchanged; confidence +0.1 (max 0.9) / −0.2; provenance stored |
| earlier step failed/blocked, or no mapped machine-checkable assertion | inconclusive, unchanged |

`BusinessRule.verification` keeps the latest provenance (level, run, step, assertion, engine, reporter, observed value, verdict). Validation enforces it: `verified`/`refuted` require `execution` evidence whose `verification` is `independently_verified`; `observed` requires non-AI evidence; AI proposals are stored `inferred` with confidence ≤ 0.6. Re-discovery merges evidence and never downgrades a status.

### Where rules come from, and how each one is probed

Most applications validate in JavaScript or on the server, with few HTML attributes. So discovery reads more than attributes:

| Source | Example | Rule (condition) |
|---|---|---|
| HTML attributes | `required`, `maxlength=60`, `min/max`, `pattern`, input type | mandatory / length / range / format |
| Visible required marker | `Loan amount *` | mandatory |
| Help text (`aria-describedby`) | "Between 10,000 and 50,00,000", "Format: ABCDE1234F" | range `{min, max}`, format `{example, pattern_guess}` (source `hint`) |
| Validation messages | "must be at most 60 characters", "Passwords do not match", "already exists" | length `{max_length}`, input_combination, custom `{constraint: unique}` |
| Field pairs (heuristic, `inferred`) | `password`/`confirm_password`, `start_date`/`end_date`, `min_x`/`max_x` | input_combination `{relation: equals / after / not_below}` |
| Dependency probes (run directly by Playwright/Selenium) | choosing "Self-employed" reveals `Business name *` | dependency `{when, then: visible}` and conditional_validation `{then: required}` |

**A probe must test what its rule states.** A length rule is decided by a length + 1 (or − 1) value, a range rule by a value outside the range, a format rule by a value of the wrong format, a mandatory rule by an empty value (an unchecked box for a checkbox). A rule with no probe of its own kind gets no probe: an empty value that only proves a field is mandatory never verifies a length or format rule. Format rules on `number`/`date` inputs get no probe, because the browser won't let those values be typed. Probes click the form's submit **button**, never a link.

**Rejection is judged from what the user sees.** `input_rejected` / `input_accepted` look at the browser constraint state, `aria-invalid`, a value the page changed, and the error text the app renders for that field: an `aria-errormessage`/error `aria-describedby` element, or an error-styled sibling of the field or of the `<label>` that wraps it. Errors that arrive asynchronously (a server round-trip) are waited for, up to 1.5 s. When the field has disappeared after submit (the form was left), the input was accepted. So a field marked `*` that the app doesn't enforce ends **refuted**, and the anomaly report raises it as `required_not_enforced`. Until a probe has decided, a marker without the attribute is only a low-severity `required_unconfirmed`.

Negative and boundary scenarios use the same constraints, attributes plus discovered rules, and every case ends with a structured assertion, so a direct engine verifies each one itself.

**Probes are isolated.** Before a probe sets its one bad value, it fills every other field with a value that satisfies everything known (`forms.build_form_values`). A rejection then points at the probed field, not at an empty neighbour. When the field's own `maxlength` already cuts a too-long value, the probe is judged right after typing, because a valid form would navigate away on submit and take the evidence with it. Login forms are not pre-filled, so a probe never spends the stored credential.

### Full valid submissions

Negative probes show what a form refuses. `generate_valid_submission_tests` shows what it **accepts**, and it tests the knowledge itself: if the application rejects a form that satisfies every known rule, the rejection reveals a rule nobody had seen. Variants:

| Variant | Fills | Proves |
|---|---|---|
| `full` | every visible field | the form is accepted, and where it leads |
| `minimal` | only fields known to be mandatory (dropped when it equals `full`) | the known mandatory set is sufficient, or reveals a missing one |
| `choice` | one case per observed dependency choice, plus the fields it reveals | each branch of the form submits |
| `boundary` | every field at its largest allowed value | limits are accepted at their edge |

Values respect patterns (a small generator, checked with `re.fullmatch`), ranges, lengths, options (placeholders skipped) and cross-field relations (equals, after, not_below). Emails and names are unique per case, so a second submission never collides with the first.

Each case clicks the submit button and ends with a `form_accepted` assertion. The direct engine waits up to 3 s for an outcome. *Accepted* means no field error, no error banner, and positive evidence: the page left the form's URL (a query or fragment change does not count) or shows success text. A submit that changes nothing visible is **not** accepted. When the run finishes, a hook in the execution engine learns from each outcome:

- accepted: a **verified** `workflow_transition` rule (from the screen, to the URL reached);
- rejected: each message becomes an **observed** rule with the execution as evidence. An error on a field the case left empty becomes a mandatory rule, which merges with any marker-derived rule for that field. "Already exists" becomes `custom {constraint: unique}`.

The next generation uses what was learned: after Phone was found mandatory, the minimal submission includes Phone. Submit buttons whose labels are on the destructive list (such as "Submit application") still need human approval before a run.

## Results and provenance

Every `StepResult` has `verification` (`independently_verified`, `engine_confirmed`, `host_reported`, `unverified`), `provenance` (reporter, engine, browser session, URL, duration) and, for evaluated assertions, `assertion_result` (assertion, observed value, evaluator). Host reports are accepted only for host-mediated runs; a host `PASSED` on an assertion step must include `actual`, and for text-visible/URL/title assertions `actual` must contain the expected value and for text-absent it must not (`assertion_evidence_required` / `assertion_evidence_mismatch`). A run's `pass_basis` states what its pass rests on.

## Knowledge base

SQLite (`knowledge.db`, WAL, mode 0600) behind the `KnowledgeRepository` Protocol. Tables: `applications`, `screens`, `screen_states`, `components`, `navigation_edges`, `workflows`, `exploration_runs`, `pom_references`, `business_rules`, `test_cases`, `test_plans`, `test_runs`, `step_results`, `defects`, `approvals`, `change_sets`, `code_dependencies`, `test_history`, `failure_associations`, `evidence_index` (also holds artifact rows), `defect_artifacts`, `capture_issues`, `investigations`, `investigation_events`, `investigation_records`, `business_actors`, `business_processes`, `business_outcomes`, `audit_log`. Schema version 2 added the evidence tables and columns, version 3 the investigation tables and version 4 the business process tables (and, created on open, `business_outcomes`), each via an idempotent in-place migration. Each row keeps the full pydantic record as JSON plus indexed key columns. To change storage, implement the Protocol.

Data location: everything is stored in `<project>/.qa-mcp/`, and passing tests keep all their evidence. The project is the folder the server is started in, or the nearest one above it with `.git`, `pyproject.toml`, `package.json`, `pom.xml` or `build.gradle`. With `CODED_QA_LOCAL_STORAGE=false`, or when started in the home folder, a folder that contains it (`/` included) or a read-only folder, it goes to the user data folder. `CODED_QA_DATA_DIR` overrides both. Run the CLI from the same project as the agent (or share `CODED_QA_DATA_DIR`). Data written earlier to the user folder is not moved automatically.

```
<data dir>/
├── graph/              feature graph; graph/features/ holds one graph per requested feature
├── memory/             memory snapshots, refreshed after observations and runs
├── knowledge.db        knowledge base
├── reports/            execution, defect and regression reports (.md + .json)
├── results/            JUnit files the runner is asked to write
├── evidence/           per-run, per-test-case artifacts + manifest.json (see docs/evidence.md)
├── exports/            defect evidence ZIPs
└── logs/audit.jsonl    append-only audit trail (also in the audit_log table)
```

## Evidence

`evidence/` (`ArtifactStore`, `CaseSession`, `Redactor`, retention, completeness) sits between the adapters and the repository. Adapters only declare capabilities and return raw files (`begin_case` / `end_case`); the recorder redacts, stores, hashes and indexes them, and `BugHunter` links the package to the defect. Full description: [evidence.md](evidence.md).

## Bug investigation

`investigation/` coordinates stages over existing components; it adds no evidence store and no execution engine. `InvestigationEngine` is the only writer of investigation state (compare-and-set `version`, every transition stored with its event, immutable append-only stage records with an input hash for idempotency). `EvidenceAnalyzer` (timeline and classified findings), `ReproductionPlanner` and `evaluate_outcome` (reproduction through `ExecutionEngine`), `RootCauseAnalyzer` (ranked hypotheses; host input untrusted), `RegressionTestGenerator` with `ConventionScanner` (proposal-only), `compare` (three-way verification) and `ReportBuilder` are deterministic and never call a model. A rejected business outcome (Phase 3) is investigated like a failed step: the analysis cites the `BusinessOutcome` record, `RootCauseAnalyzer` adds business, permission, test-data and environment rules (signals from HAR status codes, built-in wording and the phrases and codes declared per application in `investigation/signals.py`) and derives a failure classification, and a replay is judged on its own business outcome ([business-intelligence/README.md](business-intelligence/README.md#investigating-business-failures)). Details: [autonomous-bug-investigator/README.md](autonomous-bug-investigator/README.md).

## Business processes

`business/` records actors, end-to-end processes, business states and transitions on top of discovered knowledge. Steps reference screens, components, navigation edges, workflows and rules by id (each reference is checked); nothing is copied. Statuses follow the business-rule lifecycle, but a process is never `observed`, and nothing becomes `verified` without independently verified execution evidence. `generate_business_scenarios` plans scenarios of ten kinds from a process as ordinary test cases, one case per actor segment, linked by `context.depends_on_case_ids`; the execution engine blocks a case whose dependency did not pass, and any step flagged `destructive` needs approval. After a run, `business/outcomes.py` (an `ExecutionEngine.finish_hooks` entry, so it can never change the step outcome) decides each case's business verdict (`accepted` / `rejected` / `unverified` / `blocked`) from outcome checks against a read-only SQLite database, the captured HAR and backend log, UI assertions and host reports, and moves process, step and transition status only on independently verified evidence. `business/report.py` renders stored records only (process view, run acceptance, application report with scenario coverage and classified defects; Markdown, JSON and script-free static HTML) for the `qa://processes/…`, `qa://runs/…/acceptance` and `qa://applications/…/business-report` resources and `export_business_report`. Details: [business-intelligence/README.md](business-intelligence/README.md).

## Regression learning

`ingest_test_results` updates per-test history (runs, failures, pass↔fail flips, duration). When a run is linked to a `change_id`, every (changed file, test) pair is counted in `failure_associations`, so a test that failed the last time `auth.py` changed is recommended the next time `auth.py` changes, even with no import path between them.

Scoring: `50/(1+import distance)` + `30 × failure rate for these files` + `15 × overall failure rate` + `10` if it failed last time + `5` for critical paths; ties go to the faster test. File risk combines churn, fan-in, critical-path patterns, failure history and deletes/renames.
