from __future__ import annotations

import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal, TypedDict, cast
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from openai import APIError
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.services import verification_activity, wordpress, wordpress_preview
from app.services.acceptance_evidence import (
    assessment_key,
    link_runtime_evidence,
    missing_source_rows,
    verification_status,
)
from app.services.access_control import (
    RUN_ID_PATTERN,
    authenticate,
    current_actor,
    current_run_owner,
    principal_var,
    requires_authentication,
    validate_access_configuration,
)
from app.services.coding_workspace import CodingWorkspace, WorkspaceError
from app.services.design_generator import DesignSchemaError
from app.services.frontend_scaffold import bootstrap_frontend, missing_scaffold_pages
from app.services.jira_client import JiraAPIError, JiraOutcomeUnknown, JiraReconciliationConflict
from app.services.jira_plan_generator import (
    LOCAL_REVISION_HELP,
    JiraDraftConfigurationError,
    JiraDraftOutputError,
    JiraDraftPromptError,
    generate_jira_draft,
    revise_local_plan,
)
from app.services.verification import AcceptanceReviewer
from app.services.verification_sandbox import INSTALL_COMMAND, runner_available
from app.services.verification_snapshot import (
    VerificationSnapshot,
    VerificationSnapshotError,
    capture_verification_snapshot,
)
from app.services.workflow_lock import WorkflowBusy, lock_workflow
from app.workflow.approval import (
    APPROVAL_KINDS,
    APPROVAL_NODES,
    ARTIFACT_FIELDS,
    REVISION_FIELDS,
    ApprovalIdentity,
    ApprovalKind,
    ApprovalType,
    approval_artifact,
    jira_site_digest,
    latest_approval,
    pending_approval,
)
from app.workflow.graph import build_graph
from app.workflow.jira_coverage import JiraCoverageError
from app.workflow.jira_plan import JiraPlan
from app.workflow.state import ApprovalRecord, Stage, WorkflowEvent, WorkflowState

graph = build_graph()
logger = logging.getLogger(__name__)
local_web_origins = ("http://localhost:5173", "http://127.0.0.1:5173")


def _web_origins() -> tuple[str, ...]:
    return local_web_origins if settings.web_origin in local_web_origins else (settings.web_origin,)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global graph
    validate_access_configuration()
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


async def _enforce_app_access(request: Request) -> AsyncIterator[None]:
    route = getattr(request.scope.get("route"), "path", None)
    if route in {"/health", "/api/access"}:
        yield
        return
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("Origin")
        loopback_api_origin = (
            request.url.hostname in {"localhost", "127.0.0.1", "::1"}
            and origin == f"{request.url.scheme}://{request.url.netloc}"
        )
        if origin and not loopback_api_origin and origin not in _web_origins():
            raise HTTPException(403, "This browser origin cannot change a run.")
    principal = authenticate(request.headers.get("Authorization"))
    run_id = request.path_params.get("run_id")
    if run_id is not None:
        if not re.fullmatch(RUN_ID_PATTERN, run_id):
            raise HTTPException(404, "Run not found")
        if requires_authentication():
            snapshot = await run_in_threadpool(graph.get_state, _thread_config(run_id))
            if snapshot.values.get("run_owner") != principal.owner:
                raise HTTPException(404, "Run not found")
    context = principal_var.set(principal)
    try:
        yield
    finally:
        principal_var.reset(context)


app = FastAPI(
    title="Idea-to-Code API", version="0.1.0", lifespan=lifespan,
    dependencies=[Depends(_enforce_app_access)],
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_web_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type", "X-Idempotency-Key"],
)

dev_runs: dict[str, WorkflowState] = {}


class CreateRunRequest(BaseModel):
    idea: str = Field(min_length=8, max_length=4000)
    constraints: list[str] = Field(default_factory=list, max_length=30)


class JiraDraftDemoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    idea: str = Field(min_length=1, max_length=4000)
    requirements: (
        Annotated[str, Field(min_length=1, max_length=20_000)]
        | Annotated[
            list[Annotated[str, Field(min_length=1, max_length=4000)]],
            Field(min_length=1, max_length=50),
        ]
    )
    design: dict | None = None


