from __future__ import annotations

import json
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from threading import Barrier, Event, Lock

import httpx
import pytest
from app.config import Settings
from app.services.jira_client import (
    JiraAPIError,
    JiraOutcomeUnknown,
    JiraReconciliationConflict,
    JiraRestClient,
)
from app.services.jira_operations import open_jira_operations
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


class FakeJira:
    def __init__(self, storage: Path) -> None:
        self.config = Settings(
            _env_file=None,
            checkpoint_backend="sqlite",
            checkpoint_sqlite_path=str(storage),
            jira_base_url="https://example.atlassian.net",
            jira_email="dev@example.com",
            jira_api_token="test-token",
            jira_project_key="FLOWER",
        )
        self.stored: dict[str, dict] = {}
        self.posts: Counter[str] = Counter()
        self.hidden: set[str] = set()
        self.drop_response_for: str | None = None
        self.unknown_http_status: int | None = None
        self.reject_once_for: str | None = None
        self.block_before_storing: str | None = None
        self.received_blocked_post = Event()
        self.resume_blocked_post = Event()
        self.fail_search = False
        self.initial_search_barrier: Barrier | None = None
        self.search_count = 0
        self.lock = Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/rest/api/3/search/jql":
            if self.fail_search:
                raise AssertionError("a fully confirmed replay should not contact Jira search")
            label = body["jql"].split('labels = "')[1].split('"')[0]
            with self.lock:
                self.search_count += 1
                search_count = self.search_count
                issues = [
                    item
                    for role, item in self.stored.items()
                    if role not in self.hidden and label in item["fields"]["labels"]
                ]
            if self.initial_search_barrier is not None and search_count <= 2:
                self.initial_search_barrier.wait(5)
            return httpx.Response(200, json={"issues": issues})
        if request.url.path != "/rest/api/3/issue":
            return httpx.Response(404)
        fields = body["fields"]
        role = fields["labels"][1].removeprefix("i2c-item-")
        with self.lock:
            self.posts[role] += 1
            if self.reject_once_for == role:
                self.reject_once_for = None
                return httpx.Response(400, json={"errorMessages": ["field rejected"]})
        if self.block_before_storing == role:
            self.received_blocked_post.set()
            assert self.resume_blocked_post.wait(5)
        with self.lock:
            key = f"FLOWER-{len(self.stored) + 1}"
            assert role not in self.stored, f"duplicate Jira issue for {role}"
            self.stored[role] = {"key": key, "fields": fields}
        if self.drop_response_for == role:
            if self.unknown_http_status:
                return httpx.Response(self.unknown_http_status)
            raise httpx.ReadTimeout("fake Jira stored the issue and dropped its response")
        return httpx.Response(201, json={"key": key})

    def create(self, plan: JiraPlan | None = None, *, legacy_reconcile_only: bool = False) -> dict:
        with httpx.Client(transport=httpx.MockTransport(self)) as http:
            client = JiraRestClient(self.config, http)
            return client.create_plan(
                run_id="workflow-123",
                plan=plan or _plan(),
                legacy_reconcile_only=legacy_reconcile_only,
            )


def test_jira_plan_creation_is_hierarchical_and_idempotent(tmp_path: Path) -> None:
    jira = FakeJira(tmp_path / "operations.sqlite")
    created = jira.create()
    jira.fail_search = True
    replayed = jira.create()

    assert created["issue_count"] == 3
    assert created["epic"]["key"] == "FLOWER-1"
    assert created["stories"][0]["key"] == "FLOWER-2"
    assert created["stories"][0]["tasks"][0]["key"] == "FLOWER-3"
    assert replayed == created
    assert jira.posts == {"epic": 1, "story-01": 1, "story-01-task-01": 1}
    assert jira.stored["story-01"]["fields"]["parent"] == {"key": "FLOWER-1"}
    assert jira.stored["story-01-task-01"]["fields"]["parent"] == {"key": "FLOWER-2"}


@pytest.mark.parametrize("http_status", [None, 502, 429])
def test_lost_create_response_is_reconciled_before_creating_children(
    tmp_path: Path,
    http_status: int | None,
) -> None:
    jira = FakeJira(tmp_path / "operations.sqlite")
    jira.drop_response_for = "story-01"
    jira.unknown_http_status = http_status

    created = jira.create()

    assert created["stories"][0]["key"] == "FLOWER-2"
    assert jira.posts == {"epic": 1, "story-01": 1, "story-01-task-01": 1}
    assert jira.stored["story-01-task-01"]["fields"]["parent"] == {"key": "FLOWER-2"}


def test_partial_create_waits_for_search_visibility_after_restart(tmp_path: Path) -> None:
    jira = FakeJira(tmp_path / "operations.sqlite")
    jira.drop_response_for = "story-01"
    jira.hidden.add("story-01")

    for _ in range(2):
        with pytest.raises(JiraOutcomeUnknown) as failure:
            jira.create()
        assert failure.value.issue_map["issue_count"] == 1
        assert failure.value.issue_map["epic"]["key"] == "FLOWER-1"
        assert failure.value.issue_map["stories"] == []
        assert jira.posts == {"epic": 1, "story-01": 1}
    with open_jira_operations(jira.config) as operations:
        assert operations.get("workflow-123", "story-01").status == "outcome_unknown"

    jira.hidden.clear()
    recovered = jira.create()

    assert recovered["issue_count"] == 3
    assert recovered["stories"][0]["key"] == "FLOWER-2"
    assert jira.posts == {"epic": 1, "story-01": 1, "story-01-task-01": 1}
    assert jira.stored["story-01-task-01"]["fields"]["parent"] == {"key": "FLOWER-2"}


