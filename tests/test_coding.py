from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from app.services.code_retrieval import CodeRetriever, chunk_workspace_files
from app.services.coding_workspace import CodingWorkspace, WorkspaceError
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


def test_code_chunks_are_stable_and_source_located() -> None:
    source = {"path": "src/catalog.ts", "content": "\n".join(f"line {index}" for index in range(700))}

    chunks = chunk_workspace_files([source])

    assert len(chunks) > 1
    assert chunks[0]["path"] == "src/catalog.ts"
    assert chunks[0]["start_line"] == 1
    assert chunks[0]["id"] == chunk_workspace_files([source])[0]["id"]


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
    def __init__(self) -> None:
        self.calls: list[list[dict]] = []

    def implement_task(self, *, task, architecture, current_files):
        self.calls.append(current_files)
        if len(self.calls) == 1:
            return (
                TaskCodeChange(
                    summary="Update the existing secondary file",
                    files=[GeneratedFile(path="src/z.ts", content="export const z = 2;", purpose="Update z")],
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


def test_graph_approves_architecture_then_implements_tasks_sequentially(tmp_path: Path) -> None:
    coder = _CodingAgent()
    graph = build_graph(
        checkpointer=MemorySaver(),
        requirements_generator=_NoopRequirements(),
        design_generator=_NoopDesign(),
        jira_plan_generator=_NoopJiraPlanGenerator(),
        jira_client_factory=_JiraClient,
        architecture_generator=_Architect(),
        coding_agent=coder,
        coding_workspace_factory=lambda run_id: CodingWorkspace(run_id, tmp_path / "workspace"),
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

    graph.invoke(
        Command(resume={"decision": "approved", "feedback": "", "actor": "test"}),
        config=config,
    )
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


def test_graph_retrieves_existing_file_before_allowing_its_update(tmp_path: Path) -> None:
    coder = _RepairingCodingAgent()
    full_plan = _plan()
    one_story = full_plan.stories[0].model_copy(update={"tasks": full_plan.stories[0].tasks[:1]})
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
                    {"path": "src/a.ts", "content": "export const a = 1;", "purpose": "A"},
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
    graph.invoke(Command(resume={"decision": "approved", "feedback": "", "actor": "test"}), config=config)

    result = graph.get_state(config).values
    updated_file = tmp_path / "workspace" / run_id / "src" / "z.ts"
    assert result["status"] == "completed"
    assert len(coder.calls) == 2
    assert updated_file.read_text(encoding="utf-8") == "export const z = 2;"
