"""Associate acceptance criteria with the evidence the verifier actually collected."""
from __future__ import annotations

from pathlib import PurePosixPath

from app.services.wordpress import COMMERCE_CHECK

MISSING_SOURCE = "The source evidence is missing or references an unavailable path."
PROJECT_TEST_SUITE_ID = "project:test-suite"
LOCAL_PREVIEW_ID = "wordpress:local-preview"
COMMERCE_EVIDENCE_IDS = {
    "woocommerce_cart_totals": "woocommerce:cart-totals",
    "woocommerce_variation_stock": "woocommerce:variation-stock",
}
_COMMERCE_FACTS = {
    "woocommerce_cart_totals": "The WooCommerce Store API changed the variation quantity from 1 to 2. The line and cart totals were both 20.",
    "woocommerce_variation_stock": "The saved order contained two units. Variation stock went from 5 to 3 on processing and stayed at 3 on completion.",
}


def safe_source_path(path: str) -> bool:
    relative = PurePosixPath(path)
    return (
        bool(relative.parts) and not relative.is_absolute()
        and "\\" not in path and all(ord(char) >= 32 for char in path)
        and relative.as_posix() == path and all(not part.startswith(".") for part in relative.parts)
    )


def approved_source_paths(row: dict) -> set[str]:
    paths = row.get("source_paths", [])
    if not isinstance(paths, list) or not paths or any(not isinstance(path, str) or not safe_source_path(path) for path in paths):
        return set()
    return set(paths)


def valid_evidence_check_id(evidence_type: str, check_id: str) -> bool:
    if evidence_type == "local_preview":
        return check_id == LOCAL_PREVIEW_ID
    if evidence_type in COMMERCE_EVIDENCE_IDS:
        return check_id == COMMERCE_EVIDENCE_IDS[evidence_type]
    if evidence_type != "test_suite":
        return False
    if check_id == PROJECT_TEST_SUITE_ID:
        return True
    for prefix in ("pytest:", "npm:test:"):
        if check_id.startswith(prefix):
            directory = check_id.removeprefix(prefix)
            return directory == "." or safe_source_path(directory)
    return False


def assessment_key(row: dict) -> tuple[str, str]:
    return row["jira_task_key"], row.get("criterion_id") or row["criterion"]


def assess_planned_evidence(row: dict, checks: list[dict], preview: dict | None = None) -> dict | None:
    """Evaluate only the evidence type selected in the approved Jira plan."""
    evidence_type = row["evidence_type"]
    result = {**row, "status": "unclear", "evidence_paths": [], "evidence_checks": []}
    if evidence_type == "source":
        return None
    if evidence_type == "manual":
        return {**result, "explanation": f"Human confirmation is required for {row['target']}."}
    check_id = row.get("check_id")
    if not isinstance(check_id, str) or not valid_evidence_check_id(evidence_type, check_id):
        return {**result, "explanation": "The approved criterion does not identify a compatible verification check."}
    if digest := row.get("workspace_digest"):
        checks = [check for check in checks if check.get("workspace_digest") == digest]
    if evidence_type == "test_suite":
        tests = [
            check for check in checks
            if check.get("kind") == "test" and check.get("status") != "skipped" and check.get("check_id")
            and (check_id == PROJECT_TEST_SUITE_ID or check.get("check_id") == check_id)
        ]
        if check_id != PROJECT_TEST_SUITE_ID and len(tests) != 1:
            return {**result, "explanation": f"No unique recorded test matches the approved check {check_id}."}
        names = [check["name"] for check in tests if check.get("exit_code") is not None]
        if any(check.get("status") == "failed" and check.get("exit_code") not in (None, 0) for check in tests):
            result["status"] = "not_met"
        elif tests and all(check.get("status") == "passed" and check.get("exit_code") == 0 for check in tests):
            result["status"] = "met"
        return {**result, "evidence_checks": names, "explanation": ", ".join(
            f"{check['name']} ({check['status']})" for check in tests
        ) or "No executed project test suite was recorded."}
    if evidence_type in _COMMERCE_FACTS:
        passed = any(check.get("name") == COMMERCE_CHECK and check.get("kind") == "integration"
                     and check_id in check.get("observations", [])
                     and check.get("status") == "passed" and check.get("exit_code") == 0 for check in checks)
        if passed:
            return {**result, "status": "met", "evidence_checks": [COMMERCE_CHECK],
                    "explanation": _COMMERCE_FACTS[evidence_type]}
        return {**result, "explanation": "A passing WooCommerce integration check has not established this outcome."}
    if evidence_type == "local_preview":
        if preview and preview.get("check_id") == check_id and preview.get("workspace_digest") == row.get("workspace_digest") and row.get("workspace_digest"):
            return {**result, "status": "met", "evidence_checks": ["Local WordPress preview"],
                    "explanation": f"The saved theme returned its homepage at {preview['url']} on {preview['verified_at']}."}
        return {**result, "explanation": "Verify the running local WordPress preview to establish this outcome."}
    return result


def link_runtime_evidence(rows: list[dict], checks: list[dict], preview: dict | None = None) -> list[dict]:
    """Refresh typed evidence while preserving saved legacy assessments."""
    return [
        (assess_planned_evidence(row, checks, preview) or row) if row.get("evidence_type") else row
        for row in rows
    ]


def resolve_source_paths(citations: list[str], known_paths: set[str]) -> tuple[list[str], bool]:
    """A relative suffix is usable only when it identifies one supplied source file."""
    resolved = []
    complete = True
    for citation in citations:
        path = citation.strip().removeprefix("./")
        if not path or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
            complete = False
            continue
        matches = [path] if path in known_paths else [p for p in known_paths if p.endswith("/" + path)]
        if len(matches) != 1:
            complete = False
        elif matches[0] not in resolved:
            resolved.append(matches[0])
    return resolved, complete


def missing_source_rows(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row.get("status") == "unclear" and row.get("evidence_type") == "source"
            and approved_source_paths(row) and row.get("explanation", "").startswith(MISSING_SOURCE)]


def verification_status(
    test_status: str, review_status: str | None, rows: list[dict], workspace_digest: str | None = None,
) -> str:
    statuses = {row.get("status") for row in rows}
    if test_status == "failed" or "not_met" in statuses:
        return "failed"
    if test_status != "passed" or review_status != "reviewed" or not rows or statuses != {"met"}:
        return "needs_human"
    if not workspace_digest or any(row.get("workspace_digest") != workspace_digest for row in rows):
        return "needs_human"
    if any(not _has_recorded_proof(row) for row in rows):
        return "needs_human"
    return "passed"


def _has_recorded_proof(row: dict) -> bool:
    if not row.get("criterion_id"):
        return False
    evidence_type = row.get("evidence_type")
    if evidence_type == "source":
        approved = approved_source_paths(row)
        snippets = row.get("evidence_snippets", [])
        return bool(snippets and approved and all(snippet["path"] in approved for snippet in snippets))
    if evidence_type in {"test_suite", "local_preview", *_COMMERCE_FACTS}:
        check_id = row.get("check_id")
        return bool(row.get("evidence_checks") and isinstance(check_id, str) and valid_evidence_check_id(evidence_type, check_id))
    return False
