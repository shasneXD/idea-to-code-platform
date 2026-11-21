from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from app.workflow.state import WorkflowState


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def initialize_run(state: WorkflowState) -> dict[str, Any]:
    """Deterministic Milestone 1 intake node; later nodes extend this graph incrementally."""
    now = state.get("created_at", _utc_now())
    return {
        "created_at": now,
        "current_stage": "requirements",
        "status": "waiting_for_user",
        "events": [
            {
                "timestamp": now,
                "stage": "intake",
                "message": "Idea received. Requirements workflow is ready for the next milestone.",
                "kind": "info",
            }
        ],
    }


def build_graph(checkpointer: Any | None = None):
    """Compile the initial graph. Production wiring supplies a PostgreSQL checkpointer."""
    graph = StateGraph(WorkflowState)
    graph.add_node("initialize_run", initialize_run)
    graph.add_edge(START, "initialize_run")
    graph.add_edge("initialize_run", END)
    return graph.compile(checkpointer=checkpointer if checkpointer is not None else MemorySaver())