class ClarificationAnswersRequest(BaseModel):
    answers: dict[str, str] = Field(min_length=1, max_length=8)


class ApprovalRequest(BaseModel):
    decision: str = Field(pattern="^(approved|changes_requested|rejected)$")
    feedback: str = Field(default="", max_length=2000)
    approval_id: str = Field(min_length=1, max_length=80)
    artifact_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class CodingRecoveryRequest(BaseModel):
    reason: str = Field(min_length=8, max_length=1000)


class ImportRunRequest(BaseModel):
    """Whitelisted subset of GET /api/runs/{run_id}, used for one-time M3 migration."""

    model_config = ConfigDict(extra="ignore")

    run_id: str = Field(pattern=RUN_ID_PATTERN)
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
            "run_owner": current_run_owner(),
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


RecoveryKind = Literal["retry_jira_plan", "retry_jira_creation", "retry_architecture", "retry_coding", "recover_coding", "resume_workflow"]


class RecoveryAction(TypedDict):
    kind: RecoveryKind


class ReviewAction(ApprovalIdentity):
    kind: ApprovalKind


_DRAFT_RECOVERY: dict[str, RecoveryKind] = {
    "draft_jira_plan": "retry_jira_plan",
    "create_jira_issues": "retry_jira_creation",
    "draft_architecture": "retry_architecture",
}
_AUTOMATIC_STAGES: dict[str, Stage] = {
    "initialize_run": "intake",
    "draft_requirements": "requirements",
    "prepare_clarification": "clarification",
    "prepare_requirements_approval": "requirements",
    "mark_requirements_approved": "requirements",
    "requirements_rejected": "requirements",
    "draft_design": "design",
    "prepare_design_approval": "design",
    "design_rejected": "design",
    "prepare_jira_approval": "planning",
    "jira_plan_rejected": "planning",
    "prepare_architecture_approval": "architecture",
    "architecture_rejected": "architecture",
    "prepare_coding": "coding",
    "finish_coding": "coding",
}


def _jira_destination_changed(state: WorkflowState) -> bool:
    project = state.get("jira_project_key")
    site = state.get("jira_site_digest")
    return bool((project and project != settings.jira_project_key)
                or (site and site != jira_site_digest(settings.jira_base_url)))


def _recovery_action(state: WorkflowState, next_nodes: tuple[str, ...]) -> RecoveryAction | None:
    if state.get("status") not in {"queued", "failed", "running"}:
        return None
    retries = state.get("retry_counts", {})
    errors = state.get("errors", [])
    if state.get("status") == "failed" and errors and not errors[-1].get("retryable", True):
        return None
    for node, kind in _DRAFT_RECOVERY.items():
        reconciling = kind == "retry_jira_creation" and errors and errors[-1]["code"] == "JIRA_OUTCOME_UNKNOWN"
        attempts = retries.get(kind, retries.get("jira_creation", 0) if kind == "retry_jira_creation" else 0)
        if node in next_nodes and (reconciling or attempts < 2):
            return {"kind": kind}
    if "code_next_task" in next_nodes:
        if retries.get("coding", 0) < 2:
            return {"kind": "retry_coding"}
        if retries.get("coding_recoveries", 0) < 1:
            return {"kind": "recover_coding"}
    if len(next_nodes) == 1 and next_nodes[0] in _AUTOMATIC_STAGES and not _failed_design_draft(state):
        return {"kind": "resume_workflow"}
    return None