def test_concurrent_retries_share_a_single_new_create_claim(tmp_path: Path) -> None:
    jira = FakeJira(tmp_path / "operations.sqlite")
    jira.drop_response_for = "story-01"
    jira.hidden.add("story-01")
    with pytest.raises(JiraOutcomeUnknown):
        jira.create()

    jira.hidden.clear()
    jira.block_before_storing = "story-01-task-01"
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(jira.create)
        try:
            assert jira.received_blocked_post.wait(5)
            competing = executor.submit(jira.create)
            with pytest.raises(JiraOutcomeUnknown) as failure:
                competing.result(timeout=3)
            assert failure.value.role == "story-01-task-01"
            assert failure.value.issue_map["stories"][0]["key"] == "FLOWER-2"
            assert jira.posts["story-01-task-01"] == 1
        finally:
            jira.resume_blocked_post.set()
        assert first.result(timeout=3)["issue_count"] == 3
    assert jira.create()["issue_count"] == 3
    assert jira.posts == {"epic": 1, "story-01": 1, "story-01-task-01": 1}


def test_concurrent_initial_creates_cannot_both_claim_an_absent_epic(tmp_path: Path) -> None:
    jira = FakeJira(tmp_path / "operations.sqlite")
    jira.initial_search_barrier = Barrier(2)
    jira.block_before_storing = "epic"

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(jira.create), executor.submit(jira.create)]
        try:
            assert jira.received_blocked_post.wait(5)
            finished, pending = wait(futures, timeout=3, return_when=FIRST_COMPLETED)
            assert len(finished) == len(pending) == 1
            with pytest.raises(JiraOutcomeUnknown) as failure:
                finished.pop().result()
            assert failure.value.role == "epic"
            assert jira.posts == {"epic": 1}
        finally:
            jira.resume_blocked_post.set()
        assert pending.pop().result(timeout=3)["issue_count"] == 3
    assert jira.posts == {"epic": 1, "story-01": 1, "story-01-task-01": 1}


def test_explicit_jira_rejection_can_retry_without_recreating_the_epic(tmp_path: Path) -> None:
    jira = FakeJira(tmp_path / "operations.sqlite")
    jira.reject_once_for = "story-01"

    with pytest.raises(JiraAPIError) as failure:
        jira.create()
    assert not isinstance(failure.value, JiraOutcomeUnknown)
    assert failure.value.issue_map["epic"]["key"] == "FLOWER-1"

    jira.config.jira_issue_type_story = "Custom Story"

    assert jira.create()["issue_count"] == 3
    assert jira.posts == {"epic": 1, "story-01": 2, "story-01-task-01": 1}
    assert jira.stored["story-01"]["fields"]["parent"] == {"key": "FLOWER-1"}
    assert jira.stored["story-01"]["fields"]["issuetype"] == {"name": "Custom Story"}


def test_reconciliation_requires_the_original_approval_content_and_parent(tmp_path: Path) -> None:
    jira = FakeJira(tmp_path / "operations.sqlite")
    jira.drop_response_for = "story-01"
    jira.hidden.add("story-01")
    with pytest.raises(JiraOutcomeUnknown):
        jira.create()

    changed = _plan()
    changed.stories[0].summary = "Different story planned after the earlier approval"
    with pytest.raises(JiraReconciliationConflict, match="previously approved item differs"):
        jira.create(changed)

    jira.hidden.clear()
    jira.stored["story-01"]["fields"]["parent"] = {"key": "UNRELATED-1"}
    with pytest.raises(JiraReconciliationConflict, match="different parent"):
        jira.create()
    assert jira.posts == {"epic": 1, "story-01": 1}


def test_existing_labeled_issues_adopted_when_upgrading_an_old_run(tmp_path: Path) -> None:
    jira = FakeJira(tmp_path / "old.sqlite")
    created = jira.create()

    # Simulate starting the ledger-backed code with issues from an older deployment.
    jira.config.checkpoint_sqlite_path = str(tmp_path / "operations.sqlite")

    assert jira.create() == created
    assert jira.posts == {"epic": 1, "story-01": 1, "story-01-task-01": 1}


def test_legacy_recovery_only_reconciles_without_reposting_an_unindexed_issue(
    tmp_path: Path,
) -> None:
    jira = FakeJira(tmp_path / "old.sqlite")
    created = jira.create()
    # The old deployment has Jira issues without durable claims in the current database.
    jira.config.checkpoint_sqlite_path = str(tmp_path / "operations.sqlite")
    jira.hidden.add("story-01")

    with pytest.raises(JiraOutcomeUnknown) as failure:
        jira.create(legacy_reconcile_only=True)
    assert failure.value.issue_map["epic"]["key"] == "FLOWER-1"
    assert failure.value.issue_map["stories"] == []
    with pytest.raises(JiraOutcomeUnknown):
        jira.create()
    assert jira.posts == {"epic": 1, "story-01": 1, "story-01-task-01": 1}

    jira.hidden.clear()
    assert jira.create(legacy_reconcile_only=True) == created
    assert jira.posts == {"epic": 1, "story-01": 1, "story-01-task-01": 1}
