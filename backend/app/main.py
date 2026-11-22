from __future__ import annotations

import logging
import os
import shlex
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import cast
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field

from app.config import settings
from app.services import verification_activity, wordpress, wordpress_preview
from app.services.acceptance_evidence import (
    link_runtime_evidence,
    missing_source_rows,
    verification_status,
)
from app.services.coding_workspace import CodingWorkspace, WorkspaceError
from app.services.design_generator import DesignSchemaError
from app.services.frontend_scaffold import bootstrap_frontend, missing_scaffold_pages
from app.services.verification import AcceptanceReviewer
from app.workflow.graph import build_graph
from app.workflow.state import ApprovalRecord, WorkflowEvent, WorkflowState

graph = build_graph()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global graph
    if settings.checkpoint_backend == "sqlite":
        db_path = Path(settings.checkpoint_sqlite_path).expanduser()
        db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(db_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        os.chmod(db_path.parent, 0o700)
        os.chmod(db_path, 0o600)
        with SqliteSaver.from_conn_string(str(db_path)) as saver:
            saver.setup()
            graph = build_graph(checkpointer=saver)
            try:
                yield
            finally:
                graph = build_graph(checkpointer=MemorySaver())
    elif settings.checkpoint_backend == "postgres":
        with PostgresSaver.from_conn_string(settings.database_url) as saver:
            saver.setup()
            graph = build_graph(checkpointer=saver)
            try:
                yield
            finally:
                graph = build_graph(checkpointer=MemorySaver())
    elif settings.checkpoint_backend == "memory":
        graph = build_graph(checkpointer=MemorySaver())
        yield
    else:
        raise RuntimeError("CHECKPOINT_BACKEND must be sqlite, postgres, or memory")


app = FastAPI(title="Idea-to-Code API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.web_origin],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Idempotency-Key"],
)

dev_runs: dict[str, WorkflowState] = {}


class CreateRunRequest(BaseModel):
    idea: str = Field(min_length=8, max_length=4000)
    constraints: list[str] = Field(default_factory=list, max_length=30)


class ClarificationAnswersRequest(BaseModel):
    answers: dict[str, str] = Field(min_length=1, max_length=8)


class RequirementsApprovalRequest(BaseModel):
    decision: str = Field(pattern="^(approved|changes_requested|rejected)$")
    feedback: str = Field(default="", max_length=2000)


class CodingRecoveryRequest(BaseModel):
    reason: str = Field(min_length=8, max_length=1000)


class ImportRunRequest(BaseModel):
    """Whitelisted subset of GET /api/runs/{run_id}, used for one-time M3 migration."""

    model_config = ConfigDict(extra="ignore")

    run_id: str = Field(min_length=8, max_length=80)
    idea: str = Field(min_length=8, max_length=4000)
    constraints: list[str] = Field(default_factory=list, max_length=30)
    created_at: str | None = None
    clarification_answers: dict[str, str] = Field(default_factory=dict)
    requirements: dict = Field(min_length=1)
    requirements_approved: bool
    design_spec: dict = Field(min_length=1)
    design_approved: bool
    approval_requests: list[dict] = Field(default_factory=list)
    events: list[dict] = Field(default_factory=list)

    def approved_state(self) -> WorkflowState:
        approved = {item.get("approval_type") for item in self.approval_requests if item.get("decision") == "approved"}
        if not self.requirements_approved or not self.design_approved or not {"requirements", "design"}.issubset(approved):
            raise ValueError("Only a run with recorded requirements and design approvals can be imported.")
        return {
            "run_id": self.run_id,
            "idempotency_key": self.run_id,
            "idea": self.idea,
            "constraints": self.constraints,
            "created_at": self.created_at or datetime.now(UTC).isoformat(),
            "clarification_answers": self.clarification_answers,
            "requirements": self.requirements,
            "requirements_approved": True,
            "approval_decision": "approved",
            "design_spec": self.design_spec,
            "design_approved": True,
            "design_approval_decision": "approved",
            "current_stage": "design",
            "status": "running",
            "approval_requests": cast(list[ApprovalRecord], self.approval_requests),
            "events": cast(list[WorkflowEvent], [
                *self.events,
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "stage": "planning",
                    "message": "Imported an approved requirements/design run for resumable Jira planning.",
                    "kind": "info",
                },
            ]),
            "errors": [],
            "retry_counts": {},
        }


