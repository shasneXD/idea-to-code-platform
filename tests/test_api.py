from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import main
from app.main import app, settings
from app.services.design_generator import DesignSchemaError, LocalDesignGenerator


def test_health_endpoint() -> None:
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def _approval_decision(run, decision, feedback=""):
    review = run["pending_action"]
    return {"decision": decision, "feedback": feedback,
            "approval_id": review["approval_id"], "artifact_hash": review["artifact_hash"]}


def _reach_requirements_review(client):
    run = client.post("/api/runs", json={"idea": "Create a website for my flower shop"}).json()
    url = f"/api/runs/{run['run_id']}"
    answers = {q["id"]: "Not decided" for q in run["pending_action"]["questions"]}
    requirements = client.post(url + "/clarifications", json={"answers": answers})
    assert requirements.status_code == 200
    return url, requirements.json()


def _reach_design_review(client):
    url, requirements = _reach_requirements_review(client)
    design = client.post(url + "/requirements/approval", json=_approval_decision(requirements, "approved"))
    assert design.status_code == 200, design.text
    assert design.json()["pending_action"]["kind"] == "design_approval"
    return url, design.json()


def _reach_jira_review(client):
    url, design = _reach_design_review(client)
    result = client.post(url + "/design/approval", json=_approval_decision(design, "approved")).json()
    assert result["pending_action"]["kind"] == "jira_plan_approval"
    return url, result


