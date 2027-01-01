"""Command-line entry point.

Every command works on the project folder it is run in (see ``config``), like the server does.

``coded-qa serve``          run the MCP server over stdio (what Coded launches)
``coded-qa approvals``      list pending approvals
``coded-qa approve <id>``   approve a destructive plan (local human decision; not reachable via MCP)
``coded-qa reject <id>``    reject it
``coded-qa doctor``         check configuration and integrations
``coded-qa coded-config``   print the MCP configuration block for Coded
``coded-qa audit``          show recent audit entries
``coded-qa reset-verified`` list 'verified' business statuses; with --apply set them back to 'inferred'
"""

from __future__ import annotations

import argparse
import getpass
import json
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

from coded_autonomous_qa import __version__
from coded_autonomous_qa.config import load_settings


def _services():
    from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
    from coded_autonomous_qa.server import Services

    settings = load_settings()
    settings.ensure_dirs()
    return Services(settings, SQLiteKnowledgeRepository(settings.db_path))


def cmd_serve(_: argparse.Namespace) -> int:
    from coded_autonomous_qa.server import main

    main()
    return 0


def cmd_approvals(_: argparse.Namespace) -> int:
    from coded_autonomous_qa.knowledge.models import ApprovalStatus

    svc = _services()
    items = svc.repo.list_approvals(ApprovalStatus.PENDING)
    if not items:
        print(f"No pending approvals in {svc.settings.db_path}.")
    for a in items:
        print(f"{a.id}  {a.subject_type}:{a.subject_id}  requested {a.requested_at}\n    {a.reason}")
    return 0


def _show_subject(svc, approval) -> None:
    if approval.subject_type == "plan":
        plan = svc.repo.get_plan(approval.subject_id)
        print(f"Plan {plan.id}: {plan.instruction}")
        print(f"Destructive terms: {', '.join(plan.destructive_terms) or 'none'}")
        for tc_id in plan.test_case_ids:
            tc = svc.repo.get_test_case(tc_id)
            print(f"  • {tc.title} [{tc.kind}] start={tc.start_url}")
            for s in tc.steps:
                flag = "  ⚠ DESTRUCTIVE" if s.destructive else ""
                print(
                    f"      - {s.action.value} {s.target or ''} {('= ' + s.value) if s.value else ''}"
                    f"{(' → ' + s.expected) if s.expected else ''}{flag}"
                )
        if svc.execution.current_hash(plan) != approval.content_hash:
            print("!! The plan changed since approval was requested; approving will not authorise it.")


def _show_proposal(svc, approval) -> None:
    from coded_autonomous_qa.investigation.models import TestProposal

    rec = svc.repo.get_investigation_record(approval.subject_id)
    p = TestProposal.model_validate(rec.payload)
    print(f"Regression test proposal {rec.id} ({p.origin}-authored) for defect {p.source_defect_id}: {p.title}")
    print(f"Objective: {p.objective}")
    for line in p.steps:
        print(f"  {line}")
    print(f"Code status: {p.code_status}; suggested path (nothing is written): {p.suggested_path or 'none'}")
    for item in p.limitations:
        print(f"  limitation: {item}")
    if p.code:
        print("---- proposed code ----")
        print(p.code)
        print("---- end ----")
    if p.content_hash != approval.content_hash:
        print("!! The proposal changed since approval was requested; approving will not authorise it.")


def cmd_decide(args: argparse.Namespace, approve: bool) -> int:
    from coded_autonomous_qa.knowledge.sqlite_repo import NotFound

    svc = _services()
    try:
        approval = svc.repo.get_approval(args.approval_id)
    except NotFound:
        print(
            f"Approval {args.approval_id} is not in {svc.settings.db_path}. Run this from the project folder "
            "your coding agent works in.",
            file=sys.stderr,
        )
        return 2
    if approval.subject_type == "test_proposal":
        _show_proposal(svc, approval)
    else:
        _show_subject(svc, approval)
    if not sys.stdin.isatty():
        print("Refusing to decide without an interactive terminal.", file=sys.stderr)
        return 2
    answer = input(f"Type '{'approve' if approve else 'reject'}' to confirm: ").strip().lower()
    if answer != ("approve" if approve else "reject"):
        print("Cancelled.")
        return 1
    a = svc.execution.decide_approval(args.approval_id, approve, decided_by=getpass.getuser())
    print(f"{a.id} {a.status.value} by {a.decided_by}; expires {a.expires_at}.")
    return 0