def _thread_config(run_id: str) -> dict[str, dict[str, str]]:
    return {"configurable": {"thread_id": run_id}}


_design_retries: set[str] = set()
_design_retry_lock = Lock()


@contextmanager
def _design_retry(run_id: str):
    with _design_retry_lock:
        if run_id in _design_retries:
            raise HTTPException(409, "A design retry is already in progress")
        _design_retries.add(run_id)
    try:
        yield
    finally:
        with _design_retry_lock:
            _design_retries.remove(run_id)


def _failed_design_draft(state: WorkflowState) -> bool:
    errors = state.get("errors", [])
    if not (
        state.get("status") == "failed" and state.get("current_stage") == "design"
        and state.get("requirements_approved") and not state.get("design_approved") and errors
    ):
        return False
    # Older versions reported a downstream model failure as a failed approval.
    code = errors[-1]["code"]
    return (
        code == "DESIGN_GENERATION_FAILED"
        or (code == "REQUIREMENTS_APPROVAL_FAILED" and not state.get("design_spec"))
        or (code == "DESIGN_APPROVAL_FAILED" and state.get("design_approval_decision") == "changes_requested")
    )


def _run_response(run_id: str) -> dict:
    snapshot = graph.get_state(_thread_config(run_id))
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    pending_action = None
    if _failed_design_draft(snapshot.values):
        if snapshot.values.get("retry_counts", {}).get("design_generation", 0) < 2:
            pending_action = {"kind": "retry_design"}
    elif "collect_clarification" in snapshot.next:
        pending_action = {
            "kind": "clarification",
            "questions": snapshot.values.get("clarification_questions", []),
            "round": snapshot.values.get("clarification_round", 0) + 1,
        }
    elif "approve_requirements" in snapshot.next:
        pending_action = {
            "kind": "requirements_approval",
            "requirements": snapshot.values.get("requirements", {}),
            "choices": ["approved", "changes_requested", "rejected"],
        }
    elif "approve_design" in snapshot.next:
        pending_action = {
            "kind": "design_approval",
            "design_spec": snapshot.values.get("design_spec", {}),
            "choices": ["approved", "changes_requested", "rejected"],
        }
    elif "approve_jira_plan" in snapshot.next:
        pending_action = {
            "kind": "jira_plan_approval",
            "jira_plan": snapshot.values.get("jira_plan", {}),
            "choices": ["approved", "changes_requested", "rejected"],
        }
    elif "approve_architecture" in snapshot.next:
        pending_action = {
            "kind": "architecture_approval",
            "architecture": snapshot.values.get("architecture", {}),
            "choices": ["approved", "changes_requested", "rejected"],
        }
    workspace_root = Path(settings.coding_workspace_root).expanduser().resolve()
    root = workspace_root / run_id
    report = snapshot.values.get("verification_results")
    if report and snapshot.values.get("current_stage") == "verification":
        # Recalculate actions for saved reports produced before stack detection.
        report = {**report, "frontend_bootstrap_available": (
            not snapshot.values.get("frontend_setup_path") and not (root / "frontend/package.json").exists()
            and not missing_scaffold_pages(root)
            and report.get("frontend_bootstrap_available", True)
        )}
    return {
        **snapshot.values,
        **({"verification_results": report} if report else {}),
        "acceptance_evidence_action": _evidence_action(snapshot.values),
        "wordpress_setup": _wordpress_setup(run_id, snapshot.values),
        "next_nodes": list(snapshot.next),
        "verification_activity": verification_activity.current(run_id),
        "verification_after_setup": _awaiting_setup_review(snapshot.values),
        "pending_action": pending_action,
        "integrations": {"jira_configured": settings.jira_configured, "jira_project_key": settings.jira_project_key},
    }


