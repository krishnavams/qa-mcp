"""Environment-based configuration.

All settings come from ``CODED_QA_*`` environment variables, which is what an
MCP client's ``env`` block sets. Runtime data (knowledge base, evidence,
reports, audit log) lives **outside the repository**:

* macOS: ``~/Library/Application Support/coded-autonomous-qa``
* other: ``$XDG_DATA_HOME/coded-autonomous-qa`` (``~/.local/share/...``)
* project-local: ``<project_dir>/.qa-mcp`` when ``CODED_QA_LOCAL_STORAGE=true`` (or ``CODED_QA_PROJECT_DIR`` is set)

``CODED_QA_DATA_DIR`` overrides all of them.
"""

from __future__ import annotations

import os
import shlex
import sys
from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

ENV_PREFIX = "CODED_QA_"
APP_DIR_NAME = "coded-autonomous-qa"
PROJECT_DATA_DIR_NAME = ".qa-mcp"

#: Environments in which the server will plan or accept UI execution.
TEST_ENVIRONMENTS = frozenset({"local", "dev", "test", "qa", "sit", "uat", "staging", "preprod-test"})

DEFAULT_DESTRUCTIVE_KEYWORDS = (
    "delete",
    "remove",
    "drop",
    "truncate",
    "purge",
    "destroy",
    "terminate",
    "wipe",
    "pay",
    "payment",
    "transfer",
    "purchase",
    "checkout",
    "place order",
    "buy now",
    "withdraw",
    "disburse",
    "send money",
    "wire",
    "refund",
    "close account",
    "deactivate",
    "cancel account",
    "reset password",
    "revoke",
    "approve loan",
    "sanction",
    "submit application",
)


class PermissionMode(StrEnum):
    """What the server may do. Discovery never touches the application."""

    DISCOVERY = "discovery"  # learn, analyse, plan, record host observations
    EXECUTION = "execution"  # additionally hand out execution action requests


def default_data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / APP_DIR_NAME


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(ENV_PREFIX + name)
    return value if value not in (None, "") else default


def _env_list(name: str) -> list[str]:
    value = _env(name)
    return [v.strip() for v in value.split(",") if v.strip()] if value else []


def _env_bool(name: str, default: bool) -> bool:
    value = _env(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}


class BrowserSettings(BaseModel):
    """Options for the direct engines (Playwright, Selenium)."""

    name: str = Field(
        default="chromium", description="Playwright chromium|firefox|webkit; Selenium chrome|firefox|edge."
    )
    headless: bool = True
    executable_path: str | None = Field(default=None, description="Browser binary to use instead of the default.")
    webdriver_path: str | None = Field(default=None, description="Selenium: driver binary (else Selenium Manager).")
    webdriver_args: list[str] = Field(default_factory=list, description="Selenium: extra driver service arguments.")
    remote_url: str | None = Field(default=None, description="Selenium: remote WebDriver / Grid URL.")
    action_timeout_ms: int = 10_000
    viewport: str = "1280x800"


