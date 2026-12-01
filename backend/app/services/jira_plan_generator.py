from __future__ import annotations

import logging
from time import perf_counter
from typing import Protocol

from openai import OpenAI

from app.config import settings
from app.workflow.jira_plan import CriterionEvidence, EngineeringTask, JiraPlan, UserStory

logger = logging.getLogger(__name__)


class JiraPlanGenerator(Protocol):
    def generate(self, *, idea: str, requirements: dict, design: dict, feedback: str = "") -> JiraPlan: ...


LOCAL_REVISION_HELP = "Use ‘Epic title: …’ or ‘Planning note: …’ in local mode. Story and task revisions require OpenAI."


def revise_local_plan(plan: JiraPlan, feedback: str) -> JiraPlan:
    label, separator, value = feedback.partition(":")
    value = value.strip()
    if separator and label.strip().casefold() == "epic title" and 8 <= len(value) <= 180:
        if value == plan.epic_summary:
            raise ValueError("Enter a new epic title.")
        return plan.model_copy(update={"epic_summary": value})
    if separator and label.strip().casefold() == "planning note" and value:
        if value in plan.planning_notes:
            raise ValueError("Enter a new planning note.")
        if len(plan.planning_notes) >= 12:
            raise ValueError("This plan already has 12 notes. Change the epic title or review the current plan.")
        return plan.model_copy(update={"planning_notes": [*plan.planning_notes, value]})
    raise ValueError(LOCAL_REVISION_HELP + " Epic titles must contain 8–180 characters.")


class LocalJiraPlanGenerator:
    """Deterministic breakdown used when no model is configured and in tests."""

    def generate(self, *, idea: str, requirements: dict, design: dict, feedback: str = "") -> JiraPlan:
        title = (requirements.get("product_objective") or idea).strip().rstrip(".")
        criteria = requirements.get("acceptance_criteria") or [
            "The feature follows the approved product requirements and design specification.",
            "Validation and empty, loading, success, and error states are handled accessibly.",
        ]
        pages = design.get("pages", [])
        page_names = [page.get("title", "Page") for page in pages]
        stories: list[UserStory] = []
        if page_names:
            stories.append(
                UserStory(
                    summary=f"Build the {page_names[0]} experience",
                    description=f"Implement the {page_names[0]} page from the approved design.\n\nProduct: {title}",
                    acceptance_criteria=criteria[:6],
                    tasks=[
                        EngineeringTask(
                            summary=f"Implement {page_names[0]} layout and components",
                            description="Build responsive page sections and shared components specified in the approved design.",
                            acceptance_criteria=["Page matches the approved page specification.", "Layout works at mobile and desktop breakpoints."],
                            acceptance_evidence=[CriterionEvidence(target=page_names[0], evidence_type="source"),
                                                 CriterionEvidence(target=page_names[0], evidence_type="manual")],
                        ),
                        EngineeringTask(
                            summary=f"Add tests for {page_names[0]} experience",
                            description="Cover primary page behavior, accessibility semantics, and relevant states.",
                            acceptance_criteria=["Automated tests cover the page's primary behavior.", "Tests pass in the project test suite."],
                            acceptance_evidence=[CriterionEvidence(target=f"{page_names[0]} test cases", evidence_type="source"),
                                                 CriterionEvidence(target="Project test suite", evidence_type="test_suite", check_id="project:test-suite")],
                        ),
                    ],
                )
            )
            for page in pages[1:]:
                name = page.get("title", "Page")
                stories.append(
                    UserStory(
                        summary=f"Build the {name} experience",
                        description=f"Implement the {name} page and its approved user interactions.\n\nPurpose: {page.get('purpose', '')}",
                        acceptance_criteria=criteria[:6],
                        tasks=[
                            EngineeringTask(
                                summary=f"Implement {name} page behavior",
                                description=f"Implement the page sections and components for {name} using the approved design specification.",
                                acceptance_criteria=["Page and interactions match the approved specification.", "Relevant loading, empty, and error states are represented."],
                                acceptance_evidence=[CriterionEvidence(target=name, evidence_type="manual"),
                                                     CriterionEvidence(target=name, evidence_type="source")],
                            ),
                            EngineeringTask(
                                summary=f"Test {name} page behavior",
                                description=f"Add automated coverage for the main {name} page interactions and states.",
                                acceptance_criteria=["Tests cover the page's primary user flow.", "Tests pass in the project test suite."],
                                acceptance_evidence=[CriterionEvidence(target=f"{name} test cases", evidence_type="source"),
                                                     CriterionEvidence(target="Project test suite", evidence_type="test_suite", check_id="project:test-suite")],
                            ),
                        ],
                    )
                )
        else:
            stories.append(
                UserStory(
                    summary=f"Implement {title[:120]}",
                    description=f"Deliver the approved product experience for: {idea}",
                    acceptance_criteria=criteria[:6],
                    tasks=[EngineeringTask(
                        summary="Implement approved product scope",
                        description="Build the approved pages and interactions from the design specification.",
                        acceptance_criteria=["Approved scope is implemented.", "Relevant automated tests pass."],
                        acceptance_evidence=[CriterionEvidence(target="Approved product behavior", evidence_type="manual"),
                                             CriterionEvidence(target="Project test suite", evidence_type="test_suite", check_id="project:test-suite")],
                    )],
                )
            )
        for index, requirement in enumerate(requirements.get("functional_requirements", [])[:8], 1):
            if len(stories) >= 12:
                break
            stories.append(
                UserStory(
                    summary=f"Support product requirement {index}: {requirement[:110]}",
                    description=f"Implement this approved functional requirement: {requirement}",
                    acceptance_criteria=[requirement, *criteria[:2]],
                    tasks=[EngineeringTask(
                        summary=f"Implement requirement {index}",
                        description=requirement,
                        acceptance_criteria=[requirement, "Add or update automated tests for this behavior."],
                        acceptance_evidence=[CriterionEvidence(target=requirement[:240], evidence_type="manual"),
                                             CriterionEvidence(target=f"Tests for product requirement {index}", evidence_type="source")],
                    )],
                )
            )
        plan = JiraPlan(
            epic_summary=title[:180],
            epic_description=f"Product objective: {title}\n\nOriginal idea: {idea}\n\nApproved requirements and design are attached to this workflow run.",
            stories=stories,
            planning_notes=["This is a deterministic draft; review story scope and estimates before creating Jira issues."],
        )
        return revise_local_plan(plan, feedback) if feedback else plan