def _record_workflow_failure(run_id: str, code: str, message: str, *, as_node: str | None = None) -> None:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        return
    errors = [
        *snapshot.values.get("errors", []),
        {
            "code": code,
            "message": message,
            "retryable": True,
            "stage": snapshot.values.get("current_stage", "requirements"),
        },
    ]
    graph.update_state(
        config,
        {
            "status": "failed",
            "errors": errors,
            "events": [
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "stage": snapshot.values.get("current_stage", "requirements"),
                    "message": message,
                    "kind": "error",
                }
            ],
        },
        as_node=as_node,
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "idea-to-code-api"}


@app.post("/api/runs", status_code=201)
def create_run(request: CreateRunRequest) -> dict:
    run_id = str(uuid4())
    initial: WorkflowState = {
        "run_id": run_id,
        "idempotency_key": run_id,
        "idea": request.idea.strip(),
        "constraints": request.constraints,
        "current_stage": "intake",
        "status": "queued",
        "clarification_answers": {},
        "approval_requests": [],
        "events": [],
        "errors": [],
        "retry_counts": {},
    }
    try:
        graph.invoke(initial, config=_thread_config(run_id))
    except Exception as exc:  # raw provider details belong in server logs, never the API response
        _record_workflow_failure(
            run_id,
            "REQUIREMENTS_GENERATION_FAILED",
            "Requirements could not be generated after the allowed retry. Review the server logs and try again.",
        )
        if graph.get_state(_thread_config(run_id)).values:
            return _run_response(run_id)
        raise HTTPException(status_code=500, detail="Unable to initialize workflow run") from exc
    return _run_response(run_id)


@app.post("/api/runs/import", status_code=201)
def import_approved_run(request: ImportRunRequest) -> dict:
    config = _thread_config(request.run_id)
    if graph.get_state(config).values:
        raise HTTPException(status_code=409, detail="A run with this ID already exists")
    try:
        imported = request.approved_state()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    graph.update_state(config, imported, as_node="approve_design")
    try:
        graph.invoke(None, config=config)
    except Exception:  # noqa: BLE001 - the checkpoint remains available for a safe retry
        _record_workflow_failure(
            request.run_id,
            "JIRA_PLAN_GENERATION_FAILED",
            "The approved run was imported, but Jira planning could not start. Retry after checking server logs.",
        )
    return _run_response(request.run_id)


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict:
    return _run_response(run_id)


@app.post("/api/runs/{run_id}/clarifications")
def submit_clarifications(run_id: str, request: ClarificationAnswersRequest) -> dict:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    if "collect_clarification" not in snapshot.next:
        raise HTTPException(status_code=409, detail="This run is not waiting for clarification")

    questions = snapshot.values.get("clarification_questions", [])
    required_ids = {question["id"] for question in questions}
    supplied_ids = set(request.answers)
    if supplied_ids != required_ids:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Provide one answer for every current clarification question.",
                "required_question_ids": sorted(required_ids),
            },
        )
    if any(not answer.strip() for answer in request.answers.values()):
        raise HTTPException(status_code=422, detail="Answers cannot be blank; use ‘not decided’ if unsure")

    try:
        graph.invoke(Command(resume={"answers": request.answers}), config=config)
    except Exception:  # noqa: BLE001 - convert provider/workflow failures into checkpointed run state
        _record_workflow_failure(
            run_id,
            "REQUIREMENTS_GENERATION_FAILED",
            "Requirements could not be updated after the allowed retry. Review the server logs and try again.",
        )
        return _run_response(run_id)
    return _run_response(run_id)


def _record_design_failure(run_id: str, exc: Exception) -> None:
    message = (
        "OpenAI rejected the design response schema."
        if isinstance(exc, DesignSchemaError)
        else "The design draft could not be generated. Check the backend log."
    )
    counts = graph.get_state(_thread_config(run_id)).values.get("retry_counts", {})
    if counts.get("design_generation", 0) >= 2:
        message += " Both design retries have been used. Review the backend log before continuing."
    _record_workflow_failure(
        run_id, "DESIGN_GENERATION_FAILED", f"Your requirements approval is saved. {message}",
        as_node="mark_requirements_approved",
    )


