from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from langgraph.types import Command
from pydantic import BaseModel, Field

from app.config import settings
from app.workflow.graph import build_graph
from app.workflow.state import WorkflowState

app = FastAPI(title="Idea-to-Code API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.web_origin],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Idempotency-Key"],
)

graph = build_graph()
dev_runs: dict[str, WorkflowState] = {}


class CreateRunRequest(BaseModel):
    idea: str = Field(min_length=8, max_length=4000)
    constraints: list[str] = Field(default_factory=list, max_length=30)


class ClarificationAnswersRequest(BaseModel):
    answers: dict[str, str] = Field(min_length=1, max_length=8)


class RequirementsApprovalRequest(BaseModel):
    decision: str = Field(pattern="^(approved|changes_requested|rejected)$")
    feedback: str = Field(default="", max_length=2000)


def _thread_config(run_id: str) -> dict[str, dict[str, str]]:
    return {"configurable": {"thread_id": run_id}}


def _run_response(run_id: str) -> dict:
    snapshot = graph.get_state(_thread_config(run_id))
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="Run not found")
    pending_action = None
    if "collect_clarification" in snapshot.next:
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
    return {
        **snapshot.values,
        "next_nodes": list(snapshot.next),
        "pending_action": pending_action,
        "integrations": {"jira_configured": settings.jira_configured, "jira_project_key": settings.jira_project_key},
    }


def _record_workflow_failure(run_id: str, code: str, message: str) -> None:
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
    except Exception:  # noqa: BLE001 - convert provider/workflow failures into checkpointed run state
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
    except Exception:  # noqa: BLE001 - persist approval workflow failures for diagnosis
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