class OpenAIJiraPlanGenerator:
    def __init__(self, client: OpenAI | None = None) -> None:
        self.client = client or OpenAI(
            api_key=settings.openai_api_key, timeout=settings.openai_request_timeout_seconds, max_retries=0,
        )

    def generate(self, *, idea: str, requirements: dict, design: dict, feedback: str = "") -> JiraPlan:
        started = perf_counter()
        response = self.client.responses.parse(
            model=settings.openai_model,
            max_output_tokens=settings.openai_max_output_tokens,
            input=[
                {
                    "role": "system",
                    "content": (
                        "You are a pragmatic product and engineering planner. Create one Jira epic, a small "
                        "set of independently reviewable user stories, and concrete engineering subtasks for "
                        "each story. Use only approved requirements and design; do not invent payment, auth, "
                        "business policies, or integrations. Acceptance criteria must be testable. Tasks should "
                        "describe implementation work, not repeat the story. Respect reviewer feedback. "
                        "Give each task one acceptance_evidence entry per acceptance_criteria item, in the same order. "
                        "Leave criterion_id null. The workflow assigns it when it saves the draft. "
                        "Name the exact page, component, behavior, provider, or check target. Use source only for static claims "
                        "that code can directly establish, including the existence of test cases. For source, supply one to three "
                        "exact, safe workspace-relative source_paths that this task will create or update. Use test_suite only "
                        "for the project suite passing, with check_id project:test-suite or an exact project operation "
                        "such as npm:test:frontend or pytest:backend (use . for the root). Use woocommerce:cart-totals for "
                        "WooCommerce Store API cart totals and woocommerce:variation-stock for order-driven variation stock. "
                        "Use wordpress:local-preview only for reachability of the local WordPress homepage. Set source_paths to [] "
                        "for runtime or manual criteria, and check_id to null for source and manual. Use manual when the binding "
                        "is unknown or for browser interaction, third-party results, email receipt or payments."
                    ),
                },
                {
                    "role": "user",
                    "content": f"Idea: {idea}\nApproved requirements: {requirements}\nApproved design: {design}\nFeedback: {feedback}",
                },
            ],
            text_format=JiraPlan,
        )
        plan = response.output_parsed
        if plan is None:
            raise ValueError("The model returned no structured Jira plan")
        if any(not task.acceptance_evidence for story in plan.stories for task in story.tasks):
            raise ValueError("The model must specify an evidence requirement for each engineering criterion.")
        logger.info(
            "jira_plan_generation_succeeded",
            extra={"model": settings.openai_model, "latency_ms": round((perf_counter() - started) * 1000)},
        )
        return plan


def get_jira_plan_generator() -> JiraPlanGenerator:
    if settings.openai_api_key:
        return OpenAIJiraPlanGenerator()
    return LocalJiraPlanGenerator()
