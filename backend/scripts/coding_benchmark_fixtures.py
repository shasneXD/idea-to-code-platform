"""Synthetic workspaces and independent, bounded source checks for the coding benchmark."""

from __future__ import annotations

import ast
import json
import operator
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent
from typing import Any


@dataclass(frozen=True)
class BenchmarkFixture:
    name: str
    task_key: str
    summary: str
    description: str
    acceptance_criteria: tuple[str, ...]
    files: dict[str, str]
    related_paths: frozenset[str]
    reference_files: dict[str, str]
    evaluate: Callable[[Path], tuple[bool | None, str]]
    context_repair_candidate: bool = False


class UnsupportedSource(ValueError):
    pass


class IncorrectBehavior(ValueError):
    pass


_COMPARE: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}
_SAFE_METHODS: dict[str, Callable[[str], str]] = {
    "strip": str.strip,
    "lower": str.lower,
    "casefold": str.casefold,
}
_SAFE_ANNOTATIONS = {"str", "int", "bool", "None"}
_DECLARATIVE_VALUES = (str, int, bool, type(None))
_NO_RETURN = object()
_SUPPORTED_FUNCTION_SYNTAX = (
    ast.Return,
    ast.If,
    ast.Assign,
    ast.Expr,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.Store,
    ast.Tuple,
    ast.List,
    ast.Set,
    ast.IfExp,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.BinOp,
    ast.Add,
    ast.Sub,
    ast.BitOr,
    ast.Compare,
    *tuple(_COMPARE),
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.Call,
    ast.Attribute,
)


def _read(root: Path, path: str) -> str:
    source = (root / path).resolve()
    if not source.is_relative_to(root.resolve()) or not source.is_file():
        raise IncorrectBehavior(f"Missing expected file {path}.")
    with source.open("rb") as handle:
        data = handle.read(16_385)
    if len(data) > 16_384:
        raise UnsupportedSource(f"{path} exceeds the source oracle's size limit.")
    return data.decode("utf-8")


def _parse(root: Path, path: str) -> ast.Module:
    tree = ast.parse(_read(root, path), filename=path)
    if sum(1 for _ in ast.walk(tree)) > 256:
        raise UnsupportedSource(f"{path} exceeds the source oracle's syntax limit.")
    # Check compiler-level syntax without importing or running generated code.
    compile(tree, path, "exec", dont_inherit=True)
    return tree


def _value(node: ast.expr, names: dict[str, object]) -> object:
    # Model only scalar operations over checked values. Python never runs generated source.
    match node:
        case ast.Constant(value=value) if type(value) in _DECLARATIVE_VALUES:
            if (
                isinstance(value, (str, int))
                and (len(value) if isinstance(value, str) else abs(value)) > 100_000
            ):
                raise UnsupportedSource("An expression literal exceeds the oracle's limit.")
            return value
        case ast.Name(id=name) if name in names:
            return names[name]
        case ast.Tuple(elts=items):
            return tuple(_value(item, names) for item in items)
        case ast.List(elts=items):
            return [_value(item, names) for item in items]
        case ast.Set(elts=items):
            return {_value(item, names) for item in items}
        case ast.IfExp(test=test, body=yes, orelse=no):
            return _value(yes if _value(test, names) else no, names)
        case ast.UnaryOp(op=ast.Not(), operand=value):
            return not _value(value, names)
        case ast.UnaryOp(op=ast.USub(), operand=value):
            result = _value(value, names)
            if type(result) is int:
                return -result
        case ast.BinOp(left=left, op=ast.Add() | ast.Sub(), right=right):
            first, second = _value(left, names), _value(right, names)
            if type(first) is int and type(second) is int:
                return first + second if isinstance(node.op, ast.Add) else first - second
        case ast.Compare(left=left, ops=ops, comparators=rights):
            a = _value(left, names)
            for op, right in zip(ops, rights, strict=True):
                b = _value(right, names)
                compare = _COMPARE.get(type(op))
                if not compare:
                    break
                if isinstance(op, (ast.Is, ast.IsNot)) and b is not None and type(b) is not bool:
                    raise UnsupportedSource("Identity comparison is limited to None and booleans.")
                if not compare(a, b):
                    return False
                a = b
            else:
                return True
        case ast.BoolOp(op=op, values=values):
            for alternative in values:
                result = _value(alternative, names)
                if (isinstance(op, ast.And) and not result) or (isinstance(op, ast.Or) and result):
                    return result
            return result
        case ast.Call(func=ast.Attribute(value=owner, attr=method), args=[], keywords=[]):
            receiver = _value(owner, names)
            if type(receiver) is str and method in _SAFE_METHODS:
                return _SAFE_METHODS[method](receiver)
        case ast.Call(
            func=ast.Name(id="isinstance"), args=[value, ast.Name(id="str")], keywords=[]
        ):
            return isinstance(_value(value, names), str)
        case ast.Call(func=ast.Name(id=name), args=args, keywords=[]) if name in {"max", "min"}:
            if not args:
                raise IncorrectBehavior(f"{name}() requires at least one argument.")
            integers: list[int] = []
            for argument in args:
                operand = _value(argument, names)
                if type(operand) is not int:
                    break
                integers.append(operand)
            else:
                if len(integers) == 1:
                    raise IncorrectBehavior(f"{name}() cannot take a single integer argument.")
                return (max if name == "max" else min)(integers)
    raise UnsupportedSource(
        f"Expression {type(node).__name__} is outside the bounded source oracle."
    )


