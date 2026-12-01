# Idea-to-Code

A resumable software-engineering workflow for requirements, design, Jira planning, implementation, and verification. Human approvals gate requirements, design, Jira issue creation, and coding.

## Architecture and data flow

```mermaid
flowchart TD
  subgraph CURRENT[Implemented]
    U[React UI] --> A[FastAPI and LangGraph]
    A --> R[Requirements review]
    R --> D[Design review]
    D --> P[Jira plan approval]
    P --> J[Jira issue creation and reconciliation]
    J --> H[Architecture review]
    H --> C[Task-by-task coding]
    C --> V[Isolated checks and acceptance review]
    V --> W[Optional local WordPress preview]
  end
  subgraph FUTURE[Planned]
    GH[GitHub publication] --> G[Deployment approval]
    G --> B[Deploy and health check]
    B --> O[Hosted application URL]
  end
  V -.-> GH
```

Local development uses a permission-restricted SQLite database. Docker Compose uses PostgreSQL. Each Jira approval identifies the exact plan being reviewed. Jira issue creation keeps a durable record of confirmed keys and stops for reconciliation when a submitted write has an unknown outcome. If a later stage fails, the run shows the failed stage and the available recovery action alongside any confirmed Jira issues.

Explore the workflow and implementation scope. [Architecture documentation](docs/architecture.md)

## Repository layout

```text
backend/app/            FastAPI application and workflow package
frontend/               React + TypeScript + Vite UI
docs/                   Architecture and implementation decisions
tests/                  Backend/API and workflow tests
backend/Dockerfile*      API and verification container images
docker-compose.yml       Local API, UI, PostgreSQL, and verification broker
```

## Requirements

- Python 3.12+
- Node.js 20+ and npm
- Docker Engine and the Compose plugin for the container stack and generated-code verification
- Git

The backend dependency set is in `backend/pyproject.toml`; the browser app dependencies are in `frontend/package.json`. The deterministic fallback supports requirements, design, and Jira plan review without an OpenAI key.

## Run locally

Copy `.env.example` to `.env` if you need platform credentials or local overrides. The demo defaults to loopback and assumes one operator. A shared deployment needs authenticated run ownership and attributable approvals.

```bash
docker compose up --build
```