def cmd_doctor(_: argparse.Namespace) -> int:
    svc = _services()
    s = svc.settings
    ok = True

    def line(good: bool, text: str) -> None:
        nonlocal ok
        ok &= good
        print(f"{'✔' if good else '✘'} {text}")

    print(f"coded-autonomous-qa {__version__} (python {sys.version.split()[0]})")
    line(sys.version_info >= (3, 11), "Python 3.11+")
    line(True, f"data dir {s.data_dir}" + (" (.qa-mcp project-local)" if s.data_dir.name == ".qa-mcp" else ""))
    if s.data_dir.name == ".qa-mcp":
        gi = s.data_dir / ".gitignore"
        line(
            gi.is_file(),
            f".qa-mcp/.gitignore present ({'ignores all' if s.gitignore_all else 'ignores proofs/DB/logs'})",
        )
    line(s.is_test_environment, f"environment '{s.environment}' is a test environment")
    line(bool(s.allowed_hosts), f"allowed hosts: {', '.join(s.allowed_hosts)}")
    line(
        bool(s.allowed_roots),
        f"allowed roots: {', '.join(map(str, s.allowed_roots)) or 'NONE (set CODED_QA_ALLOWED_ROOTS)'}",
    )
    print(f"• permission mode: {s.permission_mode.value}")
    p = svc.ctx.profile
    if p is None:
        line(False, f"host profile '{s.host_profile}' is INVALID (fails closed): {svc.profile_error}")
    else:
        line(True, f"host profile {p.name} ({p.source}), engine {p.engine}")
        placeholders = [c for c in p.capabilities if p.tool_is_placeholder(c)]
        line(
            p.verified and not placeholders,
            "host profile tools verified" + (f" — placeholders: {', '.join(placeholders)}" if placeholders else ""),
        )
    from coded_autonomous_qa.server import engine_status

    eng = engine_status(svc)
    sel = eng["selected"]
    line(
        sel["ready"],
        f"automation engine: {sel.get('name', sel['configured'])}" + ("" if sel["ready"] else f" — {sel.get('error')}"),
    )
    for name, info in eng["registered"].items():
        missing = info["missing_dependencies"]
        print(
            f"  • {name:<14} {info['mode']:<14} "
            + (
                f"missing {', '.join(missing)} ({info['install']})"
                if missing
                else (
                    "needs a verified host profile for this engine" if info["mode"] == "host_mediated" else "installed"
                )
            )
        )
    from coded_autonomous_qa.adapters.framework import locate_skill

    for name in {s.script_generator_skill, s.pom_generator_skill}:
        info = locate_skill(name, s.allowed_roots)
        line(info.found, f"skill '{name}': {info.path or 'not found under allowed roots'}")
    for d in s.pom_dirs:
        line(d.is_dir(), f"POM dir {d}")
    line(shutil.which("git") is not None, "git available")
    print(f"• test runner: {' '.join(s.test_runner_cmd)}")
    print(f"• knowledge base: {json.dumps(svc.repo.stats())}")
    return 0 if ok else 1


def cmd_coded_config(args: argparse.Namespace) -> int:
    env = {
        "CODED_QA_ENVIRONMENT": "qa",
        "CODED_QA_PERMISSION_MODE": "discovery",
        "CODED_QA_ALLOWED_HOSTS": "localhost,127.0.0.1",
        "CODED_QA_HOST_PROFILE": "coded",
    }
    if args.project_dir:  # pins every run to one project; without it the folder the agent runs in is used
        project = Path(args.project_dir).resolve()
        env |= {
            "CODED_QA_PROJECT_DIR": str(project),
            "CODED_QA_ALLOWED_ROOTS": str(project),
            "CODED_QA_POM_DIRS": str(project / "pages"),
        }
    source = str(Path(__file__).resolve().parents[2])
    block = {
        "mcp_servers": {
            "coded-autonomous-qa": {
                "command": shutil.which("uv") or "uv",
                # --project, not --directory: the server has to start in the folder the agent runs in
                "args": ["run", "--project", source, "coded-qa", "serve"],
                "env": env,
            }
        }
    }
    print(json.dumps(block, indent=2))
    return 0


def cmd_reset_verified(args: argparse.Namespace) -> int:
    svc = _services()
    db = svc.settings.db_path
    print(f"Store: {db}")
    items = svc.outcomes.reset_verified()["items"]
    if not items:
        print("No process, step or transition is marked verified.")
        return 0
    for i in items:
        print(f"  {i['process']} v{i['version']}: {i['kind']} '{i['name']}'  verified -> inferred")
    if not args.apply:
        print(f"{len(items)} status(es). Nothing was changed; add --apply to reset them.")
        return 0
    if not sys.stdin.isatty():
        print("Refusing to change stored records without an interactive terminal.", file=sys.stderr)
        return 2
    if input("Type 'reset' to confirm: ").strip().lower() != "reset":
        print("Cancelled.")
        return 1
    copy = db.with_name(f"{db.name}.before-reset-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}")
    svc.repo.backup(copy)
    svc.outcomes.reset_verified(apply=True)
    print(f"Reset {len(items)} status(es). The store as it was is kept at {copy}")
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    svc = _services()
    for e in svc.repo.list_audit(args.limit):
        print(
            f"{e['ts']} {e['tool']:<32} {e['tier']:<9} {e['outcome']:<5} {e['execution_state'] or '':<24} "
            f"{e['duration_ms']}ms {e['error'] or ''}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="coded-qa", description="Coded Autonomous QA MCP server")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="Run the MCP server over stdio").set_defaults(fn=cmd_serve)
    sub.add_parser("approvals", help="List pending approvals").set_defaults(fn=cmd_approvals)
    for name, approve in (("approve", True), ("reject", False)):
        p = sub.add_parser(name, help=f"{name.title()} a pending approval")
        p.add_argument("approval_id")
        p.set_defaults(fn=lambda a, approve=approve: cmd_decide(a, approve))
    sub.add_parser("doctor", help="Check configuration").set_defaults(fn=cmd_doctor)
    p = sub.add_parser("coded-config", help="Print the Coded MCP configuration block")
    p.add_argument("--project-dir", help="Always use this project (default: the folder the agent runs in)")
    p.set_defaults(fn=cmd_coded_config)
    p = sub.add_parser("reset-verified", help="Set 'verified' business process statuses back to 'inferred'")
    p.add_argument("--apply", action="store_true", help="Make the change (asks for confirmation); default: preview")
    p.set_defaults(fn=cmd_reset_verified)
    p = sub.add_parser("audit", help="Show recent audit entries")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(fn=cmd_audit)
    args = parser.parse_args(argv)
    if not getattr(args, "fn", None):
        args = parser.parse_args(["serve"])
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
