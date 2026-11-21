from __future__ import annotations

import json

import httpx

from app.config import Settings
from app.services.jira_client import JiraRestClient
from app.workflow.jira_plan import EngineeringTask, JiraPlan, UserStory


def _plan() -> JiraPlan:
    return JiraPlan(
        epic_summary="Build the Bloom Room shop website",
        epic_description="Approved flower shop storefront.",
        stories=[
            UserStory(
                summary="Browse the available flower arrangements",
                description="Show the approved product catalog.",
                acceptance_criteria=["Visitors can browse arrangements."],
                tasks=[
                    EngineeringTask(
                        summary="Implement the responsive catalog page",
                        description="Render product cards on mobile and desktop.",
                        acceptance_criteria=["Catalog cards reflow at mobile widths."],
                    )
                ],
            )
        ],
    )


def test_empty_jira_url_and_project_use_connected_sample_defaults() -> None:
    config = Settings(_env_file=None, jira_base_url="", jira_project_key="")
    assert config.jira_base_url == "https://snehaworkmail1998.atlassian.net"
    assert config.jira_project_key == "SCRUM"
    assert config.jira_issue_type_task == "Subtask"


def test_jira_plan_creation_is_hierarchical_and_idempotent() -> None:
    stored: list[dict] = []
    create_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal create_count
        if request.url.path == "/rest/api/3/search/jql":
            body = json.loads(request.content)
            label = body["jql"].split('labels = "')[1].split('"')[0]
            issues = [
                {"key": item["key"], "fields": {"labels": item["labels"]}}
                for item in stored
                if label in item["labels"]
            ]
            return httpx.Response(200, json={"issues": issues})
        if request.url.path == "/rest/api/3/issue":
            create_count += 1
            body = json.loads(request.content)["fields"]
            key = f"FLOWER-{create_count}"
            stored.append({"key": key, "labels": body["labels"], "fields": body})
            return httpx.Response(201, json={"key": key, "id": str(create_count)})
        return httpx.Response(404)

    config = Settings(
        jira_base_url="https://example.atlassian.net",
        jira_email="dev@example.com",
        jira_api_token="test-token",
        jira_project_key="FLOWER",
    )
    client = JiraRestClient(config, httpx.Client(transport=httpx.MockTransport(handler)))
    created = client.create_plan(run_id="workflow-123", plan=_plan())
    replayed = client.create_plan(run_id="workflow-123", plan=_plan())

    assert created["issue_count"] == 3
    assert created["epic"]["key"] == "FLOWER-1"
    assert created["stories"][0]["key"] == "FLOWER-2"
    assert created["stories"][0]["tasks"][0]["key"] == "FLOWER-3"
    assert replayed["epic"]["key"] == "FLOWER-1"
    assert create_count == 3
    assert stored[1]["fields"]["parent"] == {"key": "FLOWER-1"}
    assert stored[2]["fields"]["parent"] == {"key": "FLOWER-2"}
