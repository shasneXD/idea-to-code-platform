from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from app import main
from app.main import app, settings
from app.services.design_generator import DesignSchemaError, LocalDesignGenerator
from fastapi.testclient import TestClient


def test_health_endpoint() -> None:
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def _jira_decision(run, decision, feedback=""):
    review = run["pending_action"]
    return {"decision": decision, "feedback": feedback,
            "approval_id": review["approval_id"], "artifact_hash": review["artifact_hash"]}


def _reach_jira_review(client):
    run = client.post("/api/runs", json={"idea": "Create a website for my flower shop"}).json()
    url = f"/api/runs/{run['run_id']}"
    answers = {q["id"]: "Not decided" for q in run["pending_action"]["questions"]}
    assert client.post(url + "/clarifications", json={"answers": answers}).status_code == 200
    assert client.post(url + "/requirements/approval", json={"decision": "approved"}).status_code == 200
    result = client.post(url + "/design/approval", json={"decision": "approved"}).json()
    assert result["pending_action"]["kind"] == "jira_plan_approval"
    return url, result


def test_run_clarification_approval_and_checkpoint_resume() -> None:
    client = TestClient(app)
    created = client.post("/api/runs", json={"idea": "Create a website for my flower shop"})

    assert created.status_code == 201
    run = created.json()
    assert run["status"] == "waiting_for_user"
    assert run["current_stage"] == "clarification"
    assert run["pending_action"]["kind"] == "clarification"
    questions = run["pending_action"]["questions"]
    assert len(questions) == 3

    answers = {
        "audience_and_area": "Local customers in Noida",
        "purchase_flow": "Browse bouquets and request orders by contact form; no online payments",
        "fulfillment_and_brand": "Pickup and local delivery; shop is called Bloom Room, botanical green brand",
    }
    clarified = client.post(f"/api/runs/{run['run_id']}/clarifications", json={"answers": answers})
    assert clarified.status_code == 200
    draft = clarified.json()
    assert draft["pending_action"]["kind"] == "requirements_approval"
    assert draft["requirements"]["users"] == ["Local customers in Noida"]
    assert any("Online payments are not included" in item for item in draft["requirements"]["functional_requirements"])
    assert draft["status"] == "waiting_for_user"

    approved = client.post(
        f"/api/runs/{run['run_id']}/requirements/approval",
        json={"decision": "approved"},
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "waiting_for_user"
    assert approved.json()["requirements_approved"] is True
    assert approved.json()["pending_action"]["kind"] == "design_approval"
    assert approved.json()["design_spec"]["pages"]

    design_approved = client.post(
        f"/api/runs/{run['run_id']}/design/approval",
        json={"decision": "approved"},
    )
    assert design_approved.status_code == 200
    assert design_approved.json()["status"] == "waiting_for_user"
    assert design_approved.json()["design_approved"] is True
    assert design_approved.json()["pending_action"]["kind"] == "jira_plan_approval"
    assert design_approved.json()["jira_plan"]["stories"]

    rejected_plan = client.post(
        f"/api/runs/{run['run_id']}/jira/approval",
        json=_jira_decision(design_approved.json(), "rejected"),
    )
    assert rejected_plan.status_code == 200
    assert rejected_plan.json()["status"] == "rejected"

    fetched = client.get(f"/api/runs/{run['run_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["requirements_approved"] is True
    assert fetched.json()["design_approved"] is True


def test_jira_plan_changes_require_feedback() -> None:
    client = TestClient(app)
    url, run = _reach_jira_review(client)
    response = client.post(url + "/jira/approval", json=_jira_decision(run, "changes_requested", "  "))
    assert response.status_code == 422


def test_jira_approval_rejects_stale_decision_after_revision_and_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_sqlite_path", str(tmp_path / "db" / "runs.sqlite"))
    monkeypatch.setattr(settings, "openai_api_key", None)
    with TestClient(app) as client:
        url, first = _reach_jira_review(client)
        unsupported = client.post(url + "/jira/approval", json=_jira_decision(first, "changes_requested", "Remove one story"))
        assert unsupported.status_code == 422
        assert client.get(url).json()["pending_action"] == first["pending_action"]
        response = client.post(url + "/jira/approval", json=_jira_decision(first, "changes_requested", "Epic title: Revised flower shop delivery"))
        assert response.status_code == 200, response.text
        revised = response.json()
        assert revised["jira_plan"]["epic_summary"] == "Revised flower shop delivery"
        assert revised["pending_action"]["approval_id"] != first["pending_action"]["approval_id"]
        assert revised["pending_action"]["artifact_hash"] != first["pending_action"]["artifact_hash"]
    with TestClient(app) as client:
        stale = client.post(url + "/jira/approval", json=_jira_decision(first, "approved"))
        assert stale.status_code == 409
        current = client.get(url).json()
        assert current["pending_action"] == revised["pending_action"]
        assert client.post(url + "/jira/approval", json=_jira_decision(current, "rejected")).json()["status"] == "rejected"
        assert client.post(url + "/jira/approval", json=_jira_decision(current, "rejected")).status_code == 409
    history = [entry for entry in current["approval_requests"] if entry["approval_type"] == "jira_plan"]
    assert [entry["decision"] for entry in history] == ["pending", "changes_requested", "pending"]
    evidence = revised["jira_plan"]["stories"][0]["tasks"][0]["acceptance_evidence"]
    assert evidence == first["jira_plan"]["stories"][0]["tasks"][0]["acceptance_evidence"]
    assert evidence[0]["criterion_id"] == "S1-T1-C1"


def test_concurrent_jira_request_cannot_consume_the_same_approval(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_sqlite_path", str(tmp_path / "db" / "runs.sqlite"))
    monkeypatch.setattr(settings, "openai_api_key", None)
    entered = Event()
    release = Event()

    def slow_revision(plan, feedback):
        entered.set()
        assert release.wait(10)
        return main.revise_local_plan(plan, feedback)

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        url, first = _reach_jira_review(client)
        monkeypatch.setattr("app.workflow.graph.revise_local_plan", slow_revision)
        approval_url = url + "/jira/approval"
        winner = pool.submit(client.post, approval_url, json=_jira_decision(first, "changes_requested", "Epic title: Revised flower shop delivery"))
        try:
            assert entered.wait(10)
            assert client.post(approval_url, json=_jira_decision(first, "rejected")).status_code == 409
        finally:
            release.set()
        result = winner.result(timeout=10).json()
        assert result["pending_action"]["approval_id"] != first["pending_action"]["approval_id"]


def test_jira_destination_cannot_change_under_a_pending_review(monkeypatch):
    monkeypatch.setattr(settings, "checkpoint_backend", "memory")
    monkeypatch.setattr(settings, "openai_api_key", None)
    monkeypatch.setattr(settings, "jira_email", "fake@example.test")
    monkeypatch.setattr(settings, "jira_api_token", "fixture")
    with TestClient(app) as client:
        url, first = _reach_jira_review(client)
        monkeypatch.setattr(settings, "jira_project_key", "OTHER")
        stale_destination = client.post(url + "/jira/approval", json=_jira_decision(first, "approved"))
        assert stale_destination.status_code == 409
        current = client.get(url).json()
        assert current["integrations"]["jira_destination_changed"]
        assert current["pending_action"]["approval_id"] == first["pending_action"]["approval_id"]


def test_failed_jira_plan_revision_offers_draft_recovery(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_sqlite_path", str(tmp_path / "db" / "runs.sqlite"))
    monkeypatch.setattr(settings, "openai_api_key", None)

    def fail_revision(plan, feedback):
        raise RuntimeError("Simulated plan drafting outage")

    with TestClient(app) as client:
        url, plan = _reach_jira_review(client)
        with monkeypatch.context() as failing:
            failing.setattr("app.workflow.graph.revise_local_plan", fail_revision)
            failed = client.post(url + "/jira/approval", json=_jira_decision(plan, "changes_requested", "Epic title: Revised flower shop delivery")).json()
            assert failed["errors"][-1]["code"] == "JIRA_PLAN_GENERATION_FAILED"
            assert failed["available_actions"] == [{"kind": "retry_jira_plan"}]
            assert client.post(url + "/jira/retry").status_code == 409
        resumed = client.post(url + "/jira/plan/retry").json()
        assert resumed["pending_action"]["kind"] == "jira_plan_approval"
        assert resumed["jira_plan"]["epic_summary"] == "Revised flower shop delivery"


def test_architecture_retry_preserves_confirmed_jira_hierarchy(monkeypatch, tmp_path):
    from app.services.architecture_generator import ArchitectureGenerator

    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_sqlite_path", str(tmp_path / "db" / "runs.sqlite"))
    monkeypatch.setattr(settings, "openai_api_key", None)
    monkeypatch.setattr(settings, "jira_email", "fake@example.test")
    monkeypatch.setattr(settings, "jira_api_token", "fixture")
    writes = []

    def create_plan(self, *, run_id, plan):
        writes.append(run_id)
        return {"project_key": "TEST", "jira_base_url": "https://jira.example.test",
                "epic": {"key": "TEST-1", "summary": plan.epic_summary}, "stories": [], "issue_count": 1}

    def fail_architecture(self, **kwargs):
        raise RuntimeError("Simulated architecture outage")

    monkeypatch.setattr("app.services.jira_client.JiraRestClient.create_plan", create_plan)
    with monkeypatch.context() as failing:
        failing.setattr(ArchitectureGenerator, "generate", fail_architecture)
        with TestClient(app) as client:
            url, plan = _reach_jira_review(client)
            response = client.post(url + "/jira/approval", json=_jira_decision(plan, "approved"))
            assert response.status_code == 200, response.text
            failed = response.json()
            assert failed["current_stage"] == "architecture"
            assert failed["errors"][-1]["code"] == "ARCHITECTURE_GENERATION_FAILED"
            assert failed["jira_issue_map"]["epic"]["key"] == "TEST-1"
            assert failed["available_actions"] == [{"kind": "retry_architecture"}]
            assert client.post(url + "/jira/retry").status_code == 409
    with TestClient(app) as client:
        response = client.post(url + "/architecture/retry")
        assert response.status_code == 200, response.text
        assert response.json()["pending_action"]["kind"] == "architecture_approval"
        assert response.json()["jira_issue_map"] == failed["jira_issue_map"]
    assert writes == [failed["run_id"]]


def test_approved_milestone_three_backup_imports_without_reapproval() -> None:
    client = TestClient(app)
    backup = {
        "run_id": "legacy-run-123",
        "idea": "Create a website for my flower shop",
        "constraints": [],
        "requirements": {
            "problem": "Create a flower shop website.",
            "product_objective": "Help local customers discover flower arrangements.",
            "users": ["Local customers"],
            "functional_requirements": ["Customers can browse arrangements."],
            "acceptance_criteria": ["Customers can browse the catalog."],
        },
        "requirements_approved": True,
        "design_spec": {"summary": "A botanical floral storefront", "pages": []},
        "design_approved": True,
        "approval_requests": [
            {"approval_type": "requirements", "decision": "approved", "requested_at": "2026-01-01"},
            {"approval_type": "design", "decision": "approved", "requested_at": "2026-01-01"},
        ],
        "events": [],
        "next_nodes": [],
        "pending_action": None,
    }
    imported = client.post("/api/runs/import", json=backup)
    assert imported.status_code == 201
    assert imported.json()["run_id"] == backup["run_id"]
    assert imported.json()["requirements_approved"] is True
    assert imported.json()["design_approved"] is True
    assert imported.json()["pending_action"]["kind"] == "jira_plan_approval"


def test_import_rejects_unapproved_legacy_state() -> None:
    client = TestClient(app)
    response = client.post(
        "/api/runs/import",
        json={
            "run_id": "legacy-run-unapproved",
            "idea": "Create a flower shop website",
            "requirements": {"problem": "A flower site"},
            "requirements_approved": True,
            "design_spec": {"summary": "A site"},
            "design_approved": True,
            "approval_requests": [],
        },
    )
    assert response.status_code == 422


def test_api_checkpoint_survives_backend_restart(monkeypatch, tmp_path) -> None:
    checkpoint_path = tmp_path / "runs.sqlite"
    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_sqlite_path", str(checkpoint_path))
    with TestClient(app) as first_process:
        created = first_process.post(
            "/api/runs", json={"idea": "Create a website for my flower shop"}
        ).json()
    with TestClient(app) as restarted_process:
        restored = restarted_process.get(f"/api/runs/{created['run_id']}")
    assert restored.status_code == 200
    assert restored.json()["idea"] == "Create a website for my flower shop"
    assert restored.json()["pending_action"]["kind"] == "clarification"


@pytest.mark.parametrize("legacy", [False, True])
def test_failed_design_resumes_saved_approval_after_restart(monkeypatch, tmp_path, legacy):
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_sqlite_path", str(tmp_path / "runs.sqlite"))
    attempts = []

    def invalid_schema(self, **kwargs):
        attempts.append(kwargs)
        raise DesignSchemaError("OpenAI rejected the design response schema.")

    with monkeypatch.context() as failing:
        failing.setattr(LocalDesignGenerator, "generate", invalid_schema)
        if legacy:
            def old_failure(run_id, _exc):
                main._record_workflow_failure(run_id, "REQUIREMENTS_APPROVAL_FAILED", "The requirements decision could not be saved.")
            failing.setattr(main, "_record_design_failure", old_failure)
        with TestClient(app) as client:
            run = client.post("/api/runs", json={"idea": "Create a candle shop"}).json()
            url = f"/api/runs/{run['run_id']}"
            assert client.post(url + "/design/retry").status_code == 409
            answers = {q["id"]: "Not decided" for q in run["pending_action"]["questions"]}
            reviewed = client.post(url + "/clarifications", json={"answers": answers}).json()
            assert reviewed["pending_action"]["kind"] == "requirements_approval"
            failed = client.post(url + "/requirements/approval", json={"decision": "approved"}).json()
            assert failed["status"] == "failed"
            assert failed["requirements_approved"] is True
            assert failed["errors"][-1]["code"] == ("REQUIREMENTS_APPROVAL_FAILED" if legacy else "DESIGN_GENERATION_FAILED")
            assert len(attempts) == 1
            if not legacy:
                with main._design_retry(run["run_id"]):
                    assert client.post(url + "/design/retry").status_code == 409
                for _ in range(2):
                    failed = client.post(url + "/design/retry").json()
                assert len(attempts) == 3
                assert failed["pending_action"] is None
                assert client.post(url + "/design/retry").status_code == 409
                assert "Both design retries" in failed["errors"][-1]["message"]
                return

    with TestClient(app) as client:
        saved = client.get(url).json()
        assert saved["pending_action"] == {"kind": "retry_design"}
        recovered = client.post(url + "/design/retry").json()
        assert recovered["run_id"] == run["run_id"]
        assert recovered["requirements"] == reviewed["requirements"]
        assert recovered["clarification_answers"] == saved["clarification_answers"]
        assert recovered["approval_requests"][:-1] == saved["approval_requests"]
        assert recovered["approval_requests"][-1]["approval_type"] == "design"
        assert recovered["pending_action"]["kind"] == "design_approval"
        assert recovered["design_spec"]["design_system"]["colors"]
        assert recovered["errors"] == []
        assert client.post(url + "/design/retry").status_code == 409


def test_clarification_rejects_missing_answers_and_wrong_stage() -> None:
    client = TestClient(app)
    created = client.post("/api/runs", json={"idea": "Create a flower shop website"}).json()
    missing = client.post(
        f"/api/runs/{created['run_id']}/clarifications",
        json={"answers": {"audience_and_area": "Local customers"}},
    )
    assert missing.status_code == 422

    answers = {
        "audience_and_area": "Not decided",
        "purchase_flow": "Not decided",
        "fulfillment_and_brand": "Not decided",
    }
    resumed = client.post(
        f"/api/runs/{created['run_id']}/clarifications", json={"answers": answers}
    )
    assert resumed.status_code == 200

    wrong_stage = client.post(
        f"/api/runs/{created['run_id']}/clarifications", json={"answers": answers}
    )
    assert wrong_stage.status_code == 409
    assert resumed.json()["requirements"]["missing_information"]


def test_requirements_change_request_requires_feedback() -> None:
    client = TestClient(app)
    created = client.post("/api/runs", json={"idea": "Create a flower shop website"}).json()
    answers = {
        "audience_and_area": "Local customers",
        "purchase_flow": "Browse products and contact the shop",
        "fulfillment_and_brand": "Pickup, shop name Bloom Room",
    }
    client.post(f"/api/runs/{created['run_id']}/clarifications", json={"answers": answers})

    response = client.post(
        f"/api/runs/{created['run_id']}/requirements/approval",
        json={"decision": "changes_requested", "feedback": "  "},
    )
    assert response.status_code == 422


def test_coding_recovery_is_human_authorized_and_single_use(monkeypatch) -> None:
    state = {
        "run_id": "coding-recovery-run",
        "idea": "Create a flower shop website",
        "status": "failed",
        "current_stage": "coding",
        "retry_counts": {"coding": 2},
        "errors": [{"code": "CODING_TASK_FAILED", "message": "Previous failure"}],
        "events": [],
        "coding_tasks": [{"jira_task_key": "SCRUM-59", "summary": "Implement requirement 1", "status": "queued"}],
        "coding_task_index": 0,
    }

    class FakeGraph:
        def get_state(self, _config):
            return SimpleNamespace(values=state.copy(), next=("code_next_task",))

        def update_state(self, _config, values):
            state.update(values)

        def invoke(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(main, "graph", FakeGraph())
    client = TestClient(app)
    recovered = client.post(
        "/api/runs/coding-recovery-run/coding/recover",
        json={"reason": "Verified the API key and organization billing"},
    )

    assert recovered.status_code == 200
    assert recovered.json()["retry_counts"] == {"coding": 0, "coding_recoveries": 1}
    assert recovered.json()["status"] == "running"
    assert recovered.json()["errors"] == []

    repeated = client.post(
        "/api/runs/coding-recovery-run/coding/recover",
        json={"reason": "Trying to recover a second time"},
    )
    assert repeated.status_code == 409
