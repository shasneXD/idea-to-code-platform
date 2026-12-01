from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from app import main
from app.services.coding_workspace import CodingWorkspace
from app.services.frontend_scaffold import bootstrap_frontend
from app.services.verification import AcceptanceReviewer, VerificationRunner
from app.services.verification_snapshot import capture_verification_snapshot
from app.services.verification_worker import CommandResult
from app.workflow.graph import build_graph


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
    assert result["frontend_bootstrap_available"] is False


def test_node_scripts_are_dispatched_as_fixed_operations(tmp_path: Path, monkeypatch) -> None:
    workspace = CodingWorkspace("verify-run-456", tmp_path / "workspaces")
    (workspace.path / "package.json").write_text(
        '{"scripts":{"test":"vitest run","lint":"eslint .","typecheck":"tsc --noEmit","build":"vite build"}}',
        encoding="utf-8",
    )
    (workspace.path / "node_modules").mkdir()
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-forwarded")
    operations: list[str] = []
    staged_roots: set[Path] = set()

    def fake_run(root, project, operation):
        operations.append(operation)
        assert root == project and root != workspace.path
        assert (root / "package.json").read_bytes() == (workspace.path / "package.json").read_bytes()
        staged_roots.add(root)
        return CommandResult(exit_code=0, output="ok")

    monkeypatch.setattr("app.services.verification.run_isolated", fake_run)
    result = VerificationRunner().run(workspace)

    assert result["status"] == "passed"
    assert operations == [f"npm:{name}" for name in ("test", "lint", "typecheck", "build")]
    assert len(staged_roots) == 1
    assert result["checks"][1]["check_id"] == "npm:test:."
    assert {item["status"] for item in result["checks"] if item["kind"] != "security"} == {"passed"}


def test_node_scripts_are_discovered_in_nested_frontend_project(tmp_path: Path, monkeypatch) -> None:
    workspace = CodingWorkspace("verify-nested-123", tmp_path / "workspaces")
    project = workspace.path / "frontend"
    project.mkdir()
    (project / "package.json").write_text('{"scripts":{"test":"vitest run","build":"vite build"}}', encoding="utf-8")
    (project / "node_modules").mkdir()
    called_cwds: list[str] = []

    def fake_run(root, project, operation):
        assert root != workspace.path
        called_cwds.append(project.relative_to(root).as_posix())
        return CommandResult(exit_code=0, output="ok")

    monkeypatch.setattr("app.services.verification.run_isolated", fake_run)
    result = VerificationRunner().run(workspace)

    assert called_cwds == ["frontend", "frontend"]
    assert [item["name"] for item in result["checks"] if item["kind"] in {"test", "build"}] == [
        "frontend Node test",
        "frontend Node build",
    ]
    assert result["status"] == "passed"


def test_secret_scan_blocks_dispatch_and_never_reports_the_value(tmp_path: Path, monkeypatch) -> None:
    workspace = CodingWorkspace("verify-run-789", tmp_path / "workspaces")
    source = workspace.path / "src" / "config.ts"
    source.parent.mkdir()
    source.write_text("x" * 131_070 + "\nexport const token = 'ghp_" + "A" * 40 + "';", encoding="utf-8")
    (workspace.path / "package.json").write_text('{"scripts":{"test":"fixture"}}')
    (workspace.path / ".env.local").write_text("SAMPLE=fixture")
    monkeypatch.setattr("app.services.verification.run_isolated", lambda *_: pytest.fail("Unsafe workspace was dispatched"))

    result = VerificationRunner().run(workspace)
    security = next(item for item in result["checks"] if item["kind"] == "security")

    assert security["status"] == "failed"
    assert "src/config.ts" in security["summary"]
    assert ".env.local" in security["summary"]
    assert "ghp_" not in security["summary"]
    assert len(result["checks"]) == 1


def test_acceptance_review_requires_human_when_model_is_not_configured(monkeypatch) -> None:
    from app.services import verification

    monkeypatch.setattr(verification.settings, "openai_api_key", None)
    result = AcceptanceReviewer().review(
        tasks=[{"jira_task_key": "SCRUM-1", "planned_criteria": [
            {"criterion_id": "S1-T1-C1", "criterion": "The component exists.", "target": "App component",
             "evidence_type": "source", "source_paths": ["src/App.tsx"]},
        ]}],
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
                    criterion_id="S1-T1-C1",
                    criterion="First criterion",
                    status="met",
                    evidence_paths=["src/App.tsx"],
                    evidence_snippets=[{"path": "src/App.tsx", "quote": "export default function App() {}"}],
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
        tasks=[{"jira_task_key": "SCRUM-1", "planned_criteria": [
            {"criterion_id": f"S1-T1-C{index}", "criterion": name, "target": "App component",
             "evidence_type": "source", "source_paths": ["src/App.tsx"]}
            for index, name in enumerate(("First criterion", "Second criterion"), 1)
        ]}],
        files=[{"path": "src/App.tsx", "content": "export default function App() {}"}],
    )

    assert result["status"] == "needs_human"
    assert [item["status"] for item in result["assessments"]] == ["met", "unclear"]


