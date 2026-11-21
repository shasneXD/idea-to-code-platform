# Idea-to-Code

A stateful software-engineering workflow that takes an idea through requirements, design, Jira planning, repository-aware implementation, verification, and deployment. The system is built incrementally; this first milestone establishes the architecture, contracts, API/frontend shells, and reproducible local configuration.

## Current milestone

**Milestone 1: Architecture + repository skeleton.** The API exposes health and run-intake endpoints. Intake initializes a typed LangGraph state and checkpoints it in an in-memory development saver. Requirements/design generation, external integrations, code execution, and deployment are deliberately staged for later milestones.

## Architecture and data flow

```mermaid
flowchart TD
  U[User] --> UI[React UI]
  UI --> API[FastAPI]
  API --> G[LangGraph]
  G --> R[Requirements]
  R --> D[Design]
  D --> P[Jira Planning]
  P --> C[Repository-aware Coding]
  C --> V[Review and Tests]
  V --> H[Human Approval]
  H --> GH[GitHub]
  GH --> B[Build and Deploy]
  B --> O[Application URL]
```

The API creates a run and owns user-facing run operations. LangGraph owns the durable workflow state, node transitions, bounded retry/repair paths, and approval interrupts. Nodes call typed services: LLM, Jira, GitHub, isolated execution, and deployment. Deterministic API operations remain ordinary Python services; model calls are constrained to structured product/design/technical planning outputs. Generated code runs in an isolated workspace/container, never inside the API process. A PostgreSQL-backed LangGraph checkpointer and run/event tables provide resume and audit history. Jira/GitHub/deployment actions are idempotent through stored external IDs and operation keys.

See [docs/architecture.md](docs/architecture.md) for the complete system design, state schema, node map, security boundaries, and integration plan.

## Repository layout

```text
backend/app/            FastAPI application and workflow package
frontend/               React + TypeScript + Vite UI
docs/                   Architecture and implementation decisions
tests/                  Backend/API and workflow tests
Dockerfile              Backend container image
docker-compose.yml       API, frontend, and PostgreSQL for local development
```

## Requirements

- Python 3.12+
- Node.js 20+ and npm
- Docker Engine + Docker Compose plugin (for the full local stack)
- Git

The backend dependency set is in `backend/pyproject.toml`; the browser app dependencies are in `frontend/package.json`. No external credentials are required for Milestone 1.

## Run locally

Copy `.env.example` to `.env` and adjust values only when needed. Never commit `.env`.

```bash
docker compose up --build
```

- UI: http://localhost:5173
- API docs: http://localhost:8000/docs
- Health: http://localhost:8000/health

Without Docker, start the API from `backend/` with Python 3. On macOS use `python3 -m venv .venv`, then `./.venv/bin/python -m pip install -e '.[dev]'` and `./.venv/bin/uvicorn app.main:app --reload`. This avoids relying on shell activation or a `python` alias. Start the UI in a second terminal with `cd frontend && npm install && npm run dev`.

## Verify

```bash
cd backend && python -m pytest
cd frontend && npm run build
```

External APIs are disabled until their milestones and credentials are configured. Human approval is required before pushing changes, opening a PR, or deploying.

Jira and GitHub will be configured once for the platform and reused by all generated projects. The connected GitHub owner is `shasneXD`; each project receives its own repository under that owner. Each project also receives its own Jira epic/story/task set in the single configured Jira project. No per-project credential entry is planned.
