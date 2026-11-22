# Idea-to-Code system architecture

## 1. System boundaries

| Layer | Responsibility | Implementation |
|---|---|---|
| Frontend | Idea intake, clarification, approvals, progress, artifacts, run history | React + TypeScript + Vite; REST initially, SSE progress later |
| API | Authentication boundary, run CRUD, validation, event delivery | FastAPI + Pydantic |
| Orchestration | Stateful transitions, routing, checkpoints, interrupt/resume, bounded retries | LangGraph |
| Persistence | Workflow checkpoints, normalized run data, audit events, idempotency keys | PostgreSQL; LangGraph Postgres checkpointer |
| Agent nodes | Focused structured reasoning tasks | LLM-backed requirements/design/planning/architecture/review nodes |
| Integration services | Jira/GitHub/provider API operations | Typed service adapters; deterministic Python |
| Coding workspace | Read existing repo, edit task-scoped files, run checks | Ephemeral isolated Docker worker with resource/time limits |
| Deployment | Build and deploy an approved artifact, health check | Provider adapter; Vercel for static/web prototype, extensible to AWS |
| Observability | Run/node/tool/model spans, errors, latency, usage, decisions | Structured JSON logs + OpenTelemetry-compatible trace IDs |

The API does not execute generated code. A worker with a read-only base image and isolated writable workspace handles code and tests. Secrets are injected only into the specific adapter that needs them. Jira and GitHub are platform-level connections shared by every workflow run: the Jira project key `SCRUM` and GitHub owner `shasneXD` are defaults, each generated application gets its own issue hierarchy and repository, and project runs store only references to those resources. Jira API credentials are supplied in the local/deployment environment; they are never copied into generated projects.

## 2. End-to-end flow

1. UI submits an idea and optional constraints to `POST /api/runs`.
2. API validates input, creates a run ID and idempotency key, then starts the graph.
3. The Requirements node calls OpenAI Structured Outputs when `OPENAI_API_KEY` is configured and validates the result against a Pydantic model. Otherwise, the deterministic fallback asks targeted questions and records only known facts.
4. If important information is missing, LangGraph pauses at a clarification interrupt. The UI submits answers to `POST /api/runs/{run_id}/clarifications`; the same checkpoint resumes and updates the draft.
5. The structured requirements are returned with open questions/assumptions visible. The graph pauses at a requirements approval interrupt; `POST /api/runs/{run_id}/requirements/approval` approves, requests bounded changes, or rejects the draft.
6. After requirements approval, the design node produces validated pages/sections/components, navigation, user flows, responsive behavior, design tokens, UI states, assumptions, and open questions. A page preview is rendered in the UI.
7. The graph pauses for a separate design approval. Approval gates Jira planning; change requests allow at most two automated revision passes.
8. The Jira planning node converts approved requirements and design into a validated epic/story/task hierarchy. A Jira plan interrupt shows the complete plan and requires approval before writes.
9. The Jira REST adapter searches for run-labeled issues, then creates the epic, stories parented to that epic, and subtasks parented to stories. Run-scoped labels reconcile interrupted/failed writes. User-triggered creation retries are bounded.
10. The Technical Architect node maps the approved Jira engineering tasks to an ordered, typed implementation plan. A human approval interrupt gates code generation. The coding node processes a bounded queue sequentially: it scans safe text files in the current run workspace, chunks them with overlap, persists the vectors in a run-scoped embedded Qdrant store, and retrieves the most semantically relevant source chunks using the local FastEmbed `BAAI/bge-small-en-v1.5` model. Only retrieved snippets and complete files that fit the context budget are sent to the coding model. The model handles one task at a time; the filesystem adapter validates paths, secret-like content, file sizes, and existing-file provenance before atomically replacing individual files. The workspace, vector index, and task index persist between nodes; each task's summary, retrieved sources, changed paths, hashes, and model usage are recorded. Git branch/commit creation remains in Milestone 7.
11. Review/test nodes run unit/integration tests, lint, type checks, and build in the isolated worker. Failed checks route to a task repair node up to the configured limit, then escalate.
12. GitHub service creates/updates the repository, pushes the branch, opens a PR, and reads required checks. Human approval is required before consequential pushes/merges according to configured policy.
13. After deployment approval, the provider adapter deploys, polls status, performs a health check, then returns the URL. Failures route to diagnosis; no failed deployment is marked successful.

The UI subscribes to run events (SSE planned after the first vertical slice) and also supports polling. The browser stores the active run ID and restores the checkpoint through the API on refresh. Local API runs use a permission-restricted SQLite checkpoint; Docker Compose uses Postgres. A one-time `/api/runs/import` endpoint migrates an explicitly approved Milestone 3 response into the new graph and resumes at Jira planning.

