# Business process intelligence

QA-MCP learns screens, fields, navigation and business rules. This layer adds **why** and **by whom** those screens
are used: business actors, end-to-end processes, business states and the transitions between them. It is the base
for business scenarios and business outcome validation (later phases, see [design.md](design.md)).

Status: **Phases 1 and 2 implemented**: actors, processes, versioning and links to discovered knowledge (Phase 1), and
business scenarios planned from a process (Phase 2). Nothing in this layer executes anything; scenario plans run
through `execute_test_plan` with the usual approval and safety gates.

## The rule that matters

A navigation path is not a business process, and a stated requirement is not proof that the application implements
it. So every actor, process, step and transition has a status with the same meaning as for business rules:

| Status | Means | How it is reached |
|---|---|---|
| `inferred` | A claim: derived from navigation, proposed by the host, or declared as a requirement | Every new actor, process, step and transition |
| `observed` | Seen in the application (actors, steps, transitions only; **never a whole process**) | Needs non-claim evidence; a host-inferred item can't be observed |
| `verified` / `refuted` | The business outcome was checked by the server in an executed scenario | Needs `independently_verified` execution evidence (Phase 3); the models refuse anything less |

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
that cannot be built is returned in `not_generated` with the reason; it is never dropped silently.

How the steps are made:

* Only observed knowledge is used: fields and values from `forms.build_form_values` (rule-aware, unique per
  scenario), clicks from the controls the steps reference, sign-in from the observed login screen with
  `${secret:<login_ref>_USERNAME}` / `${secret:<login_ref>_PASSWORD}`. No POM name or selector is invented.
* Each actor segment is its own test case, so each actor gets a fresh browser context. A later case lists the earlier
  ones in `context.depends_on_case_ids`.
* A later actor finds the earlier actor's item by the scenario's unique test data (decision Q3). That is a free-form
  step: direct Playwright/Selenium engines report it blocked, and the scenario lists this as a limitation.
* A process step with no observed component becomes a free-form step, with a limitation.
* Clicks (and free-form steps) of a state-changing step are flagged `destructive`.

What the scenarios do **not** do: expected business outcomes are expectations, not assertions. For a scenario that
expects a refusal, steps that pass show only that the steps could be performed; whether the business refused is for
outcome checks (Phase 3) to decide. Passing steps are never a business acceptance. Cleanup is documentation only.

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

## Storage

Scenarios add no tables: their cases are ordinary test cases (origin `business_process`) whose `context` holds
the scenario id, kind, process id and version, step ids, actor, test data token, `expects_refusal` and
`depends_on_case_ids`.

Schema version 4 adds `business_actors` (unique name per application) and `business_processes` (one row per version,
never overwritten). Older databases migrate in place when opened. Older versions of the server can't read records
written by this version.
