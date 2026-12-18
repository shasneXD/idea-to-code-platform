from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings, settings
from app.services.jira_operations import JiraOperations, JiraOperationsError, open_jira_operations
from app.workflow.jira_plan import EngineeringTask, JiraPlan

logger = logging.getLogger(__name__)
type RunIssues = dict[str, dict[str, str | None]]
_CREATE_REJECTED_STATUSES = {400, 401, 403, 422}
_REQUIREMENT_EXCERPT_LENGTH = 160


class JiraConfigurationError(RuntimeError):
    pass


class JiraAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.issue_map: dict[str, Any] | None = None


class JiraOutcomeUnknown(JiraAPIError):
    def __init__(self, role: str) -> None:
        super().__init__(
            503,
            f"Jira creation for {role} has an unknown outcome. Retry to check Jira for the existing issue.",
            retryable=True,
        )
        self.role = role


class JiraReconciliationConflict(JiraAPIError):
    def __init__(self, role: str, description: str) -> None:
        super().__init__(409, f"Jira reconciliation for {role} needs attention. {description}")
        self.role = role


def _adf(text: str) -> dict[str, Any]:
    paragraphs = []
    for line in text.splitlines() or [""]:
        paragraphs.append(
            {"type": "paragraph", "content": [{"type": "text", "text": line}] if line else []}
        )
    return {"version": 1, "type": "doc", "content": paragraphs}


def _with_criteria(description: str, criteria: list[str]) -> str:
    return description + "\n\nAcceptance criteria:\n" + "\n".join(f"- {item}" for item in criteria)


def _task_description(task: EngineeringTask, requirement_texts: dict[str, str]) -> str:
    description = _with_criteria(task.description, task.acceptance_criteria)
    coverage: list[str] = []
    if task.workstream:
        coverage.append(f"Workstream: {task.workstream.capitalize()}")
    if task.requirement_ids:
        coverage.append("Linked requirements:")
        for requirement_id in task.requirement_ids:
            excerpt = " ".join(requirement_texts.get(requirement_id, "").split())
            if len(excerpt) > _REQUIREMENT_EXCERPT_LENGTH:
                excerpt = f"{excerpt[:_REQUIREMENT_EXCERPT_LENGTH - 1].rstrip()}…"
            coverage.append(f"- {requirement_id}: {excerpt}" if excerpt else f"- {requirement_id}")
    # Legacy task descriptions are part of existing Jira operation digests.
    return description + "\n\n" + "\n".join(coverage) if coverage else description


