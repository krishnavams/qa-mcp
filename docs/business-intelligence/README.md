# Business process intelligence

QA-MCP learns screens, fields, navigation and business rules. This layer adds **why** and **by whom** those screens
are used: business actors, end-to-end processes, business states and the transitions between them. It is the base
for business scenarios and business outcome validation (later phases, see [design.md](design.md)).

Status: **Phase 1 implemented** (actors, processes, versioning, links to discovered knowledge). Nothing in this layer
executes anything.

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

A step whose `changes_business_state` is unset is treated as **state-changing**. Phase 2 uses this to require a
person's approval before any scenario that submits, approves or rejects runs.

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
```

The loan example lives in `tests/unit/business_support.py` only. The framework has no domain-specific code.

## Storage

Schema version 4 adds `business_actors` (unique name per application) and `business_processes` (one row per version,
never overwritten). Older databases migrate in place when opened. Older versions of the server can't read records
written by this version.
