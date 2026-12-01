import json

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app import main
from app.config import settings


@pytest.fixture
def authenticated_app(monkeypatch):
    monkeypatch.setattr(settings, "checkpoint_backend", "memory")
    monkeypatch.setattr(settings, "openai_api_key", None)
    monkeypatch.setattr(settings, "app_access_mode", "bearer")
    tokens = {"alice": "a" * 32, "bob": "b" * 32}
    monkeypatch.setattr(settings, "app_access_tokens", SecretStr(json.dumps(tokens)))
    with TestClient(main.app) as client:
        yield client, {actor: {"Authorization": f"Bearer {token}"} for actor, token in tokens.items()}


def test_bearer_mode_requires_identity_and_isolates_runs(authenticated_app):
    client, headers = authenticated_app
    idea = {"idea": "Create a website for a sample flower shop"}
    assert client.get("/health").status_code == 200
    assert client.get("/api/access").json() == {"authentication_required": True}
    missing = client.post("/api/runs", json=idea)
    assert missing.status_code == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"
    assert client.get("/api/session", headers=headers["alice"]).json() == {"actor": "alice"}

    created = client.post("/api/runs", headers=headers["alice"], json={**idea, "run_owner": "bearer:bob"})
    assert created.status_code == 201
    run = created.json()
    path = f"/api/runs/{run['run_id']}"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=headers["bob"]).status_code == 404
    assert client.get(f"{path}/verification/activity", headers=headers["bob"]).status_code == 404

    answers = {item["id"]: "Not decided" for item in run["pending_action"]["questions"]}
    assert client.post(f"{path}/clarifications", headers=headers["bob"], json={"answers": answers}).status_code == 404
    assert client.post(f"{path}/clarifications", headers=headers["alice"], json={"answers": answers}).status_code == 200
    assert client.get(path, headers=headers["alice"]).status_code == 200


def test_bearer_mode_does_not_expose_ownerless_history_or_accept_imports(authenticated_app):
    client, headers = authenticated_app
    run_id = "legacy-fixture-run"
    main.graph.update_state(main._thread_config(run_id), {
        "run_id": run_id, "idea": "Private legacy data", "status": "rejected", "current_stage": "planning",
    }, as_node="jira_plan_rejected")
    assert client.get(f"/api/runs/{run_id}", headers=headers["alice"]).status_code == 404
    backup = {
        "run_id": "valid-backup-id", "idea": "An old approved project",
        "requirements": {"project": "Store"}, "requirements_approved": True,
        "design_spec": {"summary": "Design"}, "design_approved": True,
    }
    assert client.post("/api/runs/import", headers=headers["alice"], json=backup).status_code == 403


def test_production_cannot_start_in_local_access_mode(monkeypatch):
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "app_access_mode", "local")
    with pytest.raises(RuntimeError, match="requires APP_ACCESS_MODE=bearer"), TestClient(main.app):
        pass


def test_cross_origin_browser_write_is_denied_in_local_mode(monkeypatch):
    monkeypatch.setattr(settings, "checkpoint_backend", "memory")
    monkeypatch.setattr(settings, "openai_api_key", None)
    with TestClient(main.app) as client:
        response = client.post(
            "/api/runs", json={"idea": "Create a website for a sample flower shop"},
            headers={"Origin": "https://unrelated.example"},
        )
        assert response.status_code == 403
        assert client.post(
            "/api/runs", json={"idea": "Create a website for a sample flower shop"},
            headers={"Origin": settings.web_origin},
        ).status_code == 201
