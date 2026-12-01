from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from app.workflow.state import ApprovalRecord, WorkflowState


def artifact_hash(artifact: dict[str, Any]) -> str:
    payload = json.dumps(artifact, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def jira_site_digest(site: str | None) -> str:
    return hashlib.sha256((site or "").rstrip("/").encode()).hexdigest()


def latest_jira_approval(state: WorkflowState) -> ApprovalRecord | None:
    return next(
        (entry for entry in reversed(state.get("approval_requests", [])) if entry.get("approval_type") == "jira_plan"),
        None,
    )


def pending_jira_approval(state: WorkflowState) -> dict[str, str] | None:
    latest = latest_jira_approval(state)
    if not latest or latest["decision"] != "pending":
        return None
    digest = artifact_hash(state.get("jira_plan", {}))
    if latest.get("artifact_hash", digest) != digest:
        return None
    # A pre-upgrade checkpoint has a digest and timestamp but no approval ID.
    approval_id = latest.get("approval_id") or str(uuid5(
        NAMESPACE_URL, f"{state['run_id']}/jira/{latest['requested_at']}/{digest}"
    ))
    return {"approval_id": approval_id, "artifact_hash": digest}
