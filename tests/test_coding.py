from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from openai import OpenAI

from app.services import coding_workspace
from app.services.code_retrieval import CodeRetriever, chunk_workspace_files
from app.services.coding_agent import CodingAgent, CodingOutputError
from app.services.coding_workspace import (
    MAX_CONTEXT_BYTES,
    CodingWorkspace,
    WorkspaceError,
)
from app.workflow.coding import (
    ArchitectureSpec,
    GeneratedFile,
    ImplementationStep,
    RepositoryFile,
    TaskCodeChange,
)
from app.workflow.graph import build_graph
from app.workflow.jira_plan import EngineeringTask, JiraPlan, UserStory


def test_workspace_inspects_prior_files_and_excludes_secrets(tmp_path: Path) -> None:
    workspace = CodingWorkspace("coding-run-123", tmp_path / "workspaces")
    workspace.write_files([{"path": "src/app.ts", "content": "export const app = true", "purpose": "app"}])
    (workspace.path / ".env").write_text("SECRET=value", encoding="utf-8")
    (workspace.path / "src" / ".secret").write_text("TOKEN=should-not-be-context", encoding="utf-8")

    inspected = workspace.inspect()

    assert [item["path"] for item in inspected] == ["src/app.ts"]
    assert inspected[0]["content"] == "export const app = true"


@pytest.mark.parametrize("path", ["../escape.py", "/tmp/outside.py", ".env", "src/.secret", "node_modules/pkg/index.js"])
def test_workspace_rejects_unsafe_paths(tmp_path: Path, path: str) -> None:
    workspace = CodingWorkspace("coding-run-123", tmp_path / "workspaces")

    with pytest.raises(WorkspaceError):
        workspace.write_files([{"path": path, "content": "unsafe", "purpose": "test"}])


def test_workspace_blocks_secret_patterns_and_unretrieved_overwrites(tmp_path: Path) -> None:
    workspace = CodingWorkspace("coding-run-123", tmp_path / "workspaces")
    workspace.write_files([{"path": "src/app.ts", "content": "export const app = true", "purpose": "app"}])

    with pytest.raises(WorkspaceError, match="retrieved"):
        workspace.write_files([{"path": "src/app.ts", "content": "replacement", "purpose": "app"}])
    with pytest.raises(WorkspaceError, match="credential"):
        workspace.write_files([{"path": "src/token.ts", "content": 'const token = "ghp_' + "A" * 40 + '"', "purpose": "token"}])


def test_workspace_ranks_an_inventory_before_reading_file_content(tmp_path: Path) -> None:
    workspace = CodingWorkspace("coding-run-123", tmp_path / "workspaces")
    files = [
        {"path": "a-oversize.txt", "content": "x" * (MAX_CONTEXT_BYTES + 1)},
        {"path": "b-filler.txt", "content": "y" * MAX_CONTEXT_BYTES},
        {"path": "src/ZCatalogCard.tsx", "content": "export const catalogCard = true;"},
    ]
    workspace.write_files(files)
    inventory = workspace.inventory()
    assert [(entry["path"], entry["size"]) for entry in inventory] == [
        (file["path"], len(file["content"])) for file in files
    ]
    assert [entry["path"] for entry in workspace.inspect()] == ["b-filler.txt"]
    task = {"summary": "Show names on catalog cards"}
    candidates = CodeRetriever.rank_inventory(inventory, task)
    result = CodeRetriever(mode="path").retrieve(
        run_id="coding-run-123", task=task, architecture={}, files=workspace.inspect(candidates=candidates),
    )
    assert result["retrieval"] == "deterministic-path"
    assert result["context_files"][0]["path"] == "src/ZCatalogCard.tsx"
    assert result["context_files"][0]["editable"] is True