@app.post("/api/runs/{run_id}/design/retry")
def retry_design_generation(run_id: str) -> dict:
    config = _thread_config(run_id)
    with _design_retry(run_id):
        snapshot = graph.get_state(config)
        if not snapshot.values:
            raise HTTPException(404, "Run not found")
        if not _failed_design_draft(snapshot.values):
            raise HTTPException(409, "This run has no failed design draft to retry")
        counts = dict(snapshot.values.get("retry_counts", {}))
        if counts.get("design_generation", 0) >= 2:
            raise HTTPException(409, "Design retry limit reached. Review the backend log.")
        counts["design_generation"] = counts.get("design_generation", 0) + 1
        # Schedule only the draft, even if the legacy failure checkpoint lost its pending node.
        graph.update_state(config, {"retry_counts": counts}, as_node="mark_requirements_approved")
        try:
            graph.invoke(None, config=config)
        except Exception as exc:
            logger.exception("design_generation_retry_failed", extra={"run_id": run_id})
            _record_design_failure(run_id, exc)
        return _run_response(run_id)


@app.post("/api/runs/{run_id}/requirements/approval")
def approve_requirements(run_id: str, request: RequirementsApprovalRequest) -> dict:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    if "approve_requirements" not in snapshot.next:
        raise HTTPException(status_code=409, detail="This run is not waiting for requirements approval")
    if request.decision == "changes_requested" and not request.feedback.strip():
        raise HTTPException(status_code=422, detail="Explain the requested requirements changes")

    try:
        graph.invoke(
            Command(
                resume={
                    "decision": request.decision,
                    "feedback": request.feedback.strip(),
                    "actor": "user",
                }
            ),
            config=config,
        )
    except Exception as exc:
        logger.exception("requirements_approval_workflow_failed", extra={"run_id": run_id})
        if "draft_design" in graph.get_state(config).next:
            _record_design_failure(run_id, exc)
        else:
            _record_workflow_failure(
                run_id,
                "REQUIREMENTS_APPROVAL_FAILED",
                "The requirements decision could not be saved. Review the server logs and retry.",
            )
        return _run_response(run_id)
    return _run_response(run_id)


@app.post("/api/runs/{run_id}/design/approval")
def approve_design(run_id: str, request: RequirementsApprovalRequest) -> dict:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    if "approve_design" not in snapshot.next:
        raise HTTPException(status_code=409, detail="This run is not waiting for design approval")
    if request.decision == "changes_requested" and not request.feedback.strip():
        raise HTTPException(status_code=422, detail="Explain the requested design changes")

    try:
        graph.invoke(
            Command(
                resume={
                    "decision": request.decision,
                    "feedback": request.feedback.strip(),
                    "actor": "user",
                }
            ),
            config=config,
        )
    except Exception as exc:
        logger.exception("design_approval_workflow_failed", extra={"run_id": run_id})
        if "draft_design" in graph.get_state(config).next:
            _record_design_failure(run_id, exc)
        else:
            _record_workflow_failure(
                run_id,
                "DESIGN_APPROVAL_FAILED",
                "The design decision could not be saved. Review the server logs and retry.",
            )
        return _run_response(run_id)
    return _run_response(run_id)


@app.post("/api/runs/{run_id}/jira/approval")
def approve_jira_plan(run_id: str, request: RequirementsApprovalRequest) -> dict:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    if "approve_jira_plan" not in snapshot.next:
        raise HTTPException(status_code=409, detail="This run is not waiting for Jira plan approval")
    if request.decision == "changes_requested" and not request.feedback.strip():
        raise HTTPException(status_code=422, detail="Explain the requested Jira plan changes")
    if request.decision == "approved" and not settings.jira_configured:
        raise HTTPException(
            status_code=503,
            detail="Jira is not configured. Set JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN, and JIRA_PROJECT_KEY, then retry.",
        )

    try:
        graph.invoke(
            Command(
                resume={
                    "decision": request.decision,
                    "feedback": request.feedback.strip(),
                    "actor": "user",
                }
            ),
            config=config,
        )
    except Exception:  # noqa: BLE001 - don't expose credentials or raw Jira responses to API clients
        _record_workflow_failure(
            run_id,
            "JIRA_ISSUE_CREATION_FAILED",
            "Jira issue creation failed. Check project permissions and issue type settings, then retry.",
        )
        return _run_response(run_id)
    return _run_response(run_id)


