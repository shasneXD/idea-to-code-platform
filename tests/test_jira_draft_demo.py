from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import OpenAI

from app import main
from app.config import settings
from app.services import jira_plan_generator
from app.services.jira_client import JiraRestClient
from app.workflow.jira_coverage import (
    JiraCoverageError,
    build_requirement_catalog,
    validate_jira_coverage,
)
from app.workflow.jira_plan import JiraPlan

DEMO_URL = "/api/intake/jira-draft-demo"
DEMO_IDEA = "Show shoppers when the store is closed"
DEMO_REQUIREMENT = "Render a holiday closure banner on the storefront above the catalog."
DEMO_DESIGN = {"placement": "Above the product catalog", "role": "status"}

DEMO_PLAN = {
    "epic_summary": "Show holiday closures on the storefront",
    "epic_description": "Let shoppers see when the store is closed before browsing the catalog.",
    "stories": [
        {
            "summary": "[Frontend] Display a holiday closure banner",
            "description": "Show the holiday closure notice above the product catalog.",
            "acceptance_criteria": [
                "The banner appears above the catalog and is exposed as a status message.",
            ],
            "tasks": [
                {
                    "summary": "Render and test the storefront banner",
                    "description": "Add the status banner and test its text, role, and placement.",
                    "workstream": "frontend",
                    "requirement_ids": ["REQ-01"],
                    "acceptance_criteria": [
                        "A storefront test checks the notice, status role, and catalog placement.",
                    ],
                    "acceptance_evidence": [
                        {
                            "criterion_id": None,
                            "target": "Storefront banner notice, status role, and placement test",
                            "evidence_type": "manual",
                            "source_paths": [],
                            "check_id": None,
                        },
                    ],
                },
            ],
        },
    ],
    "planning_notes": [],
}


@contextmanager
def _mock_openai(
    monkeypatch: pytest.MonkeyPatch,
    output: dict[str, Any],
    *,
    status: str = "completed",
) -> Iterator[list[dict[str, Any]]]:
    requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path.endswith("/responses")
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "resp_demo",
            "object": "response",
            "status": status,
            "output": [{
                "id": "msg_demo",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{
                    "type": "output_text",
                    "text": json.dumps(output),
                    "annotations": [],
                }],
            }],
        })

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        monkeypatch.setattr(jira_plan_generator, "OpenAI", partial(OpenAI, http_client=http_client))
        yield requests


@pytest.fixture
def demo_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "app_access_mode", "local")
    monkeypatch.setattr(settings, "openai_api_key", "demo-test-key")
    monkeypatch.setattr(settings, "jira_base_url", "https://jira.example.test")
    monkeypatch.setattr(settings, "jira_project_key", "DEMO")
    monkeypatch.setattr(settings, "jira_email", "demo@example.test")
    monkeypatch.setattr(settings, "jira_api_token", "demo-test-token")
    assert settings.jira_configured

    workflow = Mock(spec_set=main.graph)
    workflow.invoke.side_effect = AssertionError("The demo must not run the delivery workflow.")
    monkeypatch.setattr(main, "graph", workflow)
    jira_connection = Mock(side_effect=AssertionError("The demo must not connect to Jira."))
    monkeypatch.setattr(JiraRestClient, "__init__", jira_connection)

    def deny_live_http(_transport: httpx.HTTPTransport, _request: httpx.Request) -> httpx.Response:
        raise AssertionError("Only mocked HTTP requests are allowed in the Jira draft demo tests.")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny_live_http)
    client = TestClient(main.app)
    try:
        yield client
        assert not workflow.mock_calls
        jira_connection.assert_not_called()
    finally:
        client.close()