def test_workspace_resumes_the_same_batch_after_an_interrupted_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "workspaces"
    workspace = CodingWorkspace("coding-run-123", root)
    old = workspace.write_files([{"path": "app.py", "content": "original"}])[0]
    changes = [
        {"path": "app.py", "content": "updated", "purpose": "Update the app"},
        {"path": "test_app.py", "content": "test", "purpose": "Cover the app"},
    ]
    result = {"jira_task_key": "FLOWER-10", "summary": "Update and cover the app"}
    atomic_write = coding_workspace._atomic_write

    def fail_second_target(path: Path, content: bytes) -> None:
        if path.name == "test_app.py":
            raise OSError("simulated stop after first replacement")
        atomic_write(path, content)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(coding_workspace, "_atomic_write", fail_second_target)
        with pytest.raises(OSError, match="simulated stop"):
            workspace.apply_task(
                index=0, result=result, files=changes, expected_hashes={"app.py": old["sha256"]},
            )
    before_recovery = workspace.path / "app.py"
    initial_file_stat = before_recovery.stat()
    assert before_recovery.read_text() == "updated"
    assert not (workspace.path / "test_app.py").exists()

    reopened = CodingWorkspace("coding-run-123", root)
    recovered = reopened.resume_task(index=0, jira_task_key="FLOWER-10")
    assert recovered is not None
    assert recovered["summary"] == result["summary"]
    assert [(file["path"], file["purpose"]) for file in recovered["files"]] == [
        (file["path"], file["purpose"]) for file in changes
    ]
    assert (reopened.path / "test_app.py").read_text() == "test"
    assert before_recovery.stat().st_ino == initial_file_stat.st_ino
    assert reopened.resume_task(index=0, jira_task_key="FLOWER-10") == recovered


def test_workspace_requires_conflicting_edits_to_be_reconciled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = CodingWorkspace("coding-run-123", tmp_path / "workspaces")
    atomic_write = coding_workspace._atomic_write

    def fail_after_journaling(path: Path, content: bytes) -> None:
        if path.parent == workspace.path:
            raise OSError("simulated stop after publishing the journal")
        atomic_write(path, content)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(coding_workspace, "_atomic_write", fail_after_journaling)
        with pytest.raises(OSError, match="simulated stop"):
            workspace.apply_task(
                index=0, result={"jira_task_key": "FLOWER-10"},
                files=[{"path": "a.txt", "content": "first"}, {"path": "b.txt", "content": "second"}],
                expected_hashes={},
            )
    (workspace.path / "b.txt").write_text("manually edited")
    with pytest.raises(WorkspaceError, match="differs from both recorded versions"):
        workspace.resume_task(index=0, jira_task_key="FLOWER-10")
    assert not (workspace.path / "a.txt").exists()
    assert (workspace.path / "b.txt").read_text() == "manually edited"


def test_code_chunks_are_stable_and_source_located() -> None:
    source = {"path": "src/catalog.ts", "content": "\n".join(f"line {index}" for index in range(700))}

    chunks = chunk_workspace_files([source])

    assert len(chunks) > 1
    assert chunks[0]["path"] == "src/catalog.ts"
    assert chunks[0]["start_line"] == 1
    assert chunks[0]["id"] == chunk_workspace_files([source])[0]["id"]