@app.post("/api/runs/{run_id}/jira/retry")
def retry_jira_creation(run_id: str) -> dict:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    if "create_jira_issues" not in snapshot.next:
        raise HTTPException(status_code=409, detail="This run has no pending Jira creation action")
    if not settings.jira_configured:
        raise HTTPException(status_code=503, detail="Jira is not configured. Update the environment before retrying.")
    retries = snapshot.values.get("retry_counts", {}).get("jira_creation", 0)
    if retries >= 2:
        raise HTTPException(status_code=409, detail="Jira retry limit reached; human investigation is required")
    graph.update_state(
        config,
        {"retry_counts": {**snapshot.values.get("retry_counts", {}), "jira_creation": retries + 1}, "status": "running"},
    )
    try:
        graph.invoke(None, config=config)
    except Exception:  # noqa: BLE001 - preserve checkpoint; API response includes only safe diagnostic
        _record_workflow_failure(
            run_id,
            "JIRA_ISSUE_CREATION_FAILED",
            "Jira issue creation failed again. Inspect server logs; duplicate prevention is active for this run.",
        )
        return _run_response(run_id)
    return _run_response(run_id)


@app.post("/api/runs/{run_id}/architecture/approval")
def approve_architecture(run_id: str, request: RequirementsApprovalRequest) -> dict:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    if "approve_architecture" not in snapshot.next:
        raise HTTPException(status_code=409, detail="This run is not waiting for architecture approval")
    if request.decision == "changes_requested" and not request.feedback.strip():
        raise HTTPException(status_code=422, detail="Explain the requested architecture changes")
    try:
        graph.invoke(
            Command(
                resume={
                    "decision": request.decision,
                    "feedback": request.feedback.strip(),
                    "actor": "user",
                }
            ),
            config=config,
        )
    except Exception:
        logger.exception("coding_task_execution_failed", extra={"run_id": run_id, "entrypoint": "architecture_approval"})
        _record_workflow_failure(
            run_id,
            "CODING_TASK_FAILED",
            "The implementation could not proceed. Review the backend logs, configure an OpenAI API key with API credits, then retry.",
        )
        return _run_response(run_id)
    return _run_response(run_id)


@app.post("/api/runs/{run_id}/coding/retry")
def retry_coding_task(run_id: str) -> dict:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    if "code_next_task" not in snapshot.next:
        raise HTTPException(status_code=409, detail="This run has no pending coding task to retry")
    retries = snapshot.values.get("retry_counts", {}).get("coding", 0)
    if retries >= 2:
        raise HTTPException(status_code=409, detail="Coding retry limit reached; human investigation is required")
    errors = [error for error in snapshot.values.get("errors", []) if error.get("code") != "CODING_TASK_FAILED"]
    graph.update_state(
        config,
        {
            "retry_counts": {**snapshot.values.get("retry_counts", {}), "coding": retries + 1},
            "status": "running",
            "errors": errors,
            "events": [
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "stage": "coding",
                    "message": f"Resuming the pending Jira task (retry {retries + 1}/2).",
                    "kind": "info",
                }
            ],
        },
    )
    try:
        graph.invoke(None, config=config)
    except Exception:
        logger.exception("coding_task_execution_failed", extra={"run_id": run_id, "entrypoint": "coding_retry"})
        _record_workflow_failure(
            run_id,
            "CODING_TASK_FAILED",
            "Code generation failed again. Inspect backend logs; the task workspace and previous task results are preserved.",
        )
        return _run_response(run_id)
    return _run_response(run_id)


