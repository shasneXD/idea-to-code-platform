from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy, interrupt

from app.services.requirements_generator import (
    RequirementsGenerator,
    get_requirements_generator,
)
from app.workflow.state import WorkflowState


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _event(stage: str, message: str, kind: str = "info") -> dict[str, str]:
    return {"timestamp": _utc_now(), "stage": stage, "message": message, "kind": kind}


def build_graph(
    checkpointer: Any | None = None,
    requirements_generator: RequirementsGenerator | None = None,
):
    """Build the resumable requirements workflow; later milestones extend this graph."""
    generator = requirements_generator or get_requirements_generator()
    graph = StateGraph(WorkflowState)

    def initialize_run(state: WorkflowState) -> dict[str, Any]:
        now = state.get("created_at", _utc_now())
        return {
            "created_at": now,
            "current_stage": "requirements",
            "status": "running",
            "clarification_round": 0,
            "requirements_revision_count": 0,
            "events": [
                _event("intake", "Idea received; extracting product requirements.")
            ],
        }

    def draft_requirements(state: WorkflowState) -> dict[str, Any]:
        draft = generator.generate(
            idea=state["idea"],
            constraints=state.get("constraints", []),
            answers=state.get("clarification_answers", {}),
            feedback=state.get("requirements_feedback", ""),
        )
        questions = [question.model_dump(mode="json") for question in draft.clarification_questions]
        event = _event(
            "requirements",
            "Prepared a structured requirements draft."
            if not questions
            else f"Need {len(questions)} clarification answer(s) before finalizing requirements.",
        )
        return {
            "requirements": draft.model_dump(mode="json", exclude={"clarification_questions"}),
            "clarification_questions": questions,
            "current_stage": "requirements",
            "status": "running",
            "events": [event],
        }

    def route_after_draft(state: WorkflowState) -> Literal["clarify_prepare", "approval_prepare"]:
        if state.get("clarification_questions") and state.get("clarification_round", 0) < 2:
            return "clarify_prepare"
        return "approval_prepare"

    def prepare_clarification(state: WorkflowState) -> dict[str, Any]:
        return {
            "current_stage": "clarification",
            "status": "waiting_for_user",
            "events": [
                _event("clarification", "Waiting for answers to targeted product questions.", "approval")
            ],
        }

    def collect_clarification(state: WorkflowState) -> dict[str, Any]:
        submission = interrupt(
            {
                "kind": "clarification",
                "questions": state.get("clarification_questions", []),
                "round": state.get("clarification_round", 0) + 1,
            }
        )
        answers = submission["answers"]
        return {
            "clarification_answers": {
                **state.get("clarification_answers", {}),
                **answers,
            },
            "clarification_questions": [],
            "clarification_round": state.get("clarification_round", 0) + 1,
            "current_stage": "requirements",
            "status": "running",
            "events": [_event("clarification", "Clarification answers received; refining requirements.")],
        }

    def prepare_approval(state: WorkflowState) -> dict[str, Any]:
        requirements_hash = hashlib.sha256(
            json.dumps(state.get("requirements", {}), sort_keys=True).encode("utf-8")
        ).hexdigest()
        return {
            "current_stage": "requirements",
            "status": "waiting_for_user",
            "approval_requests": [
                *state.get("approval_requests", []),
                {
                    "approval_type": "requirements",
                    "decision": "pending",
                    "requested_at": _utc_now(),
                    "artifact_hash": requirements_hash,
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
        approval_requests = list(state.get("approval_requests", []))
        if approval_requests:
            approval_requests[-1] = {
                **approval_requests[-1],
                "decision": decision["decision"],
                "decided_at": _utc_now(),
                "actor": decision.get("actor", "user"),
            }
        result: dict[str, Any] = {
            "approval_requests": approval_requests,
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
            result["events"] = [
                _event("requirements", f"Requirements {decision['decision']} by reviewer.", "approval")
            ]
        return result

    def route_after_approval(state: WorkflowState) -> Literal["complete", "revise", "reject"]:
        decision = state.get("approval_decision")
        if decision == "approved":
            return "complete"
        if decision == "changes_requested" and state.get("requirements_revision_count", 0) <= 2:
            return "revise"
        return "reject"

    def complete_requirements(state: WorkflowState) -> dict[str, Any]:
        return {
            "current_stage": "requirements",
            "status": "completed",
            "events": [_event("requirements", "Approved requirements saved; ready for design milestone.")],
        }

    def reject_or_escalate(state: WorkflowState) -> dict[str, Any]:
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

    graph.add_node("initialize_run", initialize_run)
    graph.add_node("draft_requirements", draft_requirements, retry_policy=RetryPolicy(max_attempts=2))
    graph.add_node("prepare_clarification", prepare_clarification)
    graph.add_node("collect_clarification", collect_clarification)
    graph.add_node("prepare_approval", prepare_approval)
    graph.add_node("approve_requirements", approve_requirements)
    graph.add_node("complete_requirements", complete_requirements)
    graph.add_node("reject_or_escalate", reject_or_escalate)

    graph.add_edge(START, "initialize_run")
    graph.add_edge("initialize_run", "draft_requirements")
    graph.add_conditional_edges(
        "draft_requirements",
        route_after_draft,
        {"clarify_prepare": "prepare_clarification", "approval_prepare": "prepare_approval"},
    )
    graph.add_edge("prepare_clarification", "collect_clarification")
    graph.add_edge("collect_clarification", "draft_requirements")
    graph.add_edge("prepare_approval", "approve_requirements")
    graph.add_conditional_edges(
        "approve_requirements",
        route_after_approval,
        {"complete": "complete_requirements", "revise": "draft_requirements", "reject": "reject_or_escalate"},
    )
    graph.add_edge("complete_requirements", END)
    graph.add_edge("reject_or_escalate", END)
    return graph.compile(checkpointer=checkpointer if checkpointer is not None else MemorySaver())