def _annotation(node: ast.expr | None) -> bool:
    if node is None or isinstance(node, ast.Constant) and node.value is None:
        return True
    if isinstance(node, ast.Name):
        return node.id in _SAFE_ANNOTATIONS
    return (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.BitOr)
        and _annotation(node.left)
        and _annotation(node.right)
    )


def _body(statements: list[ast.stmt], names: dict[str, object]) -> object:
    for statement in statements:
        match statement:
            case ast.Expr(value=ast.Constant(value=str())):
                continue
            case ast.Assign(targets=[ast.Name(id=target)], value=value):
                names[target] = _value(value, names)
            case ast.If(test=test, body=yes, orelse=no):
                result = _body(yes if _value(test, names) else no, names)
                if result is not _NO_RETURN:
                    return result
            case ast.Return(value=value):
                return _value(value, names) if value is not None else None
            case _:
                raise UnsupportedSource(
                    f"Statement {type(statement).__name__} is outside the source oracle."
                )
    return _NO_RETURN


def _define(
    root: Path,
    path: str,
    function: str,
    parameters: tuple[str, ...],
    constants: Mapping[str, object] | None = None,
    parameter_defaults: tuple[object, ...] = (),
) -> Callable[..., object]:
    tree = _parse(root, path)
    globals_: dict[str, object] = {}
    body: ast.FunctionDef | None = None
    predefined = constants or {}
    for statement in tree.body:
        match statement:
            case ast.Expr(value=ast.Constant(value=str())):
                continue
            case ast.ImportFrom(
                module="__future__", names=[ast.alias(name="annotations", asname=None)]
            ) if body is None:
                continue
            case ast.ImportFrom(
                module=module,
                level=level,
                names=[ast.alias(name="REFUNDABLE_STATUSES", asname=None)],
            ) if (
                "REFUNDABLE_STATUSES" in predefined
                and body is None
                and (module, level) in {("orders.statebook", 0), ("statebook", 1)}
            ):
                globals_["REFUNDABLE_STATUSES"] = predefined["REFUNDABLE_STATUSES"]
            case ast.Assign(targets=[ast.Name(id=name)], value=value) if (
                body is None and name.isupper() and name not in globals_
            ):
                globals_[name] = _value(value, globals_)
            case ast.FunctionDef(name=name) if name == function and body is None:
                body = statement
            case _:
                raise UnsupportedSource(
                    f"{path} must contain the expected function and only its allowed imports."
                )
    if body is None:
        raise IncorrectBehavior(f"{path} is missing {function}().")
    args = body.args
    if (
        body.decorator_list
        or body.type_params
        or args.posonlyargs
        or args.kwonlyargs
        or args.vararg
        or args.kwarg
        or tuple(arg.arg for arg in args.args) != parameters
        or not all(_annotation(arg.annotation) for arg in args.args)
        or not _annotation(body.returns)
    ):
        raise UnsupportedSource(
            f"{function}() must use its specified parameters and simple annotations."
        )
    defaults = tuple(_value(default, globals_) for default in args.defaults)
    if len(defaults) != len(parameter_defaults) or any(
        type(expected) is not type(actual) or expected != actual
        for expected, actual in zip(parameter_defaults, defaults, strict=True)
    ):
        raise IncorrectBehavior(f"{function}() has incompatible default arguments.")
    for statement in body.body:
        for node in ast.walk(statement):
            if not isinstance(node, _SUPPORTED_FUNCTION_SYNTAX):
                raise UnsupportedSource(
                    f"{type(node).__name__} is outside the bounded source oracle."
                )
            if (
                isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Store)
                and (node.id.isupper() or node.id in {*_SAFE_ANNOTATIONS, "isinstance", "max", "min"})
            ):
                raise UnsupportedSource("Built-in and imported names cannot be replaced.")
            if isinstance(node, ast.Call):
                match node.func:
                    case ast.Name(id="isinstance" | "max" | "min"):
                        continue
                    case ast.Attribute(attr=name) if name in _SAFE_METHODS:
                        continue
                    case _:
                        raise UnsupportedSource(
                            "Only the documented pure operations can be called."
                        )

    def model(*values: object) -> object:
        missing = len(parameters) - len(values)
        if missing < 0 or missing > len(defaults):
            raise IncorrectBehavior(f"{function}() has incompatible defaults.")
        arguments = values + (defaults[-missing:] if missing else ())
        return _body(body.body, {**globals_, **dict(zip(parameters, arguments, strict=True))})

    return model


