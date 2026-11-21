# Idea-to-Code

A stateful software-engineering workflow that takes an idea through requirements, design, Jira planning, repository-aware implementation, verification, and deployment. Milestones 1–4 establish a resumable requirements, design, and Jira-planning workflow with human approval before issues are written.

## Current milestone

**Milestone 5: Jira task → generated code.** After Jira issues are created, a Technical Architect node prepares an architecture and maps each Jira task to a sequenced implementation step. The UI pauses for human architecture approval before code generation. A coding node then handles one Jira task at a time, chunks the current workspace, indexes it in a per-run local Qdrant vector store, retrieves semantically relevant code using the local FastEmbed `BAAI/bge-small-en-v1.5` model, and includes the retrieved source context in an OpenAI Structured Output coding request. It validates safe relative paths, secret-like content, file sizes, and that existing files were retrieved before modification. The workspace, vector index, and task progress persist between tasks. Code generation requires OpenAI API billing and `OPENAI_API_KEY`; local embeddings and vector search do not require API credits. The architecture has a deterministic fallback. Coding can resume at the failed task with a bounded retry. Tests and deployment are subsequent milestones and are not claimed as completed here.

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

The API creates a run and exposes clarification, requirements approval, design approval, Jira-plan approval, Jira creation, state retrieval, and a validated legacy-run import. LangGraph owns typed run state, conditional routing, bounded retries/revisions, checkpointing, and separate human interrupts. Requirements, design, and planning nodes use OpenAI Structured Outputs when configured, then validate responses with Pydantic. Local development uses a permission-restricted SQLite checkpoint file; Docker Compose uses the PostgreSQL checkpointer. Jira writes use the configured Jira Cloud account credentials and are held behind the plan approval interrupt.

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

Copy `.env.example` to `.env`. Add an OpenAI API key to `OPENAI_API_KEY` to enable model-generated requirements and designs. A ChatGPT subscription or login password is not an API key. Never commit `.env`.

```bash
docker compose up --build
```

- UI: http://localhost:5173
- API docs: http://localhost:8000/docs
- Health: http://localhost:8000/health

Without Docker, start the API from `backend/` with Python 3. On macOS use `python3 -m venv .venv`, then `./.venv/bin/python -m pip install -e '.[dev]'` and `./.venv/bin/uvicorn app.main:app --reload`. This avoids relying on shell activation or a `python` alias. Start the UI in a second terminal with `cd frontend && npm install && npm run dev`.

Generated files are placed in `CODING_WORKSPACE_ROOT/<run-id>` (default `.idea-to-code/workspaces/<run-id>`); the local Qdrant vector index is stored under `CODING_VECTOR_ROOT/<run-id>` (default `.idea-to-code/vectors/<run-id>`). Keep these folders if you need to resume a run or inspect generated code. The coding agent never receives `.env` files from the workspace and accepts only safe, relative text-file paths. The first coding task downloads the small local embedding model; this requires internet access once. Approving the architecture may incur OpenAI API charges because each Jira task is a separate model call.

## Verify

```bash
cd backend && python -m pytest
cd frontend && npm run build
```

Requirements, design, and Jira plan generation use `OPENAI_API_KEY` when configured. Configure `JIRA_EMAIL` and `JIRA_API_TOKEN` in the local `.env`; the connected Jira site and shared sample project (`SCRUM`, “My Software Team”) are prefilled in `.env.example`. Check the issue type names if you change projects. The plan is shown for approval before Jira writes. Jira API tokens are managed from [Atlassian account security](https://id.atlassian.com/manage-profile/security/api-tokens); create a dedicated token with only the access required for this project. Do not share the token in chat or commit `.env`.

Jira and GitHub are configured once for the platform and reused by all generated projects. The connected Jira sample project is `SCRUM`; each run gets a separate epic, stories, and linked subtasks in that shared project. The connected GitHub owner is `shasneXD`; each generated project receives its own repository under that owner. No per-project credential entry is planned.

## Keep runs across refreshes and upgrades

The browser remembers the latest run ID and restores its state on refresh. Local development persists LangGraph checkpoints in `.idea-to-code/checkpoints.sqlite`; Docker Compose stores them in PostgreSQL. Both survive API restarts. Do not remove the `.idea-to-code` folder or the `postgres_data` Docker volume if you want to keep run history.

One-time migration from the earlier Milestone 3 build (which used in-memory checkpoints): while that old backend is still running, save the approved run response before stopping it:

```bash
curl -fsS http://localhost:8000/api/runs/YOUR_RUN_ID -o ~/Desktop/idea-to-code-run-backup.json
```

After pulling this milestone and restarting the app, select **Restore it here** under the idea form and choose that JSON file. The import preserves the approved requirements and design and resumes at Jira plan review, so you do not need to re-enter or re-approve them. New runs need no export/import step.