## 3. LangGraph state contract

The implementation starts with `backend/app/workflow/state.py`. It is intentionally normalized and typed so nodes can update only their output fields.

| Field group | State content |
|---|---|
| Identity/input | `run_id`, `idea`, `constraints`, `created_at`, `idempotency_key` |
| Product | `clarification_questions`, `clarification_answers`, `clarification_round`, `requirements`, `requirements_approved`, `requirements_feedback`, `requirements_revision_count`, `approval_decision` |
| Design/architecture | `design_spec`, `design_approved`, `architecture`, `architecture_approved` |
| Planning | `jira_project_key`, `jira_plan`, `jira_plan_approved`, `jira_plan_feedback`, `jira_plan_revision_count`, `jira_issue_map`, `stories`, `engineering_tasks` |
| Coding | `implementation_plan`, `coding_tasks`, `coding_task_index`, `coding_workspace_path`, `coding_results` (retrieved sources and file hashes), `workspace`, `generated_files`, `repository`, `branch`, `commits`, `pull_request` |
| Verification | `test_results`, `lint_results`, `typecheck_results`, `build_result`, acceptance-criteria coverage, `verification_results`, optional `frontend_setup_path` |
| Release | `deployment_approval`, `deployment`, `health_check` |
| Runtime | `current_stage`, `status`, `events`, `errors`, `retry_counts`, `approval_requests` |

Large file contents and tool logs belong in object storage/workspace; state stores references, checksums, and concise summaries. This keeps checkpoint payloads small and auditable.

## 4. Workflow nodes and routing

| Node | Type | Purpose / routes |
|---|---|---|
| `initialize_run` | Deterministic | Normalize state, initialize run timestamps and counters |
| `draft_requirements` | OpenAI Structured Outputs + Pydantic validation; deterministic no-key fallback | Produce problem, users, functionality, non-functional requirements, pages, constraints, acceptance criteria, assumptions, missing information, and targeted questions |
| `prepare_clarification` / `collect_clarification` | Deterministic + LangGraph interrupt | Persist waiting status, collect answers, resume the same thread; maximum two clarification rounds |
| `prepare_requirements_approval` / `approve_requirements` | Deterministic + LangGraph interrupt | Present the structured draft; approve, reject, or request bounded changes |
| `mark_requirements_approved` | Deterministic | Record approval and route to design generation |
| `draft_design` | OpenAI Structured Outputs + Pydantic validation; deterministic fallback | Produce navigation, page/section/component specs, user flows, responsive behavior, design tokens, states/errors, assumptions, and open questions |
| `prepare_design_approval` / `approve_design` | Deterministic + LangGraph interrupt | Present the design preview; approve, reject, or request bounded changes |
| `draft_jira_plan` | OpenAI Structured Outputs + Pydantic; deterministic fallback | Create an epic, bounded stories, acceptance criteria, and engineering tasks from approved requirements/design |
| `prepare_jira_approval` / `approve_jira_plan` | Deterministic + LangGraph interrupt | Show the Jira plan; approve, reject, or request bounded revisions before external writes |
| `create_jira_issues` | Deterministic Jira REST tool node | Reconcile run labels then create epic, stories, and subtasks sequentially; persist issue keys |
| `design_rejected` / terminal routing | Deterministic | Record decision or stop after rejection/revision limit |
| `draft_architecture` | OpenAI Structured Outputs when configured; deterministic stack policy without a key | Choose project boundaries, storage/testing decisions, structure, and exact Jira task sequence |
| `approve_architecture` | Human interrupt | Review the technical plan before paying for code generation |
| `prepare_coding` | Deterministic | Create the per-run isolated workspace and bounded Jira task queue |
| `code_next_task` | Local Qdrant + FastEmbed vector retrieval; OpenAI Structured Outputs; deterministic path/secret/size validation | Retrieve relevant existing code from the task workspace, implement one Jira task, preserve previous work, and record sources/output metadata |
| `finish_coding` | Deterministic | Mark task-by-task implementation complete and retain the run checkpoint |
| `retry_coding_task` | Deterministic API resume | Retry only the current task, at most twice; preserve earlier task outputs |
| `verify_generated_code` | Deterministic runner + optional OpenAI review | Discover nested project roots, run configured checks, scan for likely secrets, and compare each Jira acceptance criterion against supplied source evidence |
| `verification/frontend-scaffold` | Deterministic workspace tool | Add missing React/Vite entrypoint, navigation shell, and test/build configuration without replacing generated pages; dependency installation remains a user action |
| `verification/start` and `verification/retry` | Human-triggered API resume | Run or rerun checks without restarting earlier workflow nodes; cap reruns at two |
| `github_publish` | Deterministic API node | Branch/commits/PR/checks; idempotent operation keys |
| `approve_deploy` | Human interrupt | Explicit release approval |
| `deploy` / `health_check` | Deterministic API nodes | Deploy, poll, verify URL; diagnose failures |
| `complete` / `failed` | Deterministic | Terminal result and final event |