class EvidenceSettings(BaseModel):
    """Defect-evidence capture, storage limits and retention (``CODED_QA_EVIDENCE_*``).

    Everything stays under the server's data directory; nothing is ever uploaded.
    """

    video: bool = Field(default=True, description="Record a video per test case (Playwright).")
    video_when_secrets: bool = Field(
        default=False,
        description="Video and trace screenshots cannot be redacted. When a test case types a ${secret:...} "
        "value they are switched off unless this is true.",
    )
    trace: bool = Field(default=True, description="Record a Playwright trace per test case.")
    har: bool = True
    console_log: bool = True
    network_log: bool = True
    dom_snapshot: bool = True
    keep_passed: str = Field(
        default="screenshots",
        description="What a passing test case keeps: 'screenshots' (step screenshots + manifest) or 'all'.",
    )
    failed_retention_days: int = Field(
        default=0, ge=0, description="Age-based cleanup of failed-test evidence; 0 keeps it until removed by hand."
    )
    max_artifact_bytes: int = Field(default=200 * 1024 * 1024, ge=1, description="Largest single artifact.")
    max_total_bytes: int = Field(default=5 * 1024**3, ge=0, description="Evidence store quota; 0 = unlimited.")
    correlation_headers: list[str] = Field(
        default_factory=lambda: ["x-request-id", "x-correlation-id"],
        description="Response headers whose values are used to find backend log lines.",
    )
    backend_log_file: Path | None = Field(default=None, description="Backend log file read by the file provider.")
    backend_log_window_s: int = Field(default=5, ge=0, description="Seconds of log kept around the test case window.")
    backend_log_max_lines: int = Field(default=2000, ge=1)

    @field_validator("keep_passed")
    @classmethod
    def _keep_passed(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in {"screenshots", "all"}:
            raise ValueError("keep_passed must be 'screenshots' or 'all'")
        return v


class Settings(BaseModel):
    data_dir: Path
    environment: str = "local"
    permission_mode: PermissionMode = PermissionMode.DISCOVERY

    allowed_hosts: list[str] = Field(
        default_factory=lambda: ["localhost", "127.0.0.1"],
        description="Hosts (or '*.suffix') an application URL may use.",
    )
    blocked_host_markers: list[str] = Field(
        default_factory=lambda: ["prod", "production", "live", "www."],
        description="Host substrings that mark production; refused unless explicitly listed by exact host.",
    )
    allowed_roots: list[Path] = Field(
        default_factory=list, description="Directories the server may read (repos, POMs, results, evidence)."
    )
    destructive_keywords: list[str] = Field(default_factory=lambda: list(DEFAULT_DESTRUCTIVE_KEYWORDS))
    approval_ttl_minutes: int = 120

    host_profile: str = Field(default="coded", description="Name or path of the host tool profile.")
    host_profile_explicit: bool = Field(
        default=False, description="True when CODED_QA_HOST_PROFILE was set; an invalid explicit profile fails closed."
    )
    automation_engine: str | None = Field(
        default=None,
        description="coded-browser | pymidsense | playwright | selenium. None: the host profile's engine.",
    )
    browser: BrowserSettings = Field(default_factory=lambda: BrowserSettings())
    pom_dirs: list[Path] = Field(default_factory=list)
    test_dirs: list[Path] = Field(default_factory=list)
    test_runner_cmd: list[str] = Field(default_factory=lambda: ["python", "-m", "pytest"])
    script_generator_skill: str = "automation-script-generator"
    pom_generator_skill: str = "automation-script-generator"

    evidence: EvidenceSettings = Field(default_factory=lambda: EvidenceSettings())
    app_db_paths: list[Path] = Field(default_factory=list, description="SQLite files opened read-only.")
    app_databases: dict[str, str] = Field(
        default_factory=dict,
        description="Read-only PostgreSQL databases by name: postgresql://user@host:port/dbname (no password).",
    )
    allow_secret_injection: bool = False
    local_storage: bool = Field(
        default=False,
        description="Store all proofs, memory, taxonomy graph and reports inside <project_dir>/.qa-mcp.",
    )
    gitignore_all: bool = Field(
        default=False,
        description="When using .qa-mcp, ignore everything instead of only heavy/sensitive runtime subdirectories.",
    )
    max_screens_per_run: int = 40
    log_level: str = "INFO"

    @field_validator("environment")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()

    # derived locations -------------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.data_dir / "knowledge.db"

    @property
    def evidence_dir(self) -> Path:
        return self.data_dir / "evidence"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def results_dir(self) -> Path:
        return self.data_dir / "results"

    @property
    def memory_dir(self) -> Path:
        return self.data_dir / "memory"

    @property
    def graph_dir(self) -> Path:
        return self.data_dir / "graph"

    @property
    def healing_dir(self) -> Path:
        return self.data_dir / "healing"

    @property
    def visual_baselines_dir(self) -> Path:
        return self.data_dir / "visual-baselines"

    @property
    def audit_log_path(self) -> Path:
        return self.data_dir / "logs" / "audit.jsonl"

    @property
    def is_test_environment(self) -> bool:
        return self.environment in TEST_ENVIRONMENTS

    def readable_roots(self) -> list[Path]:
        """Every directory the server may read: configured roots plus its own data dir."""
        return [*self.allowed_roots, self.data_dir]

    def ensure_dirs(self) -> None:
        for d in (
            self.data_dir,
            self.evidence_dir,
            self.exports_dir,
            self.reports_dir,
            self.results_dir,
            self.memory_dir,
            self.graph_dir,
            self.healing_dir,
            self.visual_baselines_dir,
            self.audit_log_path.parent,
        ):
            d.mkdir(parents=True, exist_ok=True)
        if self.data_dir.name == PROJECT_DATA_DIR_NAME:
            gi = self.data_dir / ".gitignore"
            if not gi.exists():
                content = (
                    "*\n!.gitignore\n"
                    if self.gitignore_all
                    else (
                        "# Auto-generated by coded-autonomous-qa (.qa-mcp workspace storage)\n"
                        "# Ignore heavy/sensitive binary proofs and SQLite WAL files; keep structured graph/memory "
                        "snapshots if desired.\n"
                        "evidence/\n"
                        "exports/\n"
                        "logs/\n"
                        "reports/history/\n"
                        "knowledge.db*\n"
                    )
                )
                gi.write_text(content, encoding="utf-8")
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:  # pragma: no cover - best effort on odd filesystems
            pass


def _env_int(name: str, default: int) -> int:
    value = _env(name)
    return default if value is None else int(value)


def _evidence_from_env() -> EvidenceSettings:
    d = EvidenceSettings()
    log_file = _env("EVIDENCE_BACKEND_LOG_FILE")
    return EvidenceSettings(
        video=_env_bool("EVIDENCE_VIDEO", d.video),
        video_when_secrets=_env_bool("EVIDENCE_VIDEO_WITH_SECRETS", d.video_when_secrets),
        trace=_env_bool("EVIDENCE_TRACE", d.trace),
        har=_env_bool("EVIDENCE_HAR", d.har),
        console_log=_env_bool("EVIDENCE_CONSOLE_LOG", d.console_log),
        network_log=_env_bool("EVIDENCE_NETWORK_LOG", d.network_log),
        dom_snapshot=_env_bool("EVIDENCE_DOM_SNAPSHOT", d.dom_snapshot),
        keep_passed=_env("EVIDENCE_KEEP_PASSED", d.keep_passed),
        failed_retention_days=_env_int("EVIDENCE_FAILED_RETENTION_DAYS", d.failed_retention_days),
        max_artifact_bytes=_env_int("EVIDENCE_MAX_ARTIFACT_MB", d.max_artifact_bytes // 1024**2) * 1024**2,
        max_total_bytes=_env_int("EVIDENCE_MAX_TOTAL_MB", d.max_total_bytes // 1024**2) * 1024**2,
        correlation_headers=[h.lower() for h in _env_list("EVIDENCE_CORRELATION_HEADERS")] or d.correlation_headers,
        backend_log_file=Path(log_file).expanduser().resolve() if log_file else None,
        backend_log_window_s=_env_int("EVIDENCE_BACKEND_LOG_WINDOW_S", d.backend_log_window_s),
        backend_log_max_lines=_env_int("EVIDENCE_BACKEND_LOG_MAX_LINES", d.backend_log_max_lines),
    )


def _databases(values: list[str]) -> dict[str, str]:
    """``name=postgresql://…`` pairs; each is validated when it is used (adapters.database)."""
    out: dict[str, str] = {}
    for item in values:
        name, sep, dsn = item.partition("=")
        if not sep or not name.strip() or not dsn.strip():
            raise ValueError(f"CODED_QA_APP_DATABASES entry {item!r} is not name=postgresql://user@host:port/dbname.")
        out[name.strip()] = dsn.strip()
    return out


def _paths(values: list[str]) -> list[Path]:
    return [Path(v).expanduser().resolve() for v in values]


def load_settings() -> Settings:
    explicit_data_dir = _env("DATA_DIR")
    local_storage = _env_bool("LOCAL_STORAGE", False)
    project_dir_raw = _env("PROJECT_DIR")
    resolved_project_dir = Path(project_dir_raw).expanduser().resolve() if project_dir_raw else None
    if explicit_data_dir:
        resolved_data_dir = Path(explicit_data_dir).expanduser().resolve()
    elif resolved_project_dir is not None:
        local_storage = True
        resolved_data_dir = (resolved_project_dir / PROJECT_DATA_DIR_NAME).resolve()
    elif local_storage:
        resolved_data_dir = (Path.cwd().resolve() / PROJECT_DATA_DIR_NAME).resolve()
    else:
        resolved_data_dir = default_data_dir().expanduser().resolve()
    allowed_roots_raw = _env_list("ALLOWED_ROOTS")
    allowed_roots = _paths(allowed_roots_raw)
    if resolved_project_dir is not None and not allowed_roots_raw:
        allowed_roots = [resolved_project_dir]
    kwargs: dict = {
        "data_dir": resolved_data_dir,
        "local_storage": local_storage or resolved_data_dir.name == PROJECT_DATA_DIR_NAME,
        "gitignore_all": _env_bool("GITIGNORE_ALL", False),
        "environment": _env("ENVIRONMENT", "local"),
        "permission_mode": PermissionMode(_env("PERMISSION_MODE", "discovery")),
        "allowed_roots": allowed_roots,
        "pom_dirs": _paths(_env_list("POM_DIRS")),
        "test_dirs": _paths(_env_list("TEST_DIRS")),
        "app_db_paths": _paths(_env_list("APP_DB_PATHS")),
        "app_databases": _databases(_env_list("APP_DATABASES")),
        "host_profile": _env("HOST_PROFILE", "coded"),
        "host_profile_explicit": _env("HOST_PROFILE") is not None,
        "automation_engine": (_env("AUTOMATION_ENGINE") or "").strip().lower() or None,
        "browser": BrowserSettings(
            name=_env("BROWSER", "chromium"),
            headless=_env_bool("HEADLESS", True),
            executable_path=_env("BROWSER_EXECUTABLE"),
            webdriver_path=_env("WEBDRIVER_PATH"),
            webdriver_args=shlex.split(_env("WEBDRIVER_ARGS") or ""),
            remote_url=_env("SELENIUM_REMOTE_URL"),
            action_timeout_ms=int(_env("ACTION_TIMEOUT_MS", "10000")),
            viewport=_env("VIEWPORT", "1280x800"),
        ),
        "evidence": _evidence_from_env(),
        "allow_secret_injection": _env_bool("ALLOW_SECRET_INJECTION", False),
        "log_level": _env("LOG_LEVEL", "INFO"),
        "approval_ttl_minutes": int(_env("APPROVAL_TTL_MINUTES", "120")),
        "max_screens_per_run": int(_env("MAX_SCREENS_PER_RUN", "40")),
    }
    if hosts := _env_list("ALLOWED_HOSTS"):
        kwargs["allowed_hosts"] = [h.lower() for h in hosts]
    if markers := _env_list("BLOCKED_HOST_MARKERS"):
        kwargs["blocked_host_markers"] = [m.lower() for m in markers]
    if extra := _env_list("DESTRUCTIVE_KEYWORDS"):
        kwargs["destructive_keywords"] = [*DEFAULT_DESTRUCTIVE_KEYWORDS, *(k.lower() for k in extra)]
    if runner := _env("TEST_RUNNER_CMD"):
        kwargs["test_runner_cmd"] = shlex.split(runner)
    if skill := _env("SCRIPT_GENERATOR_SKILL"):
        kwargs["script_generator_skill"] = skill
    if skill := _env("POM_GENERATOR_SKILL"):
        kwargs["pom_generator_skill"] = skill
    return Settings(**kwargs)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
