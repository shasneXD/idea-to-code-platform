from fastapi.testclient import TestClient

from app.main import app


def test_health_endpoint() -> None:
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_create_and_read_run() -> None:
    client = TestClient(app)
    created = client.post("/api/runs", json={"idea": "Create a website for my flower shop"})
    assert created.status_code == 201
    run = created.json()
    assert run["current_stage"] == "requirements"
    assert run["status"] == "waiting_for_user"
    fetched = client.get(f"/api/runs/{run['run_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["idea"] == "Create a website for my flower shop"
