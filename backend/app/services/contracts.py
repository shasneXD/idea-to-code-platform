from __future__ import annotations

from typing import Any, Protocol


class JiraService(Protocol):
    async def create_issue(
        self, *, project_key: str, issue_type: str, fields: dict[str, Any], operation_key: str
    ) -> dict[str, Any]: ...

    async def get_issue(self, issue_key: str) -> dict[str, Any]: ...

    async def update_issue(self, issue_key: str, fields: dict[str, Any]) -> dict[str, Any]: ...


class GitHubService(Protocol):
    async def ensure_repository(self, *, owner: str, name: str, private: bool) -> dict[str, Any]: ...

    async def inspect_files(self, *, repository: str, reference: str) -> list[dict[str, str]]: ...

    async def publish_changes(
        self, *, repository: str, branch: str, files: list[dict[str, str]], operation_key: str
    ) -> dict[str, Any]: ...

    async def create_pull_request(
        self, *, repository: str, branch: str, title: str, body: str
    ) -> dict[str, Any]: ...

    async def read_checks(self, *, repository: str, reference: str) -> dict[str, Any]: ...


class ExecutionService(Protocol):
    async def run_checks(
        self, *, workspace_id: str, commands: list[str], timeout_seconds: int
    ) -> dict[str, Any]: ...


class DeploymentService(Protocol):
    async def deploy(self, *, repository: str, reference: str, operation_key: str) -> dict[str, Any]: ...

    async def get_deployment(self, deployment_id: str) -> dict[str, Any]: ...

    async def health_check(self, url: str) -> dict[str, Any]: ...