@app.post("/api/runs/{run_id}/coding/recover")
def recover_coding_task(run_id: str, request: CodingRecoveryRequest) -> dict:
    """Allow one human-authorized recovery after bounded automated retries."""
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    if "code_next_task" not in snapshot.next:
        raise HTTPException(status_code=409, detail="This run has no pending coding task to recover")

    retry_counts = snapshot.values.get("retry_counts", {})
    if retry_counts.get("coding", 0) < 2:
        raise HTTPException(status_code=409, detail="Use the standard coding retry before requesting recovery")
    if retry_counts.get("coding_recoveries", 0) >= 1:
        raise HTTPException(status_code=409, detail="The one human-authorized coding recovery has already been used")

    graph.update_state(
        config,
        {
            "retry_counts": {**retry_counts, "coding": 0, "coding_recoveries": 1},
            "status": "running",
            "errors": [error for error in snapshot.values.get("errors", []) if error.get("code") != "CODING_TASK_FAILED"],
            "events": [
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "stage": "coding",
                    "message": f"Human-authorized recovery for the pending task: {request.reason.strip()}",
                    "kind": "info",
                }
            ],
        },
    )
    try:
        graph.invoke(None, config=config)
    except Exception:
        logger.exception("coding_task_execution_failed", extra={"run_id": run_id, "entrypoint": "human_recovery"})
        _record_workflow_failure(
            run_id,
            "CODING_TASK_FAILED",
            "The recovered coding task failed. The backend log now contains its traceback; the workspace and completed tasks are preserved.",
        )
    return _run_response(run_id)


def _awaiting_setup_review(state: dict) -> bool:
    # Older checkpoints recorded the setup path while retaining the pre-setup report.
    checks = state.get("test_results", {}).get("checks", [])
    missing_setup = any(
        check.get("name") == "Test/build setup" and check.get("status") == "blocked"
        for check in checks
    )
    return bool(state.get("frontend_setup_path") and missing_setup
                and not state.get("retry_counts", {}).get("verified_after_setup"))


def _wordpress_setup(run_id: str, state: dict) -> dict | None:
    if state.get("current_stage") != "verification" or not state.get("verification_results"):
        return None
    root = Path(settings.coding_workspace_root).expanduser().resolve()
    themes = wordpress.theme_directories(root / run_id)
    if not themes:
        return None
    checks = state.get("test_results", {}).get("checks", [])
    previous = next((c for c in checks if c.get("name") == wordpress.CHECK_NAME), {})
    retries = state.get("retry_counts", {})
    # Saved runs can have exhausted both retries in the earlier, WordPress-only environment.
    dependency_recheck = bool(previous.get("command") and previous.get("status") == "failed"
                              and not previous.get("woocommerce_version") and not retries.get("woocommerce_setup")
                              and wordpress.needs_woocommerce(themes))
    order_check_pending = bool(previous.get("status") == "passed" and previous.get("woocommerce_version")
                               and not retries.get("woocommerce_order_check")
                               and not any(c.get("name") == wordpress.COMMERCE_CHECK for c in checks))
    command = ["npm", "install", "--prefix", str(wordpress.tool_directory(root)), wordpress.PLAYGROUND_PACKAGE]
    if os.getenv("IDEA_TO_CODE_COMPOSE") == "1":
        command = ["docker", "compose", "exec", "api", *command]
    return {
        "themes": [p.name for p in themes],
        "ready": wordpress.playground_cli(root).is_file(),
        "install_command": shlex.join(command),
        "local_preview_available": len(themes) == 1 and previous.get("status") == "passed"
            and os.getenv("IDEA_TO_CODE_COMPOSE") != "1" and state.get("status") == "completed",
        "first_check": dependency_recheck or order_check_pending or (
            not previous.get("command") and not retries.get("wordpress_setup") and not retries.get("woocommerce_setup")
        ),
        "dependency_recheck": dependency_recheck,
        "order_check_pending": order_check_pending,
    }


def _run_verification(run_id: str, *, retry: bool) -> dict:
    try:
        with verification_activity.track(run_id):
            _execute_verification(run_id, retry=retry)
    except verification_activity.VerificationBusy as exc:
        raise HTTPException(409, "Verification is already running for this run") from exc
    return _run_response(run_id)