def test_coding_provider_preserves_usage_for_incomplete_responses() -> None:
    request_bodies = []

    def respond(request: httpx.Request) -> httpx.Response:
        request_bodies.append(json.loads(request.content))
        complete = len(request_bodies) == 1
        status = "completed" if complete else "incomplete"
        response_text = json.dumps({
            "summary": "Apply a fixture patch",
            "files": [{"path": "fixture.py", "purpose": "Update fixture", "content": "example = True\n"}],
            "implementation_notes": [],
        }) if complete else '{"summary":"truncated'
        return httpx.Response(200, json={
            "id": "resp_fixture", "object": "response", "status": status, "model": "fixture",
            "created_at": 1.0, "parallel_tool_calls": False, "tool_choice": "none", "tools": [],
            "output": [{
                "id": "msg_fixture", "type": "message", "role": "assistant", "status": status,
                "content": [{"type": "output_text", "text": response_text, "annotations": []}],
            }],
            "usage": {"input_tokens": 27, "output_tokens": 13, "total_tokens": 40},
        })

    with OpenAI(api_key="local-test", http_client=httpx.Client(transport=httpx.MockTransport(respond))) as client:
        agent = CodingAgent(client=client)
        inputs = {"task": {"summary": "Change the fixture"}, "architecture": {}, "current_files": []}
        change, usage = agent.implement_task(**inputs)
        with pytest.raises(CodingOutputError) as error:
            agent.implement_task(**inputs)

    assert change.files[0].path == "fixture.py"
    assert usage["provider_status"] == "completed"
    assert error.value.metadata["provider_status"] == "incomplete"
    assert error.value.metadata["input_tokens"] == usage["input_tokens"] == 27
    assert error.value.metadata["output_tokens"] == usage["output_tokens"] == 13
    assert request_bodies[0] == request_bodies[1]


class _FakeVectorClient:
    def __init__(self, path: str) -> None:
        self.points = []

    def get_embedding_size(self, model: str) -> int:
        assert model == "BAAI/bge-small-en-v1.5"
        return 384

    def collection_exists(self, collection: str) -> bool:
        return False

    def create_collection(self, **kwargs) -> None:
        assert kwargs["collection_name"] == "code_chunks"

    def upload_points(self, *, collection_name: str, points: list, wait: bool) -> None:
        self.points = points

    def query_points(self, *, collection_name: str, query, limit: int, with_payload: bool):
        assert query.text.startswith("Create the catalog")
        point = self.points[0]
        return SimpleNamespace(points=[SimpleNamespace(payload=point.payload, score=0.91)])

    def close(self) -> None:
        return None


def test_qdrant_retriever_returns_code_context_and_editable_file(tmp_path: Path) -> None:
    retriever = CodeRetriever(root=tmp_path / "vectors", client_factory=_FakeVectorClient)
    files = [{"path": "src/catalog.ts", "content": "export const catalog = [];", "sha256": "abc"}]

    result = retriever.retrieve(
        run_id="coding-run-123",
        task={"summary": "Create the catalog page", "acceptance_criteria": ["Render catalog cards"]},
        architecture={},
        files=files,
    )

    assert result["retrieval"] == "qdrant-fastembed"
    assert result["indexed_chunks"] == 1
    assert result["sources"][0]["path"] == "src/catalog.ts"
    assert result["context_files"][0]["editable"] is True
    assert result["context_files"][0]["complete_file_content"] == "export const catalog = [];"


def test_retriever_adds_full_existing_edit_target_to_context() -> None:
    files = [
        {"path": "src/a.ts", "content": "export const a = 1;", "sha256": "a"},
        {"path": "src/z.ts", "content": "export const z = 1;", "sha256": "z"},
    ]
    initial = {
        "context_files": [
            {
                "path": "src/a.ts",
                "score": 0.9,
                "start_line": 1,
                "end_line": 1,
                "retrieved_snippet": files[0]["content"],
                "complete_file_content": files[0]["content"],
                "editable": True,
            }
        ],
        "sources": [],
        "indexed_chunks": 2,
        "retrieval": "qdrant-fastembed",
    }

    expanded = CodeRetriever.include_existing_edit_targets(result=initial, files=files, paths={"src/z.ts"})
    target = next(item for item in expanded["context_files"] if item["path"] == "src/z.ts")

    assert target["editable"] is True
    assert target["complete_file_content"] == "export const z = 1;"
    assert any(item["path"] == "src/z.ts" for item in expanded["sources"])


def test_retriever_refuses_to_expand_context_past_safe_file_size() -> None:
    target_content = "x" * 12_001
    with pytest.raises(ValueError, match="too large"):
        CodeRetriever.include_existing_edit_targets(
            result={"context_files": [], "sources": []},
            files=[{"path": "src/large.ts", "content": target_content, "sha256": "large"}],
            paths={"src/large.ts"},
        )