def _run_response(run_id: str) -> dict:
    snapshot = graph.get_state(_thread_config(run_id))
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    pending_action = None
    available_actions: list[RecoveryAction | ReviewAction] = []
    if _failed_design_draft(snapshot.values):
        if snapshot.values.get("retry_counts", {}).get("design_generation", 0) < 2:
            pending_action = {"kind": "retry_design"}
    elif "collect_clarification" in snapshot.next:
        pending_action = {
            "kind": "clarification",
            "questions": snapshot.values.get("clarification_questions", []),
            "round": snapshot.values.get("clarification_round", 0) + 1,
        }
    else:
        for approval_type, node in APPROVAL_NODES.items():
            if node not in snapshot.next or (identity := pending_approval(snapshot.values, approval_type)) is None:
                continue
            approval_action: ReviewAction = {
                "kind": APPROVAL_KINDS[approval_type],
                **identity,
            }
            available_actions.append(approval_action)
            pending_action = {
                **approval_action,
                ARTIFACT_FIELDS[approval_type]: approval_artifact(snapshot.values, approval_type),
                "choices": ["approved", "changes_requested", "rejected"],
                "can_request_changes": snapshot.values.get(REVISION_FIELDS[approval_type], 0) < 2,
            }
            break
    workspace_root = Path(settings.coding_workspace_root).expanduser().resolve()
    root = workspace_root / run_id
    report = snapshot.values.get("verification_results")
    if report and snapshot.values.get("current_stage") == "verification":
        if report.get("status") == "passed":
            report = {**report, "status": verification_status(
                snapshot.values.get("test_results", {}).get("status", "blocked"),
                report.get("criteria_review_status"), snapshot.values.get("acceptance_criteria_results", []),
                _report_workspace_digest(snapshot.values),
            )}
        # Recalculate actions for saved reports produced before stack detection.
        report = {**report, "frontend_bootstrap_available": (
            not snapshot.values.get("frontend_setup_path") and not (root / "frontend/package.json").exists()
            and not missing_scaffold_pages(root)
            and report.get("frontend_bootstrap_available", True)
        )}
    recovery_action = _recovery_action(snapshot.values, snapshot.next)
    if recovery_action:
        available_actions.append(recovery_action)
    jira_approval = latest_approval(snapshot.values, "jira_plan")
    return {
        **snapshot.values,
        **({"verification_results": report} if report else {}),
        "acceptance_evidence_action": _evidence_action(snapshot.values),
        "wordpress_setup": _wordpress_setup(run_id, snapshot.values),
        "next_nodes": list(snapshot.next),
        "verification_activity": verification_activity.current(run_id),
        "verification_pending": "verify_generated_code" in snapshot.next,
        "verification_after_setup": _awaiting_setup_review(snapshot.values),
        "pending_action": pending_action,
        "available_actions": available_actions,
        **({"jira_plan_approved": jira_approval["decision"] == "approved"} if jira_approval else {}),
        "integrations": {
            "jira_configured": settings.jira_configured,
            "jira_project_key": settings.jira_project_key,
            "jira_destination_changed": _jira_destination_changed(snapshot.values),
            "jira_revision_help": None if settings.openai_api_key else LOCAL_REVISION_HELP,
        },
    }


