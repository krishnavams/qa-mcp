# Defect evidence and video capture

Every failed test case gets an **evidence package**: video, Playwright trace, step screenshots, console and network logs, HAR, DOM snapshot, environment metadata, reproduction steps and (optionally) backend log lines. The package is stored once, indexed in the existing SQLite database, linked to the defect, and never deleted while a defect references it.

A synthetic example lives in [`examples/evidence-package/`](../examples/evidence-package/README.md) (regenerate with `uv run python scripts/gen_example_evidence.py`).

## What each engine captures

Each adapter declares `evidence_capabilities`; the server never claims more.

| Kind | Playwright | Selenium | Coded browser / PyMidsense (host) |
|---|---|---|---|
| Video (`.webm`) | yes, per test case | **no** (WebDriver has none) | host supplies via `ingest_evidence` |
| Trace (`.zip`) | yes | **no** | host supplies |
| HAR | yes (bodies omitted) | **no** | host supplies |
| Console log | yes | Chrome/Edge only | host supplies |
| Network log | yes | Chrome/Edge: failed requests only | host supplies |
| DOM snapshot | yes | yes | host supplies |
| Step screenshots | yes | yes | host reports a path; it is copied, hashed and verified |
| Environment metadata, reproduction steps | server-generated | server-generated | server-derived from the plan and step results (`capture_engine=server`) |
| Backend log | optional file provider | optional file provider | optional file provider |

Host-mediated engines never get fabricated evidence: a missing item shows as `missing_host_evidence` or `not_supplied`, and host files keep `source=host`.

## Lifecycle (direct engines)

1. `CaseSession.begin` builds a capture plan from `CODED_QA_EVIDENCE_*` and the engine's capabilities, then `adapter.begin_case` opens a **fresh browser context per test case** with video, HAR and trace already running.
2. Steps run; each step screenshot is moved into the store and hashed.
3. `adapter.end_case` takes the DOM snapshot, stops the trace, **closes the context** (this finalizes video and HAR) and only then collects files.
4. Text, HAR and trace files are redacted; everything is size/MIME/magic-byte checked, copied while hashing, indexed, and `manifest.json` is rewritten.
5. Retention is applied (below).

Capture problems become `capture_issues` rows and never change or hide the test outcome. `begin_case` degrades one capability at a time (no video, then no HAR, then plain) so the test still runs.

## Storage layout

```
<data dir>/evidence/<run_id>/<test_case_id>/<kind>-<artifact_id>.<ext>
<data dir>/evidence/<run_id>/<test_case_id>/manifest.json
<data dir>/exports/<defect_id>-<timestamp>.zip
```

No second database: artifacts are `evidence_index` rows (`owner_type='artifact'`) plus a `defect_artifacts` link table (untruncated) and `capture_issues`. Schema version 2 migrates old databases in place (`ALTER TABLE ADD COLUMN`, idempotent); old rows load unchanged because every new model field is optional.

## Defects

`save_defect` links every artifact the defect's evidence references. A defect keeps one `DefectOccurrence` per execution (run, test case, failed step, artifact ids); a duplicate failure adds a second occurrence and a second set of artifacts, so the first execution's video is never replaced. The report gets an "Evidence package" section with one table per execution.

## Retention, limits and cleanup

| Setting | Default | Meaning |
|---|---|---|
| `CODED_QA_EVIDENCE_KEEP_PASSED` | `all` with project-local storage, else `screenshots` | Passed cases keep step screenshots, small text artifacts and the manifest; video, trace and HAR are discarded. `all` keeps everything. |
| `CODED_QA_EVIDENCE_FAILED_RETENTION_DAYS` | `0` | Failed-case evidence expires after N days (0 = keep). |
| `CODED_QA_EVIDENCE_MAX_ARTIFACT_MB` | `200` | Per-file cap. |
| `CODED_QA_EVIDENCE_MAX_TOTAL_MB` | `5120` | Store quota; new artifacts are refused (and reported) above it. |

`get_evidence_storage_report` shows usage by kind; `cleanup_evidence` (dry run by default) returns `removed`, `protected_by_defects`, `skipped`, `freed_bytes`, `usage_before/after`, `unindexed_files`. **Evidence referenced by a defect is never removed**: planning skips it and the repository refuses the delete (`ArtifactInUse`).

## Redaction

Before storage: known secret values (`${secret:NAME}`, in plain, URL-encoded and JSON-escaped form), `Authorization`/cookie/token headers, URL query secrets and everything the existing `mask_text` catches are scrubbed from logs, DOM, HAR and trace files; a post-condition scan fails closed (the artifact is not stored). **Pixels cannot be redacted**: when a test case types a `${secret:…}` value, video and trace screenshots are disabled (`disabled_by_policy`) unless `CODED_QA_EVIDENCE_VIDEO_WITH_SECRETS=true`. Disable video entirely with `CODED_QA_EVIDENCE_VIDEO=false`.

## Backend logs (optional)

Set `CODED_QA_EVIDENCE_BACKEND_LOG_FILE` to a file under `CODED_QA_ALLOWED_ROOTS`. For **failed** cases the server keeps lines that carry a correlation id (response headers listed in `CODED_QA_EVIDENCE_CORRELATION_HEADERS`, default `x-request-id`, `x-correlation-id`) plus lines inside the execution window ± `CODED_QA_EVIDENCE_BACKEND_LOG_WINDOW_S` (default 5), capped at `…_MAX_LINES` (2000). Nothing is read when it is unset; no match is reported as `not_found`; a path outside the allowed roots becomes a capture issue. Files are read locally and never uploaded.

## MCP tools

`get_defect_evidence`, `get_artifact_manifest`, `export_defect_evidence_zip`, `ingest_evidence`, `check_evidence_completeness`, `get_evidence_storage_report`, `cleanup_evidence` — see [tools.md](tools.md). Completeness statuses: `captured`, `corrupt`, `missing`, `missing_host_evidence` (these three make a package incomplete) and the explained non-gaps `unsupported_by_engine`, `disabled_by_policy`, `disabled_by_config`, `discarded_by_retention`, `not_configured`, `not_found`, `not_applicable`, `not_supplied`.

## Investigation reports

`export_investigation_report` stores a Markdown and a JSON report as artifacts of kind `investigation_report` in the original run's case directory, hashed, manifest-indexed and linked to the defect (so cleanup keeps them). The kind is produced by the server only: `ingest_evidence` refuses it (`server_only_kind`), and investigation analysis ignores it so a report is never read back as evidence. See [autonomous-bug-investigator/README.md](autonomous-bug-investigator/README.md).

## Known limitations

- Video and trace pixels are not redacted; the policy above is the only protection.
- Selenium has no video, trace or HAR; its network log lists failed requests only, and Firefox exposes no browser log.
- Host-supplied evidence is verified for integrity (hash, size, type) but its content comes from the host.
- Backend log timestamps must be ISO-8601-like at the start of a line; lines without one inherit the previous line's window verdict.
- Artifacts are never uploaded; sharing is an explicit `export_defect_evidence_zip` the operator carries elsewhere.
