import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from app.services.jira_plan_generator import LocalJiraPlanGenerator
from app.services.requirements_generator import LocalRequirementsGenerator
from app.workflow.graph import build_graph
from app.workflow.jira_coverage import JiraCoverageError
from app.workflow.jira_plan import JiraPlan
from app.workflow.state import WorkflowState


def _initial_state(run_id: str = "run-test") -> WorkflowState:
    return {
        "run_id": run_id,
        "idempotency_key": run_id,
        "idea": "Create a website for a flower shop",
        "current_stage": "intake",
        "status": "queued",
        "constraints": [],
        "clarification_answers": {},
        "events": [],
        "errors": [],
        "retry_counts": {},
    }


def _decision(snapshot, decision, **details) -> Command:
    review = snapshot.interrupts[0].value
    return Command(resume={
        "decision": decision, "approval_id": review["approval_id"], "artifact_hash": review["artifact_hash"],
        **details,
    })


class FakeJiraClient:
    def create_plan(self, *, run_id: str, plan: JiraPlan) -> dict:
        return {
            "project_key": "TEST",
            "jira_base_url": "https://example.atlassian.net",
            "epic": {"key": "TEST-1", "summary": plan.epic_summary},
            "stories": [],
            "issue_count": 1,
        }


def test_local_requirements_ask_targeted_questions_without_inventing_details() -> None:
    draft = LocalRequirementsGenerator().generate(
        idea="Create a website for a flower shop",
        constraints=[],
        answers={},
    )
    assert draft.clarification_questions
    assert draft.functional_requirements == []
    assert draft.missing_information
    assert "pay on the website" in draft.clarification_questions[1].question


def test_graph_pauses_for_clarification_then_pauses_for_approval() -> None:
    graph = build_graph(
        requirements_generator=LocalRequirementsGenerator(),
        jira_client_factory=FakeJiraClient,
    )
    config = {"configurable": {"thread_id": "run-resume"}}
    graph.invoke(_initial_state("run-resume"), config=config)
    waiting = graph.get_state(config)
    assert waiting.values["current_stage"] == "clarification"
    assert waiting.values["status"] == "waiting_for_user"
    assert "collect_clarification" in waiting.next

    answers = {
        "audience_and_area": "Local shoppers",
        "purchase_flow": "Browse and order by phone",
        "fulfillment_and_brand": "Pickup only, name is Petal House",
    }
    graph.invoke(Command(resume={"answers": answers}), config=config)
    approval = graph.get_state(config)
    assert approval.values["status"] == "waiting_for_user"
    assert "approve_requirements" in approval.next
    assert approval.values["requirements"]["users"] == ["Local shoppers"]

    graph.invoke(_decision(approval, "approved", actor="test-user"), config=config)
    design_review = graph.get_state(config)
    assert design_review.values["requirements_approved"] is True
    assert design_review.values["status"] == "waiting_for_user"
    assert "approve_design" in design_review.next
    assert design_review.values["design_spec"]["pages"]

    graph.invoke(_decision(design_review, "approved", actor="test-user"), config=config)
    jira_review = graph.get_state(config)
    assert jira_review.values["design_approved"] is True
    assert jira_review.values["status"] == "waiting_for_user"
    assert "approve_jira_plan" in jira_review.next
    assert jira_review.values["jira_plan"]["stories"]

    graph.invoke(_decision(jira_review, "approved", actor="test-user"), config=config)
    architecture_review = graph.get_state(config)
    assert architecture_review.values["status"] == "waiting_for_user"
    assert architecture_review.values["current_stage"] == "architecture"
    assert "approve_architecture" in architecture_review.next
    assert architecture_review.values["jira_issue_map"]["epic"]["key"] == "TEST-1"
    jira_approval = next(
        item for item in architecture_review.values["approval_requests"]
        if item["approval_type"] == "jira_plan" and item["decision"] == "approved"
    )
    assert jira_approval["actor"] == "test-user"