def _execute_verification(run_id: str, *, retry: bool) -> None:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    if snapshot.values.get("coding_task_index", 0) < len(snapshot.values.get("coding_tasks", [])):
        raise HTTPException(status_code=409, detail="Finish coding all Jira tasks before running verification")
    if snapshot.values.get("current_stage") not in {"coding", "verification"}:
        raise HTTPException(status_code=409, detail="This run is not ready for verification")

    verification = snapshot.values.get("verification_results")
    retry_counts = snapshot.values.get("retry_counts", {})
    after_setup = retry and _awaiting_setup_review(snapshot.values)
    first_wordpress_check = False
    if retry:
        if not verification:
            raise HTTPException(status_code=409, detail="Verification has not been run yet")
        if verification.get("status") == "passed":
            raise HTTPException(status_code=409, detail="Verification already passed")
        wp = _wordpress_setup(run_id, snapshot.values)
        if wp and not wp["ready"]:
            raise HTTPException(409, "Install the WordPress verification tool shown on the run page first.")
        first_wordpress_check = bool(wp and wp["first_check"])
        retries = retry_counts.get("verification", 0)
        if after_setup and not (Path(snapshot.values["frontend_setup_path"]) / "node_modules").is_dir():
            raise HTTPException(409, "Run npm install in the generated frontend folder, then run verification.")
        if retries >= 2 and not after_setup and not first_wordpress_check:
            raise HTTPException(status_code=409, detail="Verification retry limit reached; review failures and workspace manually")
    else:
        if (
            snapshot.values.get("status") != "completed"
            or snapshot.values.get("current_stage") != "coding"
            or not snapshot.values.get("coding_workspace_path")
        ):
            raise HTTPException(status_code=409, detail="A completed coding workspace is required to start verification")
        if verification:
            raise HTTPException(status_code=409, detail="Verification already exists; use the retry action if it needs another run")
        retries = 0

    counts = dict(retry_counts)
    counts["verification"] = retries
    if after_setup:
        counts["verified_after_setup"] = 1
    elif first_wordpress_check:
        if wp["order_check_pending"]:
            counts["woocommerce_order_check"] = 1
        else:
            counts["woocommerce_setup" if wp["dependency_recheck"] else "wordpress_setup"] = 1
    elif retry:
        counts["verification"] += 1

    graph.update_state(
        config,
        {
            "current_stage": "verification",
            "status": "running",
            "retry_counts": counts,
            "events": [
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "stage": "verification",
                    "message": "Started verification from the saved coding workspace.",
                    "kind": "info",
                }
            ],
        },
        as_node="queue_verification",
    )
    try:
        graph.invoke(None, config=config)
    except Exception:
        logger.exception("verification_execution_failed", extra={"run_id": run_id, "retry": retry})
        _record_workflow_failure(
            run_id,
            "VERIFICATION_FAILED",
            "Verification could not complete. Review the backend log; generated files are preserved.",
        )
    verification_activity.report(run_id, "Finished verification request")


@app.get("/api/runs/{run_id}/verification/activity")
def get_verification_activity(run_id: str) -> dict:
    return {"step": verification_activity.current(run_id)}


@app.post("/api/runs/{run_id}/verification/start")
def start_verification(run_id: str) -> dict:
    """Run tests and acceptance review against the saved coding workspace."""
    return _run_verification(run_id, retry=False)


@app.post("/api/runs/{run_id}/verification/retry")
def retry_verification(run_id: str) -> dict:
    """Re-run checks after a human has inspected or changed the workspace."""
    return _run_verification(run_id, retry=True)


def _evidence_action(state: dict) -> dict | None:
    report = state.get("verification_results") or {}
    if not report or state.get("current_stage") != "verification" or state.get("status") != "completed":
        return None
    rows = state.get("acceptance_criteria_results", [])
    linked = link_runtime_evidence(rows, state.get("test_results", {}).get("checks", []))
    sources = missing_source_rows(linked) if not report.get("source_evidence_reviewed_at") else []
    can_review = bool(sources and settings.openai_api_key)
    if rows == linked and not can_review:
        return None
    return {"source_criteria_count": len(sources) if can_review else 0}


