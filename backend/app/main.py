from __future__ import annotations

from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.config import settings
from app.workflow.graph import build_graph
from app.workflow.state import WorkflowState

app = FastAPI(title="Idea-to-Code API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.web_origin],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Idempotency-Key"],
)

graph = build_graph()
dev_runs: dict[str, WorkflowState] = {}


class CreateRunRequest(BaseModel):
    idea: str = Field(min_length=8, max_length=4000)
    constraints: list[str] = Field(default_factory=list, max_length=30)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "idea-to-code-api"}


@app.post("/api/runs", status_code=201)
def create_run(request: CreateRunRequest) -> WorkflowState:
    run_id = str(uuid4())
    initial: WorkflowState = {
        "run_id": run_id,
        "idempotency_key": run_id,
        "idea": request.idea.strip(),
        "constraints": request.constraints,
        "current_stage": "intake",
        "status": "queued",
        "events": [],
        "errors": [],
        "retry_counts": {},
    }
    try:
        result = graph.invoke(initial, config={"configurable": {"thread_id": run_id}})
    except Exception as exc:  # surfaced safely; diagnostic is logged by production observability middleware
        raise HTTPException(status_code=500, detail="Unable to initialize workflow run") from exc
    dev_runs[run_id] = result
    return result


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> WorkflowState:
    state = dev_runs.get(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return state