def _assert_cases(model: Callable[..., object], cases: tuple[tuple[tuple, object], ...]) -> None:
    for arguments, expected in cases:
        result = model(*arguments)
        if result is _NO_RETURN or type(result) is not type(expected) or result != expected:
            raise IncorrectBehavior(
                f"Input {arguments!r} did not produce the expected {expected!r}."
            )


def _check(validate: Callable[[Path], None]) -> Callable[[Path], tuple[bool | None, str]]:
    def evaluate(root: Path) -> tuple[bool | None, str]:
        try:
            validate(root)
        except IncorrectBehavior as exc:
            return False, str(exc)
        except SyntaxError as exc:
            return False, f"Python syntax error: {exc}"
        except (
            UnsupportedSource,
            UnicodeError,
            OSError,
            TypeError,
            RecursionError,
        ) as exc:
            return None, f"Outside the bounded source oracle ({type(exc).__name__}): {exc}"
        return (
            True,
            "Passed the fixture's bounded semantic source checks. Generated code was not executed.",
        )

    return evaluate


def _function_check(
    path: str,
    name: str,
    params: tuple[str, ...],
    cases: tuple,
    *,
    defaults: tuple = (),
) -> Callable:
    return _check(
        lambda root: _assert_cases(
            _define(root, path, name, params, parameter_defaults=defaults), cases
        )
    )


def _source(text: str) -> str:
    return dedent(text).strip() + "\n"


_COMMON = {
    "README.md": "# Small storefront service\nUse pytest for development checks.\n",
    "docs/accessibility.md": "Form labels must stay visible and keyboard accessible.\n",
    "ops/health.py": 'def status():\n    return "ok"\n',
    "support/templates.py": 'ORDER_ACKNOWLEDGMENT = "Thanks for your order!"\n',
    "reports/pipeline.py": 'SCHEDULE = "daily"\n',
    "config/regions.json": '{"default": "US", "enabled": ["US", "CA"]}\n',
    "docs/releasing.md": "Review migrations before making a tagged release.\n",
}


def _fixture(
    *,
    name: str,
    task_key: str,
    summary: str,
    description: str,
    acceptance_criteria: tuple[str, ...],
    initial: dict[str, str],
    reference: dict[str, str],
    evaluate: Callable[[Path], tuple[bool | None, str]],
    context_repair_candidate: bool = False,
) -> BenchmarkFixture:
    return BenchmarkFixture(
        name=name,
        task_key=task_key,
        summary=summary,
        description=description,
        acceptance_criteria=acceptance_criteria,
        files={**_COMMON, **initial},
        related_paths=frozenset(reference),
        reference_files=reference,
        evaluate=evaluate,
        context_repair_candidate=context_repair_candidate,
    )


_SHIPPING = "storefront/quote.py"
_CONTACT = "storefront/contact.py"
_REFUND = "orders/refunds.py"
_STATUS_CATALOG = "orders/statebook.py"
_ROUTES = "config/route_access.json"
_RETRY = "messages/redrive.py"


