"""Associate acceptance criteria with the evidence the verifier actually collected."""
from __future__ import annotations

from pathlib import PurePosixPath

from app.services.wordpress import COMMERCE_CHECK

MISSING_SOURCE = "The source evidence is missing or references an unavailable path."
_CART = "cart updates quantities and totals correctly"
_STOCK = "stock updates correctly after test order"
_GUEST = "guest checkout places order without account"


def link_runtime_evidence(rows: list[dict], checks: list[dict]) -> list[dict]:
    """Apply only the assertions made by the platform's WooCommerce blueprint."""
    commerce = next((c for c in checks if c.get("name") == COMMERCE_CHECK and c.get("kind") == "integration"), {})
    if commerce.get("status") != "passed" or commerce.get("exit_code") != 0:
        return rows
    facts = {
        _CART: ("met", "The WooCommerce Store API changed the selected variation’s quantity from 1 to 2. Both the line total and the cart total were 20 after the change."),
        _STOCK: ("met", "The saved order contained two units. Variation stock went from 5 to 3 on processing and stayed at 3 on completion."),
        _GUEST: ("unclear", "WooCommerce created a guest order with customer ID 0 through its order-creation API. Submitting checkout as a signed-out shopper still needs a storefront test."),
    }
    linked = []
    for row in rows:
        criterion = " ".join(row["criterion"].strip().rstrip(".").casefold().split())
        fact = facts.get(criterion)
        if fact is None or row.get("status") == "not_met":
            linked.append(row)
            continue
        status, explanation = fact
        if criterion == _GUEST and row.get("status") == "met" and any(
            c.get("name") != COMMERCE_CHECK and c.get("kind") in {"integration", "test", "e2e"}
            and c.get("exit_code") == 0 and c.get("status") == "passed" for c in checks
        ):
            linked.append(row)
            continue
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
    return "passed"
