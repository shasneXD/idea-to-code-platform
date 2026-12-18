# Idea-to-Code

A resumable software-engineering workflow for requirements, design, Jira planning, implementation, and verification. Human approvals gate requirements, design, Jira issue creation, and coding.

## Run it yourself

Start Docker Desktop or Docker Engine with Compose. From a fresh checkout, run the following from the repository root. The example environment supports the demo without Jira or OpenAI credentials. The API connects to the demo database through a shared Unix socket, and PostgreSQL has TCP disabled.

```bash
OPENAI_API_KEY= JIRA_API_TOKEN= docker compose --env-file .env.example up --build -d --wait
```

On macOS, if your shell cannot find Docker Desktop or its credential helper, run `export PATH="/Applications/Docker.app/Contents/Resources/bin:$HOME/.docker/bin:$PATH"` first.

Open the [app](http://localhost:5173). The [API health check](http://localhost:8000/health) should return `status: ok`. The [API reference](http://localhost:8000/docs) lists the run and approval endpoints.

### Walk through the review workflow

1. Enter `Create a website for my flower shop` and select **Start building**.
2. Use these sample answers to clarify the scope.
   - **Audience and area.** Serve local customers buying flowers for gifts and special occasions. The exact neighborhood is not decided.
   - **First version.** Show seasonal bouquets with photos, prices, and availability. Let customers request a pickup time and give staff a way to confirm the request. Customers pay at the shop.
   - **Fulfillment and style.** Offer in-store pickup. Use the name Bloom Room, a mobile-friendly layout, readable contrast, keyboard navigation, and soft pink and sage green accents.
3. Review the requirements and select **Approve requirements**. Review the design preview and select **Approve design**.
4. At Jira plan review, enter `Epic title: Bloom Room storefront` and select **Request changes**. Confirm that the new title appears, then refresh the page to check that the revision was saved.

The credential-free walkthrough ends at Jira plan review. [Live Jira writes and code generation](#live-jira-and-openai) use your own credentials.

The regular OpenAI planner uses the flower-shop brief and backlog as its worked example. It links every engineering task to IDs from the current project's approved requirements and design. The backend checks those links and any explicitly requested workstreams before showing the Jira approval screen. Jira subtasks carry the same references. [Flower-shop project brief and one-shot example](backend/app/services/flower_shop_jira_reference.md)

### Try the draft-only Jira demo

The standalone `POST /api/intake/jira-draft-demo` endpoint accepts an idea, requirements as a text block or list, and an optional `design` object. It loads the worked example for each request and returns the draft Jira plan as JSON. OpenAI is the only provider the endpoint calls. [One-shot prompt](backend/app/services/jira_one_shot_prompt.md)

With the [backend dev dependencies installed](#native-development-and-integrations), run this from the repository root to print a sample draft using a mocked OpenAI response.

```bash
(cd backend && OPENAI_API_KEY= JIRA_API_TOKEN= ./.venv/bin/python -m pytest -q -s ../tests/test_jira_draft_demo.py::test_jira_draft_demo_returns_draft)
```

To draft from your own requirements, start the API with `OPENAI_API_KEY` configured and send the request below. This sends the input to OpenAI. If the server uses bearer mode, include your app access token in the `Authorization` header.

```bash
curl --fail-with-body http://localhost:8000/api/intake/jira-draft-demo \
  --json '{"idea":"Make the pickup slot form keyboard-accessible","requirements":["Display a visible keyboard focus ring on each existing pickup slot button."]}'
```

### Try the Docker verifier

Run this from the repository root while the stack is up. It sends a temporary Python test through the same broker used by the app. Expect `1 passed`.

```bash
docker compose --env-file .env.example exec -T api python - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory

from app.services.verification_sandbox import run_isolated

with TemporaryDirectory() as directory:
    workspace = Path(directory)
    (workspace / "test_demo.py").write_text("def test_demo():\n    assert 2 + 2 == 4\n")
    result = run_isolated(workspace, workspace, "pytest")
    print(result.output)
    if result.exit_code != 0:
        raise SystemExit(result.blocked or f"Verifier exited with {result.exit_code}")
PY
```

When you finish, `docker compose --env-file .env.example down` stops the stack and retains saved runs.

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

Local development uses a permission-restricted SQLite database. Docker Compose uses PostgreSQL. Requirements, design, Jira, and architecture decisions are bound to the displayed artifact and recorded with the approving identity. A revision makes an earlier approval request stale. Jira issue creation saves confirmed keys and reconciles uncertain writes before proceeding. The run shows the failed stage and recovery action alongside any confirmed Jira issues.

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

## Native development and integrations

Copy `.env.example` to `.env` if you need platform credentials or local overrides. The default stack binds to loopback and assumes one trusted operator.

For a native API, run these commands from the repository root.

```bash
python3 -m venv backend/.venv
./backend/.venv/bin/python -m pip install -e './backend[dev]'
./backend/.venv/bin/uvicorn app.main:app --reload --reload-dir backend
```

Start the UI in a second terminal with `cd frontend && npm ci && npm run dev`. Native API verification uses the same Docker image. Run `docker compose build verifier` from the repository root to make the image available to the local Docker engine.

For an authenticated demo, set `APP_ACCESS_MODE=bearer` and set `APP_ACCESS_TOKENS` on the server to a JSON object mapping actor names to distinct, randomly generated URL-safe tokens of at least 32 characters. Generate a token per actor with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. The UI asks for the token when opened and keeps it in memory. Each actor can open and change only their own runs. Existing local runs stay accessible in local mode. `APP_ENV=production` requires bearer mode, and bearer mode requires an HTTPS browser origin outside loopback.

Generated files are placed in `CODING_WORKSPACE_ROOT/<run-id>` (default `.idea-to-code/workspaces/<run-id>`). Keep the workspace root, including `.task-journal`, to resume interrupted coding tasks. Vector retrieval is the default and uses a local Qdrant index under `CODING_VECTOR_ROOT`. Its first use downloads the embedding model. Set `CODING_RETRIEVAL_MODE=path` in the API process environment for deterministic path retrieval without a model download. Approving architecture can incur OpenAI API charges. Each coding attempt makes one model request and allows one follow-up when the model requests missing context.

### Live Jira and OpenAI

Set `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`, and `JIRA_PROJECT_KEY` in your local `.env`. Use a project where your account can browse and create issues, and confirm the epic, story, and subtask issue type names. **Approve and create Jira issues** writes an epic, stories, and subtasks to that project. Create a dedicated token with only the access your project requires and keep it in your local `.env`. [Atlassian API token settings](https://id.atlassian.com/manage-profile/security/api-tokens)

Set `OPENAI_API_KEY` to enable model-backed drafting and code generation. To load the updated settings in Docker, run `docker compose --env-file .env up -d --wait api` and refresh the saved run. For a plan drafted before Jira was configured, request a revision such as `Planning note: Review the configured Jira destination` and review the resulting plan before approving. If the plan has used both revisions, start a new run with the destination already configured. GitHub repository creation and hosted deployment are planned.

### Compare the coding model configurations

The benchmark uses the same five synthetic coding tasks for path selection with one call, vector retrieval with one call, and vector retrieval with one optional context-repair call. It records checked task completion, unrelated file edits, elapsed time, model calls, and token usage for every run. [Benchmark script](backend/scripts/compare_retrieval.py)

Run from `backend/` with the backend dependencies installed.

```bash
./.venv/bin/python -m scripts.compare_retrieval
./.venv/bin/python -m scripts.compare_retrieval --offline-smoke
./.venv/bin/python -m scripts.compare_retrieval --with-code-model
```

The first command measures retrieval coverage without OpenAI. `--mode path` also skips the embedding model. The smoke run uses scripted responses to exercise the workflow and the repair branch. The last command uses the configured OpenAI model and can bill up to 20 calls. Supply `--input-rate` and `--output-rate` in USD per million tokens to add an estimated model cost. [Benchmark method and results](docs/llm-benchmark.md)

## Run the integration tests

Install the backend dev dependencies, then run this from `backend/`.

```bash
OPENAI_API_KEY= JIRA_API_TOKEN= ./.venv/bin/python -m pytest ../tests/test_jira.py ../tests/test_api.py ../tests/test_access_control.py ../tests/test_verification_sandbox.py
```

Expect the fake Jira to create exactly one epic, story, and subtask with the correct parent keys after losing a create response. When search temporarily hides the committed issue, the workflow waits for reconciliation. The API tests cover stale approvals, attributed decisions, cross-owner access, recovery from interrupted checkpoints, and preservation of confirmed Jira issues when architecture generation fails. The sandbox tests exercise the broker with a temporary workspace without Docker.

## Verify

```bash
(cd backend && ./.venv/bin/python -m pytest)
npm --prefix frontend run build
```

After coding finishes, use **Run tests and review**. It runs available npm test, lint, type-check and build scripts, Python pytest or Ruff checks, and WordPress smoke checks. For automated verification, an approved criterion names a specific check or set of source paths. The verifier matches check results to approved IDs and matches source quotes to the approved files. All evidence for a passing verdict must come from the same captured workspace digest. Missing or older unbound evidence is shown as **Not verified**. If verification was interrupted, use **Resume verification**. A changed workspace needs a new verification run to collect a fresh result.

Each command runs in a disposable, non-root Docker container with no external network. The API scans the captured workspace for known credential patterns before handing it to the checker. The job uses a read-only image, a bounded writable scratch directory, CPU/memory/process limits, a two-minute command deadline, and a bounded log tail. Native verification requires a local Docker Unix socket. In Compose, the API talks to an authenticated broker on an internal network. The broker holds the Docker socket and should be treated as trusted Docker host infrastructure. Keep this demo on a trusted host with trusted operators. Generated commands stay blocked until a verified runner is available.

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

Select **Verify local preview** on the run page to check the HTTP response, active theme, run ID, and the workspace digest it served. Restart the preview after verifying changed files. The checkpoint records the link and verification time. The preview supports browsing with the native backend on your computer. Its database is temporary. A hosted URL, payment transactions, and email delivery require their own evidence.

If an older Jira review says a source path is missing for a passing cart or stock check, open the saved run and select **Update acceptance evidence**. This links the stored runtime result to the matching criteria. When an OpenAI key is configured, the button shows how many remaining source citations will be checked in one targeted model request. The updated review is checkpointed for the same run.

## Keep runs across refreshes and upgrades

In local mode, the browser remembers the latest run ID and restores it on refresh. In bearer mode, bookmark or copy the run URL and sign in again after refresh. Local development persists LangGraph checkpoints in `.idea-to-code/checkpoints.sqlite`. Docker Compose stores them in PostgreSQL. Preserve the `.idea-to-code` folder or `postgres_data` Docker volume to keep run history.

One-time migration from the earlier Milestone 3 build (which used in-memory checkpoints): while that old backend is still running, save the approved run response before stopping it:

```bash
curl -fsS http://localhost:8000/api/runs/YOUR_RUN_ID -o ~/Desktop/idea-to-code-run-backup.json
```

After pulling this milestone and restarting the app, select **Restore it here** under the idea form and choose that JSON file. The import preserves the approved requirements and design and resumes at Jira plan review, so you do not need to re-enter or re-approve them. New runs need no export/import step.