def _plan() -> JiraPlan:
    return JiraPlan(
        epic_summary="Build a flower storefront",
        epic_description="A small storefront.",
        stories=[
            UserStory(
                summary="Browse flowers",
                description="Show a catalog.",
                acceptance_criteria=["The catalog is visible."],
                tasks=[
                    EngineeringTask(
                        summary="Create the catalog shell",
                        description="Add the catalog page scaffold.",
                        acceptance_criteria=["The catalog page renders."],
                    ),
                    EngineeringTask(
                        summary="Add flower product cards",
                        description="Render accessible product cards.",
                        acceptance_criteria=["Cards show names and prices."],
                    ),
                ],
            )
        ],
    )


class _NoopRequirements:
    pass


class _NoopDesign:
    pass


class _NoopJiraPlanGenerator:
    pass


class _JiraClient:
    def create_plan(self, *, run_id: str, plan: JiraPlan) -> dict:
        return {
            "project_key": "FLOWER",
            "run_label": "i2c-run-test",
            "epic": {"key": "FLOWER-1", "summary": plan.epic_summary},
            "stories": [
                {
                    "key": "FLOWER-2",
                    "summary": plan.stories[0].summary,
                    "tasks": [
                        {"key": "FLOWER-3", "summary": plan.stories[0].tasks[0].summary},
                        {"key": "FLOWER-4", "summary": plan.stories[0].tasks[1].summary},
                    ],
                }
            ],
            "issue_count": 4,
            "jira_base_url": "https://example.atlassian.net",
        }


class _Architect:
    def generate(self, *, idea, requirements, design, jira_plan, jira_issue_map, feedback=""):
        return ArchitectureSpec(
            summary="A small React storefront.",
            frontend="React and TypeScript.",
            backend="FastAPI when server behavior is needed.",
            data_storage="No database yet.",
            testing_strategy=["Test each task."],
            repository_structure=[RepositoryFile(path="src", purpose="Application source files.")],
            decisions=[{"title": "Task scope", "rationale": "Implement one task at a time."}],
            implementation_plan=[
                ImplementationStep(
                    jira_task_key=jira_issue_map["stories"][0]["tasks"][index]["key"],
                    summary=task["summary"],
                    acceptance_criteria=task["acceptance_criteria"],
                )
                for index, task in enumerate(jira_plan["stories"][0]["tasks"])
            ],
        )


class _CodingAgent:
    def __init__(self) -> None:
        self.calls: list[list[dict]] = []

    def implement_task(self, *, task, architecture, current_files):
        self.calls.append(current_files)
        call_number = len(self.calls)
        return (
            TaskCodeChange(
                summary=f"Completed {task['summary']}",
                files=[GeneratedFile(path="src/app.ts", content=f"// task {call_number}\n", purpose="Storefront source")],
            ),
            {"model": "test-model", "duration_ms": 1, "input_tokens": 0, "output_tokens": 0},
        )


class _RepairingCodingAgent:
    def __init__(self, request_context: bool) -> None:
        self.calls: list[list[dict]] = []
        self.request_context = request_context

    def implement_task(self, *, task, architecture, current_files):
        self.calls.append(current_files)
        if len(self.calls) == 1:
            assert "src/z.ts" in task["existing_workspace_paths"]
            assert all(item["path"] != "src/z.ts" for item in current_files)
            if not self.request_context:
                return TaskCodeChange(
                    summary="Replace the file without its context",
                    files=[GeneratedFile(path="src/z.ts", content="export const z = 2;", purpose="Update z")],
                ), {"model": "test-model"}
            return (
                TaskCodeChange(
                    summary="Request the existing secondary file",
                    files=[], request_context=["src/z.ts"],
                ),
                {"model": "test-model", "duration_ms": 1, "input_tokens": 2, "output_tokens": 2},
            )
        target = next(item for item in current_files if item["path"] == "src/z.ts")
        assert target["editable"] is True
        assert target["complete_file_content"] == "export const z = 1;"
        assert task.get("context_repair_feedback")
        return (
            TaskCodeChange(
                summary="Update the existing secondary file with retrieved context",
                files=[GeneratedFile(path="src/z.ts", content="export const z = 2;", purpose="Update z")],
            ),
            {"model": "test-model", "duration_ms": 1, "input_tokens": 3, "output_tokens": 3},
        )


