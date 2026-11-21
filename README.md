# Idea-to-Code

A stateful software-engineering workflow that takes an idea through requirements, design, Jira planning, repository-aware implementation, verification, and deployment. The first two milestones establish the architecture and a resumable, human-reviewed requirements workflow.

## Current milestone

**Milestone 2: Idea → requirements.** The React UI collects an idea, asks targeted follow-up questions, renders a structured requirements draft, and gates completion on human approval. LangGraph checkpoints and resumes clarification and approval interrupts. With `OPENAI_API_KEY` configured, a focused Requirements node uses OpenAI Structured Outputs with Pydantic validation. Without a key, a no-secret fallback asks clarification questions and records only user-provided details; it does not invent business requirements. Jira/design/coding/deployment remain later milestones.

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

The API creates a run and exposes clarification, approval, and state retrieval. LangGraph owns typed run state, conditional routing, bounded retries/revisions, checkpointing, and human interrupts. The Requirements node uses OpenAI Structured Outputs when configured, then validates the response with Pydantic before storing it. The API and fallback path are deterministic; neither fabricates unanswered product details. Local development uses an in-memory checkpointer; production wiring will use PostgreSQL for durable resume. Jira/GitHub/deployment nodes are later milestones.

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

The backend dependency set is in `backend/pyproject.toml`; the browser app dependencies are in `frontend/package.json`. OpenAI API credentials are optional for local operation; without them, the fallback clarification flow remains usable.

## Run locally

Copy `.env.example` to `.env`. Add an OpenAI API key to `OPENAI_API_KEY` to enable model-generated requirements. A ChatGPT subscription or login password is not an API key. Never commit `.env`.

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

The requirements API is configured through `OPENAI_API_KEY`; Jira, GitHub, execution, and deployment APIs are staged for later milestones. Human approval is required before the workflow advances past requirements.

Jira and GitHub will be configured once for the platform and reused by all generated projects. The connected GitHub owner is `shasneXD`; each project receives its own repository under that owner. Each project also receives its own Jira epic/story/task set in the single configured Jira project. No per-project credential entry is planned.