def test_jira_draft_demo_returns_draft(
    demo_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    actual = {
        "idea": DEMO_IDEA,
        "requirements": [DEMO_REQUIREMENT],
        "design": DEMO_DESIGN,
    }
    prompt = jira_plan_generator.JIRA_DRAFT_PROMPT_PATH.read_text(encoding="utf-8")
    example_input, example_output = [
        json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", prompt, flags=re.DOTALL)
    ]
    assert "pickup slot" in example_input["idea"]
    assert {story["summary"].split("]", 1)[0] for story in example_output["stories"]} == {
        "[Frontend", "[Backend", "[Database",
    }

    output = deepcopy(DEMO_PLAN)
    output["stories"][0]["tasks"][0]["requirement_ids"].append("DES-01")
    with _mock_openai(monkeypatch, output) as requests:
        response = demo_client.post(DEMO_URL, json=actual)

    assert response.status_code == 200, response.text
    catalog = [item.model_dump() for item in build_requirement_catalog(actual["requirements"], DEMO_DESIGN)]
    output["stories"][0]["summary"] = "Holiday closures on the storefront — [Frontend] Display a holiday closure banner"
    assert response.json() == {**output, "requirement_catalog": catalog}
    assert len(requests) == 1
    messages = requests[0]["input"]
    assert [message["role"] for message in messages] == ["system", "user", "assistant", "user"]
    assert "Do not force all layers into every plan." in messages[0]["content"]
    assert "names the product outcome" in messages[0]["content"]
    assert "Write each engineering task summary as a short action verb" in messages[0]["content"]
    sample, answer, submitted = [json.loads(message["content"]) for message in messages[1:]]
    assert sample == {
        **example_input,
        "requirement_catalog": [item.model_dump() for item in build_requirement_catalog(example_input["requirements"])],
    }
    assert JiraPlan.model_validate(answer) == JiraPlan.model_validate(example_output)
    assert submitted == {**actual, "requirement_catalog": catalog}
    response_format = requests[0]["text"]["format"]
    assert response_format["name"] == "JiraPlan"
    assert response_format["strict"] is True
    print(json.dumps(response.json(), indent=2))


def test_demo_accepts_pasted_requirements_without_jira_credentials_or_design(
    demo_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jira_api_token", None)
    assert not settings.jira_configured
    actual = {"idea": DEMO_IDEA, "requirements": DEMO_REQUIREMENT}

    with _mock_openai(monkeypatch, DEMO_PLAN) as requests:
        response = demo_client.post(DEMO_URL, json=actual)

    assert response.status_code == 200, response.text
    assert json.loads(requests[0]["input"][-1]["content"]) == {
        **actual,
        "requirement_catalog": [item.model_dump() for item in build_requirement_catalog(DEMO_REQUIREMENT)],
    }


def test_demo_rejects_a_valid_schema_that_misses_an_approved_requirement(
    demo_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _mock_openai(monkeypatch, DEMO_PLAN):
        response = demo_client.post(DEMO_URL, json={
            "idea": DEMO_IDEA,
            "requirements": [DEMO_REQUIREMENT, "[Deployment] Deploy the change to staging."],
        })

    assert response.status_code == 502
    assert "Uncovered requirement IDs: REQ-02" in response.json()["detail"]


def test_regular_planner_uses_the_flower_shop_reference_without_copying_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = deepcopy(DEMO_PLAN)
    output["stories"][0]["tasks"][0]["requirement_ids"] = ["FR-01"]
    output["stories"][0]["summary"] = (
        "show holiday closures on the storefront: HOLIDAY CLOSURES ON THE STOREFRONT – "
        "[Frontend] Display a holiday closure banner"
    )
    monkeypatch.setattr(settings, "openai_api_key", "demo-test-key")
    with _mock_openai(monkeypatch, output) as requests:
        plan = jira_plan_generator.OpenAIJiraPlanGenerator().generate(
            idea=DEMO_IDEA, requirements={"functional_requirements": [DEMO_REQUIREMENT]}, design={},
        )

    messages = requests[0]["input"]
    assert [message["role"] for message in messages] == ["system", "user", "assistant", "user"]
    assert "Jira assigns issue keys." in messages[0]["content"]
    assert "from its linked requirements and the actual project design" in messages[0]["content"]
    sample, answer, submitted = [json.loads(message["content"]) for message in messages[1:]]
    assert "flower" in sample["reference_project_brief"].casefold()
    assert all(not task["summary"].startswith("FS-") for story in answer["stories"] for task in story["tasks"])
    assert {task["workstream"] for story in answer["stories"] for task in story["tasks"]} >= {
        "frontend", "backend", "database", "deployment", "testing",
    }
    assert submitted["requirement_catalog"] == [item.model_dump() for item in plan.requirement_catalog]
    assert [item.id for item in plan.requirement_catalog] == ["FR-01"]
    assert plan.stories[0].summary == "Holiday closures on the storefront — [Frontend] Display a holiday closure banner"
    assert {task.workstream for story in plan.stories for task in story.tasks} == {"frontend"}


@pytest.mark.parametrize("objective", [None, "Deliver the requested product: HI please create a website for my candle shop"])
def test_local_planner_names_the_storefront_and_stories_from_approved_scope(objective: str | None) -> None:
    criterion = "The application must meet this requirement: Customers can browse the candle catalog."
    plan = jira_plan_generator.LocalJiraPlanGenerator().generate(
        idea="HI please create a website for my candle shop",
        requirements={
            "product_objective": objective,
            "functional_requirements": ["Customers can browse the candle catalog."],
            "acceptance_criteria": [criterion],
        },
        design={"pages": [{"title": "Home"}, {"title": "Shop"}]},
    )

    assert plan.epic_summary == "Launch the candle shop storefront"
    assert {story.summary for story in plan.stories} == {
        "Candle shop storefront — [Frontend] Build Home and Shop pages",
        "Candle shop storefront — [Product] Browse the candle catalog",
        "Candle shop storefront — [Testing] Verify customers can browse the candle catalog",
    }
    assert any(requirement.text == criterion for requirement in plan.requirement_catalog)


def test_local_task_titles_use_the_approved_project_deliverables() -> None:
    plan = jira_plan_generator.LocalJiraPlanGenerator().generate(
        idea="Build a public library portal",
        requirements={
            "functional_requirements": [
                "Library members can renew book loans.",
                "[Backend] Validate ISBNs before saving library records.",
                "FAQ",
            ],
            "acceptance_criteria": ["The application must meet this requirement: Members can renew loans."],
            "constraints": ["Online payments are not included in the MVP."],
        },
        design={"pages": [{"id": "my-loans", "title": "My Loans", "purpose": "List active book loans."}]},
    )
    titles = {tuple(task.requirement_ids): task.summary for story in plan.stories for task in story.tasks}
    assert titles == {
        ("FR-01",): "Enable library members to renew book loans",
        ("FR-02",): "Validate ISBNs before saving library records",
        ("FR-03",): "Implement FAQ",
        ("AC-01",): "Verify members can renew loans",
        ("CON-01",): "Keep online payments out of the MVP",
        ("DES-01",): "Build the My Loans page",
    }


def test_local_planner_preserves_an_explicit_epic_title() -> None:
    plan = jira_plan_generator.LocalJiraPlanGenerator().generate(
        idea="Please build a way to reserve bouquet pickups",
        requirements={"product_objective": "Enable same-day pickup at Bloom Room"},
        design={},
    )

    assert plan.epic_summary == "Enable same-day pickup at Bloom Room"
    revised = jira_plan_generator.revise_local_plan(plan, "Epic title: Introduce Bloom Room pickup reservations")
    assert revised.epic_summary == "Introduce Bloom Room pickup reservations"
    assert revised.stories[0].summary == "Bloom Room pickup reservations — [Product] Build a way to reserve bouquet pickups"
    assert revised.stories[0].model_dump(exclude={"summary"}) == plan.stories[0].model_dump(exclude={"summary"})


def test_planning_note_keeps_an_existing_unscoped_story_summary() -> None:
    plan = JiraPlan.model_validate(DEMO_PLAN)
    revised = jira_plan_generator.revise_local_plan(plan, "Planning note: Schedule after the holiday.")
    assert revised.stories == plan.stories
    renamed = jira_plan_generator.revise_local_plan(revised, "Epic title: Publish holiday opening hours")
    assert renamed.stories[0].summary == "Holiday opening hours — [Frontend] Display a holiday closure banner"


def test_local_planner_limits_long_epic_scopes_and_story_summaries() -> None:
    plan = jira_plan_generator.LocalJiraPlanGenerator().generate(
        idea="Build a candle catalog",
        requirements={
            "product_objective": "Launch the candle shop storefront with " + "custom gift products " * 6,
            "functional_requirements": ["[Frontend] Build a candle catalog with " + "seasonal gifts " * 12],
        },
        design={},
    )

    summary = plan.stories[0].summary
    scope, feature = summary.split(" — ", 1)
    assert scope.startswith("Candle shop storefront")
    assert len(scope) <= 48
    assert feature.startswith("[Frontend] Build a candle catalog")
    assert summary.endswith("…")
    assert len(summary) <= 180


def test_local_planner_keeps_large_approved_scope_and_all_applicable_workstreams() -> None:
    requirements = {
        "functional_requirements": [
            "[Frontend] Display open pickup slots at checkout.",
            "[Backend] Expose a pickup reservation API.",
            "[Database] Prevent double booking with a uniqueness constraint.",
        ],
        "non_functional_requirements": ["[Deployment] Release the approved checkout change to staging."],
        "acceptance_criteria": ["[Testing] Verify that two concurrent requests cannot book the same slot."],
        "constraints": ["Keep payment at pickup."],
    }
    design = {"pages": [{"title": f"Page {index}"} for index in range(1, 14)]}
    plan = jira_plan_generator.LocalJiraPlanGenerator().generate(
        idea="Reserve a flower pickup slot", requirements=requirements, design=design,
    )
    tasks = [task for story in plan.stories for task in story.tasks]
    assert {task.workstream for task in tasks} == {
        "frontend", "backend", "database", "deployment", "testing", "other",
    }
    assert {reference for task in tasks for reference in task.requirement_ids} == {
        reference.id for reference in plan.requirement_catalog
    }
    grouped_pages = next(task for task in tasks if set(task.requirement_ids) == {"DES-03", "DES-04", "DES-05"})
    assert grouped_pages.summary == "Build the Page 3 and Page 4 pages"
    assert all(reference in grouped_pages.description for reference in grouped_pages.requirement_ids)
    assert {story.summary for story in plan.stories} == {
        "Flower pickup slot — [Frontend] Display open pickup slots at checkout",
        "Flower pickup slot — [Backend] Expose a pickup reservation API",
        "Flower pickup slot — [Database] Prevent double booking with a uniqueness constraint",
        "Flower pickup slot — [Deployment] Release the approved checkout change to staging",
        "Flower pickup slot — [Testing] Verify that two concurrent requests cannot book the same slot",
        "Flower pickup slot — [Product] Keep payment at pickup",
    }

    deployment = next(task for task in tasks if task.workstream == "deployment")
    deployment.workstream = "testing"
    with pytest.raises(JiraCoverageError, match=r"NFR-01 \(deployment\)"):
        validate_jira_coverage(plan, plan.requirement_catalog)


def test_demo_reports_unavailable_prompt_before_calling_openai(
    demo_client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(jira_plan_generator, "JIRA_DRAFT_PROMPT_PATH", tmp_path / "missing.md")
    with _mock_openai(monkeypatch, DEMO_PLAN) as requests:
        response = demo_client.post(DEMO_URL, json={
            "idea": DEMO_IDEA,
            "requirements": [DEMO_REQUIREMENT],
        })

    assert response.status_code == 503, response.text
    assert "prompt" in response.json()["detail"].lower()
    assert requests == []


def test_demo_reports_model_output_that_fails_schema_validation(
    demo_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _mock_openai(monkeypatch, {**DEMO_PLAN, "stories": []}) as requests:
        response = demo_client.post(DEMO_URL, json={
            "idea": DEMO_IDEA,
            "requirements": [DEMO_REQUIREMENT],
        })

    assert response.status_code == 502, response.text
    assert "jira" in response.json()["detail"].lower()
    assert len(requests) == 1


def test_demo_rejects_an_incomplete_response_even_with_valid_plan_text(
    demo_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _mock_openai(monkeypatch, DEMO_PLAN, status="incomplete") as requests:
        response = demo_client.post(DEMO_URL, json={
            "idea": DEMO_IDEA,
            "requirements": [DEMO_REQUIREMENT],
        })

    assert response.status_code == 502, response.text
    assert "complete" in response.json()["detail"].lower()
    assert len(requests) == 1
