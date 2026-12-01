"""Compare fixed coding variants against the same fixture tasks."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, Literal

from openai import APIError, APIStatusError, OpenAI

from app.config import settings
from app.services.code_retrieval import CodeRetriever
from app.services.coding_agent import CodingAgent, CodingOutputError
from app.services.coding_workspace import CodingWorkspace
from app.workflow.coding import GeneratedFile, TaskCodeChange
from app.workflow.graph import build_graph
from scripts.coding_benchmark_fixtures import FIXTURES, BenchmarkFixture

Execution = Literal["retrieval-only", "offline-smoke", "openai"]


@dataclass(frozen=True)
class Variant:
    name: str
    retrieval: Literal["path", "vector"]
    allow_repair: bool = False

    @property
    def max_calls(self) -> int:
        return 2 if self.allow_repair else 1


VARIANTS = (
    Variant("path-once", "path"),
    Variant("vector-once", "vector"),
    Variant("vector-with-repair", "vector", allow_repair=True),
)


@dataclass(frozen=True)
class Pricing:
    input_rate: float
    output_rate: float

    def estimate(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input_rate + output_tokens * self.output_rate) / 1_000_000


class MeasuredRetriever(CodeRetriever):
    result: dict[str, Any] | None = None
    duration_ms: float | None = None

    def retrieve(self, **kwargs: Any) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            self.result = super().retrieve(**kwargs)
            return self.result
        finally:
            self.duration_ms = (time.perf_counter() - started) * 1_000


class OfflineVectorClient:
    """Drive the real vector retrieval plumbing with fixed local rankings."""

    def __init__(self, fixture: BenchmarkFixture) -> None:
        self.fixture = fixture

    def get_embedding_size(self, _model: str) -> int:
        return 1

    def collection_exists(self, _collection: str) -> bool:
        return False

    def create_collection(self, **_kwargs: Any) -> None:
        pass

    def upload_points(self, *, points: list[Any], **_kwargs: Any) -> None:
        self.points = points

    def query_points(self, *, limit: int, **_kwargs: Any) -> SimpleNamespace:
        reference_paths = self.fixture.reference_files.keys()
        candidates = sorted(
            self.points,
            key=lambda point: (point.payload["path"] not in reference_paths, point.payload["path"]),
        )
        if self.fixture.context_repair_candidate:
            candidates = [point for point in candidates if point.payload["path"] not in reference_paths]
        return SimpleNamespace(points=[
            SimpleNamespace(payload=point.payload, score=1 / (index + 1))
            for index, point in enumerate(candidates[:limit])
        ])


class ScriptedCodingAgent(CodingAgent):
    """Propose fixture answers to check wiring, independently of retrieval quality."""

    def __init__(self, fixture: BenchmarkFixture) -> None:
        self.fixture = fixture

    def implement_task(
        self, *, task: dict[str, Any], architecture: dict[str, Any], current_files: list[dict[str, Any]],
    ) -> tuple[TaskCodeChange, dict[str, Any]]:
        inventory = set(task["existing_workspace_paths"])
        editable = {item["path"] for item in current_files if item.get("editable")}
        missing = sorted(self.fixture.reference_files.keys() & (inventory - editable))
        if missing:
            return TaskCodeChange(
                summary="Request the missing fixture files",
                files=[], request_context=missing,
            ), {"model": "scripted-local"}
        return TaskCodeChange(
            summary="Apply the fixture reference changes",
            files=[
                GeneratedFile(path=path, content=content, purpose="Fixture reference")
                for path, content in self.fixture.reference_files.items()
            ],
        ), {"model": "scripted-local"}


class MeasuredCodingAgent(CodingAgent):
    def __init__(self, delegate: CodingAgent, variant: Variant) -> None:
        self.delegate = delegate
        self.variant = variant
        self.calls: list[dict[str, Any]] = []
        self.initial_prompt_inputs_sha256: str | None = None

    def implement_task(
        self, *, task: dict[str, Any], architecture: dict[str, Any], current_files: list[dict[str, Any]],
    ) -> tuple[TaskCodeChange, dict[str, Any]]:
        if len(self.calls) >= self.variant.max_calls:
            raise RuntimeError(f"Exceeded the model call limit for {self.variant.name}.")
        if not self.calls:
            common_inputs = {"task": task, "architecture": architecture}
            encoded = json.dumps(common_inputs, sort_keys=True).encode()
            self.initial_prompt_inputs_sha256 = hashlib.sha256(encoded).hexdigest()
        call: dict[str, Any] = {
            "kind": "context-repair" if task.get("context_repair_feedback") else "initial",
            "status": "failed",
            "input_tokens": None,
            "output_tokens": None,
        }
        self.calls.append(call)
        started = time.perf_counter()
        try:
            change, metadata = self.delegate.implement_task(
                task=task, architecture=architecture, current_files=current_files,
            )
            call.update(
                status="succeeded",
                input_tokens=metadata.get("input_tokens"),
                output_tokens=metadata.get("output_tokens"),
                provider_status=metadata.get("provider_status"),
            )
            return change, metadata
        except CodingOutputError as error:
            provider_status = error.metadata.get("provider_status")
            call.update(
                status="incomplete" if provider_status == "incomplete" else "failed",
                error_type=type(error).__name__,
                input_tokens=error.metadata.get("input_tokens"),
                output_tokens=error.metadata.get("output_tokens"),
                provider_status=provider_status,
            )
            raise
        except APIStatusError as error:
            call.update(error_type=type(error).__name__, provider_http_status=error.status_code)
            if isinstance(error.code, str) and error.code.isascii() and error.code.isidentifier():
                call["provider_error_code"] = error.code
            raise
        except (APIError, OSError, RuntimeError, ValueError) as error:
            call["error_type"] = type(error).__name__
            raise
        finally:
            call["elapsed_ms"] = round((time.perf_counter() - started) * 1_000, 2)


def _case_state(fixture: BenchmarkFixture, run_id: str) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "architecture_approved": True,
        "architecture": {"summary": "Keep the existing project structure and scope edits to the task."},
        "jira_plan": {
            "epic_summary": "Maintain fixture applications",
            "epic_description": "Apply the specified behavior change to the fixture application.",
            "stories": [{
                "summary": "Improve the fixture application",
                "description": "Preserve existing behavior while implementing the requested change.",
                "acceptance_criteria": list(fixture.acceptance_criteria),
                "tasks": [{
                    "summary": fixture.summary,
                    "description": fixture.description,
                    "acceptance_criteria": list(fixture.acceptance_criteria),
                }],
            }],
        },
        "jira_issue_map": {"stories": [{"tasks": [{"key": fixture.task_key}]}]},
    }


def _measure_workflow(
    fixture: BenchmarkFixture,
    workspace: CodingWorkspace,
    run_id: str,
    variant: Variant,
    retriever: CodeRetriever,
    agent: CodingAgent,
) -> dict[str, Any]:
    graph = build_graph(
        coding_agent=agent, code_retriever=retriever,
        coding_workspace_factory=lambda _: workspace,
        coding_context_repair=variant.allow_repair,
    )
    config = {"configurable": {"thread_id": run_id}}
    graph.update_state(config, _case_state(fixture, run_id), as_node="approve_architecture")
    return graph.invoke(None, config=config, durability="sync")


def _changed_paths(workspace: CodingWorkspace, baseline: dict[str, str]) -> set[str]:
    written = {
        path.relative_to(workspace.path).as_posix(): path.read_bytes()
        for path in workspace.path.rglob("*")
        if path.is_file() and not path.name.startswith(".i2c-")
    }
    return {
        path for path in written.keys() | baseline.keys()
        if path not in written or path not in baseline or written[path] != baseline[path].encode()
    }


def _strict_sum(values: list[int | float | None]) -> int | float | None:
    if not values or any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def compare_case(
    root: Path,
    fixture: BenchmarkFixture,
    variant: Variant,
    execution: Execution,
    *,
    live_agent: CodingAgent | None = None,
    pricing: Pricing | None = None,
) -> dict[str, Any]:
    run_id = f"benchmark-{variant.name}-{fixture.task_key}"
    workspace = CodingWorkspace(run_id, root / "workspaces")
    workspace.write_files([{"path": path, "content": content} for path, content in fixture.files.items()])
    if execution == "offline-smoke":
        retriever = MeasuredRetriever(
            mode=variant.retrieval, root=root / "vectors",
            client_factory=lambda **_kwargs: OfflineVectorClient(fixture),
        )
        agent = MeasuredCodingAgent(ScriptedCodingAgent(fixture), variant)
    else:
        retriever = MeasuredRetriever(mode=variant.retrieval, root=root / "vectors")
        agent = MeasuredCodingAgent(live_agent, variant) if live_agent else None
    if execution == "openai" and agent is None:
        raise ValueError("Live benchmarking requires a configured coding agent.")

    status = "not_run"
    error_type = None
    oracle_detail = None
    oracle_passed = None
    model_name = settings.openai_model if execution == "openai" else "scripted-local" if agent else None
    changed_paths: list[str] | None = None
    unrelated_edits: list[str] | None = None
    started = time.perf_counter()
    try:
        if agent is None:
            task = {
                "jira_task_key": fixture.task_key,
                "story_summary": "Improve the fixture application",
                "summary": fixture.summary,
                "description": fixture.description,
                "acceptance_criteria": list(fixture.acceptance_criteria),
            }
            candidates = retriever.rank_inventory(workspace.inventory(), task)
            retriever.retrieve(
                run_id=run_id, task=task,
                architecture=_case_state(fixture, run_id)["architecture"],
                files=workspace.inspect(candidates=candidates),
            )
        else:
            _measure_workflow(fixture, workspace, run_id, variant, retriever, agent)
    except (APIError, OSError, RuntimeError, ValueError) as error:
        status = "failed"
        error_type = type(error).__name__
    elapsed_ms = round((time.perf_counter() - started) * 1_000, 2)

    if agent is not None:
        changed_paths = sorted(_changed_paths(workspace, fixture.files))
        unrelated_edits = sorted(set(changed_paths) - fixture.related_paths)
        if status != "failed":
            oracle_passed, oracle_detail = fixture.evaluate(workspace.path)
            if oracle_passed is None:
                status = "unmeasured"
            else:
                status = "completed" if oracle_passed else "incomplete"
    calls = agent.calls if agent else []
    input_tokens = _strict_sum([call["input_tokens"] for call in calls])
    output_tokens = _strict_sum([call["output_tokens"] for call in calls])
    estimated_cost = None
    if execution == "openai" and pricing is not None and input_tokens is not None and output_tokens is not None:
        estimated_cost = pricing.estimate(int(input_tokens), int(output_tokens))
    editable = {
        file["path"] for file in (retriever.result or {}).get("context_files", []) if file["editable"]
    }
    return {
        "record": "task",
        "execution": execution,
        "variant": variant.name,
        "task_key": fixture.task_key,
        "task": fixture.name,
        "status": status,
        "oracle_detail": oracle_detail,
        "source_oracle_passed": oracle_passed,
        "error_type": error_type,
        "changed_paths": changed_paths,
        "unrelated_edits": unrelated_edits,
        "editable_reference_files": len(editable & fixture.reference_files.keys()),
        "reference_files": len(fixture.reference_files),
        "existing_reference_files": len(fixture.reference_files.keys() & fixture.files.keys()),
        "retrieval_ms": None if retriever.duration_ms is None else round(retriever.duration_ms, 2),
        "elapsed_ms": elapsed_ms,
        "call_limit": variant.max_calls,
        "model": model_name,
        "model_calls": calls,
        "model_calls_attempted": len(calls),
        "model_calls_succeeded": sum(call["status"] == "succeeded" for call in calls),
        "model_calls_incomplete": sum(call["status"] == "incomplete" for call in calls),
        "model_calls_failed": sum(call["status"] == "failed" for call in calls),
        "context_repair_triggered": None if agent is None else any(call["kind"] == "context-repair" for call in calls),
        "initial_prompt_inputs_sha256": agent.initial_prompt_inputs_sha256 if agent else None,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "estimated_model_cost_usd": estimated_cost,
    }


def summarize(variant: Variant, results: list[dict[str, Any]], execution: Execution) -> dict[str, Any]:
    completed = sum(result["status"] == "completed" for result in results)
    failed = sum(result["status"] == "failed" for result in results)
    incomplete = sum(result["status"] == "incomplete" for result in results)
    unmeasured = sum(result["status"] == "unmeasured" for result in results)
    measured_edits = [result["unrelated_edits"] for result in results if result["unrelated_edits"] is not None]
    return {
        "record": "variant",
        "execution": execution,
        "variant": variant.name,
        "status": (
            "retrieval_only" if execution == "retrieval-only" and not failed
            else "retrieval_failed" if execution == "retrieval-only"
            else "completed_tasks_observed" if completed
            else "no_completed_tasks"
        ),
        "tasks": len(results),
        "completed_tasks": None if execution == "retrieval-only" else completed,
        "incomplete_tasks": None if execution == "retrieval-only" else incomplete,
        "unmeasured_tasks": None if execution == "retrieval-only" else unmeasured,
        "failed_tasks": failed,
        "total_unrelated_edits": sum(len(edits) for edits in measured_edits) if measured_edits else None,
        "total_model_calls_attempted": sum(result["model_calls_attempted"] for result in results),
        "total_model_calls_succeeded": sum(result["model_calls_succeeded"] for result in results),
        "total_model_calls_incomplete": sum(result["model_calls_incomplete"] for result in results),
        "total_model_calls_failed": sum(result["model_calls_failed"] for result in results),
        "tasks_with_context_repair": (
            None if execution == "retrieval-only" else sum(bool(result["context_repair_triggered"]) for result in results)
        ),
        "total_input_tokens": _strict_sum([result["input_tokens"] for result in results]),
        "total_output_tokens": _strict_sum([result["output_tokens"] for result in results]),
        "total_estimated_model_cost_usd": _strict_sum([result["estimated_model_cost_usd"] for result in results]),
        "total_elapsed_ms": round(sum(result["elapsed_ms"] for result in results), 2),
        "median_elapsed_ms": median(result["elapsed_ms"] for result in results),
        "editable_reference_files": sum(result["editable_reference_files"] for result in results),
        "reference_files": sum(result["reference_files"] for result in results),
        "existing_reference_files": sum(result["existing_reference_files"] for result in results),
    }


def _check_report(results: list[dict[str, Any]], execution: Execution) -> None:
    for fixture in FIXTURES:
        cases = [result for result in results if result["task_key"] == fixture.task_key]
        inputs = {result["initial_prompt_inputs_sha256"] for result in cases if result["initial_prompt_inputs_sha256"]}
        if len(inputs) > 1:
            raise RuntimeError(f"Initial model inputs changed across variants for {fixture.task_key}.")
        if execution == "offline-smoke" and fixture.context_repair_candidate:
            by_variant = {result["variant"]: result for result in cases}
            one_call = by_variant["vector-once"]
            repaired = by_variant["vector-with-repair"]
            if (
                one_call["status"] != "failed"
                or one_call["model_calls_attempted"] != 1
                or repaired["status"] != "completed"
                or repaired["model_calls_attempted"] != 2
                or not repaired["context_repair_triggered"]
            ):
                raise RuntimeError(f"Offline context repair did not behave as expected for {fixture.task_key}.")


def _rate(value: str) -> float:
    amount = float(value)
    if not math.isfinite(amount) or amount < 0:
        raise argparse.ArgumentTypeError("A token rate must be finite and nonnegative.")
    return amount


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["both", "path", "vector"], default="both",
                        help="Limit credential-free retrieval to a selected mode")
    run_mode = parser.add_mutually_exclusive_group()
    run_mode.add_argument("--with-code-model", action="store_true", help="Allow billed OpenAI coding calls")
    run_mode.add_argument("--offline-smoke", action="store_true", help="Run all variants with scripted local dependencies")
    parser.add_argument("--input-rate", type=_rate, help="OpenAI input price in USD per million tokens")
    parser.add_argument("--output-rate", type=_rate, help="OpenAI output price in USD per million tokens")
    args = parser.parse_args()
    execution: Execution = "openai" if args.with_code_model else "offline-smoke" if args.offline_smoke else "retrieval-only"
    if execution != "retrieval-only" and args.mode != "both":
        parser.error("--mode applies only to credential-free retrieval.")
    if (args.input_rate is None) != (args.output_rate is None):
        parser.error("Supply both token rates for a cost estimate.")
    if args.input_rate is not None and execution != "openai":
        parser.error("Token rates apply only to --with-code-model.")
    if execution == "openai" and not settings.openai_api_key:
        parser.error("--with-code-model requires OPENAI_API_KEY.")
    pricing = Pricing(args.input_rate, args.output_rate) if args.input_rate is not None else None
    variants = [variant for variant in VARIANTS if args.mode in {"both", variant.retrieval}]

    client = OpenAI(
        api_key=settings.openai_api_key, timeout=settings.openai_request_timeout_seconds, max_retries=0,
    ) if execution == "openai" else None
    try:
        agent = CodingAgent(client=client) if client is not None else None
        with TemporaryDirectory(prefix="i2c-retrieval-") as directory:
            root = Path(directory)
            results = [
                compare_case(root, fixture, variant, execution, live_agent=agent, pricing=pricing)
                for fixture in FIXTURES
                for variant in variants
            ]
    finally:
        if client is not None:
            client.close()
    _check_report(results, execution)
    for result in results:
        print(json.dumps(result))
    for variant in variants:
        print(json.dumps(summarize(variant, [result for result in results if result["variant"] == variant.name], execution)))
    if execution == "openai" and not any(result["model_calls_succeeded"] for result in results):
        raise SystemExit("No live coding response produced a patch. See the provider errors in the report.")


if __name__ == "__main__":
    main()
