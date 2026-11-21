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

The API does not execute generated code. A worker with a read-only base image and isolated writable workspace handles code and tests. Secrets are injected only into the specific adapter that needs them. Jira and GitHub are platform-level connections shared by every workflow run: the configured Jira project key and GitHub owner are defaults, each generated application gets its own issue hierarchy and repository, and project runs store only references to those resources. The connected GitHub owner is `shasneXD`; Jira project credentials/key are not exposed through a connector in this workspace and must be configured securely when that milestone begins. Credentials are never copied into generated projects.

## 2. End-to-end flow

1. UI submits an idea and optional constraints to `POST /api/runs`.
2. API validates input, creates a run ID and idempotency key, then starts the graph.
3. The Requirements node calls OpenAI Structured Outputs when `OPENAI_API_KEY` is configured and validates the result against a Pydantic model. Otherwise, the deterministic fallback asks targeted questions and records only known facts.
4. If important information is missing, LangGraph pauses at a clarification interrupt. The UI submits answers to `POST /api/runs/{run_id}/clarifications`; the same checkpoint resumes and updates the draft.
5. The structured requirements are returned with open questions/assumptions visible. The graph pauses at a requirements approval interrupt; `POST /api/runs/{run_id}/requirements/approval` approves, requests bounded changes, or rejects the draft.
5. Design and architecture nodes produce validated JSON specs and a preview. Human approval gates Jira creation.
6. Jira service creates the epic, stories, and tasks using external issue IDs stored in state. Retry uses idempotency checks to avoid duplicates.
7. Coding iterates over approved tasks, inspecting current files before planning and editing. Each task has its own branch/commit intent and bounded repair counter.
8. Review/test nodes run unit/integration tests, lint, type checks, and build in the isolated worker. Failed checks route to a task repair node up to the configured limit, then escalate.
9. GitHub service creates/updates the repository, pushes the branch, opens a PR, and reads required checks. Human approval is required before consequential pushes/merges according to configured policy.
10. After deployment approval, the provider adapter deploys, polls status, performs a health check, then returns the URL. Failures route to diagnosis; no failed deployment is marked successful.

The UI subscribes to run events (SSE planned after the first vertical slice) and also supports polling. Every transition emits a timestamped event so refreshes and resumed runs show accurate progress.

## 3. LangGraph state contract

The implementation starts with `backend/app/workflow/state.py`. It is intentionally normalized and typed so nodes can update only their output fields.

| Field group | State content |
|---|---|
| Identity/input | `run_id`, `idea`, `constraints`, `created_at`, `idempotency_key` |
| Product | `clarification_questions`, `clarification_answers`, `clarification_round`, `requirements`, `requirements_approved`, `requirements_feedback`, `requirements_revision_count`, `approval_decision` |
| Design/architecture | `design_spec`, `design_approved`, `architecture`, `architecture_approved` |
| Planning | `jira_project_key`, `jira_epic`, `stories`, `engineering_tasks`, external issue IDs |
| Coding | `implementation_plan`, `workspace`, `generated_files`, `repository`, `branch`, `commits`, `pull_request` |
| Verification | `test_results`, `lint_results`, `typecheck_results`, `build_result`, acceptance-criteria coverage |
| Release | `deployment_approval`, `deployment`, `health_check` |
| Runtime | `current_stage`, `status`, `events`, `errors`, `retry_counts`, `approval_requests` |

Large file contents and tool logs belong in object storage/workspace; state stores references, checksums, and concise summaries. This keeps checkpoint payloads small and auditable.

## 4. Workflow nodes and routing

| Node | Type | Purpose / routes |
|---|---|---|
| `initialize_run` | Deterministic | Normalize state, initialize run timestamps and counters |
| `draft_requirements` | OpenAI Structured Outputs + Pydantic validation; deterministic no-key fallback | Produce problem, users, functionality, non-functional requirements, pages, constraints, acceptance criteria, assumptions, missing information, and targeted questions |
| `prepare_clarification` / `collect_clarification` | Deterministic + LangGraph interrupt | Persist waiting status, collect answers, resume the same thread; maximum two clarification rounds |
| `prepare_approval` / `approve_requirements` | Deterministic + LangGraph interrupt | Present the structured draft; approve, reject, or request bounded changes |
| `complete_requirements` / `reject_or_escalate` | Deterministic | Record decision or stop after rejection/revision limit |
| `design` | LLM-driven structured design | Pages, flows, layout, components, responsive/error/empty states, tokens |
| `approve_design` | Human interrupt | Gate Jira planning and downstream cost |
| `architecture` | LLM-supported, deterministic validation | Tech boundaries, APIs, repo structure, testing and release strategy |
| `jira_plan` | LLM decomposition + deterministic API calls | Epic/stories/tasks; store Jira IDs and deduplicate retries |
| `approve_implementation` | Human interrupt | Confirm repository target and implementation scope |
| `inspect_repository` | Deterministic tool node | Clone/read current repo and branch; produce bounded file index |
| `implement_task` | LLM planning + isolated code tool | Handle one Jira task; preserve existing work and return patch/commit data |
| `verify` | Deterministic tool node | Run checks and map failures to acceptance criteria |
| `repair_or_escalate` | Conditional | Bounded repair loop; escalate after max attempts |
| `github_publish` | Deterministic API node | Branch/commits/PR/checks; idempotent operation keys |
| `approve_deploy` | Human interrupt | Explicit release approval |
| `deploy` / `health_check` | Deterministic API nodes | Deploy, poll, verify URL; diagnose failures |
| `complete` / `failed` | Deterministic | Terminal result and final event |

Conditional edges route based on missing answers and approval decisions. The requirements node retries at most once after a model error; clarification rounds and human-requested revisions are capped at two. A persistent checkpointer enables resume using `run_id` as the thread ID. Local development uses `MemorySaver`; deployed environments must use PostgreSQL checkpointer. API state reads come from the graph checkpoint, not a separate process-local run map.

## 5. Integrations and tool policy

- **LLM:** provider interface returning Pydantic-validated structured output; per-node timeouts, token ceilings, redacted prompts/logs, and usage accounting.
- **Jira:** REST adapter for epic/story/task create/read/update; project allowlist, operation keys, retry-after handling, and external ID reconciliation.
- **GitHub:** GitHub REST adapter for repo/branch/commit/PR/checks; fine-grained token, repository allowlist, secret scanning, and human-gated publication.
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
2. **Idea → requirements** — OpenAI structured-output adapter, no-key fallback, clarification loop, validated requirements, approval interrupt, resumable run APIs. (Current)
3. **Requirements → design** — structured design, preview, states/responsive specs, approval.
4. **Design → Jira** — real Jira API integration, dedupe, epic/story/task relationships, integration tests using mocks.
5. **Jira task → generated code** — architecture plan, workspace abstraction, repository-aware task loop.
6. **Testing + repair** — isolated runner, checks, criteria mapping, bounded repair/escalation.
7. **GitHub** — repository/branch/commit/PR/check integration and approval gates.
8. **Deployment** — provider adapter, deploy approval, status/health checks and failure handling.
9. **Complete UI + observability** — event stream, review screens, run history, trace/cost views, polish.
