from __future__ import annotations

import logging
from time import perf_counter
from typing import Protocol

from openai import OpenAI

from app.config import settings
from app.workflow.jira_plan import EngineeringTask, JiraPlan, UserStory

logger = logging.getLogger(__name__)


class JiraPlanGenerator(Protocol):
    def generate(self, *, idea: str, requirements: dict, design: dict, feedback: str = "") -> JiraPlan: ...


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
                        ),
                        EngineeringTask(
                            summary=f"Add tests for {page_names[0]} experience",
                            description="Cover primary page behavior, accessibility semantics, and relevant states.",
                            acceptance_criteria=["Automated tests cover the page's primary behavior.", "Tests pass in the project test suite."],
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
                            ),
                            EngineeringTask(
                                summary=f"Test {name} page behavior",
                                description=f"Add automated coverage for the main {name} page interactions and states.",
                                acceptance_criteria=["Tests cover the page's primary user flow.", "Tests pass in the project test suite."],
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
                    )],
                )
            )
        return JiraPlan(
            epic_summary=title[:180],
            epic_description=f"Product objective: {title}\n\nOriginal idea: {idea}\n\nApproved requirements and design are attached to this workflow run.",
            stories=stories,
            planning_notes=["This is a deterministic draft; review story scope and estimates before creating Jira issues."],
        )


class OpenAIJiraPlanGenerator:
    def __init__(self, client: OpenAI | None = None) -> None:
        self.client = client or OpenAI(api_key=settings.openai_api_key)

    def generate(self, *, idea: str, requirements: dict, design: dict, feedback: str = "") -> JiraPlan:
        started = perf_counter()
        response = self.client.responses.parse(
            model=settings.openai_model,
            input=[
                {
                    "role": "system",
                    "content": (
                        "You are a pragmatic product and engineering planner. Create one Jira epic, a small "
                        "set of independently reviewable user stories, and concrete engineering subtasks for "
                        "each story. Use only approved requirements and design; do not invent payment, auth, "
                        "business policies, or integrations. Acceptance criteria must be testable. Tasks should "
                        "describe implementation work, not repeat the story. Respect reviewer feedback."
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
        logger.info(
            "jira_plan_generation_succeeded",
            extra={"model": settings.openai_model, "latency_ms": round((perf_counter() - started) * 1000)},
        )
        return plan


def get_jira_plan_generator() -> JiraPlanGenerator:
    if settings.openai_api_key:
        return OpenAIJiraPlanGenerator()
    return LocalJiraPlanGenerator()
