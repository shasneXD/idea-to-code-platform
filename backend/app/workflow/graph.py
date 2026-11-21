from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy, interrupt

from app.services.design_generator import DesignGenerator, get_design_generator
from app.services.requirements_generator import (
    RequirementsGenerator,
    get_requirements_generator,
)
from app.workflow.state import WorkflowState


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _event(stage: str, message: str, kind: str = "info") -> dict[str, str]:
    return {"timestamp": _utc_now(), "stage": stage, "message": message, "kind": kind}


def _artifact_hash(artifact: dict[str, Any]) -> str:
    payload = json.dumps(artifact, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def build_graph(
    checkpointer: Any | None = None,
    requirements_generator: RequirementsGenerator | None = None,
    design_generator: DesignGenerator | None = None,
):
    """Build a resumable requirements-to-design graph with independent approval gates."""
    requirements_agent = requirements_generator or get_requirements_generator()
    design_agent = design_generator or get_design_generator()
    graph = StateGraph(WorkflowState)

    def initialize_run(state: WorkflowState) -> dict[str, Any]:
        now = state.get("created_at", _utc_now())
        return {
            "created_at": now,
            "current_stage": "requirements",
            "status": "running",
            "clarification_round": 0,
            "requirements_revision_count": 0,
            "design_revision_count": 0,
            "events": [_event("intake", "Idea received; extracting product requirements.")],
        }

    def draft_requirements(state: WorkflowState) -> dict[str, Any]:
        draft = requirements_agent.generate(
            idea=state["idea"],
            constraints=state.get("constraints", []),
            answers=state.get("clarification_answers", {}),
            feedback=state.get("requirements_feedback", ""),
        )
        questions = [question.model_dump(mode="json") for question in draft.clarification_questions]
        return {
            "requirements": draft.model_dump(mode="json", exclude={"clarification_questions"}),
            "clarification_questions": questions,
            "current_stage": "requirements",
            "status": "running",
            "events": [
                _event(
                    "requirements",
                    "Prepared a structured requirements draft."
                    if not questions
                    else f"Need {len(questions)} clarification answer(s) before finalizing requirements.",
                )
            ],
        }

    def route_after_draft(state: WorkflowState) -> Literal["clarify_prepare", "approval_prepare"]:
        if state.get("clarification_questions") and state.get("clarification_round", 0) < 2:
            return "clarify_prepare"
        return "approval_prepare"

    def prepare_clarification(state: WorkflowState) -> dict[str, Any]:
        return {
            "current_stage": "clarification",
            "status": "waiting_for_user",
            "events": [_event("clarification", "Waiting for answers to targeted product questions.", "approval")],
        }

    def collect_clarification(state: WorkflowState) -> dict[str, Any]:
        submission = interrupt(
            {
                "kind": "clarification",
                "questions": state.get("clarification_questions", []),
                "round": state.get("clarification_round", 0) + 1,
            }
        )
        return {
            "clarification_answers": {**state.get("clarification_answers", {}), **submission["answers"]},
            "clarification_questions": [],
            "clarification_round": state.get("clarification_round", 0) + 1,
            "current_stage": "requirements",
            "status": "running",
            "events": [_event("clarification", "Clarification answers received; refining requirements.")],
        }

    def prepare_requirements_approval(state: WorkflowState) -> dict[str, Any]:
        return {
            "current_stage": "requirements",
            "status": "waiting_for_user",
            "approval_requests": [
                *state.get("approval_requests", []),
                {
                    "approval_type": "requirements",
                    "decision": "pending",
                    "requested_at": _utc_now(),
                    "artifact_hash": _artifact_hash(state.get("requirements", {})),
                },
            ],
            "events": [_event("requirements", "Requirements are ready for human review.", "approval")],
        }

    def approve_requirements(state: WorkflowState) -> dict[str, Any]:
        decision = interrupt(
            {
                "kind": "requirements_approval",
                "requirements": state.get("requirements", {}),
                "choices": ["approved", "changes_requested", "rejected"],
            }
        )
        approvals = list(state.get("approval_requests", []))
        if approvals:
            approvals[-1] = {
                **approvals[-1],
                "decision": decision["decision"],
                "decided_at": _utc_now(),
                "actor": decision.get("actor", "user"),
            }
        result: dict[str, Any] = {
            "approval_requests": approvals,
            "approval_decision": decision["decision"],
            "requirements_approved": decision["decision"] == "approved",
            "requirements_feedback": decision.get("feedback", ""),
            "status": "running",
        }
        if decision["decision"] == "changes_requested":
            result["requirements_revision_count"] = state.get("requirements_revision_count", 0) + 1
            result["clarification_answers"] = {
                **state.get("clarification_answers", {}),
                "reviewer_feedback": decision.get("feedback", ""),
            }
            result["events"] = [_event("requirements", "Reviewer requested a bounded requirements revision.", "warning")]
        else:
            result["events"] = [_event("requirements", f"Requirements {decision['decision']} by reviewer.", "approval")]
        return result

    def route_after_requirements_approval(
        state: WorkflowState,
    ) -> Literal["design", "revise", "reject"]:
        decision = state.get("approval_decision")
        if decision == "approved":
            return "design"
        if decision == "changes_requested" and state.get("requirements_revision_count", 0) <= 2:
            return "revise"
        return "reject"

    def requirements_rejected(state: WorkflowState) -> dict[str, Any]:
        decision = state.get("approval_decision", "rejected")
        if decision == "changes_requested":
            return {
                "status": "failed",
                "errors": [
                    *state.get("errors", []),
                    {
                        "code": "REQUIREMENTS_REVISION_LIMIT",
                        "message": "Requirements need further human revision after two automated passes.",
                        "retryable": False,
                        "stage": "requirements",
                    },
                ],
                "events": [_event("requirements", "Revision limit reached; human follow-up is required.", "error")],
            }
        return {
            "status": "rejected",
            "events": [_event("requirements", "Requirements were rejected by reviewer.", "warning")],
        }

    def mark_requirements_approved(state: WorkflowState) -> dict[str, Any]:
        return {
            "current_stage": "design",
            "status": "running",
            "events": [_event("requirements", "Requirements approved; preparing the design specification.")],
        }

    def draft_design(state: WorkflowState) -> dict[str, Any]:
        design = design_agent.generate(
            idea=state["idea"],
            requirements=state.get("requirements", {}),
            feedback=state.get("design_feedback", ""),
        )
        return {
            "design_spec": design.model_dump(mode="json"),
            "current_stage": "design",
            "status": "running",
            "events": [_event("design", "Prepared a structured design specification.")],
        }

    def prepare_design_approval(state: WorkflowState) -> dict[str, Any]:
        return {
            "current_stage": "design",
            "status": "waiting_for_user",
            "approval_requests": [
                *state.get("approval_requests", []),
                {
                    "approval_type": "design",
                    "decision": "pending",
                    "requested_at": _utc_now(),
                    "artifact_hash": _artifact_hash(state.get("design_spec", {})),
                },
            ],
            "events": [_event("design", "Design specification is ready for human review.", "approval")],
        }

    def approve_design(state: WorkflowState) -> dict[str, Any]:
        decision = interrupt(
            {
                "kind": "design_approval",
                "design_spec": state.get("design_spec", {}),
                "choices": ["approved", "changes_requested", "rejected"],
            }
        )
        approvals = list(state.get("approval_requests", []))
        if approvals:
            approvals[-1] = {
                **approvals[-1],
                "decision": decision["decision"],
                "decided_at": _utc_now(),
                "actor": decision.get("actor", "user"),
            }
        result: dict[str, Any] = {
            "approval_requests": approvals,
            "design_approval_decision": decision["decision"],
            "design_approved": decision["decision"] == "approved",
            "design_feedback": decision.get("feedback", ""),
            "status": "running",
        }
        if decision["decision"] == "changes_requested":
            result["design_revision_count"] = state.get("design_revision_count", 0) + 1
            result["events"] = [_event("design", "Reviewer requested a bounded design revision.", "warning")]
        else:
            result["events"] = [_event("design", f"Design {decision['decision']} by reviewer.", "approval")]
        return result

    def route_after_design_approval(
        state: WorkflowState,
    ) -> Literal["complete", "revise", "reject"]:
        decision = state.get("design_approval_decision")
        if decision == "approved":
            return "complete"
        if decision == "changes_requested" and state.get("design_revision_count", 0) <= 2:
            return "revise"
        return "reject"

    def complete_design(state: WorkflowState) -> dict[str, Any]:
        return {
            "current_stage": "design",
            "status": "completed",
            "events": [_event("design", "Approved design saved; ready for Jira planning milestone.")],
        }

    def design_rejected(state: WorkflowState) -> dict[str, Any]:
        decision = state.get("design_approval_decision", "rejected")
        if decision == "changes_requested":
            return {
                "status": "failed",
                "errors": [
                    *state.get("errors", []),
                    {
                        "code": "DESIGN_REVISION_LIMIT",
                        "message": "Design needs further human revision after two automated passes.",
                        "retryable": False,
                        "stage": "design",
                    },
                ],
                "events": [_event("design", "Revision limit reached; human follow-up is required.", "error")],
            }
        return {
            "status": "rejected",
            "events": [_event("design", "Design was rejected by reviewer.", "warning")],
        }

    graph.add_node("initialize_run", initialize_run)
    graph.add_node("draft_requirements", draft_requirements, retry_policy=RetryPolicy(max_attempts=2))
    graph.add_node("prepare_clarification", prepare_clarification)
    graph.add_node("collect_clarification", collect_clarification)
    graph.add_node("prepare_requirements_approval", prepare_requirements_approval)
    graph.add_node("approve_requirements", approve_requirements)
    graph.add_node("requirements_rejected", requirements_rejected)
    graph.add_node("mark_requirements_approved", mark_requirements_approved)
    graph.add_node("draft_design", draft_design, retry_policy=RetryPolicy(max_attempts=2))
    graph.add_node("prepare_design_approval", prepare_design_approval)
    graph.add_node("approve_design", approve_design)
    graph.add_node("complete_design", complete_design)
    graph.add_node("design_rejected", design_rejected)

    graph.add_edge(START, "initialize_run")
    graph.add_edge("initialize_run", "draft_requirements")
    graph.add_conditional_edges(
        "draft_requirements",
        route_after_draft,
        {"clarify_prepare": "prepare_clarification", "approval_prepare": "prepare_requirements_approval"},
    )
    graph.add_edge("prepare_clarification", "collect_clarification")
    graph.add_edge("collect_clarification", "draft_requirements")
    graph.add_edge("prepare_requirements_approval", "approve_requirements")
    graph.add_conditional_edges(
        "approve_requirements",
        route_after_requirements_approval,
        {"design": "mark_requirements_approved", "revise": "draft_requirements", "reject": "requirements_rejected"},
    )
    graph.add_edge("mark_requirements_approved", "draft_design")
    graph.add_edge("draft_design", "prepare_design_approval")
    graph.add_edge("prepare_design_approval", "approve_design")
    graph.add_conditional_edges(
        "approve_design",
        route_after_design_approval,
        {"complete": "complete_design", "revise": "draft_design", "reject": "design_rejected"},
    )
    graph.add_edge("complete_design", END)
    graph.add_edge("requirements_rejected", END)
    graph.add_edge("design_rejected", END)
    return graph.compile(checkpointer=checkpointer if checkpointer is not None else MemorySaver())

