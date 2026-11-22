from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from app import main
from app.services.coding_workspace import CodingWorkspace
from app.services.frontend_scaffold import bootstrap_frontend
from app.services.verification import AcceptanceReviewer, VerificationRunner
from app.workflow.graph import build_graph
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command


def test_verification_blocks_when_workspace_has_no_test_or_build_commands(tmp_path: Path) -> None:
    workspace = CodingWorkspace("verify-run-123", tmp_path / "workspaces")
    workspace.write_files([
        {"path": "README.md", "content": "Generated project", "purpose": "docs"},
        {"path": "frontend/src/pages/Home.tsx", "content": "export const Home = () => null", "purpose": "page"},
    ])

    result = VerificationRunner().run(workspace)

    assert result["status"] == "blocked"
    assert any(item["kind"] == "setup" and item["status"] == "blocked" for item in result["checks"])
    assert next(item for item in result["checks"] if item["kind"] == "security")["status"] == "passed"
    assert result["frontend_bootstrap_available"] is True


def test_node_scripts_run_without_forwarding_credentials(tmp_path: Path, monkeypatch) -> None:
    workspace = CodingWorkspace("verify-run-456", tmp_path / "workspaces")
    (workspace.path / "package.json").write_text(
        '{"scripts":{"test":"vitest run","lint":"eslint .","typecheck":"tsc --noEmit","build":"vite build"}}',
        encoding="utf-8",
    )
    (workspace.path / "node_modules").mkdir()
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-forwarded")
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        commands.append(command)
        assert kwargs["shell"] is False
        assert kwargs["timeout"] == 120
        assert "OPENAI_API_KEY" not in kwargs["env"]
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = VerificationRunner().run(workspace)

    assert result["status"] == "passed"
    assert commands == [["npm", "run", name] for name in ("test", "lint", "typecheck", "build")]
    assert {item["status"] for item in result["checks"] if item["kind"] != "security"} == {"passed"}


def test_node_scripts_are_discovered_in_nested_frontend_project(tmp_path: Path, monkeypatch) -> None:
    workspace = CodingWorkspace("verify-nested-123", tmp_path / "workspaces")
    project = workspace.path / "frontend"
    project.mkdir()
    (project / "package.json").write_text('{"scripts":{"test":"vitest run","build":"vite build"}}', encoding="utf-8")
    (project / "node_modules").mkdir()
    called_cwds: list[Path] = []

    def fake_run(command, **kwargs):
        called_cwds.append(kwargs["cwd"])
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = VerificationRunner().run(workspace)

    assert called_cwds == [project.resolve(), project.resolve()]
    assert [item["name"] for item in result["checks"] if item["kind"] in {"test", "build"}] == [
        "frontend Node test",
        "frontend Node build",
    ]
    assert result["status"] == "passed"


def test_secret_scan_reports_path_but_never_secret_value(tmp_path: Path) -> None:
    workspace = CodingWorkspace("verify-run-789", tmp_path / "workspaces")
    source = workspace.path / "src" / "config.ts"
    source.parent.mkdir()
    source.write_text("export const token = 'ghp_" + "A" * 40 + "';", encoding="utf-8")

    result = VerificationRunner().run(workspace)
    security = next(item for item in result["checks"] if item["kind"] == "security")

    assert security["status"] == "failed"
    assert "src/config.ts" in security["summary"]
    assert "ghp_" not in security["summary"]


def test_acceptance_review_requires_human_when_model_is_not_configured(monkeypatch) -> None:
    from app.services import verification

    monkeypatch.setattr(verification.settings, "openai_api_key", None)
    result = AcceptanceReviewer().review(
        tasks=[{"jira_task_key": "SCRUM-1", "acceptance_criteria": ["The page renders."]}],
        files=[{"path": "src/App.tsx", "content": "export default function App() {}"}],
    )

    assert result["status"] == "needs_human"
    assert result["assessments"][0]["status"] == "unclear"


def test_acceptance_review_marks_omitted_criteria_unclear(monkeypatch) -> None:
    from app.services import verification

    response = SimpleNamespace(
        output_parsed=verification.AcceptanceReview(
            assessments=[
                verification.CriterionAssessment(
                    jira_task_key="SCRUM-1",
                    criterion="First criterion",
                    status="met",
                    evidence_paths=["src/App.tsx"],
                    explanation="The component is present.",
                )
            ]
        )
    )

    class FakeOpenAI:
        def __init__(self, **_kwargs):
            self.responses = SimpleNamespace(parse=lambda **_args: response)

    monkeypatch.setattr(verification.settings, "openai_api_key", "configured")
    monkeypatch.setattr("openai.OpenAI", FakeOpenAI)
    result = AcceptanceReviewer().review(
        tasks=[{"jira_task_key": "SCRUM-1", "acceptance_criteria": ["First criterion", "Second criterion"]}],
        files=[{"path": "src/App.tsx", "content": "export default function App() {}"}],
    )

    assert result["status"] == "needs_human"
    assert [item["status"] for item in result["assessments"]] == ["met", "unclear"]