def test_planned_runtime_evidence_precedes_source_review(monkeypatch):
    from app.services import verification, wordpress

    monkeypatch.setattr(verification.settings, "openai_api_key", None)
    tasks = [{"jira_task_key": "SHOP-1", "planned_criteria": [
        {"criterion_id": "S1-T1-C1", "criterion": "The CI suite finishes green", "target": "Backend suite", "evidence_type": "test_suite", "check_id": "pytest:backend"},
        {"criterion_id": "S1-T1-C2", "criterion": "The basket recalculates on quantity changes", "target": "WooCommerce Store API cart", "evidence_type": "woocommerce_cart_totals", "check_id": "woocommerce:cart-totals"},
        {"criterion_id": "S1-T1-C3", "criterion": "Email received after order placement", "target": "Order confirmation inbox", "evidence_type": "manual"},
    ]}]
    checks = [{"kind": "test", "name": "pytest", "status": "passed", "exit_code": 0, "check_id": "pytest:backend"},
              {"kind": "integration", "name": wordpress.COMMERCE_CHECK, "status": "passed", "exit_code": 0,
               "observations": ["woocommerce:cart-totals"]}]
    result = AcceptanceReviewer().review(tasks=tasks, files=[], checks=checks)
    assert result["status"] == "reviewed"
    assert [item["status"] for item in result["assessments"]] == ["met", "met", "unclear"]
    assert result["assessments"][0]["evidence_checks"] == ["pytest"]
    blocked = AcceptanceReviewer().review(tasks=tasks, files=[], checks=[{**checks[0], "status": "blocked", "exit_code": None}])
    assert [item["status"] for item in blocked["assessments"]] == ["unclear", "unclear", "unclear"]
    unrelated = AcceptanceReviewer().review(tasks=tasks, files=[], checks=[
        {**checks[0], "check_id": "pytest:catalog"},
        {**checks[1], "observations": ["woocommerce:variation-stock"]},
    ])
    assert [item["status"] for item in unrelated["assessments"]] == ["unclear", "unclear", "unclear"]