def _record_workflow_failure(
    run_id: str, code: str, message: str, *, as_node: str | None = None,
    stage: Stage | None = None, retryable: bool = True, partial_issue_map: dict | None = None,
) -> None:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        return
    previous_partial_count = snapshot.values.get("jira_partial_issue_map", {}).get("issue_count", 0)
    if partial_issue_map and partial_issue_map.get("issue_count", 0) < previous_partial_count:
        partial_issue_map = None
    stage = stage or snapshot.values.get("current_stage", "requirements")
    errors = [
        *snapshot.values.get("errors", []),
        {
            "code": code,
            "message": message,
            "retryable": retryable,
            "stage": stage,
        },
    ]
    graph.update_state(
        config,
        {
            "status": "failed",
            "current_stage": stage,
            "errors": errors,
            **({"jira_partial_issue_map": partial_issue_map} if partial_issue_map else {}),
            "events": [
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "stage": stage,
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


@app.get("/api/access")
def access_mode() -> dict[str, bool]:
    return {"authentication_required": requires_authentication()}


@app.get("/api/session")
def session_identity() -> dict[str, str]:
    return {"actor": current_actor()}


@app.post("/api/intake/jira-draft-demo")
def jira_draft_demo(request: JiraDraftDemoRequest) -> JiraPlan:
    """Draft a Jira plan directly from requirements without starting a workflow run."""
    try:
        return generate_jira_draft(
            idea=request.idea, requirements=request.requirements, design=request.design,
        )
    except (JiraDraftConfigurationError, JiraDraftPromptError) as exc:
        raise HTTPException(503, str(exc)) from exc
    except JiraDraftOutputError as exc:
        raise HTTPException(502, str(exc)) from exc
    except APIError as exc:
        logger.warning("jira_draft_demo_provider_failed", extra={"error_type": type(exc).__name__})
        raise HTTPException(502, "OpenAI could not complete the Jira draft request.") from exc


@app.post("/api/runs", status_code=201)
def create_run(request: CreateRunRequest) -> dict:
    run_id = str(uuid4())
    initial: WorkflowState = {
        "run_id": run_id,
        "run_owner": current_run_owner(),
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
    if requires_authentication():
        raise HTTPException(403, "Importing historical approvals is available in local mode only.")
    with _delivery_lock(request.run_id):
        return _import_approved_run(request)


def _import_approved_run(request: ImportRunRequest) -> dict:
    config = _thread_config(request.run_id)
    if graph.get_state(config).values:
        raise HTTPException(status_code=409, detail="A run with this ID already exists")
    try:
        imported = request.approved_state()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    graph.update_state(config, imported, as_node="approve_design")
    try:
        graph.invoke(None, config=config, durability="sync")
    except Exception as exc:  # noqa: BLE001 - translate provider and graph failures into public stage errors
        _record_delivery_failure(request.run_id, exc)
    return _run_response(request.run_id)


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict:
    return _run_response(run_id)


@app.post("/api/runs/{run_id}/clarifications")
def submit_clarifications(run_id: str, request: ClarificationAnswersRequest) -> dict:
    with _delivery_lock(run_id):
        return _submit_clarifications(run_id, request)


def _submit_clarifications(run_id: str, request: ClarificationAnswersRequest) -> dict:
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
        graph.invoke(Command(resume={"answers": request.answers}), config=config, durability="sync")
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
    with _design_retry(run_id), _delivery_lock(run_id):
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
            graph.invoke(None, config=config, durability="sync")
        except Exception as exc:
            logger.exception("design_generation_retry_failed", extra={"run_id": run_id})
            _record_design_failure(run_id, exc)
        return _run_response(run_id)


@app.post("/api/runs/{run_id}/requirements/approval")
def approve_requirements(run_id: str, request: ApprovalRequest) -> dict:
    return _approve_review(run_id, "requirements", request)


@app.post("/api/runs/{run_id}/design/approval")
def approve_design(run_id: str, request: ApprovalRequest) -> dict:
    return _approve_review(run_id, "design", request)


@contextmanager
def _delivery_lock(run_id: str):
    try:
        with lock_workflow(run_id):
            yield
    except WorkflowBusy as exc:
        raise HTTPException(409, "This run is applying another decision or retry. Check the latest run state.") from exc


def _record_delivery_failure(run_id: str, exc: Exception) -> None:
    snapshot = graph.get_state(_thread_config(run_id))
    next_nodes = snapshot.next
    logger.error("delivery_workflow_failed", extra={"run_id": run_id, "next_nodes": next_nodes,
                 "error_type": type(exc).__name__})
    if "create_jira_issues" in next_nodes:
        if isinstance(exc, JiraOutcomeUnknown):
            code = "JIRA_OUTCOME_UNKNOWN"
            message = "Jira may have created an issue. Retry to reconcile its key before any further creates."
        elif isinstance(exc, JiraReconciliationConflict):
            code = "JIRA_RECONCILIATION_CONFLICT"
            message = "Jira reconciliation found conflicting issue records. Review the matching issues before retrying."
        else:
            code = "JIRA_ISSUE_CREATION_FAILED"
            message = "Jira issue creation stopped. Check Jira permissions and issue types, then retry from the confirmed issues."
        _record_workflow_failure(run_id, code, message, stage="planning",
                                 partial_issue_map=exc.issue_map if isinstance(exc, JiraAPIError) else None)
    elif "draft_jira_plan" in next_nodes:
        message = (
            str(exc) if isinstance(exc, JiraCoverageError)
            else "The Jira plan could not be drafted. Retry plan generation to continue."
        )
        _record_workflow_failure(run_id, "JIRA_PLAN_GENERATION_FAILED", message, stage="planning")
    elif "draft_architecture" in next_nodes:
        confirmed = "The Jira hierarchy is saved. " if snapshot.values.get("jira_issue_map") else ""
        _record_workflow_failure(run_id, "ARCHITECTURE_GENERATION_FAILED",
                                 confirmed + "The architecture draft failed. Retry architecture generation to continue.",
                                 stage="architecture")
    elif "draft_design" in next_nodes:
        _record_design_failure(run_id, exc)
    elif "code_next_task" in next_nodes:
        _record_workflow_failure(run_id, "CODING_TASK_FAILED",
                                 "Implementation stopped. Check the backend log for the coding stage.",
                                 stage="coding")
    elif len(next_nodes) == 1 and next_nodes[0] in _AUTOMATIC_STAGES:
        _record_workflow_failure(
            run_id, "WORKFLOW_STEP_FAILED",
            "The saved workflow step could not complete. Retry it to continue.",
            stage=_AUTOMATIC_STAGES[next_nodes[0]],
        )
    else:
        _record_workflow_failure(run_id, "WORKFLOW_DECISION_FAILED",
                                 "The workflow stopped while applying the decision. Check the current review and backend log.",
                                 retryable=any(node in next_nodes for node in APPROVAL_NODES.values()))


def _approve_review(run_id: str, approval_type: ApprovalType, request: ApprovalRequest) -> dict:
    config = _thread_config(run_id)
    with _delivery_lock(run_id):
        snapshot = graph.get_state(config)
        if not snapshot.values:
            raise HTTPException(404, "Run not found")
        identity = pending_approval(snapshot.values, approval_type) if APPROVAL_NODES[approval_type] in snapshot.next else None
        if identity != {"approval_id": request.approval_id, "artifact_hash": request.artifact_hash}:
            raise HTTPException(409, "The artifact changed or its review already closed. Review the latest run state.")

        feedback = request.feedback.strip()
        if request.decision == "changes_requested":
            if not feedback:
                raise HTTPException(422, "Explain the requested changes")
            if snapshot.values.get(REVISION_FIELDS[approval_type], 0) >= 2:
                raise HTTPException(409, "Both revisions have been used. Approve or reject the current artifact.")
            if approval_type == "jira_plan" and not settings.openai_api_key:
                try:
                    revise_local_plan(JiraPlan.model_validate(snapshot.values["jira_plan"]), feedback)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
        if approval_type == "jira_plan" and request.decision == "approved":
            if not settings.jira_configured:
                raise HTTPException(503, "Jira is not configured. Set JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN, and JIRA_PROJECT_KEY.")
            if _jira_destination_changed(snapshot.values):
                raise HTTPException(409, "The Jira destination changed after this plan was drafted. Request a plan revision or restore the approved destination.")

        review_interrupts = [
            interrupt
            for task in snapshot.tasks if task.name == APPROVAL_NODES[approval_type]
            for interrupt in task.interrupts
        ]
        if len(review_interrupts) > 1 or (snapshot.interrupts and not review_interrupts):
            raise HTTPException(409, "The saved workflow has no single matching review interrupt.")
        decision = {**identity, "decision": request.decision, "feedback": feedback, "actor": current_actor()}
        # A crash after preparing a review can happen before LangGraph saved the interrupt.
        # The graph still validates the exact prepared artifact before recording a decision.
        resume = {review_interrupts[0].id: decision} if review_interrupts else decision
        try:
            graph.invoke(
                Command(resume=resume),
                config=config,
                durability="sync",
            )
        except Exception as exc:  # noqa: BLE001 - preserve the checkpoint and report its failed stage
            _record_delivery_failure(run_id, exc)
        return _run_response(run_id)


@app.post("/api/runs/{run_id}/jira/approval")
def approve_jira_plan(run_id: str, request: ApprovalRequest) -> dict:
    return _approve_review(run_id, "jira_plan", request)


def _retry_delivery_stage(run_id: str, kind: RecoveryKind) -> dict:
    config = _thread_config(run_id)
    with _delivery_lock(run_id):
        snapshot = graph.get_state(config)
        if not snapshot.values:
            raise HTTPException(404, "Run not found")
        if _recovery_action(snapshot.values, snapshot.next) != {"kind": kind}:
            raise HTTPException(409, "This recovery action is unavailable for the current run state.")
        if kind == "retry_jira_creation" and not settings.jira_configured:
            raise HTTPException(503, "Jira is not configured. Update the environment before retrying.")
        if kind == "retry_jira_creation" and _jira_destination_changed(snapshot.values):
            raise HTTPException(409, "Restore the approved Jira destination before reconciling this run.")
        if kind != "resume_workflow":
            counts = snapshot.values.get("retry_counts", {})
            previous_attempts = counts.get(kind, counts.get("jira_creation", 0) if kind == "retry_jira_creation" else 0)
            errors = snapshot.values.get("errors", [])
            reconciling = kind == "retry_jira_creation" and errors and errors[-1]["code"] == "JIRA_OUTCOME_UNKNOWN"
            graph.update_state(
                config, {"retry_counts": {**counts, kind: previous_attempts + (0 if reconciling else 1)}, "status": "running"},
            )
        try:
            graph.invoke(None, config=config, durability="sync")
        except Exception as exc:  # noqa: BLE001 - preserve the checkpoint and report its failed stage
            _record_delivery_failure(run_id, exc)
        return _run_response(run_id)


@app.post("/api/runs/{run_id}/jira/plan/retry")
def retry_jira_plan(run_id: str) -> dict:
    return _retry_delivery_stage(run_id, "retry_jira_plan")


@app.post("/api/runs/{run_id}/jira/retry")
def retry_jira_creation(run_id: str) -> dict:
    return _retry_delivery_stage(run_id, "retry_jira_creation")


@app.post("/api/runs/{run_id}/architecture/retry")
def retry_architecture(run_id: str) -> dict:
    return _retry_delivery_stage(run_id, "retry_architecture")


@app.post("/api/runs/{run_id}/resume")
def resume_workflow(run_id: str) -> dict:
    return _retry_delivery_stage(run_id, "resume_workflow")


@app.post("/api/runs/{run_id}/architecture/approval")
def approve_architecture(run_id: str, request: ApprovalRequest) -> dict:
    return _approve_review(run_id, "architecture", request)


@app.post("/api/runs/{run_id}/coding/retry")
def retry_coding_task(run_id: str) -> dict:
    with _delivery_lock(run_id):
        return _retry_coding_task(run_id)


def _retry_coding_task(run_id: str) -> dict:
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
        graph.invoke(None, config=config, durability="sync")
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
    with _delivery_lock(run_id):
        return _recover_coding_task(run_id, request)


def _recover_coding_task(run_id: str, request: CodingRecoveryRequest) -> dict:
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
        graph.invoke(None, config=config, durability="sync")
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
    return {
        "themes": [p.name for p in themes],
        "ready": runner_available(),
        "install_command": INSTALL_COMMAND,
        "local_preview_available": len(themes) == 1 and previous.get("status") == "passed"
            and os.getenv("IDEA_TO_CODE_COMPOSE") != "1" and state.get("status") == "completed"
            and bool(_report_workspace_digest(state)),
        "first_check": dependency_recheck or order_check_pending or (
            not previous.get("command") and not retries.get("wordpress_setup") and not retries.get("woocommerce_setup")
        ),
        "dependency_recheck": dependency_recheck,
        "order_check_pending": order_check_pending,
    }


def _run_verification(run_id: str, *, retry: bool) -> dict:
    try:
        with _delivery_lock(run_id), verification_activity.track(run_id):
            _execute_verification(run_id, retry=retry)
    except verification_activity.VerificationBusy as exc:
        raise HTTPException(409, "Verification is already running for this run") from exc
    return _run_response(run_id)


def _report_workspace_digest(state: dict) -> str | None:
    digest = (state.get("verification_results") or {}).get("workspace_digest")
    if digest and (state.get("test_results") or {}).get("workspace_digest") == digest:
        return digest
    return None


@contextmanager
def _matching_verification_snapshot(run_id: str, state: dict):
    digest = _report_workspace_digest(state)
    if not digest:
        raise HTTPException(409, "Reverify the workspace before updating evidence for this saved report.")
    try:
        with capture_verification_snapshot(CodingWorkspace(run_id)) as snapshot:
            if snapshot.digest != digest or snapshot.security_findings:
                raise HTTPException(409, "The workspace changed. Reverify the edited workspace before updating evidence.")
            yield snapshot
    except (OSError, WorkspaceError, VerificationSnapshotError) as exc:
        raise HTTPException(409, "The verification workspace could not be captured safely.") from exc


def _verification_workspace_changed(run_id: str, state: dict) -> bool:
    workspace_path = Path(settings.coding_workspace_root).expanduser().resolve() / run_id
    if not workspace_path.is_dir():
        return False
    try:
        with capture_verification_snapshot(CodingWorkspace(run_id)) as snapshot:
            return snapshot.digest != _report_workspace_digest(state)
    except (OSError, WorkspaceError, VerificationSnapshotError):
        return False


def _execute_verification(run_id: str, *, retry: bool) -> None:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    if snapshot.values.get("coding_task_index", 0) < len(snapshot.values.get("coding_tasks", [])):
        raise HTTPException(status_code=409, detail="Finish coding all Jira tasks before running verification")
    if snapshot.values.get("current_stage") not in {"coding", "verification"}:
        raise HTTPException(status_code=409, detail="This run is not ready for verification")
    if "verify_generated_code" in snapshot.next:
        _invoke_verification(run_id, config, retry=retry)
        return
    if snapshot.next:
        raise HTTPException(409, "Complete the pending workflow action before starting verification.")

    verification = snapshot.values.get("verification_results")
    retry_counts = snapshot.values.get("retry_counts", {})
    after_setup = retry and _awaiting_setup_review(snapshot.values)
    first_wordpress_check = False
    changed = False
    if retry:
        if not verification:
            raise HTTPException(status_code=409, detail="Verification has not been run yet")
        wp = _wordpress_setup(run_id, snapshot.values)
        if wp and not wp["ready"]:
            raise HTTPException(409, "Install the WordPress verification tool shown on the run page first.")
        first_wordpress_check = bool(wp and wp["first_check"])
        retries = retry_counts.get("verification", 0)
        if verification.get("status") == "passed" or (retries >= 2 and not after_setup and not first_wordpress_check):
            changed = _verification_workspace_changed(run_id, snapshot.values)
        if verification.get("status") == "passed" and not changed:
            raise HTTPException(409, "Verification already passed for this workspace snapshot.")
        if after_setup and not (Path(snapshot.values["frontend_setup_path"]) / "node_modules").is_dir():
            raise HTTPException(409, "Run npm install --ignore-scripts for the generated frontend, then run verification.")
        if retries >= 2 and not after_setup and not first_wordpress_check and not changed:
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
    if changed:
        counts["verification"] = 0
    elif after_setup:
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
    _invoke_verification(run_id, config, retry=retry)


def _invoke_verification(run_id: str, config: dict, *, retry: bool) -> None:
    try:
        graph.invoke(None, config=config, durability="sync")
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
    if not report or not _report_workspace_digest(state) or state.get("current_stage") != "verification" or state.get("status") != "completed":
        return None
    rows = state.get("acceptance_criteria_results", [])
    linked = link_runtime_evidence(rows, state.get("test_results", {}).get("checks", []), report.get("local_preview"))
    sources = missing_source_rows(linked) if not report.get("source_evidence_reviewed_at") else []
    can_review = bool(sources and settings.openai_api_key)
    if rows == linked and not can_review:
        return None
    return {"source_criteria_count": len(sources) if can_review else 0}


@app.post("/api/runs/{run_id}/verification/evidence")
def update_acceptance_evidence(run_id: str) -> dict:
    config = _thread_config(run_id)
    try:
        with _delivery_lock(run_id), verification_activity.track(run_id):
            snapshot = graph.get_state(config)
            state = snapshot.values
            if not state:
                raise HTTPException(404, "Run not found")
            if state.get("current_stage") != "verification" or state.get("status") != "completed" or snapshot.next:
                raise HTTPException(409, "A completed verification report is required")
            with _matching_verification_snapshot(run_id, state) as captured:
                _update_snapshot_evidence(run_id, config, state, captured)
    except verification_activity.VerificationBusy as exc:
        raise HTTPException(409, "Verification is already running for this run") from exc
    return _run_response(run_id)


def _update_snapshot_evidence(run_id: str, config: dict, state: dict, captured: VerificationSnapshot) -> None:
    action = _evidence_action(state)
    if not action:
        return
    tests = state["test_results"]
    report = dict(state["verification_results"])
    rows = link_runtime_evidence(state["acceptance_criteria_results"], tests["checks"], report.get("local_preview"))
    now = datetime.now(UTC).isoformat()
    if action["source_criteria_count"]:
        verification_activity.report(run_id, "Reviewing missing source citations")
        review = AcceptanceReviewer().review_missing_sources(
            snapshot=captured, tasks=state.get("coding_tasks", []), rows=missing_source_rows(rows),
            checks=tests["checks"], design=state.get("design_spec"),
        )
        if review.get("status") == "reviewed":
            replacements = {assessment_key(row): {**row, "workspace_digest": captured.digest} for row in review["assessments"]}
            rows = [replacements.get(assessment_key(row), row) for row in rows]
            report["source_evidence_reviewed_at"] = now
            report.pop("source_evidence_note", None)
            if all(row["status"] != "unclear" for row in rows):
                report["criteria_review_status"] = "reviewed"
                report.pop("criteria_review_reason", None)
        else:
            report["source_evidence_note"] = review.get("reason") or "Source review was incomplete. The prior source assessments are available."
    report["status"] = verification_status(tests["status"], report.get("criteria_review_status"), rows, captured.digest)
    report["evidence_updated_at"] = now
    graph.update_state(config, {"verification_results": report, "acceptance_criteria_results": rows},
                       as_node="verify_generated_code")


@app.post("/api/runs/{run_id}/verification/local-preview")
def verify_local_preview(run_id: str) -> dict:
    config = _thread_config(run_id)
    try:
        with _delivery_lock(run_id), verification_activity.track(run_id):
            snapshot = graph.get_state(config)
            if not snapshot.values:
                raise HTTPException(404, "Run not found")
            setup = _wordpress_setup(run_id, snapshot.values)
            if not setup or not setup["local_preview_available"] or snapshot.next:
                raise HTTPException(409, "Verify the saved theme before checking its local preview.")
            state = snapshot.values
            with _matching_verification_snapshot(run_id, state) as captured:
                try:
                    proof = wordpress_preview.probe(run_id, setup["themes"], captured.digest)
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
                report = {**state["verification_results"], "local_preview": proof}
                tests = state.get("test_results", {})
                rows = link_runtime_evidence(state.get("acceptance_criteria_results", []), tests.get("checks", []), proof)
                updates: dict = {"verification_results": report}
                if rows != state.get("acceptance_criteria_results", []):
                    report["status"] = verification_status(tests.get("status", "blocked"), report.get("criteria_review_status"), rows, captured.digest)
                    updates["acceptance_criteria_results"] = rows
                graph.update_state(config, updates, as_node="verify_generated_code")
    except verification_activity.VerificationBusy as exc:
        raise HTTPException(409, "Verification is already running for this run") from exc
    return _run_response(run_id)


@app.post("/api/runs/{run_id}/verification/frontend-scaffold")
def create_frontend_scaffold(run_id: str) -> dict:
    """Create only the missing React/Vite shell in the saved workspace."""
    with _delivery_lock(run_id):
        return _create_frontend_scaffold(run_id)


def _create_frontend_scaffold(run_id: str) -> dict:
    config = _thread_config(run_id)
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    report = snapshot.values.get("verification_results", {})
    if snapshot.values.get("current_stage") != "verification" or not report or snapshot.next:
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