- [Open the UI](http://localhost:5173)
- [Read the API docs](http://localhost:8000/docs)
- [Check API health](http://localhost:8000/health)

For a native API, run these commands from the repository root.

```bash
python3 -m venv backend/.venv
./backend/.venv/bin/python -m pip install -e './backend[dev]'
./backend/.venv/bin/uvicorn app.main:app --reload --reload-dir backend
```

Start the UI in a second terminal with `cd frontend && npm ci && npm run dev`. Native API verification uses the same Docker image. Run `docker compose build verifier` from the repository root to make the image available to the local Docker engine.

Generated files are placed in `CODING_WORKSPACE_ROOT/<run-id>` (default `.idea-to-code/workspaces/<run-id>`). Keep the workspace root, including `.task-journal`, to resume interrupted coding tasks. Vector retrieval is the default and uses a local Qdrant index under `CODING_VECTOR_ROOT`. Its first use downloads the embedding model. Set `CODING_RETRIEVAL_MODE=path` in the API process environment for deterministic path retrieval without a model download. Approving architecture can incur OpenAI API charges because each coding task uses a model call.

### Compare the coding model configurations

The benchmark uses the same five synthetic coding tasks for path selection with one call, vector retrieval with one call, and vector retrieval with one optional context-repair call. It records checked task completion, unrelated file edits, elapsed time, model calls, and token usage for every run. [Benchmark script](backend/scripts/compare_retrieval.py)

Run from `backend/` with the backend dependencies installed.

```bash
./.venv/bin/python -m scripts.compare_retrieval
./.venv/bin/python -m scripts.compare_retrieval --offline-smoke
./.venv/bin/python -m scripts.compare_retrieval --with-code-model
```

The first command measures retrieval coverage without OpenAI. `--mode path` also skips the embedding model. The smoke run uses scripted responses to exercise the workflow and the repair branch. The last command uses the configured OpenAI model and can bill up to 20 calls. Supply `--input-rate` and `--output-rate` in USD per million tokens to add an estimated model cost. [Benchmark method and results](docs/llm-benchmark.md)

## Credential-free demo

Install the backend dev dependencies, then run this from `backend/`.

```bash
OPENAI_API_KEY= JIRA_API_TOKEN= ./.venv/bin/python -m pytest ../tests/test_jira.py ../tests/test_api.py ../tests/test_verification_sandbox.py
```

Expect the fake Jira to create exactly one epic, story, and subtask with the correct parent keys after losing a create response. When search temporarily hides the committed issue, the workflow waits for reconciliation. The API tests also demonstrate that an old approval receives HTTP 409 after revision, and that an architecture failure preserves confirmed Jira issues while exposing an architecture retry. The sandbox tests exercise the broker with a temporary workspace and do not require Docker.

For a browser demo, prefix the API startup command with `OPENAI_API_KEY= JIRA_API_TOKEN=`. Enter “Create a website for my flower shop,” answer clarification, and approve requirements and design. On the Jira plan, request a change with `Epic title: Bloom Room storefront` and verify that the new title appears. Stop at Jira plan review, or reject the plan and refresh to see the saved decision.

## Verify

```bash
(cd backend && ./.venv/bin/python -m pytest)
npm --prefix frontend run build
```

After coding finishes, use **Run tests and review**. It runs available npm test, lint, type-check and build scripts, Python pytest or Ruff checks, and WordPress smoke checks. The reviewer uses recorded command or runtime results for criteria that require them. For source criteria, a configured model can explain what the code shows and the verifier checks its quotes against the workspace files. The report displays **Not verified** when the required evidence is missing. Older runs retain their evidence history and need explicit criteria before receiving a passing verdict under the current rules. You can rerun checks after inspecting the saved workspace. Reverification uses the same workspace and skips code generation.

Each command runs in a disposable, non-root Docker container with no external network. The API sends only a capped snapshot of the selected workspace. The container uses a read-only image, a bounded writable scratch directory, CPU/memory/process limits, a two-minute command deadline, and a bounded log tail. In Compose, the internal broker holds the Docker socket and starts fixed verification images. Keep that broker private. The job containers and API have no Docker socket mount. Without the verifier, generated commands stay blocked.

If verification offers **Add frontend project setup**, use it to create the missing React/Vite entrypoint. Review the dependency list, then prepare dependencies with `npm install --ignore-scripts` in the generated frontend directory. Use Linux dependencies compatible with the verifier if the project has native packages. With Compose you can copy out the selected frontend directory with `docker compose cp`, prepare dependencies in a disposable Linux environment, and copy back its `node_modules` before rerunning checks.

For Python projects that need extra packages, prepare Linux wheels for Python 3.12 in the project directory with `python -m pip install --only-binary=:all: --target .verification-deps -r requirements.txt`. The isolated pytest command includes that directory when importing dependencies.

### Verify a generated WordPress theme

The verifier image includes a pinned WordPress core and WordPress Playground. Open an existing run containing a theme under `wp-content/themes/` or a standalone theme with a `Theme Name` header, then select **Verify WordPress theme**. The runner bundles the theme, parses its PHP, activates it in a temporary WordPress site, and checks that its home page renders.

For shop themes with WooCommerce overrides, a WooCommerce support declaration, or a shop permalink call in the homepage, verification downloads a pinned WooCommerce release from WordPress.org and verifies its SHA-256. The temporary site activates the plugin and creates its shop pages before rendering the theme. The API caches the verified archive outside the generated workspace and sends a copy to the check. Saved runs that failed the older WordPress-only check can retry once with WooCommerce from the same run page.

After the shop theme passes the smoke test, a separate temporary WooCommerce site tests cart and stock behavior with the theme active. The check adds a test variation through the Store API, updates its quantity, creates a guest order from that cart, and checks stock after processing and completion. It uses synthetic inventory, suppresses test mail, and runs without a payment gateway. Saved runs with an earlier passing shop smoke test can select **Verify cart and stock** to collect this evidence. Browser interactions, delivery to an inbox, and Razorpay transactions each need their own runtime evidence.

**Browse a saved WordPress theme locally.** This optional manual launcher is for trusted themes on the native backend. Install the preview tool once with Node 24. With the API started from the repository root and the default workspace path, run:

```bash
npm install --ignore-scripts --prefix .idea-to-code/tools/wordpress @wp-playground/cli@3.1.65
```

After a successful theme smoke test, open the saved run and find **Local storefront preview**. From the repository root, run the command shown there in another terminal. The launcher uses the same WordPress release, verified WooCommerce package and saved theme as the smoke test. It starts a fresh temporary shop on `http://127.0.0.1:9400/` and assigns links to the theme’s registered menus. For an empty candle shop it adds four seasonal sample products and images, then checks the shop, collection and product pages before printing the link. Sample stock, prices and images belong to the disposable preview. Keep the terminal open while browsing and press Ctrl+C when finished. One preview can use this port at a time.

Select **Verify local preview** on the run page to check the HTTP response, active theme and run ID. The checkpoint records the link and verification time. The preview supports browsing with the native backend on your computer. Its database is temporary. A hosted URL, payment transactions, and email delivery require their own evidence.

If an older Jira review says a source path is missing for a passing cart or stock check, open the saved run and select **Update acceptance evidence**. This links the stored runtime result to the matching criteria. When an OpenAI key is configured, the button shows how many remaining source citations will be checked in one targeted model request. The updated review is checkpointed for the same run.

Requirements, design, and Jira plan generation use `OPENAI_API_KEY` when configured. Configure `JIRA_EMAIL` and `JIRA_API_TOKEN` in the local `.env`; the connected Jira site and shared sample project (`SCRUM`, “My Software Team”) are prefilled in `.env.example`. Check the issue type names if you change projects. The plan is shown for approval before Jira writes. Jira API tokens are managed from [Atlassian account security](https://id.atlassian.com/manage-profile/security/api-tokens); create a dedicated token with only the access required for this project. Do not share the token in chat or commit `.env`.

The shared Jira sample project is `SCRUM`. Each approved run creates a separate epic, stories, and linked subtasks in that project. GitHub repository creation and hosted deployment are planned.

## Keep runs across refreshes and upgrades

The browser remembers the latest run ID and restores its state on refresh. Local development persists LangGraph checkpoints in `.idea-to-code/checkpoints.sqlite`; Docker Compose stores them in PostgreSQL. Both survive API restarts. Do not remove the `.idea-to-code` folder or the `postgres_data` Docker volume if you want to keep run history.

One-time migration from the earlier Milestone 3 build (which used in-memory checkpoints): while that old backend is still running, save the approved run response before stopping it:

```bash
curl -fsS http://localhost:8000/api/runs/YOUR_RUN_ID -o ~/Desktop/idea-to-code-run-backup.json
```

After pulling this milestone and restarting the app, select **Restore it here** under the idea form and choose that JSON file. The import preserves the approved requirements and design and resumes at Jira plan review, so you do not need to re-enter or re-approve them. New runs need no export/import step.