Conditional edges route based on missing answers and approval decisions. Requirements, design, and Jira plan generation each retry at most once after a model error; clarification rounds and human-requested revisions are capped at two per artifact. A persistent checkpointer enables resume using `run_id` as the thread ID. Local development uses `SqliteSaver`; Docker Compose uses `PostgresSaver`. `MemorySaver` is reserved for tests and explicit ephemeral development. API state reads come from the graph checkpoint, not a separate process-local run map.

## 5. Integrations and tool policy

- **LLM:** provider interface returning Pydantic-validated structured output; per-node timeouts, token ceilings, redacted prompts/logs, and usage accounting.
- **Jira:** Jira Cloud REST v3 adapter for epic/story/subtask create and search; shared project allowlist; deterministic run/item labels; bounded retry after transient transport/429/5xx errors; checkpoint-resumable reconciliation. No write occurs until the full issue plan is approved. User-facing API errors omit raw request and account data.
- **GitHub:** GitHub REST adapter for repo/branch/commit/PR/checks; fine-grained token, repository allowlist, secret scanning, and human-gated publication.
- **Coding RAG:** Qdrant embedded persistent storage scoped by run ID; FastEmbed CPU inference using an open model; no embedding API key or remote vector database required. The index stays on the local disk and is mounted on the Docker persistent volume. Indexing skips hidden/secret paths, dependency/build directories, lockfiles, and high-confidence credential-like files. Context is bounded and source metadata is attached to each result.
- **Execution:** one task at a time in a no-privilege, network-restricted worker; fixed allowlisted commands, CPU/memory/time limits, output truncation, no Docker socket mount.
- **Deployment:** provider adapter with approval, build provenance, status polling, health check, and rollback metadata.
- **MCP:** not needed for the first version. Internal typed service interfaces are simpler and safer for fixed integrations. Add an MCP server only when these capabilities must be exposed interoperably to multiple independent clients/agents; it should reuse the same service layer and authorization checks.

## 6. Reliability, security, and observability

- Postgres stores checkpoints, run metadata, event history, approvals, and integration idempotency records.
- Each external create/publish/deploy action records intent before execution and reconciliation data after execution.
- Resume uses the same thread/run ID; nodes are written to be idempotent and state updates are append/merge-safe.
- Human approvals are explicit state records with actor, timestamp, scope, and artifact hash; edits invalidate downstream approvals.
- Credentials use environment or secret manager injection, never prompt/state/repository contents. `.env` is ignored; sample file contains blanks only.
- Log `run_id`, `node`, `attempt`, `tool`, duration, result, and provider request IDs. Track model usage/cost when returned; redact credentials, user secrets, and sensitive source data.
- Failures include a stable code, safe user message, diagnostic detail, retryability, and resume stage.

## 7. Milestones

1. **Architecture + repository skeleton** — docs, typed state, FastAPI and React shells, integration interfaces, Docker Compose, smoke checks. (Complete)
2. **Idea → requirements** — OpenAI structured-output adapter, no-key fallback, clarification loop, validated requirements, approval interrupt, resumable run APIs. (Complete)
3. **Requirements → design** — structured design, page previews, states/responsive specs, separate approval interrupt, and bounded revisions. (Complete)
4. **Design → Jira** — structured plan, review gate, Jira Cloud REST adapter, shared `SCRUM` project, issue dedupe, epic/story/subtask hierarchy, mocked integration tests. (Complete)
5. **Jira task → generated code** — architecture plan, workspace abstraction, repository-aware task loop. (Current)
6. **Testing + acceptance review** — configured checks, source-based Jira criteria review, secret-pattern scan, checkpointed results, bounded human-triggered reruns. (Complete)
7. **GitHub** — repository/branch/commit/PR/check integration and approval gates.
8. **Deployment** — provider adapter, deploy approval, status/health checks and failure handling.
9. **Complete UI + observability** — event stream, review screens, run history, trace/cost views, polish.

Verification is an explicit user action because it executes the generated project's configured scripts. The runner passes a small environment allowlist and does not install dependencies, but it runs under the backend process's operating-system account; it is not a container or OS sandbox. The user should review generated commands before starting checks. The acceptance reviewer returns `unclear` if the LLM is unavailable or omits a criterion; no automated pass is inferred in those cases. Automated code repair is not part of this milestone; a person can change the preserved workspace and request up to two retests.
