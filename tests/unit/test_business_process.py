"""Business Process Intelligence (phase 1): actors, processes, versioning and the fact/inference boundary."""

from __future__ import annotations

import sqlite3

import pytest
from pydantic import ValidationError

from coded_autonomous_qa.business.models import (
    BusinessActor,
    BusinessProcess,
    BusinessState,
    KnowledgeOrigin,
    ProcessProposal,
    ProcessStep,
    ProposedStep,
)
from coded_autonomous_qa.knowledge import SQLiteKnowledgeRepository
from coded_autonomous_qa.knowledge.models import (
    Evidence,
    EvidenceKind,
    RuleStatus,
    VerificationLevel,
)
from coded_autonomous_qa.safety.guards import SafetyError
from tests.unit.business_support import build_app, component, maker_checker_proposal, register_actors

D = KnowledgeOrigin.DISCOVERED
H = KnowledgeOrigin.HOST_INFERRED
HUMAN = KnowledgeOrigin.HUMAN_DECLARED
OBS = Evidence(kind=EvidenceKind.OBSERVATION, summary="seen")
AI = Evidence(kind=EvidenceKind.AI_INFERENCE, summary="guess")
VERIFIED_RUN = Evidence(
    kind=EvidenceKind.EXECUTION, summary="outcome checked", verification=VerificationLevel.INDEPENDENTLY_VERIFIED
)


def step(**kw) -> ProcessStep:
    return ProcessStep(
        **{"order": 1, "name": "s", "action": "do", "origin": D, "confidence": 0.5, "evidence": [OBS], **kw}
    )


def process(**kw) -> BusinessProcess:
    return BusinessProcess(
        **{
            "app_id": "app_x",
            "name": "Proc",
            "steps": [step()],
            "origin": D,
            "confidence": 0.4,
            "evidence": [OBS],
            **kw,
        }
    )


def propose(svc, ids, proposal=None, **kw):
    kw = {"origin": HUMAN, "confidence": 0.9, "rationale": "From REQ-LOAN-7", **kw}
    return svc.processes.propose_process(ids["app"], proposal or maker_checker_proposal(svc, ids), **kw)


# ----------------------------------------------------------------------------- models: truthfulness
class TestModelTruthfulness:
    def test_verified_needs_independently_verified_execution_evidence(self):
        with pytest.raises(ValidationError, match="independently verified"):
            step(status=RuleStatus.VERIFIED)
        host_run = Evidence(kind=EvidenceKind.EXECUTION, summary="x", verification=VerificationLevel.HOST_REPORTED)
        with pytest.raises(ValidationError, match="independently verified"):
            step(status=RuleStatus.REFUTED, evidence=[host_run])
        assert step(status=RuleStatus.VERIFIED, evidence=[VERIFIED_RUN]).status is RuleStatus.VERIFIED

    def test_observed_needs_an_observation_not_a_claim(self):
        with pytest.raises(ValidationError, match="observed in the application"):
            step(status=RuleStatus.OBSERVED, evidence=[AI])
        human = Evidence(kind=EvidenceKind.HUMAN, summary="the requirement says so")
        with pytest.raises(ValidationError, match="observed in the application"):
            step(status=RuleStatus.OBSERVED, evidence=[human], origin=HUMAN)

    def test_host_inferred_is_capped_and_never_observed(self):
        with pytest.raises(ValidationError, match=r"at most 0\.6"):
            step(origin=H, confidence=0.7, evidence=[AI])
        with pytest.raises(ValidationError, match="starts as inferred"):
            step(origin=H, confidence=0.5, status=RuleStatus.OBSERVED, evidence=[OBS])
        with pytest.raises(ValidationError, match=r"at most 0\.8"):
            step(origin=HUMAN, confidence=0.9)

    def test_every_claim_needs_evidence(self):
        with pytest.raises(ValidationError, match="at least one evidence"):
            step(evidence=[])

    def test_a_process_is_never_observed(self):
        with pytest.raises(ValidationError, match="never 'observed'"):
            process(status=RuleStatus.OBSERVED)

    def test_structure_is_validated(self):
        a, b = step(order=1), step(order=2)
        with pytest.raises(ValidationError, match="order numbers must be unique"):
            process(steps=[a, step(order=1)])
        with pytest.raises(ValidationError, match="unknown step"):
            process(steps=[step(depends_on=["pstep_nope"])])
        cyc_a = a.model_copy(update={"depends_on": [b.id]})
        cyc_b = b.model_copy(update={"depends_on": [a.id]})
        with pytest.raises(ValidationError, match="cycle"):
            process(steps=[cyc_a, cyc_b])
        with pytest.raises(ValidationError, match="undeclared business state"):
            process(steps=[step(from_state="Draft", to_state="Done")])
        with pytest.raises(ValidationError, match="not one of the process actors"):
            process(steps=[step(actor_id="act_1")])
        with pytest.raises(ValidationError, match="both from_state and to_state"):
            step(from_state="Draft")
        ok = process(
            states=[BusinessState(name="Draft"), BusinessState(name="Done")],
            steps=[step(from_state="Draft", to_state="Done")],
        )
        assert ok.steps[0].may_change_state  # unknown is treated as state-changing

    def test_actor_cannot_be_both_permitted_and_forbidden(self):
        with pytest.raises(ValidationError, match="both permitted and forbidden"):
            BusinessActor(
                app_id="a",
                name="M",
                role="r",
                permissions=["approve"],
                forbidden=["approve"],
                origin=HUMAN,
                confidence=0.5,
                evidence=[OBS],
            )
        with pytest.raises(ValidationError):
            BusinessActor(
                app_id="a", name="M", role="r", login_ref="${secret:X}", origin=HUMAN, confidence=0.5, evidence=[OBS]
            )


