from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy, interrupt

from app.config import settings
from app.services import verification_activity
from app.services.acceptance_evidence import link_runtime_evidence, verification_status
from app.services.architecture_generator import ArchitectureGenerator, get_architecture_generator
from app.services.code_retrieval import CodeRetriever
from app.services.coding_agent import CodingAgent, get_coding_agent
from app.services.coding_workspace import CodingWorkspace
from app.services.design_generator import DesignGenerator, get_design_generator
from app.services.jira_client import JiraRestClient
from app.services.jira_plan_generator import (
    JiraPlanGenerator,
    LocalJiraPlanGenerator,
    get_jira_plan_generator,
    revise_local_plan,
)
from app.services.requirements_generator import (
    RequirementsGenerator,
    get_requirements_generator,
)
from app.services.verification import AcceptanceReviewer, VerificationRunner
from app.workflow.approval import artifact_hash as _artifact_hash
from app.workflow.approval import jira_site_digest, latest_jira_approval, pending_jira_approval
from app.workflow.jira_plan import JiraPlan
from app.workflow.state import WorkflowState


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _event(stage: str, message: str, kind: str = "info") -> dict[str, str]:
    return {"timestamp": _utc_now(), "stage": stage, "message": message, "kind": kind}


def build_graph(
    checkpointer: Any | None = None,
    requirements_generator: RequirementsGenerator | None = None,
    design_generator: DesignGenerator | None = None,
    jira_plan_generator: JiraPlanGenerator | None = None,
    jira_client_factory: Any | None = None,
    architecture_generator: ArchitectureGenerator | None = None,
    coding_agent: CodingAgent | None = None,
    coding_workspace_factory: Any | None = None,
    code_retriever: CodeRetriever | None = None,
    verification_runner: VerificationRunner | None = None,
    acceptance_reviewer: AcceptanceReviewer | None = None,
    *,
    coding_context_repair: bool = True,
):
    """Build a resumable requirements-to-task-code workflow."""
    requirements_agent = requirements_generator or get_requirements_generator()
    design_agent = design_generator or get_design_generator()
    jira_planner = jira_plan_generator or get_jira_plan_generator()
    jira_client_builder = jira_client_factory or JiraRestClient
    architect = architecture_generator or get_architecture_generator()
    code_agent = coding_agent or get_coding_agent()
    workspace_builder = coding_workspace_factory or CodingWorkspace
    retriever = code_retriever or CodeRetriever()
    verifier = verification_runner or VerificationRunner()
    acceptance_review = acceptance_reviewer or AcceptanceReviewer()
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
            "errors": [
                error for error in state.get("errors", [])
                if not (error.get("stage") == "design" and error["code"] in {
                    "DESIGN_GENERATION_FAILED", "REQUIREMENTS_APPROVAL_FAILED", "DESIGN_APPROVAL_FAILED",
                })
            ],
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
    ) -> Literal["planning", "revise", "reject"]:
        decision = state.get("design_approval_decision")
        if decision == "approved":
            return "planning"
        if decision == "changes_requested" and state.get("design_revision_count", 0) <= 2:
            return "revise"
        return "reject"

    def draft_jira_plan(state: WorkflowState) -> dict[str, Any]:
        feedback = state.get("jira_plan_feedback", "")
        if isinstance(jira_planner, LocalJiraPlanGenerator) and feedback and state.get("jira_plan"):
            plan = revise_local_plan(JiraPlan.model_validate(state["jira_plan"]), feedback)
        else:
            plan = jira_planner.generate(
                idea=state["idea"],
                requirements=state.get("requirements", {}),
                design=state.get("design_spec", {}),
                feedback=feedback,
            )
        plan_data = plan.model_dump(mode="json")
        for story_index, story in enumerate(plan_data["stories"], 1):
            for task_index, task in enumerate(story["tasks"], 1):
                for criterion_index, evidence in enumerate(task["acceptance_evidence"], 1):
                    evidence["criterion_id"] = f"S{story_index}-T{task_index}-C{criterion_index}"
        return {
            "jira_plan": plan_data,
            "jira_project_key": settings.jira_project_key or "",
            "jira_site_digest": jira_site_digest(settings.jira_base_url),
            "current_stage": "planning",
            "status": "running",
            "events": [_event("planning", "Prepared a draft Jira epic, stories, and engineering tasks.")],
        }

    def prepare_jira_approval(state: WorkflowState) -> dict[str, Any]:
        return {
            "current_stage": "planning",
            "status": "waiting_for_user",
            "approval_requests": [
                *state.get("approval_requests", []),
                {
                    "approval_type": "jira_plan",
                    "decision": "pending",
                    "approval_id": str(uuid4()),
                    "requested_at": _utc_now(),
                    "artifact_hash": _artifact_hash(state.get("jira_plan", {})),
                },
            ],
            "events": [_event("planning", "Jira plan is ready for review before creating issues.", "approval")],
        }

    def approve_jira_plan(state: WorkflowState) -> dict[str, Any]:
        pending = pending_jira_approval(state)
        if pending is None:
            raise ValueError("The current Jira plan has no matching approval.")
        decision = interrupt(
            {
                "kind": "jira_plan_approval",
                "jira_plan": state.get("jira_plan", {}),
                "choices": ["approved", "changes_requested", "rejected"],
                **pending,
            }
        )
        if any(decision.get(key) != value for key, value in pending.items()):
            raise ValueError("The Jira plan changed before the decision was saved.")
        if decision.get("decision") not in {"approved", "changes_requested", "rejected"}:
            raise ValueError("Invalid Jira plan decision.")
        request = latest_jira_approval(state)
        assert request is not None
        result: dict[str, Any] = {
            "approval_requests": [*state.get("approval_requests", []), {
                **request,
                **pending,
                "decision": decision["decision"],
                "decided_at": _utc_now(),
                "actor": decision.get("actor", "user"),
            }],
            "jira_plan_feedback": decision.get("feedback", ""),
            "status": "running",
        }
        if decision["decision"] == "changes_requested":
            result["jira_plan_revision_count"] = state.get("jira_plan_revision_count", 0) + 1
            result["events"] = [_event("planning", "Reviewer requested a bounded Jira plan revision.", "warning")]
        else:
            result["events"] = [_event("planning", f"Jira plan {decision['decision']} by reviewer.", "approval")]
        return result

    def route_after_jira_approval(state: WorkflowState) -> Literal["create", "revise", "reject"]:
        approval = latest_jira_approval(state)
        decision = approval["decision"] if approval else state.get("jira_plan_decision")
        if decision == "approved":
            return "create"
        if decision == "changes_requested" and state.get("jira_plan_revision_count", 0) <= 2:
            return "revise"
        return "reject"

    def create_jira_issues(state: WorkflowState) -> dict[str, Any]:
        client = jira_client_builder()
        plan = JiraPlan.model_validate(state["jira_plan"])
        approval = latest_jira_approval(state)
        if isinstance(client, JiraRestClient) and approval and approval["decision"] == "approved" and not approval.get("approval_id"):
            created = client.create_plan(run_id=state["run_id"], plan=plan, legacy_reconcile_only=True)
        else:
            created = client.create_plan(run_id=state["run_id"], plan=plan)
        return {
            "jira_issue_map": created,
            "jira_partial_issue_map": {},
            "current_stage": "planning",
            "status": "running",
            "events": [
                _event("planning", f"Created Jira epic, {len(created['stories'])} stories, and linked tasks.")
            ],
        }

    def draft_architecture(state: WorkflowState) -> dict[str, Any]:
        architecture = architect.generate(
            idea=state["idea"],
            requirements=state.get("requirements", {}),
            design=state.get("design_spec", {}),
            jira_plan=state.get("jira_plan", {}),
            jira_issue_map=state.get("jira_issue_map", {}),
            feedback=state.get("architecture_feedback", ""),
        )
        expected_task_keys = [
            issue.get("key", f"TASK-{story_index + 1}-{task_index + 1}")
            for story_index, story in enumerate(state.get("jira_plan", {}).get("stories", []))
            for task_index, _task in enumerate(story.get("tasks", []))
            for issue in [
                (
                    state.get("jira_issue_map", {}).get("stories", [])[story_index].get("tasks", [])[task_index]
                    if story_index < len(state.get("jira_issue_map", {}).get("stories", []))
                    and task_index < len(state.get("jira_issue_map", {}).get("stories", [])[story_index].get("tasks", []))
                    else {}
                )
            ]
        ]
        planned_task_keys = [item.jira_task_key for item in architecture.implementation_plan]
        if planned_task_keys != expected_task_keys:
            raise ValueError("Architecture implementation plan must include each Jira task exactly once and in order.")
        return {
            "architecture": architecture.model_dump(mode="json"),
            "implementation_plan": [item.model_dump(mode="json") for item in architecture.implementation_plan],
            "current_stage": "architecture",
            "status": "running",
            "events": [_event("architecture", "Prepared the technical architecture and task-by-task implementation order.")],
        }

    def prepare_architecture_approval(state: WorkflowState) -> dict[str, Any]:
        return {
            "current_stage": "architecture",
            "status": "waiting_for_user",
            "approval_requests": [
                *state.get("approval_requests", []),
                {
                    "approval_type": "architecture",
                    "decision": "pending",
                    "requested_at": _utc_now(),
                    "artifact_hash": _artifact_hash(state.get("architecture", {})),
                },
            ],
            "events": [_event("architecture", "Technical architecture is ready for approval before code generation.", "approval")],
        }

    def approve_architecture(state: WorkflowState) -> dict[str, Any]:
        decision = interrupt(
            {
                "kind": "architecture_approval",
                "architecture": state.get("architecture", {}),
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
            "architecture_approved": decision["decision"] == "approved",
            "architecture_feedback": decision.get("feedback", ""),
            "status": "running",
        }
        if decision["decision"] == "changes_requested":
            result["architecture_revision_count"] = state.get("architecture_revision_count", 0) + 1
        result["events"] = [_event("architecture", f"Architecture {decision['decision']} by reviewer.", "approval")]
        return result

    def route_after_architecture_approval(state: WorkflowState) -> Literal["coding", "revise", "reject"]:
        if state.get("architecture_approved"):
            return "coding"
        if state.get("architecture_revision_count", 0) <= 2 and state.get("architecture_feedback"):
            return "revise"
        return "reject"

    def prepare_coding(state: WorkflowState) -> dict[str, Any]:
        plan = JiraPlan.model_validate(state["jira_plan"])
        issue_stories = state.get("jira_issue_map", {}).get("stories", [])
        tasks: list[dict[str, Any]] = []
        for story_index, story in enumerate(plan.stories):
            issue_story = issue_stories[story_index] if story_index < len(issue_stories) else {}
            issue_tasks = issue_story.get("tasks", [])
            for task_index, task in enumerate(story.tasks):
                task_issue = issue_tasks[task_index] if task_index < len(issue_tasks) else {}
                tasks.append(
                    {
                        "jira_task_key": task_issue.get("key", f"TASK-{story_index + 1}-{task_index + 1}"),
                        "story_summary": story.summary,
                        "summary": task.summary,
                        "description": task.description,
                        "acceptance_criteria": task.acceptance_criteria,
                        "planned_criteria": [
                            {
                                "criterion": task.acceptance_criteria[criterion_index],
                                **requirement.model_dump(mode="json"),
                                "criterion_id": requirement.criterion_id or f"S{story_index + 1}-T{task_index + 1}-C{criterion_index + 1}",
                            }
                            for criterion_index, requirement in enumerate(task.acceptance_evidence)
                        ],
                        "status": "queued",
                    }
                )
        if not tasks:
            raise ValueError("The approved Jira plan contains no engineering tasks.")
        if len(tasks) > 30:
            raise ValueError("The approved plan contains more than 30 coding tasks; split the work into smaller milestones.")
        workspace = workspace_builder(state["run_id"])
        relative_workspace = str(workspace.path.relative_to(workspace.root.parent))
        return {
            "coding_tasks": tasks,
            "coding_task_index": 0,
            "coding_workspace_path": relative_workspace,
            "coding_results": [],
            "generated_files": [],
            "current_stage": "coding",
            "status": "running",
            "events": [_event("coding", f"Prepared {len(tasks)} Jira tasks for sequential implementation in an isolated run workspace.")],
        }

    def implement_coding_task(
        state: WorkflowState, workspace: CodingWorkspace, task: dict[str, Any], index: int,
    ) -> dict[str, Any]:
        inventory = workspace.inventory()
        ranked = CodeRetriever.rank_inventory(inventory, task)
        current_files = workspace.inspect(candidates=ranked)
        retrieved = retriever.retrieve(
            run_id=state["run_id"],
            task=task,
            architecture=state.get("architecture", {}),
            files=current_files,
        )
        existing_paths = {item["path"] for item in inventory}
        context_hashes = {item["path"]: item["sha256"] for item in current_files}
        task_for_model = {**task, "existing_workspace_paths": sorted(existing_paths)}
        change, model_metadata = code_agent.implement_task(
            task=task_for_model,
            architecture=state.get("architecture", {}),
            current_files=retrieved["context_files"],
        )
        editable_paths = {
            item["path"] for item in retrieved["context_files"] if item.get("editable")
        }
        uncontextualized_targets = {
            item.path for item in change.files if item.path in existing_paths and item.path not in editable_paths
        }
        if uncontextualized_targets and not coding_context_repair:
            raise ValueError(
                "The coding model targeted existing files outside its editable context: "
                + ", ".join(sorted(uncontextualized_targets))
            )
        if uncontextualized_targets:
            target_files = workspace.inspect(
                candidates=[item for item in ranked if item["path"] in uncontextualized_targets],
            )
            context_hashes.update({item["path"]: item["sha256"] for item in target_files})
            retrieved = CodeRetriever.include_existing_edit_targets(
                result=retrieved,
                files=target_files,
                paths=uncontextualized_targets,
            )
            task_for_model = {
                **task_for_model,
                "context_repair_feedback": (
                    "The previous response targeted an existing file that was not in the editable context. "
                    "That complete file is now supplied and marked editable. Rework this task using the supplied "
                    "file content; do not overwrite any other existing path unless it is marked editable."
                ),
            }
            first_attempt_metadata = model_metadata
            change, model_metadata = code_agent.implement_task(
                task=task_for_model,
                architecture=state.get("architecture", {}),
                current_files=retrieved["context_files"],
            )
            editable_paths = {
                item["path"] for item in retrieved["context_files"] if item.get("editable")
            }
            repeated_uncontextualized_targets = {
                item.path for item in change.files if item.path in existing_paths and item.path not in editable_paths
            }
            if repeated_uncontextualized_targets:
                raise ValueError(
                    "The coding model again targeted existing files outside its editable context: "
                    + ", ".join(sorted(repeated_uncontextualized_targets))
                )
            model_metadata = {
                **model_metadata,
                "duration_ms": (first_attempt_metadata.get("duration_ms") or 0)
                + (model_metadata.get("duration_ms") or 0),
                "input_tokens": (first_attempt_metadata.get("input_tokens") or 0)
                + (model_metadata.get("input_tokens") or 0),
                "output_tokens": (first_attempt_metadata.get("output_tokens") or 0)
                + (model_metadata.get("output_tokens") or 0),
                "context_repair_attempts": 1,
            }
        return workspace.apply_task(
            index=index,
            result={
                "jira_task_key": task["jira_task_key"],
                "summary": change.summary,
                "model": model_metadata,
                "retrieved_sources": retrieved["sources"],
                "indexed_chunks": retrieved["indexed_chunks"],
                "retrieval": retrieved["retrieval"],
            },
            files=[item.model_dump(mode="json") for item in change.files],
            expected_hashes={path: context_hashes[path] for path in editable_paths},
        )

    def code_next_task(state: WorkflowState) -> dict[str, Any]:
        tasks = state.get("coding_tasks", [])
        index = state.get("coding_task_index", 0)
        if index >= len(tasks):
            return {"status": "running"}
        workspace = workspace_builder(state["run_id"])
        task = tasks[index]
        result = workspace.resume_task(index=index, jira_task_key=task["jira_task_key"])
        if result is None:
            result = implement_coding_task(state, workspace, task, index)
        updated_tasks = list(tasks)
        updated_tasks[index] = {**task, "status": "implemented", "implementation_summary": result["summary"]}
        return {
            "coding_tasks": updated_tasks,
            "coding_task_index": index + 1,
            "coding_results": [*state.get("coding_results", []), result],
            "generated_files": [*state.get("generated_files", []), *result["files"]],
            "current_stage": "coding",
            "status": "running",
            "events": [
                _event("coding", f"Implemented Jira task {task['jira_task_key']} ({index + 1}/{len(tasks)}): {task['summary']}.")
            ],
        }

    def route_coding_loop(state: WorkflowState) -> Literal["code", "finish"]:
        if state.get("coding_task_index", 0) < len(state.get("coding_tasks", [])):
            return "code"
        return "finish"

    def finish_coding(state: WorkflowState) -> dict[str, Any]:
        return {
            "current_stage": "coding",
            "status": "completed",
            "events": [_event("coding", f"Implemented {len(state.get('coding_results', []))} Jira tasks. Verification is the next milestone.")],
        }

    def verify_generated_code(state: WorkflowState) -> dict[str, Any]:
        workspace = workspace_builder(state["run_id"])
        verification_activity.report(state["run_id"], "Inspecting generated files and project setup")
        files = workspace.inspect()
        test_report = verifier.run(workspace)
        verification_activity.report(state["run_id"], "Reviewing Jira acceptance criteria")
        criteria_report = acceptance_review.review(
            tasks=state.get("coding_tasks", []),
            files=files,
            checks=test_report["checks"],
            design=state.get("design_spec", {}),
        )
        assessments = link_runtime_evidence(criteria_report.get("assessments", []), test_report["checks"])
        overall = verification_status(test_report["status"], criteria_report.get("status"), assessments)
        return {
            "current_stage": "verification",
            "status": "completed",
            "test_results": test_report,
            "lint_results": [item for item in test_report["checks"] if item["kind"] == "lint"],
            "typecheck_results": [item for item in test_report["checks"] if item["kind"] == "typecheck"],
            "build_result": next((item for item in test_report["checks"] if item["kind"] == "build"), {}),
            "acceptance_criteria_results": assessments,
            "verification_results": {
                "status": overall,
                "criteria_review_status": criteria_report.get("status"),
                "criteria_review_reason": criteria_report.get("reason"),
                "frontend_bootstrap_available": test_report.get("frontend_bootstrap_available", False),
                "completed_at": _utc_now(),
            },
            "events": [_event("verification", f"Verification finished with status: {overall}.", "error" if overall == "failed" else "info")],
        }

    def architecture_rejected(state: WorkflowState) -> dict[str, Any]:
        decision = "changes_requested" if state.get("architecture_feedback") else "rejected"
        if decision == "changes_requested":
            return {
                "status": "failed",
                "errors": [
                    *state.get("errors", []),
                    {"code": "ARCHITECTURE_REVISION_LIMIT", "message": "Architecture needs further human changes after two revision passes.", "retryable": False, "stage": "architecture"},
                ],
                "events": [_event("architecture", "Architecture revision limit reached; human follow-up is required.", "error")],
            }
        return {"status": "rejected", "events": [_event("architecture", "Architecture was rejected; no code was generated.", "warning")]}

    def jira_plan_rejected(state: WorkflowState) -> dict[str, Any]:
        decision = state.get("jira_plan_decision", "rejected")
        if decision == "changes_requested":
            return {
                "status": "failed",
                "errors": [
                    *state.get("errors", []),
                    {
                        "code": "JIRA_PLAN_REVISION_LIMIT",
                        "message": "The Jira plan still needs changes after two automated revision passes.",
                        "retryable": False,
                        "stage": "planning",
                    },
                ],
                "events": [_event("planning", "Revision limit reached; human follow-up is required.", "error")],
            }
        return {
            "status": "rejected",
            "events": [_event("planning", "Jira plan was rejected; no Jira issues were created.", "warning")],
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
    graph.add_node("draft_jira_plan", draft_jira_plan, retry_policy=RetryPolicy(max_attempts=2))
    graph.add_node("prepare_jira_approval", prepare_jira_approval)
    graph.add_node("approve_jira_plan", approve_jira_plan)
    graph.add_node("create_jira_issues", create_jira_issues)
    graph.add_node("draft_architecture", draft_architecture, retry_policy=RetryPolicy(max_attempts=2))
    graph.add_node("prepare_architecture_approval", prepare_architecture_approval)
    graph.add_node("approve_architecture", approve_architecture)
    graph.add_node("prepare_coding", prepare_coding)
    graph.add_node("code_next_task", code_next_task)
    graph.add_node("finish_coding", finish_coding)
    # The API applies the user action as this node on existing or completed threads.
    graph.add_node("queue_verification", lambda _: {})
    graph.add_edge("queue_verification", "verify_generated_code")
    graph.add_node("verify_generated_code", verify_generated_code)
    graph.add_node("architecture_rejected", architecture_rejected)
    graph.add_node("jira_plan_rejected", jira_plan_rejected)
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
        {"planning": "draft_jira_plan", "revise": "draft_design", "reject": "design_rejected"},
    )
    graph.add_edge("draft_jira_plan", "prepare_jira_approval")
    graph.add_edge("prepare_jira_approval", "approve_jira_plan")
    graph.add_conditional_edges(
        "approve_jira_plan",
        route_after_jira_approval,
        {"create": "create_jira_issues", "revise": "draft_jira_plan", "reject": "jira_plan_rejected"},
    )
    graph.add_edge("create_jira_issues", "draft_architecture")
    graph.add_edge("draft_architecture", "prepare_architecture_approval")
    graph.add_edge("prepare_architecture_approval", "approve_architecture")
    graph.add_conditional_edges(
        "approve_architecture",
        route_after_architecture_approval,
        {"coding": "prepare_coding", "revise": "draft_architecture", "reject": "architecture_rejected"},
    )
    graph.add_edge("prepare_coding", "code_next_task")
    graph.add_conditional_edges("code_next_task", route_coding_loop, {"code": "code_next_task", "finish": "finish_coding"})
    graph.add_edge("finish_coding", END)
    graph.add_edge("verify_generated_code", END)
    graph.add_edge("architecture_rejected", END)
    graph.add_edge("jira_plan_rejected", END)
    graph.add_edge("requirements_rejected", END)
    graph.add_edge("design_rejected", END)
    return graph.compile(checkpointer=checkpointer if checkpointer is not None else MemorySaver())

