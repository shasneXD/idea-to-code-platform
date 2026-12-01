from __future__ import annotations

from operator import add
from typing import Annotated, Any, Literal, NotRequired, TypedDict

Stage = Literal[
    "intake",
    "clarification",
    "requirements",
    "design",
    "planning",
    "architecture",
    "coding",
    "verification",
    "github",
    "deployment",
    "complete",
]
RunStatus = Literal[
    "queued", "running", "waiting_for_user", "failed", "rejected", "completed"
]


class WorkflowEvent(TypedDict):
    timestamp: str
    stage: Stage
    message: str
    kind: Literal["info", "approval", "warning", "error"]


class ErrorRecord(TypedDict):
    code: str
    message: str
    retryable: bool
    stage: Stage
    detail: NotRequired[str]


class ApprovalRecord(TypedDict):
    approval_type: str
    decision: Literal["pending", "approved", "changes_requested", "rejected"]
    requested_at: str
    decided_at: NotRequired[str]
    actor: NotRequired[str]
    artifact_hash: NotRequired[str]
    approval_id: NotRequired[str]


class WorkflowState(TypedDict, total=False):
    """Checkpointed graph state. Large payloads live in storage; state holds references."""

    run_id: str
    run_owner: str
    idempotency_key: str
    idea: str
    constraints: list[str]
    created_at: str
    current_stage: Stage
    status: RunStatus
    clarification_questions: list[dict[str, Any]]
    clarification_round: int
    clarification_answers: dict[str, str]
    requirements: dict[str, Any]
    requirements_approved: bool
    requirements_feedback: str
    requirements_revision_count: int
    approval_decision: Literal["approved", "changes_requested", "rejected"]
    design_spec: dict[str, Any]
    design_approved: bool
    design_feedback: str
    design_revision_count: int
    design_approval_decision: Literal["approved", "changes_requested", "rejected"]
    jira_plan: dict[str, Any]
    jira_plan_approved: bool
    jira_plan_feedback: str
    jira_plan_revision_count: int
    jira_plan_decision: Literal["approved", "changes_requested", "rejected"]
    jira_issue_map: dict[str, Any]
    jira_partial_issue_map: dict[str, Any]
    architecture: dict[str, Any]
    architecture_approved: bool
    architecture_feedback: str
    architecture_revision_count: int
    jira_project_key: str
    jira_site_digest: str
    jira_epic: dict[str, Any]
    stories: list[dict[str, Any]]
    engineering_tasks: list[dict[str, Any]]
    implementation_plan: list[dict[str, Any]]
    coding_tasks: list[dict[str, Any]]
    coding_task_index: int
    coding_workspace_path: str
    coding_results: list[dict[str, Any]]
    workspace: dict[str, Any]
    generated_files: list[dict[str, Any]]
    repository: dict[str, Any]
    branch: str
    commits: list[dict[str, Any]]
    pull_request: dict[str, Any]
    test_results: dict[str, Any]
    lint_results: dict[str, Any]
    typecheck_results: dict[str, Any]
    build_result: dict[str, Any]
    acceptance_criteria_results: list[dict[str, Any]]
    verification_results: dict[str, Any]
    frontend_setup_path: str
    deployment_approval: bool
    deployment: dict[str, Any]
    health_check: dict[str, Any]
    approval_requests: list[ApprovalRecord]
    events: Annotated[list[WorkflowEvent], add]
    errors: list[ErrorRecord]
    retry_counts: dict[str, int]
