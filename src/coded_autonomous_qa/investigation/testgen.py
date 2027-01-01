"""Regression-test proposals. Deterministic, read-only, proposal-only.

Python/Pytest code is built only from names that exist: POM classes, locator keys and fixtures discovered in the
configured POM/test directories (or referenced by a step's ``pom_ref``). Whatever cannot be grounded in a discovered
name is listed under ``limitations`` and left as a ``# NOT GENERATED`` comment. Literal and secret input values are
never emitted. Nothing is written to a repository, committed or overwritten. A test supplied by the host's LLM is
untrusted: it is parsed, statically screened and checked against the discovered names before it is stored.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from coded_autonomous_qa.adapters.code_index import _parse, is_test_file, iter_python_files
from coded_autonomous_qa.engines.context import EngineContext
from coded_autonomous_qa.investigation.models import EvidenceRef, Investigation, TestProposal
from coded_autonomous_qa.investigation.reproduction import NAVIGATION_KEYS
from coded_autonomous_qa.investigation.reproduction import _describe as _describe_step
from coded_autonomous_qa.knowledge import NotFound
from coded_autonomous_qa.knowledge.models import (
    AssertionKind,
    PomReference,
    StepAction,
    TestCase,
    TestStep,
    stable_hash,
)
from coded_autonomous_qa.safety.guards import SafetyError, resolve_readable_path
from coded_autonomous_qa.safety.masking import mask_text
from coded_autonomous_qa.safety.secrets import SECRET_REF

MAX_HOST_CODE = 20_000
MAX_FIXTURE_FILES = 40
MAX_EXAMPLES = 10
# Provided by pytest itself; anything else a test asks for must be discovered.
PYTEST_FIXTURES = frozenset(
    {"tmp_path", "tmp_path_factory", "monkeypatch", "request", "capsys", "caplog", "record_property"}
)
FORBIDDEN_MODULES = frozenset(
    {"os", "sys", "subprocess", "socket", "shutil", "ctypes", "requests", "urllib", "http", "ftplib", "smtplib",
     "pickle", "marshal", "importlib", "multiprocessing", "threading", "asyncio", "pty", "signal", "webbrowser"}
)  # fmt: skip
FORBIDDEN_CALLS = frozenset(
    {"eval", "exec", "compile", "open", "__import__", "input", "breakpoint", "globals", "locals"}
)
ALLOWED_TOP_LEVEL = (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Assign)
_SLUG = re.compile(r"[^a-z0-9]+")


def _norm(text: str) -> str:
    low = re.sub(r"([a-z])([A-Z])", r"\1_\2", text or "").lower()
    low = _SLUG.sub("", low)
    for suffix in ("input", "field", "button", "btn", "link", "textbox", "text"):
        if low.endswith(suffix) and len(low) > len(suffix) + 1:
            low = low[: -len(suffix)]
    return low


def _describe(step: TestStep) -> str:
    """Never shows literal values; a secret reference is shown by name only (never as `${secret:...}`)."""
    if step.value and SECRET_REF.search(step.value):
        names = ", ".join(SECRET_REF.findall(step.value))
        return f"{step.action.value} {mask_text(step.target or '')[:120]} <secret {names}>".strip()
    return _describe_step(step)


def slug(text: str, limit: int = 40) -> str:
    return _SLUG.sub("_", (text or "").lower()).strip("_")[:limit] or "defect"


@dataclass
class PomInfo:
    ref: PomReference
    init_params: list[str] | None = None  # None = file could not be parsed
    forms: dict[str, str] = field(default_factory=dict)  # locator key -> "selector" | "locator" | "other"


@dataclass
class Conventions:
    poms: list[PomInfo] = field(default_factory=list)
    fixtures: dict[str, str] = field(default_factory=dict)  # name -> conftest path
    examples: list[str] = field(default_factory=list)  # existing test files (naming convention)
    notes: list[str] = field(default_factory=list)
    suggested_dir: str | None = None

    def fingerprint(self) -> str:
        return stable_hash(
            {
                "poms": sorted(
                    (p.ref.id, p.ref.class_name, p.ref.file_path, sorted(p.ref.locators)) for p in self.poms
                ),
                "fixtures": sorted(self.fixtures),
                "examples": self.examples,
            }
        )


class ConventionScanner:
    """Read-only discovery of the target framework's existing names. Uses the already-indexed POM references and
    scans ``conftest.py`` / test files in the configured test directories."""

    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx

    def discover(self) -> Conventions:
        conv = Conventions()
        for ref in self.ctx.repo.list_poms():
            conv.poms.append(self._pom_info(ref, conv))
        if not conv.poms:
            conv.notes.append("No POM classes are indexed (run index_existing_poms with CODED_QA_POM_DIRS configured).")
        dirs = self.ctx.settings.test_dirs
        if not dirs:
            conv.notes.append("No test directory is configured (CODED_QA_TEST_DIRS); fixtures and naming are unknown.")
        for d in dirs:
            try:
                root = resolve_readable_path(d, self.ctx.settings)
            except (SafetyError, OSError):
                conv.notes.append(f"Test directory {d} is not readable under the allowed roots.")
                continue
            conv.suggested_dir = conv.suggested_dir or str(root)
            for path in iter_python_files(root, limit=MAX_FIXTURE_FILES * 10):
                rel = str(path.relative_to(root))
                if path.name == "conftest.py":
                    self._fixtures(path, conv)
                elif is_test_file(rel) and len(conv.examples) < MAX_EXAMPLES:
                    conv.examples.append(str(path))
        return conv

    def _fixtures(self, path: Path, conv: Conventions) -> None:
        tree = _parse(path)
        if tree is None:
            conv.notes.append(f"{path} could not be parsed; its fixtures are unknown.")
            return
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                self._is_fixture(d) for d in node.decorator_list
            ):
                conv.fixtures.setdefault(node.name, str(path))

    @staticmethod
    def _is_fixture(dec: ast.AST) -> bool:
        target = dec.func if isinstance(dec, ast.Call) else dec
        return ast.unparse(target) in ("pytest.fixture", "fixture")

    def _pom_info(self, ref: PomReference, conv: Conventions) -> PomInfo:
        info = PomInfo(ref=ref)
        try:
            path = resolve_readable_path(ref.file_path, self.ctx.settings)
        except (SafetyError, OSError):
            conv.notes.append(
                f"POM file for {ref.class_name} is not readable; its constructor and locator forms are unknown."
            )
            return info
        tree = _parse(path)
        if tree is None:
            return info
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == ref.class_name:
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "__init__":
                        info.init_params = [a.arg for a in item.args.args[1:]]
                    for sub in ast.walk(item):
                        if isinstance(sub, ast.Assign):
                            for tgt in sub.targets:
                                name = tgt.attr if isinstance(tgt, ast.Attribute) else getattr(tgt, "id", None)
                                if name in ref.locators:
                                    info.forms[name] = self._form(sub.value)
                if info.init_params is None and not any(
                    isinstance(i, ast.FunctionDef) and i.name == "__init__" for i in node.body
                ):
                    info.init_params = []
        return info

    @staticmethod
    def _form(value: ast.AST) -> str:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return "selector"
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and (value.func.attr == "locator" or value.func.attr.startswith("get_by_"))
        ):
            return "locator"
        return "other"


class RegressionTestGenerator:
    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx

    # ------------------------------------------------------------------ server proposal
    def propose(
        self,
        inv: Investigation,
        case: TestCase,
        analysis: dict[str, Any],
        reproduction: dict[str, Any] | None,
        hypotheses: dict[str, Any] | None,
        conv: Conventions,
    ) -> TestProposal:
        failing_id = analysis.get("failing_step_id")
        steps = self._replayed(case, failing_id)
        limitations: list[str] = list(conv.notes)
        used: list[str] = []
        needed_fixtures = ["page"]
        if "page" not in conv.fixtures:
            limitations.append(
                "Fixture `page` was not found in the scanned conftest.py files; confirm another source provides it."
            )
        lines: list[str] = []
        pom_vars: dict[str, str] = {}
        not_generated = 0
        for n, step in enumerate(steps, 1):
            code, note = self._step_code(step, n, conv, pom_vars, used)
            lines.extend(code)
            if note:
                limitations.append(note)
                not_generated += 1
        expected = [mask_text(s.expected)[:300] for s in steps if s.expected]
        decls, decl_notes = self._declarations(pom_vars, conv)
        limitations.extend(decl_notes)
        body = decls + lines
        title = f"Regression: {mask_text(case.title)[:120]}"
        fn = f"test_regression_{slug(case.title)}_{inv.defect_id[-6:].lower()}"
        code_lines = [
            "# PROPOSED by QA-MCP; not written to any repository. Review, then save it yourself.",
            "# The test asserts the EXPECTED behaviour: it fails while the defect exists and passes after the fix.",
            "from playwright.sync_api import Page, expect",
            "",
            "",
            f"def {fn}(page: Page) -> None:",
            *(
                f"    {line}" if line else ""
                for line in (body or ["# NOT GENERATED: no step could be grounded in a discovered name"])
            ),
        ]
        generated = any(not line.lstrip().startswith("#") for line in body)
        status = "specification_only" if not generated else ("partial" if not_generated or decl_notes else "generated")
        proposal = TestProposal(
            investigation_id=inv.id,
            source_defect_id=inv.defect_id,
            origin="server",
            title=title,
            objective=(
                "Guard against recurrence of the defect: "
                + mask_text(analysis.get("failing_error") or "the recorded failure")[:300]
            ),
            preconditions=self._preconditions(case, inv),
            steps=[f"{i}. {_describe(s)}" for i, s in enumerate(steps, 1)],
            expected_results=expected or ["The failing step completes without the recorded error."],
            assertions=self._assertions(steps),
            required_fixtures=needed_fixtures,
            evidence_requirements=self._evidence(analysis, reproduction, hypotheses),
            conventions_used=sorted(set(used)),
            limitations=list(dict.fromkeys(limitations)),
            code="\n".join(code_lines) + "\n" if generated else None,
            code_status=status,
            suggested_path=f"{conv.suggested_dir}/{fn}.py" if conv.suggested_dir else None,
        )
        return self.seal(proposal)

    # ------------------------------------------------------------------ host-supplied test
    def from_host(
        self, inv: Investigation, case: TestCase, host: dict[str, Any], analysis: dict[str, Any],
        reproduction: dict[str, Any] | None, hypotheses: dict[str, Any] | None, conv: Conventions,
    ) -> TestProposal:  # fmt: skip
        extra = set(host) - {"code", "title"}
        if extra:
            raise SafetyError(f"Fields not accepted from the host: {sorted(extra)}", code="invalid_host_test")
        code = str(host.get("code") or "")
        if not code.strip() or len(code) > MAX_HOST_CODE:
            raise SafetyError(f"The test code must be 1-{MAX_HOST_CODE} characters.", code="invalid_host_test")
        if mask_text(code) != code:
            raise SafetyError(
                "The test code contains secret-like content; use your secret/test-data fixture instead.",
                code="invalid_host_test",
            )
        try:
            tree = ast.parse(code)
        except SyntaxError as exc:
            raise SafetyError(
                f"The test code does not parse: {exc.msg} (line {exc.lineno}).", code="invalid_host_test"
            ) from exc
        self._screen(tree)
        tests = [
            n
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")
        ]
        if not tests:
            raise SafetyError("The code must define at least one test_ function.", code="invalid_host_test")
        limitations = list(conv.notes) + self._unverified_names(tree, tests, conv)
        base = self.propose(inv, case, analysis, reproduction, hypotheses, conv)
        proposal = base.model_copy(
            update={
                "origin": "host",
                "title": mask_text(str(host.get("title") or base.title))[:300],
                "code": code,
                "code_status": "generated",
                "limitations": [
                    *dict.fromkeys(limitations),
                    "Supplied by the host; checked statically, never executed here.",
                ],
                "required_fixtures": sorted({a.arg for t in tests for a in t.args.args}),
                "ready_for_approval": not any(
                    item.startswith("Not found among discovered names") for item in limitations
                ),
                "conventions_used": [],
                "content_hash": "",
            }
        )
        return self.seal(proposal)

    @staticmethod
    def _screen(tree: ast.Module) -> None:
        def bad(why: str) -> SafetyError:
            return SafetyError(f"The test code is not accepted: {why}.", code="invalid_host_test")

        for top in tree.body:
            if not isinstance(top, ALLOWED_TOP_LEVEL) and not (
                isinstance(top, ast.Expr) and isinstance(top.value, ast.Constant)
            ):
                raise bad(f"top-level {type(top).__name__} statements are not allowed")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                names = []
            for name in names:
                if name.split(".")[0] in FORBIDDEN_MODULES:
                    raise bad(f"import of `{name}` is not allowed")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
                raise bad(f"call to `{node.func.id}` is not allowed")
            if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
                raise bad("dunder attribute access is not allowed")

    @staticmethod
    def _unverified_names(tree: ast.Module, tests: list[Any], conv: Conventions) -> list[str]:
        pom_classes = {p.ref.class_name for p in conv.poms}
        out: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] not in (
                "pytest",
                "playwright",
                "re",
            ):
                for alias in node.names:
                    if alias.name not in pom_classes:
                        out.append(f"Not found among discovered names: imported `{alias.name}`")
        for t in tests:
            for arg in t.args.args:
                if arg.arg not in conv.fixtures and arg.arg not in PYTEST_FIXTURES:
                    out.append(f"Not found among discovered names: fixture `{arg.arg}` of {t.name}")
        return list(dict.fromkeys(out))

    # ------------------------------------------------------------------ step -> code
    @staticmethod
    def _replayed(case: TestCase, failing_id: str | None) -> list[TestStep]:
        steps = list(case.steps)
        if failing_id:
            for i, s in enumerate(steps):
                if s.id == failing_id:
                    return steps[: i + 1]
        return steps

    def _locator(self, step: TestStep, conv: Conventions) -> tuple[PomInfo, str] | None:
        if step.pom_ref and "." in step.pom_ref:
            cls, member = step.pom_ref.split(".", 1)
            hits = [p for p in conv.poms if p.ref.class_name == cls and member in p.ref.locators]
            return (hits[0], member) if len(hits) == 1 else None
        want = _norm(step.target or "")
        if not want:
            return None
        named = [(p, k) for p in conv.poms for k in p.ref.locators if _norm(k) == want]
        return named[0] if len(named) == 1 else None

    def _step_code(
        self, step: TestStep, n: int, conv: Conventions, pom_vars: dict[str, str], used: list[str]
    ) -> tuple[list[str], str | None]:
        text = _describe(step)

        def skip(reason: str) -> tuple[list[str], str]:
            return [f"# NOT GENERATED (step {n}: {text}): {reason}"], f"Step {n} ({text}): {reason}"

        act = step.action
        if act is StepAction.NAVIGATE:
            url = step.target or step.value
            if not url:
                return skip("no URL recorded")
            return [f"page.goto({mask_text(url)!r})  # URL as recorded; prefer your base-URL convention"], None
        if act is StepAction.PRESS:
            key = (step.value or step.target or "").lower()
            if key in NAVIGATION_KEYS:
                return [f"page.keyboard.press({(step.value or step.target)!r})"], None
            return skip("key input is not generated")
        if act in (StepAction.WAIT, StepAction.AI_ACTION):
            return skip(f"`{act.value}` has no grounded equivalent")
        found = self._locator(step, conv)
        if found is None:
            return skip(f"no discovered POM locator matches target {step.target!r}")
        info, key = found
        form = info.forms.get(key, "unknown")
        if form not in ("selector", "locator"):
            return skip(
                f"the locator form of {info.ref.class_name}.{key} is not a plain selector or Playwright locator"
            )
        if info.init_params not in ([], ["page"]):
            return skip(f"the constructor of {info.ref.class_name} is not (page); its signature is {info.init_params}")
        var = pom_vars.setdefault(info.ref.class_name, f"{_norm(info.ref.class_name) or 'pom'}")
        loc = f"{var}.{key}" if form == "locator" else f"page.locator({var}.{key})"
        used.append(f"{info.ref.class_name}.{key} ({info.ref.file_path}; pom {info.ref.id})")
        if act is StepAction.CLICK:
            return [f"{loc}.click()  # {info.ref.class_name}.{key}"], None
        if act is StepAction.CHECK:
            return [f"{loc}.check()  # {info.ref.class_name}.{key}"], None
        if act in (StepAction.FILL, StepAction.SELECT):
            what = "secret" if SECRET_REF.search(step.value or "") else "literal"
            return skip(f"the {what} input value is withheld; supply it from your test-data/secret fixture for {loc}")
        if act in (StepAction.ASSERT, StepAction.OBSERVE):
            if (check := step.assertion) is not None:
                if check.kind is AssertionKind.TEXT_VISIBLE and check.value:
                    return [
                        f"expect({loc}).to_contain_text({mask_text(check.value)[:300]!r})  "
                        f"# {info.ref.class_name}.{key}"
                    ], None
                if check.kind is not AssertionKind.ELEMENT_VISIBLE:
                    return skip(f"the '{check.kind.value}' assertion has no generated equivalent; write it for {loc}")
            elif step.expected:
                return [
                    f"expect({loc}).to_contain_text({mask_text(step.expected)[:300]!r})  # {info.ref.class_name}.{key}"
                ], None
            return [f"expect({loc}).to_be_visible()  # {info.ref.class_name}.{key}"], None
        return skip(f"`{act.value}` is not generated")

    def _declarations(self, pom_vars: dict[str, str], conv: Conventions) -> tuple[list[str], list[str]]:
        lines: list[str] = []
        notes: list[str] = []
        for cls, var in pom_vars.items():
            info = next(p for p in conv.poms if p.ref.class_name == cls)
            args = "page" if info.init_params == ["page"] else ""
            lines.append(f"{var} = {cls}({args})  # defined in {info.ref.file_path}")
            notes.append(
                f"Add the import for `{cls}` (defined in {info.ref.file_path}); its module path is not established."
            )
        return lines, notes

    # ------------------------------------------------------------------ specification parts
    @staticmethod
    def _preconditions(case: TestCase, inv: Investigation) -> list[str]:
        out = [f"Application environment: {inv.environment or 'a verified non-production test environment'}"]
        if case.start_url:
            out.append(f"Start at {mask_text(case.start_url)}")
        secrets = sorted({n for s in case.steps for n in SECRET_REF.findall(s.value or "")})
        if secrets:
            out.append(f"Secrets available by name: {', '.join(secrets)} (values are never stored)")
        return out

    @staticmethod
    def _assertions(steps: list[TestStep]) -> list[str]:
        out = []
        for s in steps:
            if s.action in (StepAction.ASSERT, StepAction.OBSERVE) or s.assertion:
                kind = s.assertion.kind.value if s.assertion else s.action.value
                out.append(f"{kind}: {mask_text(s.expected or s.target or '')[:300]}")
        return out or ["The failing step succeeds where the recorded run reported an error."]

    @staticmethod
    def _evidence(
        analysis: dict[str, Any], reproduction: dict[str, Any] | None, hypotheses: dict[str, Any] | None
    ) -> list[EvidenceRef]:
        refs = [EvidenceRef(type="run", id=analysis["target"]["run_id"])]
        if analysis.get("failing_step_id"):
            refs.append(EvidenceRef(type="step", id=analysis["failing_step_id"]))
        if reproduction and reproduction.get("run_id"):
            refs.append(EvidenceRef(type="run", id=reproduction["run_id"], locator="reproduction"))
        for h in (hypotheses or {}).get("hypotheses", []):
            if h["status"] in ("supported", "confirmed"):
                refs += [EvidenceRef.model_validate(r) for r in h["supporting"][:3]]
        seen: dict[tuple[str, str, str | None], EvidenceRef] = {}
        for r in refs:
            seen.setdefault((r.type, r.id, r.locator), r)
        return list(seen.values())[:20]

    @staticmethod
    def seal(proposal: TestProposal) -> TestProposal:
        body = proposal.model_dump(exclude={"id", "content_hash"})
        return proposal.model_copy(update={"content_hash": stable_hash(body)})

    # a case that can no longer be loaded is an error the caller turns into a failure
    def case_for(self, inv: Investigation) -> TestCase:
        if not inv.test_case_id:
            raise SafetyError("The investigation has no test case to base a regression test on.", code="no_test_case")
        try:
            return self.ctx.repo.get_test_case(inv.test_case_id)
        except NotFound as exc:
            raise SafetyError("The original test case no longer exists.", code="no_test_case") from exc
