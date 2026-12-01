from __future__ import annotations

import hashlib
import json
from typing import Any, Literal, TypedDict
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.workflow.state import ApprovalRecord, WorkflowState

ApprovalType = Literal["requirements", "design", "jira_plan", "architecture"]
ApprovalKind = Literal["requirements_approval", "design_approval", "jira_plan_approval", "architecture_approval"]


class ApprovalIdentity(TypedDict):
    approval_id: str
    artifact_hash: str


APPROVAL_NODES: dict[ApprovalType, str] = {
    "requirements": "approve_requirements",
    "design": "approve_design",
    "jira_plan": "approve_jira_plan",
    "architecture": "approve_architecture",
}
APPROVAL_KINDS: dict[ApprovalType, ApprovalKind] = {
    "requirements": "requirements_approval",
    "design": "design_approval",
    "jira_plan": "jira_plan_approval",
    "architecture": "architecture_approval",
}
ARTIFACT_FIELDS: dict[ApprovalType, str] = {
    "requirements": "requirements",
    "design": "design_spec",
    "jira_plan": "jira_plan",
    "architecture": "architecture",
}
REVISION_FIELDS: dict[ApprovalType, str] = {
    "requirements": "requirements_revision_count",
    "design": "design_revision_count",
    "jira_plan": "jira_plan_revision_count",
    "architecture": "architecture_revision_count",
}


def artifact_hash(artifact: dict[str, Any]) -> str:
    payload = json.dumps(artifact, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def jira_site_digest(site: str | None) -> str:
    return hashlib.sha256((site or "").rstrip("/").encode()).hexdigest()


def latest_approval(state: WorkflowState, approval_type: ApprovalType) -> ApprovalRecord | None:
    return next(
        (entry for entry in reversed(state.get("approval_requests", [])) if entry.get("approval_type") == approval_type),
        None,
    )


def approval_artifact(state: WorkflowState, approval_type: ApprovalType) -> dict[str, Any]:
    return state.get(ARTIFACT_FIELDS[approval_type], {})


def new_approval(state: WorkflowState, approval_type: ApprovalType, requested_at: str) -> ApprovalRecord:
    return {
        "approval_type": approval_type,
        "decision": "pending",
        "approval_id": str(uuid4()),
        "requested_at": requested_at,
        "artifact_hash": artifact_hash(approval_artifact(state, approval_type)),
    }


def pending_approval(state: WorkflowState, approval_type: ApprovalType) -> ApprovalIdentity | None:
    latest = latest_approval(state, approval_type)
    if not latest or latest.get("decision") != "pending":
        return None
    digest = artifact_hash(approval_artifact(state, approval_type))
    if latest.get("artifact_hash", digest) != digest:
        return None
    if not latest.get("requested_at"):
        return None
    # Keep the original Jira derivation when reopening a pending pre-upgrade checkpoint.
    scope = "jira" if approval_type == "jira_plan" else approval_type
    approval_id = latest.get("approval_id") or str(uuid5(
        NAMESPACE_URL, f"{state['run_id']}/{scope}/{latest['requested_at']}/{digest}"
    ))
    return {"approval_id": approval_id, "artifact_hash": digest}