@app.post("/api/runs/{run_id}/verification/evidence")
def update_acceptance_evidence(run_id: str) -> dict:
    config = _thread_config(run_id)
    try:
        with verification_activity.track(run_id):
            snapshot = graph.get_state(config)
            state = snapshot.values
            if not state:
                raise HTTPException(404, "Run not found")
            if state.get("current_stage") != "verification" or state.get("status") != "completed" or snapshot.next:
                raise HTTPException(409, "A completed verification report is required")
            action = _evidence_action(state)
            if action:
                tests = state["test_results"]
                report = dict(state["verification_results"])
                rows = link_runtime_evidence(state["acceptance_criteria_results"], tests["checks"])
                now = datetime.now(UTC).isoformat()
                if action["source_criteria_count"]:
                    verification_activity.report(run_id, "Reviewing missing source citations")
                    review = AcceptanceReviewer().review_missing_sources(
                        run_id=run_id, tasks=state.get("coding_tasks", []), rows=missing_source_rows(rows),
                        checks=tests["checks"], design=state.get("design_spec"),
                    )
                    if review.get("status") == "reviewed":
                        replacements = {(r["jira_task_key"], r["criterion"]): r for r in review["assessments"]}
                        rows = [replacements.get((r["jira_task_key"], r["criterion"]), r) for r in rows]
                        report["source_evidence_reviewed_at"] = now
                        report.pop("source_evidence_note", None)
                    else:
                        report["source_evidence_note"] = review.get("reason") or "Source review was incomplete. The prior source assessments are available."
                report["status"] = verification_status(tests["status"], report.get("criteria_review_status"), rows)
                report["evidence_updated_at"] = now
                graph.update_state(config, {"verification_results": report, "acceptance_criteria_results": rows},
                                   as_node="verify_generated_code")
    except verification_activity.VerificationBusy as exc:
        raise HTTPException(409, "Verification is already running for this run") from exc
    return _run_response(run_id)


@app.post("/api/runs/{run_id}/verification/local-preview")
def verify_local_preview(run_id: str) -> dict:
    config = _thread_config(run_id)
    try:
        with verification_activity.track(run_id):
            snapshot = graph.get_state(config)
            if not snapshot.values:
                raise HTTPException(404, "Run not found")
            setup = _wordpress_setup(run_id, snapshot.values)
            if not setup or not setup["local_preview_available"] or snapshot.next:
                raise HTTPException(409, "Verify the saved theme before checking its local preview.")
            try:
                proof = wordpress_preview.probe(run_id, setup["themes"])
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            report = {**snapshot.values["verification_results"], "local_preview": proof}
            graph.update_state(config, {"verification_results": report}, as_node="verify_generated_code")
    except verification_activity.VerificationBusy as exc:
        raise HTTPException(409, "Verification is already running for this run") from exc
    return _run_response(run_id)


@app.post("/api/runs/{run_id}/verification/frontend-scaffold")
def create_frontend_scaffold(run_id: str) -> dict:
    """Create only the missing React/Vite shell in the saved workspace."""
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    report = snapshot.values.get("verification_results", {})
    if snapshot.values.get("current_stage") != "verification" or not report:
        raise HTTPException(status_code=409, detail="The saved run is not eligible for the frontend scaffold action")

    try:
        workspace = CodingWorkspace(run_id)
        if missing_scaffold_pages(workspace.path) and wordpress.theme_directories(workspace.path):
            raise HTTPException(409, "This workspace contains a WordPress theme. Select Verify WordPress theme.")
        created_files = bootstrap_frontend(workspace)
    except (ValueError, WorkspaceError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    updated_report = {**report, "frontend_bootstrap_available": False}
    graph.update_state(
        config,
        {
            "verification_results": updated_report,
            "frontend_setup_path": str(workspace.path / "frontend"),
            "events": [
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "stage": "verification",
                    "message": f"Added the minimal frontend shell ({len(created_files)} files) without replacing generated pages.",
                    "kind": "info",
                }
            ],
        },
        as_node="verify_generated_code",
    )
    result = _run_response(run_id)
    result["scaffold_files_created"] = [item["path"] for item in created_files]
    return result
