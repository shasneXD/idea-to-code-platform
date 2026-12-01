from pathlib import Path

import pytest

try:
    from scripts.coding_benchmark_fixtures import FIXTURES, BenchmarkFixture
except ModuleNotFoundError as exc:
    if exc.name != "scripts":
        raise
    from backend.scripts.coding_benchmark_fixtures import FIXTURES, BenchmarkFixture


def _write(root: Path, files: dict[str, str]) -> None:
    for relative, source in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda fixture: fixture.task_key)
def test_fixture_oracle_distinguishes_seed_from_reference(
    fixture: BenchmarkFixture,
    tmp_path: Path,
) -> None:
    _write(tmp_path, fixture.files)
    assert fixture.evaluate(tmp_path)[0] is False
    _write(tmp_path, fixture.reference_files)
    assert fixture.evaluate(tmp_path)[0] is True


def test_fixture_oracle_marks_an_unmodeled_call_unmeasured(tmp_path: Path) -> None:
    fixture = FIXTURES[0]
    _write(tmp_path, fixture.reference_files)
    relative = next(iter(fixture.related_paths))
    path = tmp_path / relative
    source = path.read_text(encoding="utf-8")
    path.write_text(source + "    print('unreachable')\n", encoding="utf-8")
    passed, detail = fixture.evaluate(tmp_path)
    assert passed is None
    assert "Only the documented pure operations can be called" in detail


def test_fixture_oracle_rejects_python_that_parses_but_cannot_compile(tmp_path: Path) -> None:
    fixture = FIXTURES[0]
    _write(tmp_path, {
        relative: 'STANDARD_FEE = 599\nfrom __future__ import annotations\n' + source
        for relative, source in fixture.reference_files.items()
    })

    passed, detail = fixture.evaluate(tmp_path)
    assert passed is False
    assert "Python syntax error" in detail
    assert "__future__ imports must occur at the beginning" in detail


@pytest.mark.parametrize("operation", ["max", "min"])
def test_fixture_oracle_rejects_single_integer_min_max_calls(tmp_path: Path, operation: str) -> None:
    fixture = next(fixture for fixture in FIXTURES if fixture.task_key == "BENCH-5")
    _write(tmp_path, {
        "messages/redrive.py": (
            'def remaining_attempts(priority, attempts_used):\n'
            '    limit = 6 if priority == "urgent" else 3\n'
            '    remaining = limit - max(0, attempts_used)\n'
            f'    return {operation}(0) if remaining <= 0 else remaining\n'
        ),
    })

    passed, detail = fixture.evaluate(tmp_path)
    assert passed is False
    assert f"{operation}() cannot take a single integer argument" in detail


def test_refund_oracle_rejects_hardcoded_statuses_even_if_examples_match(tmp_path: Path) -> None:
    fixture = FIXTURES[2]
    _write(tmp_path, fixture.reference_files)
    path = tmp_path / "orders/refunds.py"
    source = path.read_text(encoding="utf-8")
    path.write_text(
        source.replace(
            "return status in REFUNDABLE_STATUSES",
            'return status in ("paid", "shipped", "delivered")',
        ),
        encoding="utf-8",
    )
    assert fixture.evaluate(tmp_path)[0] is False
