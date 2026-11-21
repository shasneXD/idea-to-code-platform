from app.workflow.graph import build_graph
from app.workflow.state import WorkflowState


def test_state_supports_required_workflow_contract() -> None:
    state: WorkflowState = {
        "run_id": "run-test",
        "idea": "Create a flower shop website",
        "current_stage": "intake",
        "status": "queued",
        "constraints": [],
    }
    assert state["idea"]
    assert state["status"] == "queued"


def test_initial_graph_moves_run_to_requirements_stage() -> None:
    graph = build_graph()
    result = graph.invoke(
        {
            "run_id": "run-test",
            "idea": "Create a flower shop website",
            "current_stage": "intake",
            "status": "queued",
            "constraints": [],
            "events": [],
        },
        config={"configurable": {"thread_id": "run-test"}},
    )
    assert result["current_stage"] == "requirements"
    assert result["status"] == "waiting_for_user"
    assert result["events"][0]["stage"] == "intake"
