# Autonomous Bug Investigator

Turns a recorded defect and its evidence into a developer-ready investigation: what happened, whether it recurs,
which explanations the evidence supports, a regression-test proposal, a check after the fix, and a report.

> **Principle:** QA-MCP never pretends to know what the evidence does not establish. A finding is a fact, an
> inference, a hypothesis or an unknown, and says which. "No root cause is established" is a normal result.

The design and its reasoning are in [design.md](design.md). Tool signatures are generated into
[../tools.md](../tools.md) (group "Bug investigation").

## Who does what

QA-MCP is deterministic: it **never calls a model**. Your host's LLM does the reasoning and calls these tools.
Whatever the host proposes (hypotheses, test code) is untrusted input and is checked against stored evidence.
Anything that runs a browser goes through the existing execution engine and its gates.

## Lifecycle

```
Defect -> Evidence -> Investigation -> Reproduction -> Root cause -> Regression test -> Verification -> Report
          (stored)     analyse          plan/run        hypotheses     proposal           replay         export
```

States: `pending`, `analysing`, `awaiting_approval`, `reproducing`, `diagnosing`, `generating_test`,
`awaiting_test_approval`, `verifying`, `completed`, `failed`, `blocked`, `inconclusive`. Every transition and
stage is stored as an immutable, append-only record with its event; an interrupted investigation resumes from
those records, and failed or incomplete work is never reported as success.

| Step | Tool | Tier | Needs a person |
|---|---|---|---|
| 1. Analyse the stored evidence | `start_bug_investigation` | discovery | no |
| 2. Read it back | `get_investigation`, `get_investigation_timeline` | discovery (read-only) | no |
| 3. Plan a reproduction | `plan_bug_reproduction` | discovery | no |
| 4. Run it | `run_bug_reproduction` | execution | only if a step is not demonstrably read-only |
| 5. Rank hypotheses | `analyse_root_cause` | discovery | no |
| 6. Propose a regression test | `generate_regression_test` | discovery | yes: `coded-qa approve <id>` |
| 7. Verify after your fix | `verify_regression_test` | execution | the proposal, and the run if state-changing |
| 8. Export the report | `export_investigation_report` | discovery | no |

## What each stage does

**Analyse.** Inventories the verified artifacts, builds one chronological timeline (steps, HAR requests, backend
log lines, capture issues; sources with no trustworthy time are listed separately, never placed in the order),
and classifies findings: `observed_fact` (literally in a server-captured artifact), `inference` (a named rule
applied to facts, or anything the host supplied), `hypothesis`, `unknown`. Missing evidence is reported with its
impact. Screenshots and video are inventoried, not interpreted.

**Reproduce.** The original test case is replayed up to its failing step as a *new* case and plan: own run id,
fresh browser context, own evidence package. Each step is classified `read_only`, `state_changing` or `unknown`;
unknown counts as state-changing and needs approval of the generated plan (the existing `coded-qa approve`).
Outcomes: `reproduced`, `not_reproduced`, `inconclusive`, `blocked`, `setup_failed`. It runs once and is never
retried automatically. Production and discovery mode refuse it.

**Root cause.** Named rules over the stored findings propose ranked hypotheses, each with supporting and
contradicting references, missing evidence, a confidence with its score inputs, a next diagnostic action and a
status (`unverified`, `supported`, `rejected`, `confirmed`). `confirmed` needs every criterion: rule-derived claim,
reproduced in an isolated run, two independent evidence kinds, correlated with the failing step, no
contradiction, and failed requests whose statuses are not explained by the account, test data or environment
(0, 401, 403, 409, 422, 429, 502, 503, 504). A host-proposed hypothesis cannot exceed `supported`; its references are validated and quoted
identifiers must appear in the cited server-captured evidence.

**Regression test.** A Pytest proposal built only from POM classes, locator keys and fixtures discovered in
`CODED_QA_POM_DIRS` / `CODED_QA_TEST_DIRS` (run `index_existing_poms` first). What cannot be grounded is listed as a
limitation and left as `# NOT GENERATED`; literal and secret values are never emitted. It is a stored proposal: never
written to a repository, committed or overwritten. A person reviews the exact code in `coded-qa approve`; any
change to the proposal voids the approval.

**Verify.** After *you* changed the system under test (QA-MCP never does), the recorded recipe is replayed through
the existing engine and the original, reproduction and verification executions are compared. Verdicts:
`still_reproducible`, `not_reproducible_after_change`, `inconclusive`, `blocked`. A pass only counts as fixed when
the same recipe was first shown to fail and the server itself (not the host) established the pass. The approved
test code is not executed by QA-MCP.

**Report.** Markdown and JSON with 12 sections: defect, investigation, environment, original failure, evidence
inventory, timeline, reproduction, hypotheses, supporting/contradicting evidence, test proposal, verification,
risks and unanswered questions. Stored through the evidence store (kind `investigation_report`, SHA-256, linked to
the defect so cleanup keeps it). Unchanged records return the same export; a changed investigation adds a new
version and keeps the old ones.

## Typical session

1. `start_bug_investigation(defect_id)`, then `get_investigation_timeline`.
2. `plan_bug_reproduction`; if it asks for approval, run `coded-qa approve <id>` in a terminal; then `run_bug_reproduction`.
3. `analyse_root_cause` (optionally with `host_hypotheses`).
4. `index_existing_poms`, then `generate_regression_test`; review and approve with `coded-qa approve <id>`.
5. Fix the application yourself; `verify_regression_test(investigation_id, approval_id)`.
6. `export_investigation_report`.

`analyse_root_cause` also returns a failure `classification` (`confirmed_defect`, `probable_defect`, `environmental`,
`test_data`, `permission`, `unverified_hypothesis`) derived from the server's own rules, with its basis and any
competing classifications. Defects raised from a rejected business outcome carry their process and scenario context;
see [business-intelligence/README.md](../business-intelligence/README.md#investigating-business-failures).

## Limits worth knowing

- Host-mediated engines (`coded-browser`, `pymidsense`) can reproduce but only report; a passing verification
  through them is `inconclusive` because the server cannot establish it. Use Playwright for a conclusive verdict.
- A passing verification run keeps only what the retention policy keeps for passing cases; the comparison states
  which evidence kinds from the reproduction are absent.
- Static screening of host-supplied test code is not a sandbox. It is never executed here.
- The "read-only" click allowlist (sign in, search, filter, view, open, ...) is a heuristic; an unrecognised click is
  treated as state-changing.