# ----------------------------------------------------------------------------- actors
class TestActors:
    def test_register_caps_confidence_and_keeps_only_a_secret_name(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        actors = {a["name"]: a for a in services.processes.list_actors(ids["app"])["actors"]}
        maker = actors["Maker"]
        assert maker["status"] == "inferred" and maker["confidence"] == 0.8 and maker["login_ref"] == "MAKER"
        assert maker["evidence"][0]["kind"] == "human"  # a claim, not an observation
        host = services.processes.register_actor(ids["app"], "Auditor", "Audit", H, 0.95)["actor"]
        assert host["confidence"] == 0.6 and host["evidence"][0]["kind"] == "ai_inference"

    def test_re_registering_by_name_keeps_the_id(self, services):
        ids = build_app(services)
        first = services.processes.register_actor(ids["app"], "Maker", "Officer", HUMAN, 0.5)["actor"]
        again = services.processes.register_actor(ids["app"], "Maker", "Senior officer", HUMAN, 0.5)["actor"]
        assert first["id"] == again["id"] and again["role"] == "Senior officer"
        assert len(services.repo.list_actors(ids["app"])) == 1

    def test_only_the_server_discovers(self, services):
        ids = build_app(services)
        with pytest.raises(SafetyError) as exc:
            services.processes.register_actor(ids["app"], "Maker", "Officer", D, 0.5)
        assert exc.value.code == "invalid_origin"


# ----------------------------------------------------------------------------- derived from discovery
class TestDerive:
    def test_workflow_becomes_a_candidate_process_not_a_verified_one(self, services):
        ids = build_app(services)
        wf = next(w for w in services.repo.list_workflows(ids["app"]) if len(w.screen_ids) == 4)
        out = services.processes.derive_from_workflow(ids["app"], wf.id)
        p = out["process"]
        assert out["created"] and p["origin"] == "discovered" and p["status"] == "inferred"
        assert p["confidence"] == 0.4 and len(p["steps"]) == 3
        first = p["steps"][0]
        assert first["screen_id"] == ids["login"] and first["edge_ids"] and first["status"] == "inferred"
        assert component(services, ids["app"], ids["login"], "Sign in") in first["component_ids"]
        assert set(first["rule_ids"]) == {
            r.id for r in services.repo.list_rules(ids["app"]) if r.screen_id == ids["login"]
        }
        assert p["steps"][1]["depends_on"] == [first["id"]]
        assert p["modules"] == ["approvals", "loans"]
        assert first["changes_business_state"] is None  # unknown, so treated as state-changing later
        assert any("actor" in u for u in out["unknowns"]) and any("business outcome" in u for u in out["unknowns"])

    def test_derive_is_idempotent_and_needs_a_known_workflow(self, services):
        ids = build_app(services)
        wf = services.repo.list_workflows(ids["app"])[0]
        first = services.processes.derive_from_workflow(ids["app"], wf.id)
        again = services.processes.derive_from_workflow(ids["app"], wf.id)
        assert again["created"] is False and again["process"]["version"] == first["process"]["version"] == 1
        with pytest.raises(SafetyError) as exc:
            services.processes.derive_from_workflow(ids["app"], "wf_missing")
        assert exc.value.code == "invalid_reference"

    def test_derive_with_actor(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        wf = services.repo.list_workflows(ids["app"])[0]
        p = services.processes.derive_from_workflow(ids["app"], wf.id, actor="maker")["process"]
        maker = next(a.id for a in services.repo.list_actors(ids["app"]) if a.name == "Maker")
        assert p["actor_ids"] == [maker] and all(s["actor_id"] == maker for s in p["steps"])


# ----------------------------------------------------------------------------- proposals
class TestPropose:
    def test_maker_checker_process_is_stored_with_actors_states_and_conditions(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        out = propose(services, ids)
        p = out["process"]
        actors = {a.name: a.id for a in services.repo.list_actors(ids["app"])}
        assert p["status"] == "inferred" and p["origin"] == "human_declared" and p["confidence"] == 0.8
        assert set(p["actor_ids"]) == set(actors.values())
        create, submit, approve = p["steps"]
        assert create["actor_id"] == actors["Maker"] and approve["actor_id"] == actors["Checker"]
        assert submit["from_state"] == "Draft" and submit["to_state"] == "Pending Approval"
        assert submit["postconditions"][0]["state"] == "Pending Approval"
        assert approve["depends_on"] == [submit["id"]] and create["preconditions"][0]["kind"] == "role"
        assert create["rule_ids"] and create["changes_business_state"] is False
        assert p["modules"] == ["approvals", "loans"]  # spans modules
        approve_t = next(t for t in p["transitions"] if t["action"] == "approve")
        assert approve_t["forbidden_actor_ids"] == [actors["Maker"]] and approve_t["step_id"] == approve["id"]
        # the claim and the observations it rests on are separate evidence items
        kinds = [e["kind"] for e in create["evidence"]]
        assert kinds[0] == "human" and "observation" in kinds

    def test_get_process_keeps_facts_apart_from_claims(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        pid = propose(services, ids)["process"]["id"]
        got = services.processes.get_process(pid)
        k = got["knowledge"]
        assert k["claims_verified"] == 0 and k["claims_unverified"] == len(k["claims"])
        assert all(c["status"] == "inferred" for c in k["claims"])
        screens = [f for f in k["observed_facts"] if f["kind"] == "screen"]
        assert screens and all(f["status"] == "observed" for f in screens)
        rules = [f for f in k["observed_facts"] if f["kind"] == "rule"]
        assert rules and {f["status"] for f in rules} <= {"observed", "inferred"}  # the rule's own status
        assert any("changes business data" in q for q in k["open_questions"])  # the approve step left it unset
        assert not k["dangling_references"]
        assert "hypothesis" in got["message"]
        assert got["mermaid_flow"].startswith("flowchart LR") and "Checker" in got["mermaid_flow"]
        assert "Pending Approval" in got["mermaid_states"] and "[*] --> S0" in got["mermaid_states"]

    @pytest.mark.parametrize(
        ("change", "code"),
        [
            ({"screen_id": "scr_missing"}, "invalid_reference"),
            ({"rule_ids": ["rule_missing"]}, "invalid_reference"),
            ({"edge_ids": ["nav_missing"]}, "invalid_reference"),
            ({"workflow_id": "wf_missing"}, "invalid_reference"),
            ({"actor": "Ghost"}, "invalid_reference"),
            ({"depends_on": ["nope"]}, "invalid_process"),
        ],
    )
    def test_references_must_exist(self, services, change, code):
        ids = build_app(services)
        register_actors(services, ids["app"])
        proposal = maker_checker_proposal(services, ids)
        proposal.steps[0] = proposal.steps[0].model_copy(update=change)
        with pytest.raises(SafetyError) as exc:
            propose(services, ids, proposal)
        assert exc.value.code == code
        assert services.repo.list_processes(ids["app"]) == []  # nothing stored

    def test_component_must_be_on_the_steps_screen(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        proposal = maker_checker_proposal(services, ids)
        proposal.steps[0].component_ids = [component(services, ids["app"], ids["review"], "Approve")]
        with pytest.raises(SafetyError, match="not on screen"):
            propose(services, ids, proposal)

    def test_undeclared_state_and_duplicate_keys_are_refused(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        proposal = maker_checker_proposal(services, ids)
        proposal.states = proposal.states[:1]
        with pytest.raises(ValidationError, match="undeclared business state"):
            propose(services, ids, proposal)
        proposal = maker_checker_proposal(services, ids)
        proposal.steps.append(ProposedStep(key="create", name="dup", action="dup"))
        with pytest.raises(SafetyError, match="unique"):
            propose(services, ids, proposal)

    def test_host_inferred_process_is_capped(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        p = propose(services, ids, origin=H, confidence=1.0)["process"]
        assert p["confidence"] == 0.6 and p["evidence"][0]["kind"] == "ai_inference"
        assert all(s["confidence"] == 0.6 for s in p["steps"])

    def test_discovered_origin_cannot_be_claimed(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        with pytest.raises(SafetyError) as exc:
            propose(services, ids, origin=D)
        assert exc.value.code == "invalid_origin"


# ----------------------------------------------------------------------------- versions
class TestVersions:
    def test_changes_make_new_versions_and_history_is_kept(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        v1 = propose(services, ids)["process"]
        same = propose(services, ids)
        assert same["created"] is False and same["process"]["version"] == 1
        proposal = maker_checker_proposal(services, ids)
        proposal.objective = "Changed objective"
        v2 = propose(services, ids, proposal)["process"]
        assert v2["id"] == v1["id"] and v2["version"] == 2 and v2["content_hash"] != v1["content_hash"]
        got = services.processes.get_process(v1["id"])
        assert got["versions"] == [1, 2] and got["process"]["objective"] == "Changed objective"
        assert services.processes.get_process(v1["id"], 1)["process"]["objective"] != "Changed objective"
        listed = services.processes.list_processes(ids["app"])["processes"]
        assert len(listed) == 1 and listed[0]["version"] == 2

    def test_version_by_id_and_foreign_process(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        v1 = propose(services, ids)["process"]
        proposal = maker_checker_proposal(services, ids)
        proposal.name = "Renamed approval"
        v2 = propose(services, ids, proposal, process_id=v1["id"])["process"]
        assert v2["id"] == v1["id"] and v2["version"] == 2 and v2["name"] == "Renamed approval"
        other = services.explorer.register_application("Other QA", "http://localhost:9090/")["application"]["id"]
        bare = ProcessProposal(name="Bare", steps=[ProposedStep(key="a", name="a", action="a")])
        with pytest.raises(SafetyError) as exc:
            services.processes.propose_process(other, bare, HUMAN, 0.5, "copy", process_id=v1["id"])
        assert exc.value.code == "foreign_process"
        assert services.processes.propose_process(other, bare, HUMAN, 0.5, "own")["created"]

    def test_stored_versions_are_never_overwritten(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        p = services.repo.get_process(propose(services, ids)["process"]["id"])
        with pytest.raises(ValueError, match="already exists"):
            services.repo.save_process(p)

    def test_list_filters_by_status(self, services):
        ids = build_app(services)
        register_actors(services, ids["app"])
        propose(services, ids)
        assert len(services.processes.list_processes(ids["app"], RuleStatus.INFERRED)["processes"]) == 1
        assert services.processes.list_processes(ids["app"], RuleStatus.VERIFIED)["processes"] == []


# ----------------------------------------------------------------------------- storage
def test_v3_database_migrates_to_v4_in_place(tmp_path):
    path = tmp_path / "v3.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta VALUES('schema_version','3');"
        "CREATE TABLE applications (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, data TEXT NOT NULL);"
    )
    conn.close()
    repo = SQLiteKnowledgeRepository(path)
    names = {r["name"] for r in repo._rows("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"business_actors", "business_processes"} <= names
    assert repo._rows("SELECT value FROM meta WHERE key='schema_version'")[0]["value"] == "4"
    assert repo.stats()["business_processes"] == 0
    repo.close()
    again = SQLiteKnowledgeRepository(path)  # idempotent re-open
    assert again._rows("SELECT value FROM meta WHERE key='schema_version'")[0]["value"] == "4"


def test_processes_survive_a_reopen(services, settings):
    ids = build_app(services)
    register_actors(services, ids["app"])
    pid = propose(services, ids)["process"]["id"]
    reopened = SQLiteKnowledgeRepository(settings.db_path)
    assert reopened.get_process(pid).name == "Loan application approval"
    assert len(reopened.list_actors(ids["app"])) == 2
    assert reopened.list_evidence("process", f"{pid}@1")


def test_existing_discovery_is_unchanged(services):
    ids = build_app(services)
    wf = services.explorer.discover_workflows(ids["app"])
    assert wf["workflows"] and all(w["status"] == "inferred" for w in wf["workflows"])
    assert services.rules.list_rules(ids["app"])["rules"]
