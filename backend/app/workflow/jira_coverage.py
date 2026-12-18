from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import cast, get_args

from app.workflow.jira_plan import JiraPlan, PlanningRequirement, Workstream

# ArchitectureSpec has room for one implementation step per task up to this limit.
MAX_PLANNING_TASKS = 30

_REQUIREMENT_FIELDS = (
    ("functional_requirements", "FR"),
    ("non_functional_requirements", "NFR"),
    ("acceptance_criteria", "AC"),
    ("constraints", "CON"),
    ("pages_and_features", "PF"),
)
_UI_DESIGN_FIELDS = (
    "navigation",
    "shared_components",
    "user_flows",
    "responsive_behavior",
    "states_and_errors",
    "design_system",
)
_DESIGN_FIELDS = {"pages", "summary", "assumptions", "open_questions", *_UI_DESIGN_FIELDS}
_WORKSTREAMS = get_args(Workstream)
_WORKSTREAM_TAG = re.compile(
    r"^\s*(?:(?:[-+*]|\d+[.)])\s+)?\[([a-zA-Z]+)\]",
)


class JiraCoverageError(ValueError):
    """The draft fails to trace each approved requirement to an engineering task."""


def _requirement_rows(values: object, source: str, prefix: str) -> list[PlanningRequirement]:
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return []
    texts = [value for value in values if isinstance(value, str) and value.strip()]
    rows = []
    for index, text in enumerate(texts, 1):
        match = _WORKSTREAM_TAG.match(text)
        tag = match[1].lower() if match else None
        rows.append(PlanningRequirement(
            id=f"{prefix}-{index:02d}",
            text=text,
            source=source,
            required_workstream=cast(Workstream, tag) if tag in _WORKSTREAMS else None,
        ))
    return rows


def _design_text(value: object) -> str | None:
    if isinstance(value, str):
        return value if value.strip() else None
    if value in (None, [], {}):
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _design_rows(design: dict) -> list[PlanningRequirement]:
    pages = design.get("pages")
    if not isinstance(pages, list):
        pages = [pages]
    page_texts = [_design_text(page) for page in pages]
    items: list[tuple[str, str, Workstream | None]] = [
        ("design.pages", text, "frontend") for text in page_texts if text is not None
    ]
    ui_workstream: Workstream | None = "frontend" if items else None
    for field in (*_UI_DESIGN_FIELDS, "summary"):
        if (text := _design_text(design.get(field))) is not None:
            items.append((f"design.{field}", text, ui_workstream if field != "summary" else None))
    additional_fields = {key: value for key, value in design.items() if key not in _DESIGN_FIELDS}
    if (text := _design_text(additional_fields)) is not None:
        items.append(("design.additional", text, None))
    return [
        PlanningRequirement(
            id=f"DES-{index:02d}", text=text, source=source, required_workstream=workstream,
        )
        for index, (source, text, workstream) in enumerate(items, 1)
    ]


def build_requirement_catalog(
    requirements: dict | list[str] | str,
    design: dict | None = None,
    *,
    idea: str = "",
) -> list[PlanningRequirement]:
    """Assign stable IDs to approved scope and keep full source text for review."""
    if isinstance(requirements, dict):
        catalog = [
            row
            for field, prefix in _REQUIREMENT_FIELDS
            for row in _requirement_rows(requirements.get(field), field, prefix)
        ]
    else:
        values = requirements.splitlines() if isinstance(requirements, str) else requirements
        catalog = _requirement_rows(values, "requirements", "REQ")
    if design:
        catalog.extend(_design_rows(design))
    return catalog or _requirement_rows(idea, "idea", "REQ")


def _format_ids(items: list[str]) -> str:
    shown = ", ".join(items[:12])
    return f"{shown} (+{len(items) - 12} more)" if len(items) > 12 else shown


def validate_jira_coverage(plan: JiraPlan, catalog: list[PlanningRequirement]) -> JiraPlan:
    """Check a fresh draft and attach the catalog built from its approved inputs."""
    if not catalog:
        raise JiraCoverageError("A Jira plan needs at least one requirement or design item to cover.")
    known_ids = {requirement.id for requirement in catalog}
    if len(known_ids) != len(catalog):
        raise JiraCoverageError("The requirement catalog contains duplicate IDs.")

    errors = []
    task_count = sum(len(story.tasks) for story in plan.stories)
    if task_count > MAX_PLANNING_TASKS:
        errors.append(f"The plan has {task_count} tasks and supports at most {MAX_PLANNING_TASKS}.")
    coverage: dict[str, set[Workstream]] = defaultdict(set)
    for story_index, story in enumerate(plan.stories, 1):
        for task_index, task in enumerate(story.tasks, 1):
            location = f"Story {story_index} task {task_index}"
            linked_ids = set(task.requirement_ids)
            if not linked_ids:
                errors.append(f"{location} needs at least one requirement ID.")
            if len(linked_ids) != len(task.requirement_ids):
                errors.append(f"{location} has duplicate requirement IDs.")
            if linked_ids - known_ids:
                errors.append(f"{location} links to unknown requirement IDs.")
            if task.workstream is None or task.workstream not in _WORKSTREAMS:
                errors.append(f"{location} needs a valid workstream.")
                continue
            for requirement_id in linked_ids & known_ids:
                coverage[requirement_id].add(task.workstream)

    uncovered = [requirement.id for requirement in catalog if requirement.id not in coverage]
    wrong_workstream = [
        f"{requirement.id} ({requirement.required_workstream})"
        for requirement in catalog
        if requirement.id in coverage
        and requirement.required_workstream is not None
        and requirement.required_workstream not in coverage[requirement.id]
    ]
    if uncovered:
        errors.insert(0, f"Uncovered requirement IDs: {_format_ids(uncovered)}.")
    if wrong_workstream:
        errors.insert(0, f"Missing required workstream coverage: {_format_ids(wrong_workstream)}.")
    if errors:
        detail = " ".join(errors[:12])
        if len(errors) > 12:
            detail += f" {len(errors) - 12} more coverage errors."
        raise JiraCoverageError(detail)
    return plan.model_copy(update={"requirement_catalog": list(catalog)})
