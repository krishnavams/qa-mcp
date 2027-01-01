# Business process intelligence

QA-MCP learns screens, fields, navigation and business rules. This layer adds **why** and **by whom** those screens
are used: business actors, end-to-end processes, business states and the transitions between them, the scenarios
planned from them, and the business verdict of a run (design: [design.md](design.md)).

Status: **Phases 1–5 implemented**: actors, processes, versioning and links to discovered knowledge (Phase 1),
business scenarios planned from a process (Phase 2), business outcome validation (Phase 3), evidence-driven
investigation of business failures with a failure classification (Phase 4), and business QA reports, resources and
prompts (Phase 5). Nothing in this layer
executes anything itself; scenario plans run through `execute_test_plan` with the usual approval and safety gates.

## The rule that matters

A navigation path is not a business process, and a stated requirement is not proof that the application implements
it. So every actor, process, step and transition has a status with the same meaning as for business rules:

| Status | Means | How it is reached |
|---|---|---|
| `inferred` | A claim: derived from navigation, proposed by the host, or declared as a requirement | Every new actor, process, step and transition |
| `observed` | Seen in the application (actors, steps, transitions only; **never a whole process**) | Needs non-claim evidence; a host-inferred item can't be observed |
| `verified` / `refuted` | The business outcome was checked by the server in an executed scenario | Needs `independently_verified` execution evidence (see *Business outcome validation*); the models refuse anything less |

`origin` records where a claim came from: `discovered` (the server derived it from observed knowledge),
`host_inferred` (the host's own reasoning; confidence capped at 0.6) or `human_declared` (a requirement a person
stated, relayed by the host; confidence capped at 0.8). The server can't tell a person's words from the host's, so
`human_declared` is an *expectation*, never an observation.

Observed facts are **referenced**, not copied: a step points at screen, component, navigation edge, workflow and rule
ids, and every reference must exist in the same application. `get_business_process` shows those facts with their
own status next to the process's claims, plus open questions and references that no longer resolve.

## Tools

| Tool | Does |
|---|---|
| `register_business_actor` | Actor with role, permitted and forbidden business actions, and `login_ref`: the **name** of a `${secret:NAME}`, never a value. Re-registering by name updates it. |
| `list_business_actors` | Actors of an application. |
| `derive_business_process` | Candidate process from a discovered workflow: one step per observed transition, linked to its screen, controls, edge and the rules on that screen. Lists what navigation can't show (actors, states, whether a step changes data, the outcome). |
| `propose_business_process` | Full process from requirements or host reasoning: actors, ordered steps with dependencies, pre/postconditions, modules, business states, transitions with allowed and forbidden actors, cleanup procedure (documentation only). A changed definition becomes a new version; an unchanged one returns the stored version. |
| `get_business_process` | Latest or given version, facts vs claims, open questions, Mermaid flow and state diagrams. |
| `list_business_processes` | Latest version of each process, optionally by status. |

Resource: `qa://applications/{app_id}/processes`.

A step whose `changes_business_state` is unset is treated as **state-changing**, so any scenario that submits,
approves or rejects needs a person's approval before it runs (see below).

## Example: maker-checker

```text
1. discover the app (explore_application / record_*), discover_business_rules, discover_workflows
2. register_business_actor  Maker   (permissions: create_application, submit_application; forbidden: approve_application; login_ref: MAKER)
   register_business_actor  Checker (permissions: approve_application, reject_application; login_ref: CHECKER)
3. derive_business_process  workflow_id=<Login → New application → Approval queue → Review>   # candidate, all inferred
4. propose_business_process origin=human_declared, process = {
     states: Draft (initial), Pending Approval, Approved (terminal), Rejected (terminal)
     steps:  create (Maker, screen New application, amount field + its range rule, changes_business_state=false)
             submit (Maker, Submit application control, Draft → Pending Approval, depends on create)
             approve (Checker, Review screen, Approve control, Pending Approval → Approved, depends on submit,
                      postcondition: a loan account exists)
     transitions: approve allowed for Checker, forbidden for Maker; reject allowed for Checker }
5. get_business_process → facts (screens observed, rules with their own status) vs claims (all inferred)
6. generate_business_scenarios process_id=<id>  → plan + scenarios (positive, negative, boundary, role_based,
   maker_checker, state_transition, cross_module, duplicate_submission, failure_recovery, authorization)
7. execute_test_plan plan_id=<plan>             → requires_approval (state-changing steps); a person runs
   `coded-qa approve <id>`; execute_test_plan again with approval_id
```

