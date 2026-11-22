from __future__ import annotations

import json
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
    assert result["frontend_bootstrap_available"] is False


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

        def update_state(self, _config, values, *, as_node):
            assert as_node == "queue_verification"
            state.update(values)

        def invoke(self, command, config):
            assert command is None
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

        def invoke(self, command, config):
            assert command is None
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


def test_review_matches_jira_page_and_uses_executed_test_status(monkeypatch):
    from app.services import verification

    criteria = ["Relevant loading states", "Tests pass in the project test suite."]
    task = {"jira_task_key": "SCRUM-50", "summary": "Implement Wishlist page behavior",
            "story_summary": "Wishlist", "acceptance_criteria": criteria}
    wrong_page = "frontend/src/pages/Home.tsx"

    def parse(**args):
        payload = json.loads(args["input"][1]["content"])
        assert payload["tasks"][0]["summary"] == task["summary"]
        assert payload["design"]["pages"] and payload["checks"][0]["exit_code"] == 1
        assessments = [
            verification.CriterionAssessment(jira_task_key="SCRUM-50", criterion=c,
                                            status="met", evidence_paths=[wrong_page], explanation="Home")
            for c in criteria
        ]
        return SimpleNamespace(output_parsed=verification.AcceptanceReview(assessments=assessments))

    monkeypatch.setattr("openai.OpenAI", lambda **_: SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    monkeypatch.setattr(verification.settings, "openai_api_key", "test")
    result = AcceptanceReviewer().review(
        tasks=[task], files=[{"path": wrong_page}, {"path": "frontend/src/pages/Wishlist.tsx"}],
        design={"pages": ["Wishlist"]},
        checks=[{"name": "frontend Node test", "kind": "test", "status": "failed", "exit_code": 1}],
    )
    assert [a["status"] for a in result["assessments"]] == ["unclear", "not_met"]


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
    workspace = CodingWorkspace(run_id, root)
    theme = workspace.path / "wp-content/themes/candle-shop-theme"
    theme.mkdir(parents=True)
    (theme / "style.css").write_text("/* Theme Name: Candle Shop */")
    (theme / "index.php").write_text("<?php echo 'Candles';")
    (theme / ".env").write_text("test marker")
    (theme / "linked.txt").symlink_to(tmp_path / "runs.sqlite")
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
        cli = wordpress.playground_cli(root)
        cli.parent.mkdir(parents=True)
        cli.touch(mode=0o755)

        def fake_cli(argv, **kwargs):
            assert Path(argv[0]) == cli and argv[1] == "run-blueprint"
            assert not any("mount" in arg for arg in argv)
            assert "OPENAI_API_KEY" not in kwargs["env"]
            work = kwargs["cwd"]
            filename = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--blueprint="))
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
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_cli)
        checked = client.post(base + "/verification/retry").json()
        check = next(c for c in checked["test_results"]["checks"] if c["name"] == wordpress.CHECK_NAME)
        assert check["status"] == "passed" and check["kind"] == "smoke"
        if is_shop:
            assert any(c["name"] == wordpress.COMMERCE_CHECK and c["status"] == "passed" for c in checked["test_results"]["checks"])
            assert check["woocommerce_version"] == wordpress.WOOCOMMERCE_VERSION
            assert checked["retry_counts"]["woocommerce_order_check" if previous_check == "shop_smoke_passed" else "woocommerce_setup"] == 1
        assert checked["test_results"]["status"] == "failed"  # The independent file scan caught .env.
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
    model_result = verification.AcceptanceReview(assessments=[
        verification.CriterionAssessment(jira_task_key="SHOP-1", criterion=criterion,
                                         status="met", evidence_paths=["style.css"], explanation="Model claim.")
        for criterion in criteria
    ])
    fake_client = SimpleNamespace(responses=SimpleNamespace(parse=lambda **kwargs: SimpleNamespace(output_parsed=model_result)))
    monkeypatch.setattr(verification.settings, "openai_api_key", "fixture")
    monkeypatch.setattr("openai.OpenAI", lambda **kwargs: fake_client)
    checks = [{"name": name, "kind": kind, "status": "passed", "exit_code": 0}
              for name, kind in [(wordpress.CHECK_NAME, "smoke"), (wordpress.COMMERCE_CHECK, "integration")]]
    review = AcceptanceReviewer().review(tasks=[{"jira_task_key": "SHOP-1", "acceptance_criteria": criteria}],
                                        files=[{"path": "style.css"}], checks=checks)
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
    checks = [{"name": wordpress.COMMERCE_CHECK, "kind": "integration", "status": "passed", "exit_code": 0,
               "summary": "Order and stock passed.", "duration_ms": 8200}]
    titles = ["Stock updates correctly after test order", "Cart updates quantities and totals correctly",
              "Guest checkout places order without account", "Site background and text colors match design",
              "Email received after order placement with correct info"]
    rows = [{"jira_task_key": "STORE-1", "criterion": title, "evidence_paths": [], "status": "unclear",
             "explanation": MISSING_SOURCE + " style.css applies the colors." if i < 4 else "Check a test inbox."}
            for i, title in enumerate(titles)]
    tasks = [{"jira_task_key": "STORE-1", "acceptance_criteria": titles}]
    calls = []
    def parse(**kwargs):
        calls.append(kwargs)
        inputs = json.loads(kwargs["input"][1]["content"])
        assert inputs["tasks"][0]["acceptance_criteria"] == [titles[3]]
        assert {f["path"] for f in inputs["files"]} == {css}
        return SimpleNamespace(output_parsed=AcceptanceReview(assessments=[
            CriterionAssessment(jira_task_key="STORE-1", criterion=titles[3], evidence_paths=["style.css"],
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
            "verification_results": {"status": "needs_human", "criteria_review_status": "reviewed"},
            "test_results": {"status": "passed", "checks": checks}, "acceptance_criteria_results": rows,
        }, as_node="verify_generated_code")
        assert client.get(base).json()["acceptance_evidence_action"]["source_criteria_count"] == int(api_enabled)
        response = client.post(base + "/verification/evidence")
        assert response.status_code == 200, response.text
        updated = response.json()
        result = updated["acceptance_criteria_results"]
        assert [r["status"] for r in result] == ["met", "met", "unclear", "met" if api_enabled else "unclear", "unclear"]
        assert result[0]["evidence_checks"] == result[1]["evidence_checks"] == result[2]["evidence_checks"] == [wordpress.COMMERCE_CHECK]
        assert result[3]["evidence_paths"] == ([css] if api_enabled else [])
        assert result[4] == rows[4]
        assert updated["test_results"]["checks"] == checks and updated["retry_counts"] == {"verification": 2}
        assert updated["requirements_approved"] and updated["design_approved"]
        assert updated["verification_results"]["status"] == "needs_human"
        monkeypatch.setattr(main.settings, "openai_api_key", None)
    with TestClient(main.app) as client:
        monkeypatch.setattr(main.settings, "openai_api_key", "fixture" if api_enabled else None)
        restored = client.get(base).json()
        assert restored["acceptance_evidence_action"] is None
        assert client.post(base + "/verification/evidence").json()["acceptance_criteria_results"] == result
        assert len(calls) == int(api_enabled)
        monkeypatch.setattr(main.settings, "openai_api_key", None)


def test_only_unambiguous_source_and_successful_matching_check_count_as_evidence():
    from app.services import wordpress
    from app.services.acceptance_evidence import link_runtime_evidence, resolve_source_paths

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
