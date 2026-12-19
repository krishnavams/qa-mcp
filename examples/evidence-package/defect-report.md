# Click Sign in and verify dashboard is shown (positive) — assertion mismatch

- **ID:** bug_be4d8a654186
- **Status:** suspected
- **Severity:** medium
- **Category:** assertion_mismatch
- **Environment:** qa
- **Runs:** <run_id>

## Steps to reproduce

1. Open http://localhost:8080/login
2. click Sign in

## Expected

Step succeeds

## Actual

Expected dashboard, error banner shown

## Evidence

- execution: failed:  Expected dashboard, error banner shown
- reproduction_steps: reproduction steps derived from the test plan and the recorded step results — `<tmp>/data/evidence/<run_id>/tc_2d1041cc47c2/reproduction_steps-art_4362c87f0387.md` (sha256 verified)
- environment_metadata: environment metadata known to the server — `<tmp>/data/evidence/<run_id>/tc_2d1041cc47c2/environment_metadata-art_22479918d6b5.json` (sha256 verified)
- screenshot: SYNTHETIC EXAMPLE - invented data, not a real recording — `<tmp>/data/evidence/<run_id>/tc_2d1041cc47c2/screenshot-art_12127194ed09.png` (sha256 verified)
- video: SYNTHETIC EXAMPLE - invented data, not a real recording — `<tmp>/data/evidence/<run_id>/tc_2d1041cc47c2/video-art_5df27860356e.webm` (sha256 verified)
- console_log: SYNTHETIC EXAMPLE - invented data, not a real recording — `<tmp>/data/evidence/<run_id>/tc_2d1041cc47c2/console_log-art_0e541a71310a.log` (sha256 verified)
- backend_log: SYNTHETIC EXAMPLE - invented data, not a real recording — `<tmp>/data/evidence/<run_id>/tc_2d1041cc47c2/backend_log-art_96653f494d2b.log` (sha256 verified)

## Evidence package

Artifacts are stored under the server's evidence directory; hashes are SHA-256. Use `get_defect_evidence` / `export_defect_evidence_zip` to retrieve them.

### Execution 1: run `<run_id>`

- Test case: `tc_2d1041cc47c2`  failed step: `step_56c31b45ffba`
- Recorded: 2026-12-19T13:52:26+00:00

| Kind | Artifact | SHA-256 | Size | Captured by | Redacted |
|---|---|---|---|---|---|
| reproduction_steps | `art_4362c87f0387` | `0190a72cc23e…` | 351 | server (server) | yes |
| environment_metadata | `art_22479918d6b5` | `bd1218eb2029…` | 381 | server (server) | yes |
| screenshot | `art_12127194ed09` | `9656be35bd35…` | 32 | coded-browser (host) | no |
| video | `art_5df27860356e` | `3ceedb363609…` | 64 | coded-browser (host) | no |
| console_log | `art_0e541a71310a` | `41411e4e5413…` | 143 | coded-browser (host) | yes |
| backend_log | `art_96653f494d2b` | `16236b2ee3fc…` | 158 | coded-browser (host) | yes |

Reproduction information: engine coded-browser; environment qa

> Suspected: observed once or derived from analysis. Re-run to confirm before filing.