class JiraRestClient:
    """Create each Jira item under a durable claim and reconcile uncertain writes by label."""

    def __init__(self, config: Settings | None = None, client: httpx.Client | None = None) -> None:
        self.config = config or settings
        if not self.config.jira_configured:
            raise JiraConfigurationError(
                "Jira is not configured; set JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN, and JIRA_PROJECT_KEY."
            )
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
            client.headers.update(
                {"Accept": "application/json", "Content-Type": "application/json"}
            )

    @staticmethod
    def run_label(run_id: str) -> str:
        digest = hashlib.sha256(run_id.encode()).hexdigest()[:16]
        return f"i2c-run-{digest}"

    def _request(
        self, path: str, payload: dict[str, Any], *, expected_status: int, retry_safe: bool
    ) -> dict[str, Any]:
        for attempt in range(2 if retry_safe else 1):
            try:
                response = self.client.post(
                    f"{self.base_url}{path}", json=payload, follow_redirects=False
                )
            except httpx.TransportError as exc:
                if retry_safe and attempt == 0:
                    time.sleep(0.2)
                    continue
                logger.warning("jira_transport_failure", extra={"endpoint": path})
                raise JiraAPIError(0, "Communication with Jira failed.", retryable=True) from exc
            if retry_safe and response.status_code in {429, 502, 503, 504} and attempt == 0:
                try:
                    delay = float(response.headers.get("Retry-After", "1"))
                except ValueError:
                    delay = 1.0
                time.sleep(max(0.0, min(2.0, delay)))
                continue
            if response.status_code != expected_status:
                logger.error(
                    "jira_api_error", extra={"status_code": response.status_code, "endpoint": path}
                )
                raise JiraAPIError(
                    response.status_code,
                    f"Jira API returned HTTP {response.status_code}.",
                    retryable=response.status_code >= 500 or response.status_code == 429,
                )
            try:
                result = response.json()
                if isinstance(result, dict):
                    return result
            except ValueError:
                pass
            raise JiraAPIError(response.status_code, "Jira returned an invalid response.")
        raise AssertionError("Jira request exhausted its bounded attempts")

    def _find_run_issues(self, run_label: str) -> RunIssues:
        jql = f'project = "{self.config.jira_project_key}" AND labels = "{run_label}"'
        token: str | None = None
        preceding_tokens: set[str] = set()
        issues: RunIssues = {}
        while True:
            payload: dict[str, Any] = {
                "jql": jql,
                "maxResults": 100,
                "fields": ["labels", "parent"],
            }
            if token:
                payload["nextPageToken"] = token
            page = self._request(
                "/rest/api/3/search/jql", payload, expected_status=200, retry_safe=True
            )
            try:
                if not isinstance(page["issues"], list):
                    raise TypeError("issues must be a list")
                for issue in page["issues"]:
                    key = issue["key"]
                    fields = issue["fields"]
                    labels = fields["labels"]
                    if not isinstance(key, str) or not key or not isinstance(labels, list):
                        raise TypeError("issue key and labels are required")
                    parent = (fields.get("parent") or {}).get("key")
                    for label in labels:
                        if not isinstance(label, str):
                            raise TypeError("labels must be strings")
                        if label.startswith("i2c-item-"):
                            issues.setdefault(label.removeprefix("i2c-item-"), {})[key] = parent
            except (AttributeError, KeyError, TypeError) as exc:
                raise JiraAPIError(200, "Jira returned an invalid issue search result.") from exc
            token = page.get("nextPageToken")
            if not token:
                return issues
            if not isinstance(token, str) or token in preceding_tokens:
                raise JiraAPIError(200, "Jira returned an invalid issue search page token.")
            preceding_tokens.add(token)

    @staticmethod
    def _confirm_issue(
        operations: JiraOperations,
        run_id: str,
        role: str,
        item_digest: str,
        issue_key: str,
    ) -> str:
        try:
            confirmed = operations.confirm(run_id, role, item_digest, issue_key)
        except JiraOperationsError as exc:
            raise JiraOutcomeUnknown(role) from exc
        if not confirmed:
            raise JiraReconciliationConflict(
                role, "The recorded issue or approved content differs."
            )
        return issue_key

    @staticmethod
    def _find_matching_issue(role: str, existing: RunIssues, parent_key: str | None) -> str | None:
        matches = existing.get(role, {})
        if len(matches) > 1:
            raise JiraReconciliationConflict(role, "Several Jira issues use the same item label.")
        if not matches:
            return None
        key, found_parent = next(iter(matches.items()))
        if found_parent != parent_key:
            raise JiraReconciliationConflict(
                role, "The matching Jira issue has a different parent."
            )
        return key

    def _reconcile(
        self,
        run_id: str,
        run_label: str,
        role: str,
        item_digest: str,
        parent_key: str | None,
        operations: JiraOperations,
    ) -> str:
        recorded = operations.get(run_id, role)
        if recorded and recorded.item_digest != item_digest:
            raise JiraReconciliationConflict(role, "The previously approved item differs.")
        if recorded and recorded.issue_key:
            return recorded.issue_key
        try:
            existing = self._find_run_issues(run_label)
        except JiraAPIError as exc:
            raise JiraOutcomeUnknown(role) from exc
        issue_key = self._find_matching_issue(role, existing, parent_key)
        if not issue_key:
            # A concurrent creator can confirm the issue before Jira indexes it.
            recorded = operations.get(run_id, role)
            if recorded and recorded.item_digest == item_digest and recorded.issue_key:
                return recorded.issue_key
            raise JiraOutcomeUnknown(role)
        return self._confirm_issue(operations, run_id, role, item_digest, issue_key)

    def _ensure_issue(
        self,
        *,
        operations: JiraOperations,
        run_id: str,
        role: str,
        project_key: str,
        issue_type: str,
        summary: str,
        description: str,
        run_label: str,
        previous_issues: Callable[[], RunIssues],
        legacy_reconcile_only: bool,
        parent_key: str | None = None,
    ) -> dict[str, str]:
        fields: dict[str, Any] = {
            "project": {"key": project_key},
            "issuetype": {"name": issue_type},
            "summary": summary,
            "description": _adf(description),
            "labels": [run_label, f"i2c-item-{role}"],
        }
        if parent_key:
            fields["parent"] = {"key": parent_key}
        # Keep the approved content and destination stable while allowing an
        # administrator to correct Jira's issue type mapping after a rejection.
        item_digest = hashlib.sha256(
            json.dumps([self.base_url, project_key, summary, description, parent_key]).encode()
        ).hexdigest()
        recorded = operations.get(run_id, role)
        if recorded and recorded.item_digest != item_digest:
            raise JiraReconciliationConflict(role, "The previously approved item differs.")
        if recorded and recorded.issue_key:
            return {"key": recorded.issue_key, "summary": summary}
        if recorded and recorded.status == "outcome_unknown":
            issue_key = self._reconcile(
                run_id, run_label, role, item_digest, parent_key, operations
            )
            return {"key": issue_key, "summary": summary}

        # Legacy runs may already have labeled issues without local operation records.
        existing = self._find_matching_issue(role, previous_issues(), parent_key)
        if existing:
            issue_key = self._confirm_issue(operations, run_id, role, item_digest, existing)
        elif not operations.claim(run_id, role, item_digest):
            issue_key = self._reconcile(
                run_id, run_label, role, item_digest, parent_key, operations
            )
        elif legacy_reconcile_only:
            # The older deployment may have created the issue before a claim existed.
            raise JiraOutcomeUnknown(role)
        else:
            try:
                created = self._request(
                    "/rest/api/3/issue", {"fields": fields}, expected_status=201, retry_safe=False
                )
                created_key = created.get("key")
                if not isinstance(created_key, str) or not created_key:
                    raise JiraAPIError(201, "Jira did not return an issue key.")
                issue_key = created_key
            except JiraAPIError as exc:
                # Only explicit request rejections release a claim. Transport errors and
                # transient responses can occur after Jira committed the issue.
                if exc.status_code in _CREATE_REJECTED_STATUSES:
                    operations.reject(run_id, role, item_digest)
                    raise
                try:
                    issue_key = self._reconcile(
                        run_id, run_label, role, item_digest, parent_key, operations
                    )
                except JiraOutcomeUnknown as outcome:
                    raise outcome from exc
            else:
                self._confirm_issue(operations, run_id, role, item_digest, issue_key)
                logger.info("jira_issue_created", extra={"issue_key": issue_key, "role": role})
        return {"key": issue_key, "summary": summary}

    def create_plan(
        self, *, run_id: str, plan: JiraPlan, legacy_reconcile_only: bool = False
    ) -> dict[str, Any]:
        project_key = self.config.jira_project_key
        if not project_key:
            raise JiraConfigurationError("JIRA_PROJECT_KEY is not configured.")
        requirement_texts = {
            item.id: item.text
            for item in plan.requirement_catalog
            if not item.source.startswith("design.") or item.source == "design.summary"
        }
        run_label = self.run_label(run_id)
        issue_map: dict[str, Any] = {
            "project_key": project_key,
            "run_label": run_label,
            "stories": [],
            "issue_count": 0,
            "jira_base_url": self.base_url,
        }
        try:
            with open_jira_operations(self.config) as operations:
                earlier_issues: RunIssues | None = None

                def previous_issues() -> RunIssues:
                    nonlocal earlier_issues
                    if earlier_issues is None:
                        earlier_issues = self._find_run_issues(run_label)
                    return earlier_issues

                def ensure(
                    role: str,
                    issue_type: str,
                    summary: str,
                    description: str,
                    parent_key: str | None = None,
                ) -> dict[str, str]:
                    issue = self._ensure_issue(
                        operations=operations,
                        run_id=run_id,
                        role=role,
                        project_key=project_key,
                        issue_type=issue_type,
                        summary=summary,
                        description=description,
                        run_label=run_label,
                        previous_issues=previous_issues,
                        legacy_reconcile_only=legacy_reconcile_only,
                        parent_key=parent_key,
                    )
                    issue_map["issue_count"] += 1
                    return issue

                epic = ensure(
                    "epic",
                    self.config.jira_issue_type_epic,
                    plan.epic_summary,
                    plan.epic_description,
                )
                issue_map["epic"] = epic
                for story_index, story in enumerate(plan.stories, 1):
                    story_role = f"story-{story_index:02d}"
                    story_issue = ensure(
                        story_role,
                        self.config.jira_issue_type_story,
                        story.summary,
                        _with_criteria(story.description, story.acceptance_criteria),
                        epic["key"],
                    )
                    tasks: list[dict[str, str]] = []
                    issue_map["stories"].append({**story_issue, "tasks": tasks})
                    for task_index, task in enumerate(story.tasks, 1):
                        tasks.append(
                            ensure(
                                f"{story_role}-task-{task_index:02d}",
                                self.config.jira_issue_type_task,
                                task.summary,
                                _task_description(task, requirement_texts),
                                story_issue["key"],
                            )
                        )
        except JiraAPIError as exc:
            exc.issue_map = issue_map
            raise
        except JiraOperationsError as exc:
            error = JiraAPIError(503, "The Jira operation records are unavailable.", retryable=True)
            error.issue_map = issue_map
            raise error from exc
        return issue_map