The loan example lives in `tests/unit/business_support.py` only. The framework has no domain-specific code.

## Business scenarios

`generate_business_scenarios(process_id, kinds?, max_per_kind?, version?)` plans test scenarios from a stored process
and returns a `planned` plan id. It runs nothing.

| Kind | Built from | Expects |
|---|---|---|
| `positive` | All steps in order, each by its own actor | The postconditions and the final business state |
| `negative`, `boundary` | `BugHunterEngine.negative_cases` on the forms the steps reference, signed in as the step's actor | The probe's own structured assertion (`input_rejected` / `input_accepted`), which direct engines verify |
| `role_based` | An actor whose `forbidden` actions match the step, or who is excluded from the step's transition, attempts it | A refusal; the item keeps its state |
| `maker_checker` | A transition forbids an actor who did an earlier step; that actor does the earlier steps, then attempts this one | A refusal (segregation of duties); risk `critical` |
| `state_transition` | A transition's step attempted while the item is in a reachable state other than the transition's start | A refusal; transitions with no step are listed as not covered |
| `cross_module` | Steps in two or more modules (shares the positive scenario's cases when both are generated) | Data entered in one module is what the next module works on |
| `duplicate_submission` | A state-changing step sent twice with the same data | The second attempt is refused; exactly one item has the scenario's data |
| `failure_recovery` | A step's form filled, then left before sending, then completed | No partial item; one item afterwards |
| `authorization` | A state-changing step attempted without signing in | A refusal or redirect to sign-in |

Each scenario carries an objective, actors and roles, preconditions (always: an approved non-production
environment), test data needs (secrets by **name** only, plus a unique test data token), its test case ids in order,
expected business outcomes, verification points, required evidence, a risk level with reasons, and limitations. A kind
that cannot be built is returned in `not_generated` with the reason; it is never dropped silently. Each call is also
stored as a scenario planning (requested kinds, the scenarios built per kind, `not_generated`, and the plan id, or none
when nothing could be built), returned as `planning_id`, so the business report can later say why a kind is missing.

How the steps are made:

* Only observed knowledge is used: fields and values from `forms.build_form_values` (rule-aware, unique per
  scenario), clicks from the controls the steps reference, sign-in from the observed login screen with
  `${secret:<login_ref>_USERNAME}` / `${secret:<login_ref>_PASSWORD}`. No POM name or selector is invented.
* Each actor segment is its own test case, so each actor gets a fresh browser context. A later case lists the earlier
  ones in `context.depends_on_case_ids`.
* A later actor finds the earlier actor's item by the scenario's unique test data (decision Q3): when the screen that
  leads to the item's screen has an observed search field (type `search`, or named/labelled search, find, filter,
  query, `q`), the case types the unique value there, presses the observed submit control and clicks the observed
  control of the navigation edge (e.g. `click 'Open'`). Otherwise it is a free-form step, which direct
  Playwright/Selenium engines report blocked, and the scenario lists this as a limitation.
* A process step with no observed component becomes a free-form step, with a limitation.
* Clicks (and free-form steps) of a state-changing step are flagged `destructive`.

What the scenarios do **not** do: `expected_outcomes` are expectations in business terms, not assertions. Only the
outcome checks declared on the process steps' postconditions are evaluated (next section); a scenario without any
says so in its limitations (`outcome_check_count` 0) and its cases end `unverified`. For a scenario that expects a
refusal, steps that pass show only that the steps could be performed. Passing steps are never a business
acceptance. Cleanup is documentation only.

### Safety and dependency rules in the execution engine

* **Flagged steps need approval.** A plan with any step flagged `destructive` needs a person's `coded-qa approve`,
  even when no destructive keyword matches (a checker's "Approve" matches none). The approval reason counts the
  flagged steps; `execute_test_plan` returns them in `flagged_steps`.
* **Dependencies are selected together.** Running a selection that contains a case without the cases it depends on
  (before it, in plan order) is refused: `dependency_not_selected`.
* **A failed dependency blocks its dependents.** Direct engines record every step of such a case `blocked`
  ("Not run: dependency … did not pass") without opening a browser context. In host-mediated runs the action
  requests carry `depends_on_case_ids`; a step cannot be reported passed while a dependency is pending
  (`dependency_pending`); once a dependency ends without passing, the server blocks the dependents' unreported steps
  (provenance `reporter: server, reason: dependency_not_met`) and refuses reports for them (`dependency_not_met`).

## Business outcome validation

A run's **execution outcome** (did the steps pass?) and its **business acceptance** (did the application produce the
right business result?) are reported separately. When a run with business test cases finishes, the server decides,
for every case, from the case's outcome checks:

| Verdict | Means |
|---|---|
| `accepted` | Every required check held and was **independently verified** by the server. Nothing else is accepted. |
| `rejected` | A required check did not hold (a missing record, a wrong status, an amount outside its tolerance, a request that was not made, a refusal that did not happen). |
| `unverified` | Not decided: no check is defined, a source is not configured, evidence is missing or failed its hash check, a value check matched no or several rows, or a check held only by the host's word. |
| `blocked` | The case did not get as far as its business outcome depends on (a step before it failed or was blocked). For a refusal, the steps *before* the attempt must pass and the attempt must have been made: it may fail, but a blocked, skipped or unrun attempt is not a refusal. |

A scenario's verdict combines its cases (rejected > blocked > unverified > accepted).

In a duplicate-submission or failure-recovery scenario, the case that repeats or abandons the step is `accepted` only with a required check that would fail if there were
two items: a database value check (for example `SELECT COUNT(*) ...` with `equals_number` `1`), a `count_equals` over
rows, or an API `count_equals`. "A record exists" holds for two records too, so it leaves the case `unverified`,
and the scenario lists that as a limitation when it is planned. A host agent reports a refused action as `failed`;
`blocked` means it could not be tried.

A process becomes `verified` only when a run performed every step of an end-to-end scenario and it was accepted; a run
of some of its cases does not. A later `record_business_check_result` does not re-read the server's own checks.

### Outcome checks

Checks are declared on a process step's postconditions (`Condition.check`, an `OutcomeCheck`) and copied, ready to
run, into each generated case that performs the step:

| `source` | Evaluated by the server from | Notes |
|---|---|---|
| `database` | `query` (one SELECT/WITH) with `params`, on exactly one of `db_path` (a SQLite file listed in `CODED_QA_APP_DB_PATHS`, opened read-only with an authorizer) or `database` (a PostgreSQL database named in `CODED_QA_APP_DATABASES`, queried in a read-only transaction that is always rolled back; placeholders are `%s`) | Value ops compare the first column of exactly one row; `equals_number` uses decimals (never floats) within `tolerance` |
| `api_har` | the case's HAR artifact, hash-verified: requests whose URL contains `url_contains`, optionally with `method` and response `status` | Counting ops only. A host-supplied HAR can reject, not accept |
| `backend_log` | the case's backend-log window, hash-verified: lines containing `contains` | Counting ops only |
| `ui` | a structured `Assertion` added to the case as its own assert step | Only a direct engine's own evaluation counts; a host-reported pass leaves it `unverified` |
| `host` | `record_business_check_result` | For what the server cannot observe (an email, a letter). It can reject; it never accepts |

`when` (database checks only): `end_of_run` (default) or `after_case` — see Limits.

`expect.op`: `equals`, `not_equals`, `equals_number`, `matches`, `not_matches` (on the value), `exists`, `absent`,
`count_equals` (on rows, requests or lines). Placeholders `{field:NAME}`, `{token}` and `{marker}` in `params`,
`expect.value`, `har.url_contains`, `log.contains` and `ui.value` are filled from the scenario's own generated data;
a check that needs a value the scenario doesn't have is left out, with a limitation.

For a step a scenario expects to be **refused**, its checks are inverted (`equals` → `not_equals`, `exists` →
`absent`, `matches` → `not_matches`): the postcondition must *not* hold. An `api_get` answered with 401, 403 (or,
without an `expected_status`, any other 4xx than 404) reads nothing and decides nothing. A check with no opposite (`equals_number`,
`count_equals`), a UI check, and a check an earlier case of the same scenario already established are not used for
the refusal; each is listed as a limitation.

Negative and boundary scenarios are **input probes**. Each types data no other case uses. The field-level assertion
decides the run; the business verdict asks what was stored, from the postcondition checks of the step whose control
sends the input:

