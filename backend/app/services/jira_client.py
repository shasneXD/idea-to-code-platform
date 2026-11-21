from __future__ import annotations

import hashlib
import logging
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings, settings
from app.workflow.jira_plan import JiraPlan

logger = logging.getLogger(__name__)


class JiraConfigurationError(RuntimeError):
    pass


class JiraAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


def _adf(text: str) -> dict[str, Any]:
    paragraphs = []
    for line in text.splitlines() or [""]:
        paragraphs.append({"type": "paragraph", "content": [{"type": "text", "text": line}] if line else []})
    return {"version": 1, "type": "doc", "content": paragraphs}


def _with_criteria(description: str, criteria: list[str]) -> str:
    return description + "\n\nAcceptance criteria:\n" + "\n".join(f"- {item}" for item in criteria)


class JiraRestClient:
    """Small Jira Cloud REST client with bounded retry and run-scoped idempotency labels."""

    def __init__(self, config: Settings | None = None, client: httpx.Client | None = None) -> None:
        self.config = config or settings
        if not self.config.jira_configured:
            raise JiraConfigurationError("Jira is not configured; set JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN, and JIRA_PROJECT_KEY.")
        assert self.config.jira_base_url and self.config.jira_email and self.config.jira_api_token
        parsed = urlparse(self.config.jira_base_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise JiraConfigurationError("JIRA_BASE_URL must be an HTTPS Jira Cloud site URL.")
        self.base_url = self.config.jira_base_url.rstrip("/")
        self.client = client or httpx.Client(
            auth=(self.config.jira_email, self.config.jira_api_token),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=httpx.Timeout(20.0, connect=8.0),
        )
        if client is not None:
            client.auth = (self.config.jira_email, self.config.jira_api_token)
            client.headers.update({"Accept": "application/json", "Content-Type": "application/json"})

    @staticmethod
    def run_label(run_id: str) -> str:
        digest = hashlib.sha256(run_id.encode()).hexdigest()[:16]
        return f"i2c-run-{digest}"

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        for attempt in range(2):
            try:
                response = self.client.request(method, f"{self.base_url}{path}", **kwargs)
            except httpx.TransportError as exc:
                if attempt == 0:
                    time.sleep(0.2)
                    continue
                logger.exception("jira_transport_failure", extra={"endpoint": path})
                raise JiraAPIError(0, "Jira could not be reached after one retry.", retryable=True) from exc
            if response.status_code in {429, 502, 503, 504} and attempt == 0:
                time.sleep(min(float(response.headers.get("Retry-After", "1")), 2.0))
                continue
            if response.is_error:
                body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
                # Error responses deliberately omit raw server payloads to avoid leaking request or account data.
                logger.error("jira_api_error", extra={"status_code": response.status_code, "endpoint": path})
                raise JiraAPIError(
                    response.status_code,
                    f"Jira API returned HTTP {response.status_code}: {', '.join(body.get('errorMessages', [])) or 'request rejected'}.",
                    retryable=response.status_code >= 500 or response.status_code == 429,
                )
            if response.status_code == 204 or not response.content:
                return {}
            return response.json()
        raise JiraAPIError(503, "Jira request failed after one retry.", retryable=True)

    def _find_run_issues(self, run_label: str) -> dict[str, str]:
        jql = f'project = "{self.config.jira_project_key}" AND labels = "{run_label}"'
        token: str | None = None
        issues: dict[str, str] = {}
        while True:
            payload: dict[str, Any] = {"jql": jql, "maxResults": 100, "fields": ["labels", "summary"]}
            if token:
                payload["nextPageToken"] = token
            page = self._request("POST", "/rest/api/3/search/jql", json=payload)
            for issue in page.get("issues", []):
                for label in issue.get("fields", {}).get("labels", []):
                    if label.startswith("i2c-item-"):
                        issues[label.removeprefix("i2c-item-")] = issue["key"]
            token = page.get("nextPageToken")
            if not token:
                return issues

    def _ensure_issue(
        self,
        *,
        role: str,
        project_key: str,
        issue_type: str,
        summary: str,
        description: str,
        run_label: str,
        existing: dict[str, str],
        parent_key: str | None = None,
    ) -> dict[str, str]:
        if role in existing:
            return {"key": existing[role], "summary": summary}
        fields: dict[str, Any] = {
            "project": {"key": project_key},
            "issuetype": {"name": issue_type},
            "summary": summary,
            "description": _adf(description),
            "labels": [run_label, f"i2c-item-{role}"],
        }
        if parent_key:
            fields["parent"] = {"key": parent_key}
        created = self._request("POST", "/rest/api/3/issue", json={"fields": fields})
        issue_key = str(created["key"])
        existing[role] = issue_key
        logger.info("jira_issue_created", extra={"issue_key": issue_key, "role": role})
        return {"key": issue_key, "summary": summary}

    def create_plan(self, *, run_id: str, plan: JiraPlan) -> dict[str, Any]:
        project_key = self.config.jira_project_key
        if not project_key:
            raise JiraConfigurationError("JIRA_PROJECT_KEY is not configured.")
        run_label = self.run_label(run_id)
        existing = self._find_run_issues(run_label)
        epic = self._ensure_issue(
            role="epic",
            project_key=project_key,
            issue_type=self.config.jira_issue_type_epic,
            summary=plan.epic_summary,
            description=plan.epic_description,
            run_label=run_label,
            existing=existing,
        )
        stories: list[dict[str, Any]] = []
        for story_index, story in enumerate(plan.stories, 1):
            story_role = f"story-{story_index:02d}"
            story_issue = self._ensure_issue(
                role=story_role,
                project_key=project_key,
                issue_type=self.config.jira_issue_type_story,
                summary=story.summary,
                description=_with_criteria(story.description, story.acceptance_criteria),
                run_label=run_label,
                existing=existing,
                parent_key=epic["key"],
            )
            tasks: list[dict[str, str]] = []
            for task_index, task in enumerate(story.tasks, 1):
                tasks.append(
                    self._ensure_issue(
                        role=f"{story_role}-task-{task_index:02d}",
                        project_key=project_key,
                        issue_type=self.config.jira_issue_type_task,
                        summary=task.summary,
                        description=_with_criteria(task.description, task.acceptance_criteria),
                        run_label=run_label,
                        existing=existing,
                        parent_key=story_issue["key"],
                    )
                )
            stories.append({**story_issue, "tasks": tasks})
        return {
            "project_key": project_key,
            "run_label": run_label,
            "epic": epic,
            "stories": stories,
            "issue_count": 1 + sum(1 + len(story["tasks"]) for story in stories),
            "jira_base_url": self.base_url,
        }