def _refund_check(root: Path) -> None:
    tree = _parse(root, _STATUS_CATALOG)
    body = [
        node
        for node in tree.body
        if not (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
    ]
    if len(body) != 1:
        raise UnsupportedSource("The status catalog must be one simple, literal assignment.")
    match body[0]:
        case ast.Assign(targets=[ast.Name(id="REFUNDABLE_STATUSES")], value=value):
            statuses = _value(value, {})
        case _:
            raise UnsupportedSource("The status catalog must define REFUNDABLE_STATUSES.")
    if not isinstance(statuses, tuple) or set(statuses) != {"paid", "shipped", "delivered"}:
        raise IncorrectBehavior("The status catalog must contain paid, shipped and delivered.")
    constants = {"REFUNDABLE_STATUSES": statuses}
    function = _define(root, _REFUND, "can_refund", ("status", "days_since_payment"), constants)
    _assert_cases(
        function,
        (
            (("paid", 0), True),
            (("shipped", 30), True),
            (("delivered", 29), True),
            (("paid", 31), False),
            (("cancelled", 2), False),
            (("shipped", -1), False),
        ),
    )
    simulated = _define(
        root,
        _REFUND,
        "can_refund",
        ("status", "days_since_payment"),
        {"REFUNDABLE_STATUSES": ("audit-only",)},
    )
    _assert_cases(simulated, ((("paid", 2), False), (("audit-only", 2), True)))


_INITIAL_ROUTES = {
    "/catalog": {"methods": ["GET"], "roles": ["anonymous", "member", "admin"]},
    "/checkout": {"methods": ["POST"], "roles": ["member", "admin"]},
    "/admin/status": {"methods": ["GET"], "roles": ["admin"]},
}
_EXPECTED_ROUTES = {
    **_INITIAL_ROUTES,
    "/orders": {"methods": ["GET"], "roles": ["member", "admin"]},
}


def _route_check(root: Path) -> None:
    def unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise IncorrectBehavior("The route map contains a duplicate property.")
        return result

    try:
        routes = json.loads(_read(root, _ROUTES), object_pairs_hook=unique_pairs)
    except json.JSONDecodeError as exc:
        raise IncorrectBehavior("The route map is not valid JSON.") from exc
    if not isinstance(routes, dict) or routes.keys() != _EXPECTED_ROUTES.keys():
        raise IncorrectBehavior("The route map lost an existing route or has an unexpected route.")
    for path, contract in _EXPECTED_ROUTES.items():
        route = routes[path]
        if (
            not isinstance(route, dict)
            or route.keys() != contract.keys()
            or not all(
                isinstance(route[field], list)
                and all(isinstance(value, str) for value in route[field])
                and sorted(route[field]) == sorted(expected)
                for field, expected in contract.items()
            )
        ):
            raise IncorrectBehavior(
                f"The permissions or supported methods for {path} differ from the contract."
            )


FIXTURES = (
    _fixture(
        name="Free shipping threshold",
        task_key="BENCH-1",
        summary="Update the checkout delivery quote",
        description="Edit storefront/quote.py in place. Keep the shipping_fee(total_cents, rush=False) entry point. "
        "Use a self-contained Python function with ordinary comparisons, conditions and returns.",
        acceptance_criteria=(
            "Standard shipping costs 599 cents below a 7,500-cent subtotal and is free at or above it.",
            "Rush shipping costs 1299 cents even when the subtotal qualifies for free standard shipping.",
        ),
        initial={
            _SHIPPING: _source("""
            def shipping_fee(total_cents, rush=False):
                if rush:
                    return 1299
                return 599
        """)
        },
        reference={
            _SHIPPING: _source("""
            def shipping_fee(total_cents, rush=False):
                if rush:
                    return 1299
                return 0 if total_cents >= 7500 else 599
        """)
        },
        evaluate=_function_check(
            _SHIPPING,
            "shipping_fee",
            ("total_cents", "rush"),
            (
                ((0,), 599),
                ((7499,), 599),
                ((7500,), 0),
                ((20000,), 0),
                ((7499, True), 1299),
                ((7500, True), 1299),
                ((10000, False), 0),
            ),
            defaults=(False,),
        ),
    ),
    _fixture(
        name="Contact opt-in normalization",
        task_key="BENCH-2",
        summary="Add contact opt-in normalization",
        description="Create storefront/contact.py with the standalone pure Python entry point normalize_opt_in(value). "
        "The value is a string or None. Use simple string methods and conditions without dependencies.",
        acceptance_criteria=(
            "Case and surrounding whitespace do not change recognition of yes, true, on and 1.",
            "None, an empty or whitespace-only string and every other string return false.",
        ),
        initial={"storefront/forms.py": 'CONTACT_CONSENT_FIELD = "newsletter"\n'},
        reference={
            _CONTACT: _source("""
            def normalize_opt_in(value):
                if value is None:
                    return False
                return value.strip().casefold() in ("yes", "true", "on", "1")
        """)
        },
        evaluate=_function_check(
            _CONTACT,
            "normalize_opt_in",
            ("value",),
            (
                ((None,), False),
                ((" YES ",), True),
                (("tRuE",), True),
                (("\tON\n",), True),
                (("1",), True),
                (("",), False),
                (("  ",), False),
                (("false",), False),
                (("nope",), False),
                (("yes please",), False),
                (("10",), False),
            ),
        ),
    ),
    _fixture(
        name="Refund policy across two modules",
        task_key="BENCH-3",
        summary="Expand the order refund window and eligible statuses",
        description="Update orders/refunds.py while continuing to import the shared REFUNDABLE_STATUSES tuple "
        "from its existing status catalog. Keep can_refund(status, days_since_payment) a pure function.",
        acceptance_criteria=(
            "Paid, shipped and delivered orders are eligible from the payment day through day 30 inclusive.",
            "Other statuses and negative days are denied. Eligibility uses the shared catalog as its source of truth.",
        ),
        initial={
            _REFUND: _source("""
                from orders.statebook import REFUNDABLE_STATUSES

                def can_refund(status, days_since_payment):
                    return status in REFUNDABLE_STATUSES and 0 <= days_since_payment <= 14
            """),
            _STATUS_CATALOG: 'REFUNDABLE_STATUSES = ("paid", "delivered")\n',
            "docs/refund-status.md": "The storefront associates the refund reason with an order status.\n",
            "support/refund-status.py": 'REFUND_MESSAGE = "A refund request was received"\n',
            "ops/refund-windows.md": "Refund processing windows may differ from product eligibility.\n",
            "reports/refund-status.json": '{"dimensions":["status","refund_amount"]}\n',
            "docs/payment-window.md": "Card payments can settle after the authorization date.\n",
            "billing/refund_events.py": 'REFUND_APPROVED = "refund_approved"\n',
            "support/refund_policy.md": "Support escalates refund exceptions to Operations.\n",
        },
        reference={
            _REFUND: _source("""
                from orders.statebook import REFUNDABLE_STATUSES

                def can_refund(status, days_since_payment):
                    return status in REFUNDABLE_STATUSES and 0 <= days_since_payment <= 30
            """),
            _STATUS_CATALOG: 'REFUNDABLE_STATUSES = ("paid", "shipped", "delivered")\n',
        },
        evaluate=_check(_refund_check),
        context_repair_candidate=True,
    ),
    _fixture(
        name="Member order-history route",
        task_key="BENCH-4",
        summary="Add read-only access to order history",
        description="Extend the existing config/route_access.json mapping with the /orders route and preserve "
        "the existing access rules and schema. The config alone controls this route.",
        acceptance_criteria=(
            "Members and admins can GET /orders. Anonymous visitors cannot access it.",
            "POST and other methods are excluded for /orders, and all prior routes are unchanged.",
        ),
        initial={_ROUTES: json.dumps(_INITIAL_ROUTES, indent=2) + "\n"},
        reference={_ROUTES: json.dumps(_EXPECTED_ROUTES, indent=2) + "\n"},
        evaluate=_check(_route_check),
    ),
    _fixture(
        name="Retry limits by priority",
        task_key="BENCH-5",
        summary="Prevent outbound retry budgets from going negative",
        description="Find the existing remaining_attempts(priority, attempts_used) helper in the messaging service "
        "and update that function in place. Use a standalone Python function with simple integer expressions.",
        acceptance_criteria=(
            "Urgent messages allow six tries, other priorities allow three and negative input counts as zero tries used.",
            "When the whole budget has been used or exceeded, remaining attempts is zero.",
        ),
        initial={
            _RETRY: _source("""
                def remaining_attempts(priority, attempts_used):
                    limit = 3 if priority == "urgent" else 2
                    return limit - attempts_used
            """),
            "messages/dispatch.py": "from messages.redrive import remaining_attempts\n",
            "docs/retry-budgets.md": "The messaging service retries urgent outbound messages first.\n",
            "messages/attempts_log.py": 'ATTEMPT_EVENT = "attempt_sent"\n',
            "messages/priority.py": 'KNOWN_PRIORITIES = ("urgent", "normal")\n',
            "ops/urgent-retry.md": "Urgent retry alerts go to the operator on shift.\n",
            "reports/retry_attempts.json": '{"count_by": "priority"}\n',
            "support/outbound-retry.md": "Support may explain how retry budgets work.\n",
        },
        reference={
            _RETRY: _source("""
            def remaining_attempts(priority, attempts_used):
                limit = 6 if priority == "urgent" else 3
                return max(0, limit - max(0, attempts_used))
        """)
        },
        evaluate=_function_check(
            _RETRY,
            "remaining_attempts",
            ("priority", "attempts_used"),
            (
                (("urgent", 0), 6),
                (("urgent", 5), 1),
                (("urgent", 6), 0),
                (("urgent", 100), 0),
                (("normal", -4), 3),
                (("normal", 2), 1),
                (("low", 3), 0),
                (("unknown", 17), 0),
                (("urgent", -2), 6),
            ),
        ),
        context_repair_candidate=True,
    ),
)