def test_planned_source_review_matches_id_and_keeps_runtime_out_of_model_prompt(monkeypatch):
    from app.services import verification

    monkeypatch.setattr(verification.settings, "openai_api_key", "fixture")
    rows = [
        {"criterion_id": "S1-T1-C1", "criterion": "Tests pass", "target": "Project suite", "evidence_type": "test_suite", "check_id": "project:test-suite"},
        {"criterion_id": "S1-T1-C2", "criterion": "The required labels are present", "target": "Cart", "evidence_type": "source", "source_paths": ["src/Cart.tsx"]},
        {"criterion_id": "S1-T1-C3", "criterion": "The required labels are present", "target": "Checkout", "evidence_type": "source", "source_paths": ["src/Checkout.tsx"]},
    ]

    def parse(**kwargs):
        scope = json.loads(kwargs["input"][1]["content"])
        assert scope["tasks"][0]["planned_criteria"] == rows[1:]
        assert scope["checks"] == []
        assert {file["path"] for file in scope["files"]} == {"src/Cart.tsx", "src/Checkout.tsx"}
        return SimpleNamespace(output_parsed=verification.AcceptanceReview(assessments=[
            verification.CriterionAssessment(jira_task_key="SHOP-1", criterion_id="S1-T1-C2",
                criterion="Paraphrased model response", evidence_paths=["src/Cart.tsx"],
                evidence_snippets=[verification.SourceExcerpt(path="src/Cart.tsx", quote="aria-label=\"Cart\"")],
                status="met", explanation="The label appears in the cart component."),
            verification.CriterionAssessment(jira_task_key="SHOP-1", criterion_id="S1-T1-C3",
                criterion="Checkout criterion quoted from the wrong file", evidence_paths=["src/Cart.tsx"],
                evidence_snippets=[verification.SourceExcerpt(path="src/Cart.tsx", quote="aria-label=\"Cart\"")],
                status="met", explanation="The cart label is genuine but checks the wrong target."),
        ]))

    monkeypatch.setattr("openai.OpenAI", lambda **_: SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    results = AcceptanceReviewer().review(tasks=[{"jira_task_key": "SHOP-1", "planned_criteria": rows}],
        files=[{"path": "src/Cart.tsx", "content": 'export default () => <section aria-label="Cart" />;'},
               {"path": "src/Checkout.tsx", "content": "export default () => null;"},
               {"path": "src/Excluded.tsx", "content": "not approved for review"}],
        checks=[{"name": "pytest", "kind": "test", "status": "failed", "exit_code": 1, "check_id": "pytest:."}])
    assert results["status"] == "reviewed"
    assert [item["status"] for item in results["assessments"]] == ["not_met", "met", "unclear"]
    assert results["assessments"][1]["criterion"] == rows[1]["criterion"]


def test_planned_source_with_missing_or_invented_quote_is_not_verified(monkeypatch):
    from app.services import verification
    from app.services.acceptance_evidence import verification_status

    monkeypatch.setattr(verification.settings, "openai_api_key", "fixture")
    row = {"criterion_id": "S1-T1-C1", "criterion": "The cart has an accessible label", "target": "Cart", "evidence_type": "source", "source_paths": ["src/Cart.tsx"]}
    response = verification.CriterionAssessment(
        jira_task_key="SHOP-1", criterion_id=row["criterion_id"], criterion=row["criterion"], status="met",
        evidence_paths=["src/Cart.tsx"], explanation="The label appears in the cart component.",
    )
    for snippets in ([], [verification.SourceExcerpt(path="src/Cart.tsx", quote='aria-label="Cart"')]):
        model_response = verification.AcceptanceReview(assessments=[response.model_copy(update={"evidence_snippets": snippets})])
        monkeypatch.setattr(AcceptanceReviewer, "_ask_source_model", staticmethod(lambda *_, result=model_response: result))
        result = AcceptanceReviewer().review(tasks=[{"jira_task_key": "SHOP-1", "planned_criteria": [row]}],
                                             files=[{"path": "src/Cart.tsx", "content": "export default () => <section />;"}])
        assert result["assessments"][0]["status"] == "unclear"
        assert verification_status("passed", result["status"], result["assessments"]) == "needs_human"
    assert verification_status("passed", "reviewed", [response.model_dump()]) == "needs_human"


def test_verification_node_resumes_from_completed_coding_checkpoint(tmp_path: Path) -> None:
    workspace = CodingWorkspace("verify-graph-123", tmp_path / "workspaces")
    workspace.write_files([{"path": "src/App.tsx", "content": "export default function App() {}", "purpose": "page"}])

    class FakeRunner:
        def run(self, captured):
            assert captured.path != workspace.path
            (workspace.path / "src/App.tsx").write_text("changed during verification")
            return {"status": "passed", "checks": [{"kind": "test", "status": "passed", "name": "unit tests"}]}

    class FakeReviewer:
        def review(self, *, files, **_kwargs):
            assert files[0]["content"] == "export default function App() {}"
            return {
                "status": "reviewed",
                "assessments": [{"jira_task_key": "SCRUM-1", "criterion_id": "S1-T1-C1", "criterion": "Page component exists",
                                 "target": "App component", "evidence_type": "source", "status": "met",
                                 "source_paths": ["src/App.tsx"],
                                 "evidence_paths": ["src/App.tsx"], "evidence_snippets": [{"path": "src/App.tsx", "quote": "export default function App() {}"}],
                                 "explanation": "Page component exists."}],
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
    digest = result["verification_results"]["workspace_digest"]
    assert digest == result["test_results"]["checks"][0]["workspace_digest"]
    assert digest == result["acceptance_criteria_results"][0]["workspace_digest"]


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

        def update_state(self, _config, values, *, as_node):
            assert as_node == "queue_verification"
            state.update(values)

        def invoke(self, command, config, *, durability):
            assert command is None
            assert durability == "sync"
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


def test_existing_setup_can_verify_once_after_install_at_retry_limit(monkeypatch, tmp_path):
    run_id = "completed-setup"
    state = {
        "run_id": run_id, "status": "completed", "current_stage": "verification",
        "frontend_setup_path": str(tmp_path), "retry_counts": {"verification": 2},
        "verification_results": {"status": "failed"},
        "test_results": {"checks": [{"name": "Test/build setup", "status": "blocked"}]},
    }
    client = TestClient(main.app)
    base = f"/api/runs/{run_id}"

    class FakeGraph:
        def get_state(self, _config):
            return SimpleNamespace(values=state.copy(), next=())

        def update_state(self, _config, values, *, as_node):
            assert as_node == "queue_verification"
            state.update(values)

        def invoke(self, command, config, *, durability):
            assert command is None
            assert durability == "sync"
            main.verification_activity.report(run_id, "Running frontend Node test")
            assert client.get(f"{base}/verification/activity").json()["step"] == "Running frontend Node test"
            assert client.post(f"{base}/verification/retry").status_code == 409
            state.update(status="completed", verification_results={"status": "failed"})

    monkeypatch.setattr(main, "graph", FakeGraph())
    assert client.get(base).json()["verification_after_setup"]
    assert "npm install" in client.post(f"{base}/verification/retry").json()["detail"]
    assert state["retry_counts"] == {"verification": 2}
    (tmp_path / "node_modules").mkdir()
    finished = client.post(f"{base}/verification/retry").json()
    assert not finished["verification_after_setup"]
    assert finished["verification_activity"] is None
    assert client.post(f"{base}/verification/retry").status_code == 409


def test_interrupted_first_verification_resumes_without_requeue_or_retry_charge(tmp_path, monkeypatch):
    run_id = "queued-verify-run"
    monkeypatch.setattr(main.settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(main.settings, "checkpoint_sqlite_path", str(tmp_path / "checkpoints.sqlite"))
    monkeypatch.setattr(main.settings, "coding_workspace_root", str(tmp_path / "workspaces"))
    monkeypatch.setattr(main.settings, "openai_api_key", None)
    workspace = CodingWorkspace(run_id)
    (workspace.path / "README.md").write_text("Saved project")
    config = main._thread_config(run_id)
    base = f"/api/runs/{run_id}/verification"
    with TestClient(main.app):
        main.graph.update_state(config, {
            "run_id": run_id, "status": "running", "current_stage": "verification",
            "coding_workspace_path": str(workspace.path), "retry_counts": {"verification": 0},
            "events": [{"timestamp": "2026-12-01T00:00:00Z", "stage": "verification", "kind": "info", "message": "Previously queued."}],
        }, as_node="queue_verification")
        assert main.graph.get_state(config).next == ("verify_generated_code",)

    monkeypatch.setattr(VerificationRunner, "run", lambda *_: {"status": "passed", "checks": []})
    with TestClient(main.app) as restarted:
        # An independently held workflow lock represents another API worker.
        with main.lock_workflow(run_id):
            assert restarted.post(base + "/start").status_code == 409
        assert restarted.get(f"/api/runs/{run_id}").json()["verification_pending"]
        result = restarted.post(base + "/start")
        assert result.status_code == 200
        report = result.json()
        assert not report["verification_pending"]
        assert report["verification_results"]["workspace_digest"]
        assert report["retry_counts"] == {"verification": 0}
        assert [e["message"] for e in report["events"]][:1] == ["Previously queued."]
        assert len(report["events"]) == 2


def test_passed_workspace_can_be_reverified_after_an_edit(tmp_path, monkeypatch):
    run_id = "edited-verify-run"
    monkeypatch.setattr(main.settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(main.settings, "checkpoint_sqlite_path", str(tmp_path / "checkpoints.sqlite"))
    monkeypatch.setattr(main.settings, "coding_workspace_root", str(tmp_path / "workspaces"))
    monkeypatch.setattr(main.settings, "openai_api_key", None)
    workspace = CodingWorkspace(run_id)
    source = workspace.path / "README.md"
    source.write_text("Original project")
    with capture_verification_snapshot(workspace) as snapshot:
        original_digest = snapshot.digest
    seen = []

    def fake_run(_runner, snapshot):
        seen.append((snapshot.path / source.name).read_text())
        return {"status": "passed", "checks": []}

    monkeypatch.setattr(VerificationRunner, "run", fake_run)
    base = f"/api/runs/{run_id}/verification"
    with TestClient(main.app) as client:
        main.graph.update_state(main._thread_config(run_id), {
            "run_id": run_id, "current_stage": "verification", "status": "completed",
            "coding_workspace_path": str(workspace.path), "retry_counts": {"verification": 2},
            "verification_results": {"status": "passed", "workspace_digest": original_digest},
            "test_results": {"status": "passed", "checks": [], "workspace_digest": original_digest},
        }, as_node="verify_generated_code")
        assert client.post(base + "/retry").status_code == 409
        source.write_text("Edited project")
        assert client.post(base + "/evidence").status_code == 409
        retried = client.post(base + "/retry")
        assert retried.status_code == 200, retried.text
        assert retried.json()["retry_counts"]["verification"] == 0
        assert retried.json()["verification_results"]["workspace_digest"] != original_digest
        assert seen == ["Edited project"]


def test_unbound_saved_criteria_abstain_without_calling_the_model(monkeypatch):
    from app.services import verification

    criteria = ["Relevant loading states", "Tests pass in the project test suite."]
    task = {"jira_task_key": "SCRUM-50", "summary": "Implement Wishlist page behavior",
            "story_summary": "Wishlist", "acceptance_criteria": criteria}
    monkeypatch.setattr("openai.OpenAI", lambda **_: pytest.fail("Unbound criteria reached the source model"))
    monkeypatch.setattr(verification.settings, "openai_api_key", "test")
    result = AcceptanceReviewer().review(
        tasks=[task], files=[{"path": "frontend/src/pages/Home.tsx"}, {"path": "frontend/src/pages/Wishlist.tsx"}],
        design={"pages": ["Wishlist"]},
        checks=[{"name": "frontend Node test", "kind": "test", "status": "failed", "exit_code": 1}],
    )
    assert [a["status"] for a in result["assessments"]] == ["unclear", "unclear"]
    assert "approved source paths" in result["reason"]


def test_verify_after_scaffold_resumes_only_verification_from_sqlite(monkeypatch, tmp_path):
    """A restored terminal checkpoint must schedule exactly one node for the retest."""
    run_id = "sqlite-scaffolded"
    monkeypatch.setattr(main.settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(main.settings, "checkpoint_sqlite_path", str(tmp_path / "db" / "runs.sqlite"))
    monkeypatch.setattr(main.settings, "coding_workspace_root", str(tmp_path / "workspaces"))
    monkeypatch.setattr(main.settings, "openai_api_key", None)
    frontend = CodingWorkspace(run_id).path / "frontend"
    (frontend / "node_modules").mkdir(parents=True)
    with TestClient(main.app) as client:
        main.graph.update_state(main._thread_config(run_id), {
            "run_id": run_id, "status": "completed", "current_stage": "verification",
            "coding_task_index": 1, "coding_tasks": [{"jira_task_key": "SCRUM-50"}],
            "verification_results": {"status": "failed"}, "frontend_setup_path": str(frontend),
            "test_results": {"checks": [{"name": "Test/build setup", "status": "blocked"}]},
        }, as_node="verify_generated_code")
        result = client.post(f"/api/runs/{run_id}/verification/retry").json()
        assert "completed_at" in result["verification_results"]
        assert result["status"] == "completed" and result["next_nodes"] == []
        assert result["current_stage"] == "verification" and result.get("errors", []) == []
        assert result["coding_task_index"] == 1


@pytest.mark.parametrize("previous_check", ["missing", "bare_wordpress_failure", "shop_smoke_passed"])
def test_wordpress_verification_reuses_checkpoint_and_picks_theme_action(monkeypatch, tmp_path, previous_check):
    import zipfile

    from app.services import wordpress

    run_id = "wordpress-candle-shop"
    root = tmp_path / "workspaces"
    monkeypatch.setattr(main.settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(main.settings, "checkpoint_sqlite_path", str(tmp_path / "runs.sqlite"))
    monkeypatch.setattr(main.settings, "coding_workspace_root", str(root))
    monkeypatch.setattr(main.settings, "openai_api_key", None)
    monkeypatch.setattr(main, "runner_available", lambda: False)
    workspace = CodingWorkspace(run_id, root)
    theme = workspace.path / "wp-content/themes/candle-shop-theme"
    theme.mkdir(parents=True)
    (theme / "style.css").write_text("/* Theme Name: Candle Shop */")
    (theme / "index.php").write_text("<?php echo 'Candles';")
    previous = {"kind": "setup", "status": "blocked", "name": "Test/build setup"}
    retries = {"verification": 2}
    is_shop = previous_check != "missing"
    if is_shop:
        (theme / "woocommerce").mkdir()
        previous = {"kind": "smoke", "status": "failed", "name": wordpress.CHECK_NAME, "command": ["wp-playground-cli"]}
        if previous_check == "shop_smoke_passed":
            previous.update(status="passed", woocommerce_version=wordpress.WOOCOMMERCE_VERSION)
        retries["wordpress_setup"] = 1
        plugin = tmp_path / "fixture-plugin.zip"
        plugin.write_bytes(b"test-only plugin fixture")
        monkeypatch.setattr(wordpress, "woocommerce_package", lambda tools: plugin)
    base = f"/api/runs/{run_id}"
    with TestClient(main.app) as client:
        main.graph.update_state(main._thread_config(run_id), {
            "run_id": run_id, "status": "completed", "current_stage": "verification",
            "requirements_approved": True, "design_approved": True, "coding_tasks": [],
            "coding_workspace_path": str(workspace.path), "retry_counts": retries,
            "verification_results": {"status": "needs_human"},
            "test_results": {"checks": [previous]},
        }, as_node="verify_generated_code")
        restored = client.get(base).json()
        assert restored["wordpress_setup"]["first_check"]
        assert restored["wordpress_setup"]["dependency_recheck"] == (previous_check == "bare_wordpress_failure")
        assert restored["wordpress_setup"]["order_check_pending"] == (previous_check == "shop_smoke_passed")
        assert not restored["wordpress_setup"]["ready"]
        assert not restored["verification_results"]["frontend_bootstrap_available"]
        assert client.post(base + "/verification/frontend-scaffold").status_code == 409
        assert not (workspace.path / "frontend").exists()
        assert client.post(base + "/verification/retry").status_code == 409
        assert client.get(base).json()["retry_counts"] == retries
        monkeypatch.setattr("app.services.verification.runner_available", lambda: True)
        monkeypatch.setattr(main, "runner_available", lambda: True)

        def fake_cli(snapshot, work, operation):
            assert snapshot == work
            assert operation in {"wordpress:blueprint", "wordpress:commerce"}
            filename = operation.split(":")[1] + ".json"
            spec = json.loads((work / filename).read_text())
            if filename == "commerce.json":
                assert any(step.get("code") == wordpress.PHP_TEST_ORDER for step in spec["steps"])
            assert spec["features"]["networking"] is False
            installs = [s for s in spec["steps"] if s["step"] == "installPlugin"]
            assert bool(installs) is is_shop
            if installs:
                assert installs[0]["options"]["activate"]
                assert (work / installs[0]["pluginData"]["path"]).read_bytes() == plugin.read_bytes()
            assert any(s["step"] == "activateTheme" and s["themeFolderName"] == theme.name for s in spec["steps"])
            with zipfile.ZipFile(work / "theme-0.zip") as bundle:
                assert set(bundle.namelist()) == {"candle-shop-theme/style.css", "candle-shop-theme/index.php"}
            return CommandResult(exit_code=0)

        monkeypatch.setattr("app.services.verification.run_isolated", fake_cli)
        checked = client.post(base + "/verification/retry").json()
        check = next(c for c in checked["test_results"]["checks"] if c["name"] == wordpress.CHECK_NAME)
        assert check["status"] == "passed" and check["kind"] == "smoke"
        if is_shop:
            assert any(c["name"] == wordpress.COMMERCE_CHECK and c["status"] == "passed" for c in checked["test_results"]["checks"])
            assert check["woocommerce_version"] == wordpress.WOOCOMMERCE_VERSION
            assert checked["retry_counts"]["woocommerce_order_check" if previous_check == "shop_smoke_passed" else "woocommerce_setup"] == 1
        assert checked["test_results"]["status"] == "passed"
        assert checked["requirements_approved"] and checked["design_approved"]
        assert not checked["wordpress_setup"]["first_check"]
        assert client.post(base + "/verification/retry").status_code == 409


def test_woocommerce_cache_requires_matching_package(monkeypatch, tmp_path):
    import hashlib
    from io import BytesIO

    from app.services import wordpress

    payload = b"trusted fixture"
    monkeypatch.setattr(wordpress, "WOOCOMMERCE_SHA256", hashlib.sha256(payload).hexdigest())
    monkeypatch.setattr(wordpress, "urlopen", lambda url, timeout: BytesIO(b"incomplete"))
    with pytest.raises(ValueError, match="SHA-256"):
        wordpress.woocommerce_package(tmp_path)
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(wordpress, "urlopen", lambda url, timeout: BytesIO(payload))
    cached = wordpress.woocommerce_package(tmp_path)
    assert cached.read_bytes() == payload
    monkeypatch.setattr(wordpress, "urlopen", lambda *args, **kwargs: pytest.fail("unnecessary download"))
    assert wordpress.woocommerce_package(tmp_path) == cached


def test_only_complete_storefront_qualifies_for_react_setup(tmp_path):
    workspace = CodingWorkspace("react-eligibility", tmp_path)
    pages = workspace.path / "frontend/src/pages"
    pages.mkdir(parents=True)
    for name in ("Home", "Shop", "Cart", "SignIn", "Wishlist"):
        (pages / f"{name}.tsx").write_text("export {}")
    assert VerificationRunner().run(workspace)["frontend_bootstrap_available"]


def test_local_shop_checks_do_not_confirm_external_outcomes(monkeypatch):
    from app.services import verification, wordpress

    criteria = [
        "WordPress accessible on preview link",
        "Email received after order placement with correct info",
        "Payments succeed in Razorpay Test Mode for all payment options",
        "Buttons have correct colors and rounded corners",
    ]
    planned = [
        {"criterion_id": f"S1-T1-C{index}", "criterion": criterion, "target": criterion,
         "evidence_type": "source" if index == 4 else "manual",
         "source_paths": ["style.css"] if index == 4 else []}
        for index, criterion in enumerate(criteria, 1)
    ]
    model_result = verification.AcceptanceReview(assessments=[verification.CriterionAssessment(
        jira_task_key="SHOP-1", criterion_id="S1-T1-C4", criterion=criteria[3],
        status="met", evidence_paths=["style.css"],
        evidence_snippets=[{"path": "style.css", "quote": "border-radius: 4px"}], explanation="Model source claim.",
    )])
    fake_client = SimpleNamespace(responses=SimpleNamespace(parse=lambda **kwargs: SimpleNamespace(output_parsed=model_result)))
    monkeypatch.setattr(verification.settings, "openai_api_key", "fixture")
    monkeypatch.setattr("openai.OpenAI", lambda **kwargs: fake_client)
    checks = [{"name": name, "kind": kind, "status": "passed", "exit_code": 0}
              for name, kind in [(wordpress.CHECK_NAME, "smoke"), (wordpress.COMMERCE_CHECK, "integration")]]
    review = AcceptanceReviewer().review(tasks=[{"jira_task_key": "SHOP-1", "planned_criteria": planned}],
                                        files=[{"path": "style.css", "content": "button { border-radius: 4px; }"}], checks=checks)
    assert [a["status"] for a in review["assessments"]] == ["unclear", "unclear", "unclear", "met"]


@pytest.mark.parametrize("api_enabled", [False, True])
def test_update_saved_acceptance_evidence_survives_restart_without_retesting(tmp_path, monkeypatch, api_enabled):
    from app.services import wordpress
    from app.services.acceptance_evidence import MISSING_SOURCE
    from app.services.verification import AcceptanceReview, CriterionAssessment

    root = tmp_path / "workspaces"
    monkeypatch.setattr(main.settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(main.settings, "checkpoint_sqlite_path", str(tmp_path / "checkpoints.sqlite"))
    monkeypatch.setattr(main.settings, "coding_workspace_root", str(root))
    monkeypatch.setattr(main.settings, "openai_api_key", None)
    run_id = "saved-evidence-run"
    workspace = CodingWorkspace(run_id, root)
    css = "wp-content/themes/candle-shop-theme/style.css"
    workspace.write_files([{"path": css, "content": "body { color: #4B2E2B; }", "purpose": "styles"}])
    with capture_verification_snapshot(workspace) as captured:
        digest = captured.digest
    checks = [{"name": wordpress.COMMERCE_CHECK, "kind": "integration", "status": "passed", "exit_code": 0,
               "summary": "Order and stock passed.", "duration_ms": 8200, "workspace_digest": digest,
               "observations": ["woocommerce:cart-totals", "woocommerce:variation-stock"]}]
    titles = ["Stock updates correctly after test order", "Cart updates quantities and totals correctly",
              "Guest checkout places order without account", "Site background and text colors match design",
              "Email received after order placement with correct info"]
    bindings = [
        {"evidence_type": "woocommerce_variation_stock", "check_id": "woocommerce:variation-stock"},
        {"evidence_type": "woocommerce_cart_totals", "check_id": "woocommerce:cart-totals"},
        {"evidence_type": "manual"},
        {"evidence_type": "source", "source_paths": [css]},
        {"evidence_type": "manual"},
    ]
    criteria = [{"criterion_id": f"S1-T1-C{i + 1}", "criterion": title, "target": title, **bindings[i]}
                for i, title in enumerate(titles)]
    rows = [{**criterion, "jira_task_key": "STORE-1", "evidence_paths": [], "status": "unclear",
             "workspace_digest": digest, "explanation": MISSING_SOURCE + " style.css applies the colors." if i == 3 else "",
             } for i, criterion in enumerate(criteria)]
    tasks = [{"jira_task_key": "STORE-1", "planned_criteria": criteria}]
    calls = []
    def parse(**kwargs):
        calls.append(kwargs)
        inputs = json.loads(kwargs["input"][1]["content"])
        assert inputs["tasks"][0]["planned_criteria"] == [criteria[3]]
        assert {f["path"] for f in inputs["files"]} == {css}
        return SimpleNamespace(output_parsed=AcceptanceReview(assessments=[
            CriterionAssessment(jira_task_key="STORE-1", criterion_id="S1-T1-C4", criterion=titles[3], evidence_paths=[css],
                                evidence_snippets=[{"path": css, "quote": "color: #4B2E2B"}],
                                status="met", explanation="The body color matches.")
        ]))
    monkeypatch.setattr("openai.OpenAI", lambda **kw: SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    monkeypatch.setattr(VerificationRunner, "run", lambda *args: pytest.fail("Should reuse the stored checks"))
    base = f"/api/runs/{run_id}"
    with TestClient(main.app) as client:
        monkeypatch.setattr(main.settings, "openai_api_key", "fixture" if api_enabled else None)
        main.graph.update_state(main._thread_config(run_id), {
            "run_id": run_id, "status": "completed", "current_stage": "verification", "coding_tasks": tasks,
            "requirements_approved": True, "design_approved": True, "retry_counts": {"verification": 2},
            "verification_results": {"status": "needs_human", "criteria_review_status": "reviewed", "workspace_digest": digest},
            "test_results": {"status": "passed", "checks": checks, "workspace_digest": digest}, "acceptance_criteria_results": rows,
        }, as_node="verify_generated_code")
        assert client.get(base).json()["acceptance_evidence_action"]["source_criteria_count"] == int(api_enabled)
        response = client.post(base + "/verification/evidence")
        assert response.status_code == 200, response.text
        updated = response.json()
        result = updated["acceptance_criteria_results"]
        assert [r["status"] for r in result] == ["met", "met", "unclear", "met" if api_enabled else "unclear", "unclear"]
        assert result[0]["evidence_checks"] == result[1]["evidence_checks"] == [wordpress.COMMERCE_CHECK]
        assert result[2]["evidence_checks"] == []
        assert result[3]["evidence_paths"] == ([css] if api_enabled else [])
        assert result[4]["status"] == "unclear" and result[4]["workspace_digest"] == digest
        assert updated["test_results"]["checks"] == checks and updated["retry_counts"] == {"verification": 2}
        assert updated["requirements_approved"] and updated["design_approved"]
        assert updated["verification_results"]["status"] == "needs_human"
        monkeypatch.setattr(main.settings, "openai_api_key", None)
    with TestClient(main.app) as client:
        monkeypatch.setattr(main.settings, "openai_api_key", "fixture" if api_enabled else None)
        restored = client.get(base).json()
        assert restored["acceptance_evidence_action"] is None
        assert client.post(base + "/verification/evidence").json()["acceptance_criteria_results"] == result
        (workspace.path / css).write_text("body { color: red; }")
        assert client.post(base + "/verification/evidence").status_code == 409
        assert client.get(base).json()["acceptance_criteria_results"] == result
        assert len(calls) == int(api_enabled)
        monkeypatch.setattr(main.settings, "openai_api_key", None)


def test_only_unambiguous_source_and_successful_matching_check_count_as_evidence():
    from app.services import wordpress
    from app.services.acceptance_evidence import (
        link_runtime_evidence,
        resolve_source_paths,
    )

    paths = {"a/style.css", "b/style.css", "b/buttons.css"}
    assert resolve_source_paths(["style.css", "../buttons.css"], paths) == ([], False)
    assert resolve_source_paths(["./a/style.css", "buttons.css", "b/buttons.css"], paths) == (["a/style.css", "b/buttons.css"], True)
    assert resolve_source_paths(["wrong/buttons.css", "/b/buttons.css"], paths) == ([], False)
    rows = [{"criterion": "Stock updates correctly after test order", "status": "unclear"}]
    for status, code, kind in [("failed", 1, "integration"), ("passed", None, "integration"), ("passed", 0, "smoke")]:
        check = {"name": wordpress.COMMERCE_CHECK, "kind": kind, "status": status, "exit_code": code}
        assert link_runtime_evidence(rows, [check]) == rows
    browser = [{"criterion": "Browser checkout updates quantities and totals correctly", "status": "unclear"}]
    check = {"name": wordpress.COMMERCE_CHECK, "kind": "integration", "status": "passed", "exit_code": 0}
    assert link_runtime_evidence(browser, [check]) == browser