class _Retriever:
    def retrieve(self, *, run_id, task, architecture, files):
        sources = []
        if files:
            source = files[0]
            sources.append({"path": source["path"], "score": 0.9, "start_line": 1, "end_line": 1})
        return {
            "context_files": [
                {
                    "path": source["path"],
                    "score": 0.9,
                    "start_line": 1,
                    "end_line": 1,
                    "retrieved_snippet": source["content"],
                    "complete_file_content": source["content"],
                    "editable": True,
                }
                for source in files[:1]
            ],
            "sources": sources,
            "indexed_chunks": len(files),
            "retrieval": "test-vector-retrieval",
        }


@pytest.mark.parametrize("post_write_interrupt", [False, True])
def test_graph_approves_architecture_then_implements_tasks_sequentially(
    tmp_path: Path, post_write_interrupt: bool,
) -> None:
    coder = _CodingAgent()
    interrupt_checkpoint = post_write_interrupt

    class WorkspaceWithInterruption(CodingWorkspace):
        def apply_task(self, **kwargs):
            nonlocal interrupt_checkpoint
            result = super().apply_task(**kwargs)
            if interrupt_checkpoint:
                interrupt_checkpoint = False
                raise OSError("simulated stop before the task checkpoint")
            return result

    graph = build_graph(
        checkpointer=MemorySaver(),
        requirements_generator=_NoopRequirements(),
        design_generator=_NoopDesign(),
        jira_plan_generator=_NoopJiraPlanGenerator(),
        jira_client_factory=_JiraClient,
        architecture_generator=_Architect(),
        coding_agent=coder,
        coding_workspace_factory=lambda run_id: WorkspaceWithInterruption(run_id, tmp_path / "workspace"),
        code_retriever=_Retriever(),
    )
    run_id = "milestone-5-run"
    config = {"configurable": {"thread_id": run_id}}
    graph.update_state(
        config,
        {
            "run_id": run_id,
            "idea": "Create a flower shop website",
            "requirements": {"functional_requirements": ["Browse flowers"]},
            "design_spec": {"summary": "A floral shop"},
            "jira_plan": _plan().model_dump(mode="json"),
            "jira_plan_decision": "approved",
            "jira_plan_approved": True,
            "approval_requests": [],
            "errors": [],
            "events": [],
            "retry_counts": {},
        },
        as_node="approve_jira_plan",
    )

    graph.invoke(None, config=config)
    waiting = graph.get_state(config)
    assert waiting.next == ("approve_architecture",)
    assert waiting.values["status"] == "waiting_for_user"

    review = waiting.interrupts[0].value
    resume = Command(resume={"decision": "approved", "feedback": "", "actor": "test",
                             "approval_id": review["approval_id"], "artifact_hash": review["artifact_hash"]})
    if post_write_interrupt:
        with pytest.raises(OSError, match="task checkpoint"):
            graph.invoke(resume, config=config)
        saved = graph.get_state(config)
        assert saved.values["coding_task_index"] == 0
        assert len(coder.calls) == 1
        graph.invoke(None, config=config)
    else:
        graph.invoke(resume, config=config)
    result = graph.get_state(config).values

    assert result["status"] == "completed"
    assert result["current_stage"] == "coding"
    assert result["coding_task_index"] == 2
    assert [task["status"] for task in result["coding_tasks"]] == ["implemented", "implemented"]
    assert len(coder.calls) == 2
    assert coder.calls[0] == []
    assert coder.calls[1][0]["complete_file_content"] == "// task 1\n"
    workspace_file = tmp_path / "workspace" / run_id / "src" / "app.ts"
    assert workspace_file.read_text(encoding="utf-8") == "// task 2\n"