def _configure_test_jira(monkeypatch):
    monkeypatch.setattr(settings, "jira_base_url", "https://jira.example.test")
    monkeypatch.setattr(settings, "jira_project_key", "TEST")
    monkeypatch.setattr(settings, "jira_email", "fake@example.test")
    monkeypatch.setattr(settings, "jira_api_token", "fixture")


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
        json=_approval_decision(draft, "approved"),
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "waiting_for_user"
    assert approved.json()["requirements_approved"] is True
    assert approved.json()["pending_action"]["kind"] == "design_approval"
    assert approved.json()["design_spec"]["pages"]

    design_approved = client.post(
        f"/api/runs/{run['run_id']}/design/approval",
        json=_approval_decision(approved.json(), "approved"),
    )
    assert design_approved.status_code == 200
    assert design_approved.json()["status"] == "waiting_for_user"
    assert design_approved.json()["design_approved"] is True
    assert design_approved.json()["pending_action"]["kind"] == "jira_plan_approval"
    assert design_approved.json()["jira_plan"]["stories"]

    rejected_plan = client.post(
        f"/api/runs/{run['run_id']}/jira/approval",
        json=_approval_decision(design_approved.json(), "rejected"),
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
    response = client.post(url + "/jira/approval", json=_approval_decision(run, "changes_requested", "  "))
    assert response.status_code == 422


def test_requirements_cannot_be_replayed_into_the_next_review(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_sqlite_path", str(tmp_path / "runs.sqlite"))
    monkeypatch.setattr(settings, "openai_api_key", None)
    entered, release = Event(), Event()
    generate = LocalDesignGenerator.generate

    def blocked_design(self, **kwargs):
        entered.set()
        assert release.wait(5)
        return generate(self, **kwargs)

    monkeypatch.setattr(LocalDesignGenerator, "generate", blocked_design)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        url, requirements = _reach_requirements_review(client)
        endpoint = url + "/requirements/approval"
        draft_decision = _approval_decision(requirements, "approved")
        first = pool.submit(client.post, endpoint, json=draft_decision)
        try:
            assert entered.wait(5)
            assert client.post(endpoint, json=draft_decision).status_code == 409
        finally:
            release.set()
        design = first.result(timeout=5)
        assert design.status_code == 200, design.text
        assert design.json()["pending_action"]["kind"] == "design_approval"
        assert client.post(url + "/design/approval", json=draft_decision).status_code == 409
        current = client.get(url).json()
        assert current["pending_action"] == design.json()["pending_action"]
        assert current.get("design_approved") is not True


@pytest.mark.parametrize("stage", ["requirements", "design", "architecture"])
def test_reviews_reject_prior_versions_after_revision_and_sqlite_reopen(monkeypatch, tmp_path, stage):
    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_sqlite_path", str(tmp_path / "runs.sqlite"))
    monkeypatch.setattr(settings, "openai_api_key", None)
    _configure_test_jira(monkeypatch)
    monkeypatch.setattr(
        "app.services.jira_client.JiraRestClient.create_plan",
        lambda self, *, run_id, plan: {
            "jira_base_url": "https://jira.example.test", "project_key": "TEST",
            "epic": {"key": "TEST-1", "summary": plan.epic_summary}, "stories": [], "issue_count": 1,
        },
    )
    with TestClient(app) as client:
        if stage == "requirements":
            url, old = _reach_requirements_review(client)
        elif stage == "design":
            url, old = _reach_design_review(client)
        else:
            url, jira = _reach_jira_review(client)
            approved_jira = client.post(url + "/jira/approval", json=_approval_decision(jira, "approved"))
            assert approved_jira.status_code == 200, approved_jira.text
            old = approved_jira.json()
        assert old["pending_action"]["kind"] == f"{stage}_approval"
        endpoint = f"{url}/{stage}/approval"
        changed = client.post(endpoint, json=_approval_decision(old, "changes_requested", "Use the original audience as the first priority."))
        assert changed.status_code == 200, changed.text
        current = changed.json()
        assert current["pending_action"]["kind"] == f"{stage}_approval"
        assert current["pending_action"]["approval_id"] != old["pending_action"]["approval_id"]

    with TestClient(app) as client:
        assert client.post(endpoint, json=_approval_decision(old, "approved")).status_code == 409
        wrong_digest = {**_approval_decision(current, "approved"), "artifact_hash": "0" * 64}
        assert client.post(endpoint, json=wrong_digest).status_code == 409
        stored = client.get(url).json()
        assert stored["pending_action"] == current["pending_action"]
        assert client.post(endpoint, json={"decision": "approved"}).status_code == 422
        rejected = client.post(endpoint, json=_approval_decision(stored, "rejected", "Document why we stopped."))
        assert rejected.status_code == 200, rejected.text
        result = rejected.json()
        assert result["status"] == "rejected"
        assert not result.get("coding_tasks")
        history = [record for record in result["approval_requests"] if record["approval_type"] == stage]
        assert [record["decision"] for record in history] == ["pending", "changes_requested", "pending", "rejected"]
        assert history[-1]["actor"] == "user"
        assert history[-1]["artifact_hash"] == current["pending_action"]["artifact_hash"]


def test_pending_legacy_review_has_stable_public_identity_after_reopen(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_sqlite_path", str(tmp_path / "runs.sqlite"))
    monkeypatch.setattr(settings, "openai_api_key", None)
    with TestClient(app) as client:
        url, current = _reach_requirements_review(client)
        records = [{key: value for key, value in record.items() if key != "approval_id"}
                   for record in current["approval_requests"]]
        main.graph.update_state(
            main._thread_config(current["run_id"]), {"approval_requests": records},
            as_node="prepare_requirements_approval",
        )
        legacy = client.get(url).json()
        assert legacy["pending_action"]["approval_id"] != current["pending_action"]["approval_id"]
    with TestClient(app) as client:
        assert client.get(url).json()["pending_action"] == legacy["pending_action"]
        response = client.post(url + "/requirements/approval", json=_approval_decision(legacy, "approved"))
        assert response.status_code == 200, response.text
        assert response.json()["pending_action"]["kind"] == "design_approval"


@pytest.mark.parametrize(("previous_node", "pending_kind", "status"), [
    ("draft_architecture", "architecture_approval", "waiting_for_user"),
    ("code_next_task", None, "completed"),
])
def test_resume_continues_automatic_checkpoint_without_bypassing_a_review(
    monkeypatch, tmp_path, previous_node, pending_kind, status,
):
    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_sqlite_path", str(tmp_path / "runs.sqlite"))
    monkeypatch.setattr(settings, "openai_api_key", None)
    run_id = "run-saved-automatic-step"
    url = f"/api/runs/{run_id}"
    with TestClient(app):
        main.graph.update_state(
            main._thread_config(run_id),
            {"run_id": run_id, "idea": "A saved test run", "current_stage": "architecture",
             "status": "running", "architecture": {"summary": "Wait for human review"}},
            as_node=previous_node,
        )
    with TestClient(app) as client:
        saved = client.get(url).json()
        assert saved["pending_action"] is None
        assert saved["available_actions"] == [{"kind": "resume_workflow"}]
        response = client.post(url + "/resume")
        assert response.status_code == 200, response.text
        resumed = response.json()
        assert resumed["status"] == status
        assert (resumed["pending_action"] or {}).get("kind") == pending_kind
        assert client.post(url + "/resume").status_code == 409


def test_jira_approval_rejects_stale_decision_after_revision_and_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_sqlite_path", str(tmp_path / "db" / "runs.sqlite"))
    monkeypatch.setattr(settings, "openai_api_key", None)
    with TestClient(app) as client:
        url, first = _reach_jira_review(client)
        unsupported = client.post(url + "/jira/approval", json=_approval_decision(first, "changes_requested", "Remove one story"))
        assert unsupported.status_code == 422
        assert client.get(url).json()["pending_action"] == first["pending_action"]
        response = client.post(url + "/jira/approval", json=_approval_decision(first, "changes_requested", "Epic title: Revised flower shop delivery"))
        assert response.status_code == 200, response.text
        revised = response.json()
        assert revised["jira_plan"]["epic_summary"] == "Revised flower shop delivery"
        assert revised["pending_action"]["approval_id"] != first["pending_action"]["approval_id"]
        assert revised["pending_action"]["artifact_hash"] != first["pending_action"]["artifact_hash"]
    with TestClient(app) as client:
        stale = client.post(url + "/jira/approval", json=_approval_decision(first, "approved"))
        assert stale.status_code == 409
        current = client.get(url).json()
        assert current["pending_action"] == revised["pending_action"]
        assert client.post(url + "/jira/approval", json=_approval_decision(current, "rejected")).json()["status"] == "rejected"
        assert client.post(url + "/jira/approval", json=_approval_decision(current, "rejected")).status_code == 409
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
        winner = pool.submit(client.post, approval_url, json=_approval_decision(first, "changes_requested", "Epic title: Revised flower shop delivery"))
        try:
            assert entered.wait(10)
            assert client.post(approval_url, json=_approval_decision(first, "rejected")).status_code == 409
        finally:
            release.set()
        result = winner.result(timeout=10).json()
        assert result["pending_action"]["approval_id"] != first["pending_action"]["approval_id"]


@pytest.mark.parametrize("initially_configured", [True, False])
def test_jira_destination_cannot_change_under_a_pending_review(monkeypatch, initially_configured):
    monkeypatch.setattr(settings, "checkpoint_backend", "memory")
    monkeypatch.setattr(settings, "openai_api_key", None)
    _configure_test_jira(monkeypatch)
    if not initially_configured:
        monkeypatch.setattr(settings, "jira_base_url", None)
        monkeypatch.setattr(settings, "jira_project_key", None)
    with TestClient(app) as client:
        url, first = _reach_jira_review(client)
        assert first["integrations"]["jira_configured"] is initially_configured
        _configure_test_jira(monkeypatch)
        monkeypatch.setattr(settings, "jira_project_key", "OTHER")
        stale_destination = client.post(url + "/jira/approval", json=_approval_decision(first, "approved"))
        assert stale_destination.status_code == 409
        current = client.get(url).json()
        assert current["integrations"]["jira_destination_changed"]
        assert current["pending_action"]["approval_id"] == first["pending_action"]["approval_id"]
        revised = client.post(url + "/jira/approval", json=_approval_decision(
            current, "changes_requested", "Planning note: Review the configured Jira destination."
        ))
        assert revised.status_code == 200
        resolved = revised.json()
        assert resolved["jira_project_key"] == "OTHER"
        assert not resolved["integrations"]["jira_destination_changed"]
        assert resolved["pending_action"]["approval_id"] != first["pending_action"]["approval_id"]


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
            failed = client.post(url + "/jira/approval", json=_approval_decision(plan, "changes_requested", "Epic title: Revised flower shop delivery")).json()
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
    _configure_test_jira(monkeypatch)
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
            response = client.post(url + "/jira/approval", json=_approval_decision(plan, "approved"))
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
            failed = client.post(url + "/requirements/approval", json=_approval_decision(reviewed, "approved")).json()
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
    requirements = client.post(f"/api/runs/{created['run_id']}/clarifications", json={"answers": answers}).json()

    response = client.post(
        f"/api/runs/{created['run_id']}/requirements/approval",
        json=_approval_decision(requirements, "changes_requested", "  "),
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