* a **valid edge value** must satisfy those checks as declared;
* a **rejected input** must leave nothing behind. A database check is used only when it is a plain look-up
  (`SELECT ... FROM table WHERE column = ?`, including `COUNT(*)`) by values this case typed, other than the one under
  test: then it must find no row (or count 0). A query with a join, a literal filter or another aggregate, a check that
  looks the record up by the value under test, and HAR, log, UI and host checks are left out, each listed as a
  limitation. An `api_get` check expects the record to be absent.

A probe whose submit step fails is `blocked` (nothing was sent), and a probe with no usable check is `unverified`.
Probes never move process, step or transition statuses. "Nothing stored" is read at the end of the run: an application
that writes long after answering the submit could be read too early.

The evidence recorder keeps the HAR and backend log of a passing case when one of its checks needs them
(`context.outcome_evidence_kinds`); otherwise those heavy artifacts are still kept for failed cases only.

### Tools

| Tool | Does |
|---|---|
| `verify_business_outcome` | Decides a finished run again (for example after `CODED_QA_APP_DB_PATHS` was configured). Refuses an unfinished run (`run_not_finished`). |
| `record_business_check_result` | The host's result for a `host` check: `accepted` (stays `unverified`) or `rejected`. Stored as `host_reported`; evaluated when the run finishes. |
| `get_business_acceptance` | Execution outcome and business acceptance side by side, with each check's expected and observed value, verification, reason and evidence. |

The last result of a run (`record_step_result` or a direct `execute_test_plan`) carries `business_acceptance` and says
so in its message. `generate_execution_report` adds *Execution outcome* and *Business acceptance* sections, only for
runs with business cases; other runs and reports are unchanged.

### What it changes in the knowledge base

