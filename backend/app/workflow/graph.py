from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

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
from app.services.verification import (
    AcceptanceReviewer,
    VerificationRunner,
    inspect_acceptance_sources,
    snapshot_failure_report,
    snapshot_security_report,
)
from app.services.verification_snapshot import (
    VerificationSnapshotError,
    capture_verification_snapshot,
)
from app.workflow.approval import (
    APPROVAL_KINDS,
    ARTIFACT_FIELDS,
    ApprovalType,
    approval_artifact,
    jira_site_digest,
    latest_approval,
    new_approval,
    pending_approval,
)
from app.workflow.jira_coverage import build_requirement_catalog, validate_jira_coverage
from app.workflow.jira_plan import JiraPlan
from app.workflow.state import ApprovalRecord, WorkflowState


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _event(stage: str, message: str, kind: str = "info") -> dict[str, str]:
    return {"timestamp": _utc_now(), "stage": stage, "message": message, "kind": kind}


def _review_decision(
    state: WorkflowState, approval_type: ApprovalType,
) -> tuple[dict[str, Any], list[ApprovalRecord]]:
    request = latest_approval(state, approval_type)
    pending = pending_approval(state, approval_type)
    if request is None or pending is None:
        raise ValueError("The current artifact has no matching approval.")
    decision = interrupt({
        "kind": APPROVAL_KINDS[approval_type],
        ARTIFACT_FIELDS[approval_type]: approval_artifact(state, approval_type),
        "choices": ["approved", "changes_requested", "rejected"],
        **pending,
    })
    if not isinstance(decision, dict) or any(decision.get(key) != value for key, value in pending.items()):
        raise ValueError("The artifact changed before the decision was saved.")
    if decision.get("decision") not in {"approved", "changes_requested", "rejected"}:
        raise ValueError("Invalid approval decision.")
    record: ApprovalRecord = {
        **request,
        **pending,
        "decision": decision["decision"],
        "decided_at": _utc_now(),
        "actor": decision.get("actor", "user"),
    }
    return decision, [*state.get("approval_requests", []), record]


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
                new_approval(state, "requirements", _utc_now()),
            ],
            "events": [_event("requirements", "Requirements are ready for human review.", "approval")],
        }

    def approve_requirements(state: WorkflowState) -> dict[str, Any]:
        decision, approvals = _review_decision(state, "requirements")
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
                new_approval(state, "design", _utc_now()),
            ],
            "events": [_event("design", "Design specification is ready for human review.", "approval")],
        }

    def approve_design(state: WorkflowState) -> dict[str, Any]:
        decision, approvals = _review_decision(state, "design")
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
        requirements = state.get("requirements", {})
        design = state.get("design_spec", {})
        idea = state["idea"]
        if isinstance(jira_planner, LocalJiraPlanGenerator) and feedback and state.get("jira_plan"):
            previous = JiraPlan.model_validate(state["jira_plan"])
            if not previous.requirement_catalog:
                # An older draft gains the new scope links on revision, while retaining its title and notes.
                rebuilt = jira_planner.generate(idea=idea, requirements=requirements, design=design)
                if previous.epic_summary.strip() != rebuilt.epic_summary:
                    rebuilt = revise_local_plan(rebuilt, f"Epic title: {previous.epic_summary}")
                previous = rebuilt.model_copy(update={"planning_notes": previous.planning_notes})
            plan = revise_local_plan(previous, feedback)
        else:
            plan = jira_planner.generate(idea=idea, requirements=requirements, design=design, feedback=feedback)
        plan = validate_jira_coverage(plan, build_requirement_catalog(requirements, design, idea=idea))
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
                new_approval(state, "jira_plan", _utc_now()),
            ],
            "events": [_event("planning", "Jira plan is ready for review before creating issues.", "approval")],
        }

    def approve_jira_plan(state: WorkflowState) -> dict[str, Any]:
        decision, approvals = _review_decision(state, "jira_plan")
        result: dict[str, Any] = {
            "approval_requests": approvals,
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
        approval = latest_approval(state, "jira_plan")
        decision = approval["decision"] if approval else state.get("jira_plan_decision")
        if decision == "approved":
            return "create"
        if decision == "changes_requested" and state.get("jira_plan_revision_count", 0) <= 2:
            return "revise"
        return "reject"

    def create_jira_issues(state: WorkflowState) -> dict[str, Any]:
        client = jira_client_builder()
        plan = JiraPlan.model_validate(state["jira_plan"])
        approval = latest_approval(state, "jira_plan")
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
                new_approval(state, "architecture", _utc_now()),
            ],
            "events": [_event("architecture", "Technical architecture is ready for approval before code generation.", "approval")],
        }

    def approve_architecture(state: WorkflowState) -> dict[str, Any]:
        decision, approvals = _review_decision(state, "architecture")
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
        review = latest_approval(state, "architecture")
        decision = review["decision"] if review else "approved" if state.get("architecture_approved") else "rejected"
        if decision == "approved":
            return "coding"
        if decision == "changes_requested" and state.get("architecture_revision_count", 0) <= 2:
            return "revise"
        return "reject"

    def prepare_coding(state: WorkflowState) -> dict[str, Any]:
        plan = JiraPlan.model_validate(state["jira_plan"])
        catalog = {reference.id: reference for reference in plan.requirement_catalog}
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
                        **({
                            "workstream": task.workstream,
                            "linked_requirements": [catalog[reference_id].model_dump(mode="json")
                                                    for reference_id in task.requirement_ids if reference_id in catalog],
                        } if task.requirement_ids else {}),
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
        if uncontextualized_targets:
            raise ValueError("The coding response tried to edit files outside its editable context.")
        if change.request_context:
            requested = set(change.request_context)
            if not requested <= existing_paths - editable_paths:
                raise ValueError("The coding model requested files outside the available workspace context.")
            if not coding_context_repair:
                raise ValueError("The coding model requested more context after its single allowed call.")
            target_files = workspace.inspect(
                candidates=[item for item in ranked if item["path"] in requested],
            )
            context_hashes.update({item["path"]: item["sha256"] for item in target_files})
            retrieved = CodeRetriever.include_existing_edit_targets(
                result=retrieved,
                files=target_files,
                paths=requested,
            )
            task_for_model = {
                **task_for_model,
                "context_repair_feedback": (
                    "The requested complete files are now supplied and marked editable. Return file changes "
                    "using only the supplied context. The task has no further context requests available."
                ),
            }
            first_attempt_metadata = model_metadata
            change, model_metadata = code_agent.implement_task(
                task=task_for_model,
                architecture=state.get("architecture", {}),
                current_files=retrieved["context_files"],
            )
            if change.request_context:
                raise ValueError("The coding model exhausted its context request after one follow-up.")
            editable_paths = {
                item["path"] for item in retrieved["context_files"] if item.get("editable")
            }
            repeated_uncontextualized_targets = {
                item.path for item in change.files if item.path in existing_paths and item.path not in editable_paths
            }
            if repeated_uncontextualized_targets:
                raise ValueError(
                    "The follow-up coding response tried to edit files outside its editable context."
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
        tasks = state.get("coding_tasks", [])
        digest = None
        criteria_report: dict[str, Any] = {
            "status": "needs_human",
            "reason": "Source review requires a workspace snapshot that passes the security scan.",
        }
        verification_activity.report(state["run_id"], "Capturing and scanning the verification workspace")
        try:
            with capture_verification_snapshot(workspace) as captured:
                digest = captured.digest
                if captured.security_findings:
                    test_report = {"status": "failed", "checks": [snapshot_security_report(captured)]}
                else:
                    test_report = verifier.run(captured)
                    verification_activity.report(state["run_id"], "Reviewing Jira acceptance criteria")
                    criteria_report = acceptance_review.review(
                        tasks=tasks,
                        files=inspect_acceptance_sources(captured, tasks),
                        checks=test_report["checks"],
                        design=state.get("design_spec", {}),
                    )
        except VerificationSnapshotError as exc:
            test_report = snapshot_failure_report(str(exc))
        if digest:
            test_report = {**test_report, "workspace_digest": digest,
                           "checks": [{**check, "workspace_digest": digest} for check in test_report["checks"]]}
        rows = [{**row, "workspace_digest": digest} for row in criteria_report.get("assessments", [])]
        assessments = link_runtime_evidence(rows, test_report["checks"])
        overall = verification_status(test_report["status"], criteria_report.get("status"), assessments, digest)
        return {
            "current_stage": "verification",
            "status": "completed",
            "errors": [error for error in state.get("errors", []) if error["code"] != "VERIFICATION_FAILED"],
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
                "workspace_digest": digest,
                "completed_at": _utc_now(),
            },
            "events": [_event("verification", f"Verification finished with status: {overall}.", "error" if overall == "failed" else "info")],
        }

    def architecture_rejected(state: WorkflowState) -> dict[str, Any]:
        review = latest_approval(state, "architecture")
        if review and review["decision"] == "changes_requested":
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
        review = latest_approval(state, "jira_plan")
        decision = review["decision"] if review else state.get("jira_plan_decision", "rejected")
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

