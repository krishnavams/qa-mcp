# coded-autonomous-qa-mcp

A standalone **Model Context Protocol server** that gives the [Coded](https://github.com/krishnavams/coded) agent five QA engines:

| # | Engine | What it does |
|---|---|---|
| 16 | **Zero-Touch Application Learning** | Explores an app through the host's browser/vision tools, stores screens, fields, controls and navigation, derives workflows, builds component definitions, and links existing Page Objects. |
| 17 | **AI Business Logic Discovery** | Turns observations into business rules (mandatory, length, format, range, allowed values, dependencies, conditional validation, transitions), each with evidence, confidence and a status that only an executed probe can move to `verified`. |
| 18 | **Autonomous Bug Hunter** | Exploratory charters, negative/boundary/security cases, UI-anomaly and inconsistent-message detection, failure clustering, reproducible defect reports. |
| 19 | **Natural Language Testing** | Parses plain-English tests, generates positive + negative plans mapped to host tools and existing POM members, runs them through the host, and writes reports. |
| 20 | **Autonomous Regression Brain** | Read-only git analysis, import-graph impact, POM/screen mapping, risk scoring, and test selection that learns from historical failures. |

## Highlights: defect evidence

Every failed test case gets a verified evidence package (video, trace, screenshots, logs, HAR, DOM, environment, reproduction steps, optional backend logs). Details in [docs/evidence.md](docs/evidence.md).

- **Per-test-case recording that can't lose the test.** Fresh browser context per case, with video, HAR and trace running before step one and the context closed before files are read. Capture failures degrade one capability at a time and never change the test outcome.
- **Duplicate defects keep every execution's evidence.** A repeat failure adds an occurrence with its own video, trace and logs; evidence linked to a defect is never deleted.
- **Redaction before storage.** Secrets, auth headers, cookies and URL tokens are scrubbed from logs, DOM, HAR and traces, with a fail-closed re-scan. Video and trace screenshots are disabled when a test types secrets.
- **Honest capability reporting.** Engines declare what they can capture; Selenium never claims video, trace or HAR, and host engines never get fabricated evidence. Completeness separates unsupported, disabled, discarded and genuinely missing.
- **Verified, portable packages.** SHA-256 per artifact, per-case manifests, and ZIP export that re-verifies every file and fails on corruption.

## Highlights: Autonomous Bug Investigator

From a recorded defect to a developer-ready report, with the evidence deciding what is claimed. Guide: [docs/autonomous-bug-investigator/README.md](docs/autonomous-bug-investigator/README.md).

- **Facts, inferences, hypotheses and unknowns are kept apart.** Every finding cites its evidence; missing evidence is reported with its impact; "no root cause is established" is a normal result.
- **Safe, isolated reproduction.** The failing case is replayed as a new run with its own browser context and evidence package. Anything not demonstrably read-only needs a person's approval; nothing is retried automatically.
- **Hypotheses are ranked, never decreed.** `confirmed` needs reproduction, two independent evidence kinds, step correlation and no contradiction. Your host LLM's hypotheses are untrusted and cannot exceed `supported`.
- **Regression tests from your own conventions.** Pytest proposals use only discovered POMs, locators and fixtures, withhold secret values, and are never written to your repository.
- **Honest verification.** After you fix the app, the recipe is replayed and compared with the original and reproduction runs; a pass only counts when it was first shown to fail and the server established it.
- **Markdown and JSON reports** with 12 sections, stored and versioned through the evidence store.

## Highlights: business process intelligence

Screens and rules say *what* the application does; business processes say *why* and *by whom*. Guide: [docs/business-intelligence/README.md](docs/business-intelligence/README.md).

- **Actors and processes.** Actors with permitted and forbidden business actions; processes with ordered steps, pre/postconditions, business states and transitions, spanning screens and modules.
- **Grounded in discovered knowledge.** Steps link observed screens, controls, navigation edges, workflows and rules by id, and every reference is checked.
- **Claims stay claims.** A navigation path or a stated requirement is stored `inferred`; facts and claims are reported separately, and nothing is `verified` until an executed scenario's business outcome is checked by the server.
- **Versioned.** Every changed definition is kept as a new version.
- **Business scenarios.** `generate_business_scenarios` plans positive, negative, boundary, role-based, maker-checker, state-transition, cross-module, duplicate-submission, failure/recovery and authorization scenarios from a process: one test case per actor, later cases blocked when an earlier one fails, and any state-changing step gated by a person's approval.
- **Business outcome validation.** Passing steps are not an acceptance. After a run, each business case gets its own verdict — `accepted`, `rejected`, `unverified` or `blocked` — from outcome checks the server evaluates itself: a read-only query of the application's SQLite or PostgreSQL database (amounts compared as decimals with a tolerance), requests in the captured HAR, backend log lines, structured UI assertions. A check the server cannot make (source not configured, evidence missing, reported only by the host) leaves the case `unverified`, never `accepted`. Reports show the execution outcome and the business acceptance side by side.
- **Business failures are investigated and classified.** A rejected business outcome becomes a defect even when every step passed, with the process, scenario, actor and rejected checks attached. Root-cause analysis classifies the failure — `confirmed_defect`, `probable_defect`, `environmental`, `test_data`, `permission` or `unverified_hypothesis` — from server-derived rules only; a confirmed defect needs two independent evidence sources and an isolated reproduction judged on its own business outcome, and the host can never raise the classification.
- **Business QA reports.** Resources for a process (Mermaid flow and state diagrams, facts vs claims), a run's business acceptance and an application-wide report (process status, scenario coverage by kind with the latest stored verdicts and the gaps, business defects with their classification); `export_business_report` writes it as Markdown, JSON and an optional script-free HTML page. Three prompts chain discovery, scenario testing and failure investigation.

## How it works (one paragraph)

MCP servers cannot call another server's tools or the host's built-in tools. So this server **plans, validates and remembers**, and the host **acts**: tools that need the application return `action_requests` naming the host tool to call (Coded's `browser` + `view_image`, PyMidsense vision tools, the Automation Script Generator `skill`, `bash` for the test runner). The host performs them and reports back through `record_screen_observation`, `record_step_result`, `ingest_test_results`, … Every result carries an `execution_state` (`planned`, `awaiting_host_execution`, `in_progress`, `executed`, `verified`, `blocked`, …); nothing is reported as explored, executed or verified until the host has reported it.

```
Coded agent ──calls──▶ coded-autonomous-qa (MCP, stdio)
     ▲                     │ plans · validates · SQLite knowledge · audit
     │   action_requests ◀─┘
     └── browser / view_image / PyMidsense / skill / bash  ──▶ application under test
     └── record_* / ingest_* ─────────────────────────────────▶ knowledge base
```

## Automation engines

One adapter architecture, four engines, selected explicitly with `CODED_QA_AUTOMATION_ENGINE` (never a silent fallback):

| Engine | Mode | Results |
|---|---|---|
| `coded-browser` (default) | host-mediated — Coded's `browser`/`view_image` tools | `host_reported` |
| `pymidsense` | host-mediated — PyMidsense vision tools (verified host profile required) | `host_reported` |
| `playwright` | direct — the server drives the browser (`uv sync --extra playwright`) | `independently_verified` assertions |
| `selenium` | direct — WebDriver, local or Grid (`uv sync --extra selenium`) | `independently_verified` assertions |

Every result records **who** established it (`host_reported`, `engine_confirmed`, `independently_verified`) and business rules become `verified` only from assertions the server evaluated itself. Details: [docs/engines.md](docs/engines.md).

## Quick start (macOS)

```bash
git clone <this repo> ~/tools/coded-autonomous-qa-mcp
cd ~/tools/coded-autonomous-qa-mcp
uv sync
uv run coded-qa coded-config     # prints the Coded JSON block
uv tool install --editable .     # so that `coded-qa` works in any project folder

cd ~/work/my-automation-project
coded-qa doctor
```

Paste the printed block into `~/.config/coded/config.json` (see [docs/coded-integration.md](docs/coded-integration.md)). There is no project path to set: start `coded` in your project folder and that folder is the project. Ask: *"Use coded-autonomous-qa to learn http://localhost:3000"*.

## Documentation

| Document | Contents |
|---|---|
| [docs/installation-macos.md](docs/installation-macos.md) | Install with uv, data locations, Keychain secrets, upgrades |
| [docs/coded-integration.md](docs/coded-integration.md) | Coded MCP JSON, host profiles (Coded / PyMidsense), skills, POMs, test runner |
| [docs/engines.md](docs/engines.md) | Engines, adapter architecture, install per engine, verification levels |
| [docs/architecture.md](docs/architecture.md) | Layers, orchestration loop, truthful states, rule lifecycle, data model |
| [docs/tools.md](docs/tools.md) | Every MCP tool, resource and prompt (generated from the server) |
| [docs/workflows.md](docs/workflows.md) | Example QA workflows, step by step |
| [docs/evidence.md](docs/evidence.md) | Defect evidence and video capture: engines, storage, retention, redaction, backend logs, tools |
| [docs/business-intelligence/README.md](docs/business-intelligence/README.md) | Business process, scenario and outcome intelligence: actors, processes, states, transitions, scenarios, business acceptance, investigation and failure classification (design in `design.md`) |
| [docs/autonomous-bug-investigator/README.md](docs/autonomous-bug-investigator/README.md) | Autonomous Bug Investigator: lifecycle, tools, safety gates, report (design in `design.md`) |
| [docs/security.md](docs/security.md) | Threat model and every safety control |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Common problems and fixes |

## Status of integrations

| Integration | Status |
|---|---|
| Coded MCP client (stdio, `mcp_servers`) | **Working** — tested with Coded's own `MCPManager` (`tests/integration/test_coded_host.py`). |
| Coded `browser` / `view_image` / `skill` / `bash` tools | **Working** — built-in profile verified against Coded's source; action requests executed by Coded's real `browser` tool against a live page (`tests/integration/test_coded_browser_e2e.py`). |
| PyMidsense vision tools | **Needs configuration** — the built-in `pymidsense` profile follows the pymidscene method names (`ai_click`, `ai_input`, `ai_query`, `ai_assert`, `ai_act`, …) but the tool *names* your Coded installation exposes were not available to inspect. Until you supply a verified profile with the real names, the server **refuses** to produce any PyMidsense request (`unverified_host_tool`). Tested with a verified example profile. |
| Playwright engine | **Working** — real Chromium in `tests/integration/test_direct_engines.py` (exploration, NL runs, rule verification/refutation, navigation guard, console/network capture). |
| Selenium engine | **Working** — real Chrome via ChromeDriver in the same tests. Console/network capture needs Chrome or Edge. |
| Automation Script Generator / POM generator skill | **Hand-off working, skill not inspected** — the server locates `SKILL.md` (e.g. `.idfc/skills/automation-script-generator`) and emits a `skill` call with structured component definitions. The skill itself was not available to review; its input expectations may need adjusting. |
| Existing POMs | **Working (read-only)** — classes and locators are indexed with `ast` and reused in plans. Nothing is generated or rewritten. |
| Existing test runner | **Working** — `run_existing_tests` emits the runner command for the host; `ingest_test_results` reads JUnit XML. |
| Git | **Working** — read-only subcommands only. |

## Development

```bash
uv sync --all-extras         # Python 3.11+, dev tools + Playwright + Selenium + PostgreSQL driver
uv run playwright install chromium
# no `playwright install` possible (pre-installed browsers)? scripts/link_playwright_ffmpeg.sh, see troubleshooting
uv run pytest                # unit, MCP integration and real-browser tests (browser tests skip if no browser)
uv run ruff check . && uv run ruff format --check .
CODED_REPO=~/coded uv run --with playwright --with rich --with prompt_toolkit --with openai \
  pytest tests/integration/test_coded_browser_e2e.py     # real browser end-to-end
uv run python scripts/gen_tool_docs.py                   # refresh docs/tools.md
```

License: MIT.