Only `independently_verified` check results move statuses (business states are never inferred from a host's word):

* a process **step** becomes `verified` when its own checks held in an accepted case, `refuted` when one did not hold;
* the **process** becomes `verified` when every case of a positive (end-to-end) scenario was accepted, `refuted` when
  one was rejected by an independently verified check;
* a **transition** becomes `refuted` when its step is refuted or a refusal attempt of it was not refused, `verified`
  when its step is verified and, if it forbids actors, a refusal attempt was accepted.

Each change adds `execution` evidence (run id, outcome ids). Confidence caps (`host_inferred` 0.6, `human_declared`
0.8) still apply; no new process version is created.

### Resetting `verified` statuses

A status stays `verified` until an independently verified check rejects it. To make it be earned again (for example
after upgrading from a version with a validator bug), run this from the server's folder, naming the project whose
`.qa-mcp` you want to change:

```bash
export CODED_QA_PROJECT_DIR=~/work/my-automation-project   # or CODED_QA_DATA_DIR, whichever the server is given
uv run coded-qa reset-verified           # lists what is marked verified; changes nothing
uv run coded-qa reset-verified --apply   # asks you to type "reset", keeps a copy of the store, sets them to inferred
```

The first line it prints is the store it opened; check it is the one you mean. It covers processes, steps and transitions in every stored version. Refuted statuses, business rules and past run
outcomes are left as they are. It is not an MCP tool.

### Limits

* A check is read once. By default (`when: "end_of_run"`) that is after the whole run, so a check on an
  intermediate state that a later case changes (e.g. "status is Pending Approval" after the submit step, when the
  checker approves later in the same run) would be rejected. Mark such a database check `when: "after_case"`: it is
  read as soon as the case that performs the step finishes. It is decided only when the server ran the case itself
  (a direct engine runs cases one after another). In a host-reported run the reading is kept, with what it would have
  decided, but the check stays `unverified` (`timing_not_established`): the host receives every step at once, so the
  server can't establish that a later case hadn't already acted. Deciding a run again (`verify_business_outcome`)
  reuses the reading and never reads the database again for such a check.
* SQLite files and PostgreSQL databases are queried (decision Q1, extended to PostgreSQL). Other databases, APIs
  called directly (Q2) and message queues are not sources; such checks must be `host` checks and can never accept.
* PostgreSQL values are compared as text: a `numeric` is its exact decimal text (`250000.50`), a date or timestamp
  its ISO form, a boolean `True`/`False`. Write `expect` values accordingly, or use `equals_number` for amounts.
* A database that can't be reached, refuses the query or isn't configured leaves its checks `unverified`
  (`query_failed` / `source_not_configured`), never `accepted`.
* Cleanup is never run; reversing a transaction is not attempted.

## Investigating business failures

A rejected business outcome is a defect even when every UI step passed. The existing investigation tools handle it;
no tool was added.

* `create_defect_report(run_id)` with no failed step reports the case whose business outcome is `rejected`. The
  defect has category `business`, expected and actual taken from the rejected checks, and the optional fields
  `process_id`, `process_step_id`, `scenario_id` and `business_outcome_id`. Severity is `high` when a rejected check was
  independently verified, `medium` when only the host reported it. A failed step still takes precedence and also
  carries the business context when the case has one.
* `start_bug_investigation` adds `business_context`: process, version and step names, scenario and kind, actor,
  `expects_refusal`, the rejected checks and whether any was rejected by the server itself. An independently verified
  rejection is an `observed_fact` (rule `business_check_failed`) citing the outcome record (`EvidenceRef` type
  `outcome`); a host rejection is only an `inference`; an unverified or blocked check is an `unknown`.
* `analyse_root_cause` adds four deterministic rules and a **classification**:

| Rule | Raised when | Classification it can earn |
|---|---|---|
| `business_outcome_mismatch` | an independently verified required check was rejected | `probable_defect`; `confirmed_defect` only when the hypothesis is `confirmed` |
| `permission_signal` | HTTP 401/403 in the HAR, refusal wording, or a declared permission signal (not when the step expects a refusal) | `permission` |
| `test_data_signal` | HTTP 409/422 in the HAR, duplicate / unique / validation wording, or a declared test data signal | `test_data` |
| `environment_signal` | connection errors, a request with no response (status 0), any 429/502/503/504, two or more other 5xx, a declared environmental signal, or a reproduction whose setup failed | `environmental` |

HTTP statuses are read from the HAR as numbers (each HAR finding stores `http_status`; findings stored before that
are read from their text), not from wording. Each signal hypothesis says why it fired, e.g. `[HTTP 409]`,
`[built-in wording]` or `[declared code 'ERR_DUP_APP' (fsig_…)]`. Only server-captured evidence counts; host-supplied
content never raises a signal.

**Declared signals.** `declare_failure_signals(app_id, classification, phrases, codes, note, remove_ids)` stores, per
application, the messages (any letter case, any spacing, whole words) and error codes (exact letter case, whole
tokens) that mean `permission`, `test_data` or `environmental` there: other words, other languages, the application's
own codes. Values are 3-200 printable characters, must not look like a secret or personal data (they would be
masked), at most 200 per application, and declaring one again changes nothing. The declared signals are part of a
root-cause analysis's input, so a change gives a new analysis the next time `analyse_root_cause` runs; an unchanged
set reuses the stored one. A declared signal does not classify anything by itself: it only lets the server's rule
fire on evidence that contains it, and the classifications it can lead to rank below `probable_defect` and
`confirmed_defect`, so a business outcome that the server rejected still wins and the signal shows as a competing
classification.

Classification is derived only from the server's rule and the hypothesis status; it is never declared. A
hypothesis must be at least `supported` to earn anything other than `unverified_hypothesis`, and `confirmed_defect`
needs every existing `confirmed` criterion (reproduced in an isolated run, two independent evidence kinds, correlated
with the failing step, no unresolved contradiction, and the failing step's requests not all answered with 0, 401, 403,
409, 422, 429, 502, 503 or 504). Host hypotheses stay `unverified_hypothesis` whatever they claim.
The investigation's classification is the strongest one earned, in the order `confirmed_defect`, `probable_defect`,
`permission`, `test_data`, `environmental`; the others earned are listed as `competing_classifications`, and the report
lists them as a risk.

**Reproduction.** A replay of a business case copies its outcome checks (re-mapped to the new step ids; checks on steps
that are not replayed cannot run there), so the replay gets its own business outcome. It is `reproduced` when the
same check is rejected again, `not_reproduced` when the outcome is accepted, and `inconclusive` otherwise. A check
the replay cannot carry is never dropped silently: it is listed in the replay case (`dropped_outcome_checks`), in the
reproduction result (`dropped_checks`) and in the report's reproduction section. When it is a check that was rejected
originally, an accepted replay is `inconclusive`, not `not_reproduced`, because the replay never looked at it. A replay never
changes a process or transition status (it carries no process or scenario keys), and it needs approval like any
other replay.

**Report.** The 12 sections are unchanged: section 4 gains "Business context", and the hypotheses section shows the
classification, its basis and the competing classifications.

### Limits of the classification

* Status codes are read as data, but messages are still matched as text: the built-in wording is English, and an
  application that reports a problem with other words or codes is classified only once someone declares them. A badly
  chosen declaration (a word that appears everywhere) makes the signal fire too often; it can never hide a defect
  classification, but it can make a non-defect failure look like a permission, data or environment problem.
* HTTP 409 and 422 point at test data, but an application can also send them for a real defect (a wrong conflict
  check, a validation bug); the classification is a signal, not a root cause, and `root_cause_established` stays
  false.
* Evidence from the database alone gives `probable_defect`; a `confirmed_defect` needs a second independent source
  (e.g. the HAR) and a reproduction.

## Reports, resources and prompts

Reports restate what the server already stored; they execute, evaluate and change nothing.

| Surface | Content |
|---|---|
| `qa://processes/{process_id}` (Markdown) | Status and the status sentence, versions, actors, a steps table (actor, linked screen, whether it changes business data, number of outcome checks, status), Mermaid flow and state diagrams, transitions with allowed and forbidden actors, facts vs claims and open questions |
| `qa://runs/{run_id}/acceptance` (Markdown) | The execution outcome and the business acceptance, every case and every check (the same section as the execution report) |
| `qa://applications/{app_id}/business-report` (Markdown) | Per process: status, claims verified and refuted, and for each scenario kind the scenarios planned, evaluated, the latest stored verdicts, and how many were evaluated on an older process version; kinds never evaluated, and each kind not planned with the reason from the latest planning that asked for it (or "never requested"); business defects with severity, status, latest investigation and its classification; what changed since the previous export |
| `export_business_report(app_id, html=false, run_limit=50)` | The application report written to `reports/business-<app_id>.md` and `.json` in the data directory, and with `html=true` a static `.html` page. Each export also keeps a snapshot (summary and process statuses) in `reports/history/business-<app_id>/`, numbered in order; the newest 100 are kept |

Rules the report follows:

* A scenario's verdict is the stored verdict of its **latest evaluation** (its most recent run); older runs don't count.
  Only the `run_limit` most recent runs of the application are read.
* Planned is not tested and executed is not accepted: a scenario that was never evaluated is listed as such, and a
  kind with no planned scenario is listed as "not planned" with the reason the planner stated in the latest planning
  that requested it: `skipped` (with the planner's reason and the process version it was planned on, marked when that
  is an older version), `never_requested`, or `cases_missing` (built, but its test cases are no longer stored). The
  reason is the planner's own explanation at that time; it is not re-checked against the current process.
* "Since the previous export" compares the report with the newest readable snapshot of an earlier export: changed
  counts, changed latest verdicts, process status changes, and processes added or no longer listed. Building the
  report or reading the resource never writes a snapshot; only `export_business_report` does. A snapshot that cannot
  be read is skipped, and odd values in one count as 0.
* A defect is listed when it has a process or business outcome; its classification is the one stored by the latest
  root-cause analysis of its latest investigation, or `not analysed`.
* Every value is masked. The HTML page has inline CSS only, no script and no external resource, a restrictive
  Content-Security-Policy, and every value is escaped. Mermaid diagrams are in the Markdown process view only.

Prompts: `business_process_discovery(app_id)`, `business_scenario_testing(process_id)` and
`business_failure_investigation(run_id)` chain the tools above. They name only registered tools (tested), tell the
host to ask a person for approvals instead of approving, and never to retry a submission, payment or approval step or
reverse a transaction as cleanup.

## Storage

Scenarios add no tables: their cases are ordinary test cases (origin `business_process`) whose `context` holds
the scenario id, kind, process id and version, step ids, actor, test data token, `expects_refusal`,
`depends_on_case_ids`, and for outcome validation `outcome_checks`, `outcome_evidence_kinds`, `attempt_step_ids` and
`attempt_process_step_id`.

Defects gain four optional fields (`process_id`, `process_step_id`, `scenario_id`, `business_outcome_id`) stored in the
existing JSON column; older defects load unchanged.

`business_outcomes` holds one `BusinessOutcome` per run and case (re-deciding a run updates it in place). It is created
when the database is opened; the schema version stays 4.

`scenario_plannings` holds one `ScenarioPlanning` per call of the scenario planner, blocked calls included, created the
same way (schema version 4 unchanged). `failure_signals` holds the declared signals, one row per application,
classification, kind and value, created the same way.

Schema version 4 adds `business_actors` (unique name per application) and `business_processes` (one row per version,
never overwritten). Older databases migrate in place when opened. Older versions of the server can't read records
written by this version.