def test_uncovered_jira_draft_never_reaches_the_approval_step() -> None:
    class IncompletePlanner(LocalJiraPlanGenerator):
        def generate(self, **kwargs) -> JiraPlan:
            requirements = dict(kwargs["requirements"])
            requirements["non_functional_requirements"] = []
            return super().generate(**{**kwargs, "requirements": requirements})

    def unexpected_jira_client():
        raise AssertionError("An incomplete draft must never reach Jira.")

    graph = build_graph(jira_plan_generator=IncompletePlanner(), jira_client_factory=unexpected_jira_client)
    config = {"configurable": {"thread_id": "jira-uncovered"}}
    graph.update_state(config, {
        **_initial_state("jira-uncovered"),
        "requirements": {
            "functional_requirements": ["[Frontend] Show opening hours on the flower shop homepage."],
            "non_functional_requirements": ["[Deployment] Deploy the approved site to staging."],
        },
        "design_spec": {"pages": [{"title": "Home"}]},
        "requirements_approved": True,
        "design_approved": True,
        "design_approval_decision": "approved",
    }, as_node="approve_design")

    with pytest.raises(JiraCoverageError, match="Uncovered requirement IDs: NFR-01"):
        graph.invoke(None, config=config)

    state = graph.get_state(config)
    assert state.next == ("draft_jira_plan",)
    assert "jira_plan" not in state.values


def test_state_supports_product_and_human_approval_contract() -> None:
    state = _initial_state()
    state["requirements"] = {"problem": "Build a requested product"}
    state["requirements_approved"] = False
    state["clarification_answers"] = {"scope": "To be decided"}
    assert state["requirements"]["problem"]
    assert state["requirements_approved"] is False


def test_human_requested_revisions_stop_after_two_passes() -> None:
    graph = build_graph(requirements_generator=LocalRequirementsGenerator())
    config = {"configurable": {"thread_id": "run-revision-limit"}}
    graph.invoke(_initial_state("run-revision-limit"), config=config)
    graph.invoke(
        Command(
            resume={
                "answers": {
                    "audience_and_area": "Local shoppers",
                    "purchase_flow": "Browse bouquets",
                    "fulfillment_and_brand": "Pickup only",
                }
            }
        ),
        config=config,
    )

    for pass_number in range(3):
        graph.invoke(
            _decision(graph.get_state(config), "changes_requested", feedback=f"Change {pass_number}"),
            config=config,
        )

    result = graph.get_state(config)
    assert result.values["status"] == "failed"
    assert result.values["errors"][-1]["code"] == "REQUIREMENTS_REVISION_LIMIT"


def test_sqlite_checkpoint_resumes_interrupted_run_after_reopen(tmp_path) -> None:
    checkpoint_path = tmp_path / "workflow.sqlite"
    config = {"configurable": {"thread_id": "run-durable"}}
    with SqliteSaver.from_conn_string(str(checkpoint_path)) as saver:
        saver.setup()
        graph = build_graph(checkpointer=saver, requirements_generator=LocalRequirementsGenerator())
        graph.invoke(_initial_state("run-durable"), config=config)
        assert "collect_clarification" in graph.get_state(config).next

    with SqliteSaver.from_conn_string(str(checkpoint_path)) as reopened_saver:
        reopened_saver.setup()
        graph = build_graph(checkpointer=reopened_saver, requirements_generator=LocalRequirementsGenerator())
        saved = graph.get_state(config)
        assert saved.values["idea"] == "Create a website for a flower shop"
        assert "collect_clarification" in saved.next
        graph.invoke(
            Command(
                resume={
                    "answers": {
                        "audience_and_area": "Local customers",
                        "purchase_flow": "Browse and request by phone",
                        "fulfillment_and_brand": "Pickup",
                    }
                }
            ),
            config=config,
        )
        assert "approve_requirements" in graph.get_state(config).next