def test_verification_node_resumes_from_completed_coding_checkpoint(tmp_path: Path) -> None:
    workspace = CodingWorkspace("verify-graph-123", tmp_path / "workspaces")
    workspace.write_files([{"path": "src/App.tsx", "content": "export default function App() {}", "purpose": "page"}])

    class FakeRunner:
        def run(self, _workspace):
            return {"status": "passed", "checks": [{"kind": "test", "status": "passed", "name": "unit tests"}]}

    class FakeReviewer:
        def review(self, **_kwargs):
            return {
                "status": "reviewed",
                "assessments": [{"jira_task_key": "SCRUM-1", "criterion": "Page renders", "status": "met", "evidence_paths": ["src/App.tsx"], "explanation": "Page component exists."}],
            }

    graph = build_graph(
        checkpointer=MemorySaver(),
        coding_workspace_factory=lambda _run_id: workspace,
        verification_runner=FakeRunner(),
        acceptance_reviewer=FakeReviewer(),
    )
    config = {"configurable": {"thread_id": "verify-graph-123"}}
    graph.update_state(
        config,
        {
            "run_id": "verify-graph-123",
            "status": "completed",
            "current_stage": "coding",
            "coding_task_index": 1,
            "coding_tasks": [{"jira_task_key": "SCRUM-1", "acceptance_criteria": ["Page renders"]}],
            "coding_workspace_path": "workspaces/verify-graph-123",
            "events": [],
        },
        as_node="finish_coding",
    )

    graph.invoke(Command(goto="verify_generated_code"), config=config)
    result = graph.get_state(config).values

    assert result["current_stage"] == "verification"
    assert result["verification_results"]["status"] == "passed"
    assert result["acceptance_criteria_results"][0]["status"] == "met"


def test_frontend_scaffold_adds_missing_files_without_overwriting_pages(tmp_path: Path) -> None:
    workspace = CodingWorkspace("scaffold-run-123", tmp_path / "workspaces")
    pages = workspace.path / "frontend" / "src" / "pages"
    pages.mkdir(parents=True)
    for name in ("Home", "Shop", "Wishlist", "Cart", "SignIn"):
        (pages / f"{name}.tsx").write_text(f"export const {name} = () => null", encoding="utf-8")
    original_home = (pages / "Home.tsx").read_text(encoding="utf-8")

    created = bootstrap_frontend(workspace)

    assert "frontend/package.json" in {item["path"] for item in created}
    assert "frontend/src/App.tsx" in {item["path"] for item in created}
    assert (pages / "Home.tsx").read_text(encoding="utf-8") == original_home
    assert '"test": "vitest run"' in (workspace.path / "frontend/package.json").read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="missing page files"):
        bootstrap_frontend(CodingWorkspace("scaffold-empty-123", tmp_path / "workspaces"))


def test_frontend_scaffold_api_creates_files_in_existing_saved_run(monkeypatch, tmp_path: Path) -> None:
    run_id = "scaffold-api-123"
    monkeypatch.setattr(main.settings, "coding_workspace_root", str(tmp_path / "workspaces"))
    workspace = CodingWorkspace(run_id)
    pages = workspace.path / "frontend" / "src" / "pages"
    pages.mkdir(parents=True)
    for name in ("Home", "Shop", "Wishlist", "Cart", "SignIn"):
        (pages / f"{name}.tsx").write_text(f"export const {name} = () => null", encoding="utf-8")
    state = {
        "run_id": run_id,
        "status": "completed",
        "current_stage": "verification",
        "verification_results": {"status": "needs_human", "frontend_bootstrap_available": True},
        "coding_workspace_path": str(workspace.path),
        "events": [],
    }

    class FakeGraph:
        def get_state(self, _config):
            return SimpleNamespace(values=state.copy(), next=())

        def update_state(self, _config, values, **_kwargs):
            state.update(values)

    monkeypatch.setattr(main, "graph", FakeGraph())
    response = TestClient(main.app).post(f"/api/runs/{run_id}/verification/frontend-scaffold")

    assert response.status_code == 200
    assert (workspace.path / "frontend/package.json").is_file()
    assert response.json()["frontend_setup_path"] == str(workspace.path / "frontend")


def test_verification_api_starts_and_bounds_retries(monkeypatch) -> None:
    state = {
        "run_id": "verify-api-123",
        "status": "completed",
        "current_stage": "coding",
        "coding_task_index": 1,
        "coding_tasks": [{"jira_task_key": "SCRUM-1"}],
        "coding_workspace_path": ".idea-to-code/workspaces/verify-api-123",
        "events": [],
        "retry_counts": {},
    }

    class FakeGraph:
        def get_state(self, _config):
            return SimpleNamespace(values=state.copy(), next=())

        def update_state(self, _config, values):
            state.update(values)

        def invoke(self, command, config):
            assert command.goto == "verify_generated_code"
            assert config["configurable"]["thread_id"] == "verify-api-123"
            state.update({
                "status": "completed",
                "current_stage": "verification",
                "verification_results": {"status": "failed"},
                "test_results": {"status": "failed", "checks": []},
                "acceptance_criteria_results": [],
            })

    monkeypatch.setattr(main, "graph", FakeGraph())
    client = TestClient(main.app)

    started = client.post("/api/runs/verify-api-123/verification/start")
    assert started.status_code == 200
    assert started.json()["current_stage"] == "verification"
    assert started.json()["verification_results"]["status"] == "failed"
    assert state["retry_counts"]["verification"] == 0

    retried = client.post("/api/runs/verify-api-123/verification/retry")
    assert retried.status_code == 200
    assert state["retry_counts"]["verification"] == 1

    state["retry_counts"]["verification"] = 2
    capped = client.post("/api/runs/verify-api-123/verification/retry")
    assert capped.status_code == 409