@pytest.mark.parametrize("request_context", [True, False])
def test_graph_retrieves_existing_file_before_allowing_its_update(tmp_path: Path, request_context: bool) -> None:
    coder = _RepairingCodingAgent(request_context)
    full_plan = _plan()
    task = full_plan.stories[0].tasks[0].model_copy(update={"description": "Start from src/a.ts."})
    one_story = full_plan.stories[0].model_copy(update={"tasks": [task]})
    one_task_plan = full_plan.model_copy(update={"stories": [one_story]})

    class SingleTaskJiraClient:
        def create_plan(self, *, run_id: str, plan: JiraPlan) -> dict:
            return {
                "project_key": "FLOWER",
                "run_label": "i2c-single-task-test",
                "epic": {"key": "FLOWER-1", "summary": plan.epic_summary},
                "stories": [
                    {
                        "key": "FLOWER-2",
                        "summary": plan.stories[0].summary,
                        "tasks": [
                            {"key": "FLOWER-3", "summary": plan.stories[0].tasks[0].summary},
                        ],
                    }
                ],
                "issue_count": 3,
                "jira_base_url": "https://example.atlassian.net",
            }

    def workspace_factory(run_id: str) -> CodingWorkspace:
        workspace = CodingWorkspace(run_id, tmp_path / "workspace")
        if not workspace.inspect():
            workspace.write_files(
                [
                    {"path": "src/a.ts", "content": "a" * MAX_CONTEXT_BYTES, "purpose": "A"},
                    {"path": "src/z.ts", "content": "export const z = 1;", "purpose": "Z"},
                ]
            )
        return workspace

    graph = build_graph(
        checkpointer=MemorySaver(),
        requirements_generator=_NoopRequirements(),
        design_generator=_NoopDesign(),
        jira_plan_generator=_NoopJiraPlanGenerator(),
        jira_client_factory=SingleTaskJiraClient,
        architecture_generator=_Architect(),
        coding_agent=coder,
        coding_workspace_factory=workspace_factory,
        code_retriever=_Retriever(),
    )
    run_id = "rag-repair-run"
    config = {"configurable": {"thread_id": run_id}}
    graph.update_state(
        config,
        {
            "run_id": run_id,
            "idea": "Create a flower shop website",
            "requirements": {"functional_requirements": ["Browse flowers"]},
            "design_spec": {"summary": "A floral shop"},
            "jira_plan": one_task_plan.model_dump(mode="json"),
            "jira_plan_decision": "approved",
            "jira_plan_approved": True,
            "approval_requests": [],
            "errors": [],
            "events": [],
            "retry_counts": {},
        },
        as_node="approve_jira_plan",
    )
    graph.invoke(None, config=config)
    review = graph.get_state(config).interrupts[0].value
    resume = Command(resume={"decision": "approved", "feedback": "", "actor": "test",
                             "approval_id": review["approval_id"], "artifact_hash": review["artifact_hash"]})
    updated_file = tmp_path / "workspace" / run_id / "src" / "z.ts"
    if not request_context:
        with pytest.raises(ValueError, match="edit files outside its editable context"):
            graph.invoke(resume, config=config)
        assert len(coder.calls) == 1
        assert updated_file.read_text(encoding="utf-8") == "export const z = 1;"
        return

    graph.invoke(resume, config=config)
    result = graph.get_state(config).values
    assert result["status"] == "completed"
    assert len(coder.calls) == 2
    assert updated_file.read_text(encoding="utf-8") == "export const z = 2;"
