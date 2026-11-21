from fastapi.testclient import TestClient

from app.main import app


def test_health_endpoint() -> None:
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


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
        json={"decision": "rejected"},
    )
    assert rejected_plan.status_code == 200
    assert rejected_plan.json()["status"] == "rejected"

    fetched = client.get(f"/api/runs/{run['run_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["requirements_approved"] is True
    assert fetched.json()["design_approved"] is True


def test_jira_plan_changes_require_feedback() -> None:
    client = TestClient(app)
    created = client.post("/api/runs", json={"idea": "Create a website for my flower shop"}).json()
    answers = {
        "audience_and_area": "Local customers",
        "purchase_flow": "Browse bouquets and contact the shop",
        "fulfillment_and_brand": "Pickup, shop name Bloom Room",
    }
    client.post(f"/api/runs/{created['run_id']}/clarifications", json={"answers": answers})
    client.post(f"/api/runs/{created['run_id']}/requirements/approval", json={"decision": "approved"})
    client.post(f"/api/runs/{created['run_id']}/design/approval", json={"decision": "approved"})
    response = client.post(
        f"/api/runs/{created['run_id']}/jira/approval",
        json={"decision": "changes_requested", "feedback": "  "},
    )
    assert response.status_code == 422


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
