"""Associate acceptance criteria with the evidence the verifier actually collected."""
from __future__ import annotations

from pathlib import PurePosixPath

from app.services.wordpress import COMMERCE_CHECK

MISSING_SOURCE = "The source evidence is missing or references an unavailable path."
_CART = "cart updates quantities and totals correctly"
_STOCK = "stock updates correctly after test order"
_GUEST = "guest checkout places order without account"
_COMMERCE_FACTS = {
    "woocommerce_cart_totals": "The WooCommerce Store API changed the variation quantity from 1 to 2. The line and cart totals were both 20.",
    "woocommerce_variation_stock": "The saved order contained two units. Variation stock went from 5 to 3 on processing and stayed at 3 on completion.",
}


def assessment_key(row: dict) -> tuple[str, str]:
    return row["jira_task_key"], row.get("criterion_id") or row["criterion"]


def assess_planned_evidence(row: dict, checks: list[dict], preview: dict | None = None) -> dict | None:
    """Evaluate only the evidence type selected in the approved Jira plan."""
    evidence_type = row["evidence_type"]
    result = {**row, "status": "unclear", "evidence_paths": [], "evidence_checks": []}
    if evidence_type == "source":
        return None
    if evidence_type == "test_suite":
        tests = [check for check in checks if check.get("kind") == "test" and check.get("status") != "skipped"]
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
                     and check.get("status") == "passed" and check.get("exit_code") == 0 for check in checks)
        if passed:
            return {**result, "status": "met", "evidence_checks": [COMMERCE_CHECK],
                    "explanation": _COMMERCE_FACTS[evidence_type]}
        return {**result, "explanation": "A passing WooCommerce integration check has not established this outcome."}
    if evidence_type == "local_preview":
        if preview:
            return {**result, "status": "met", "evidence_checks": ["Local WordPress preview"],
                    "explanation": f"The saved theme returned its homepage at {preview['url']} on {preview['verified_at']}."}
        return {**result, "explanation": "Verify the running local WordPress preview to establish this outcome."}
    return {**result, "explanation": f"Human confirmation is required for {row['target']}."}


def link_runtime_evidence(rows: list[dict], checks: list[dict], preview: dict | None = None) -> list[dict]:
    """Apply only the assertions made by the platform's WooCommerce blueprint."""
    commerce = next((c for c in checks if c.get("name") == COMMERCE_CHECK and c.get("kind") == "integration"), {})
    commerce_passed = commerce.get("status") == "passed" and commerce.get("exit_code") == 0
    facts = {
        _CART: ("met", "The WooCommerce Store API changed the selected variation’s quantity from 1 to 2. Both the line total and the cart total were 20 after the change."),
        _STOCK: ("met", "The saved order contained two units. Variation stock went from 5 to 3 on processing and stayed at 3 on completion."),
        _GUEST: ("unclear", "WooCommerce created a guest order with customer ID 0 through its order-creation API. Submitting checkout as a signed-out shopper still needs a storefront test."),
    }
    linked = []
    for row in rows:
        if row.get("evidence_type"):
            linked.append(assess_planned_evidence(row, checks, preview) or row)
            continue
        if not commerce_passed:
            linked.append(row)
            continue
        criterion = " ".join(row["criterion"].strip().rstrip(".").casefold().split())
        fact = facts.get(criterion)
        if fact is None or row.get("status") == "not_met":
            linked.append(row)
            continue
        status, explanation = fact
        linked.append({**row, "status": status, "explanation": explanation, "evidence_checks": [COMMERCE_CHECK]})
    return linked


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
    return [r for r in rows if r.get("status") == "unclear" and r.get("explanation", "").startswith(MISSING_SOURCE)]


def verification_status(test_status: str, review_status: str | None, rows: list[dict]) -> str:
    statuses = {row.get("status") for row in rows}
    if test_status == "failed" or "not_met" in statuses:
        return "failed"
    if test_status != "passed" or review_status != "reviewed" or not rows or statuses != {"met"}:
        return "needs_human"
    if any(not _has_recorded_proof(row) for row in rows):
        return "needs_human"
    return "passed"


def _has_recorded_proof(row: dict) -> bool:
    if not row.get("criterion_id"):
        return False
    evidence_type = row.get("evidence_type")
    if evidence_type == "source":
        return bool(row.get("evidence_snippets"))
    if evidence_type in {"test_suite", "local_preview", *_COMMERCE_FACTS}:
        return bool(row.get("evidence_checks"))
    return False
