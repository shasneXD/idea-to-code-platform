# Idea-to-Code system architecture

## 1. System boundaries

| Layer | Responsibility | Implementation |
|---|---|---|
| Frontend | Idea intake, clarification, approvals, progress, artifacts, run history | React + TypeScript + Vite with REST and polling |
| API | Run intake, validation, attribution, approval and recovery | FastAPI + Pydantic with loopback defaults and an authenticated bearer mode |
| Orchestration | Stateful transitions, routing, checkpoints, interrupt/resume, bounded retries | LangGraph |
| Persistence | Workflow checkpoints, audit events, Jira operation claims | SQLite for native runs and socket-only PostgreSQL for Compose |
| Agent nodes | Focused structured reasoning tasks | LLM-backed requirements/design/planning/architecture/review nodes |
| Integration services | Jira Cloud issue hierarchy | Deterministic REST adapter and durable item ledger |
| Coding workspace | Read existing repo, edit task-scoped files, run checks | Ephemeral isolated Docker worker with resource/time limits |
| Deployment (planned) | Publish and deploy an approved artifact, health check | Provider and GitHub interfaces reserved for future milestones |
| Observability | Run events, failure codes, model latency and usage | Checkpointed workflow events and backend logs |

The API prepares a bounded snapshot of the selected workspace for verification. A disposable non-root worker runs the checks with an isolated writable directory and networking disabled. The internal Compose broker authenticates API requests and holds the Docker socket, so its process and host belong to the trusted infrastructure. Bearer mode enforces run ownership and attributes decisions. Jira still uses one configured project connection. The Compose stack is designed for a trusted host and operators.

## 2. End-to-end flow

1. UI submits an idea and optional constraints to `POST /api/runs`.
2. API validates input, creates a run ID and idempotency key, then starts the graph.
3. The Requirements node calls OpenAI Structured Outputs when `OPENAI_API_KEY` is configured and validates the result against a Pydantic model. Otherwise, the deterministic fallback asks targeted questions and records only known facts.
4. If important information is missing, LangGraph pauses at a clarification interrupt. The UI submits answers to `POST /api/runs/{run_id}/clarifications`; the same checkpoint resumes and updates the draft.
5. The structured requirements are returned with open questions/assumptions visible. The graph pauses at a requirements approval interrupt; `POST /api/runs/{run_id}/requirements/approval` approves, requests bounded changes, or rejects the draft.
6. After requirements approval, the design node produces validated pages/sections/components, navigation, user flows, responsive behavior, design tokens, UI states, assumptions, and open questions. A page preview is rendered in the UI.
7. The graph pauses for a separate design approval. Approval gates Jira planning; change requests allow at most two automated revision passes.
8. The Jira planning node drafts the hierarchy and assigns stable engineering-criterion IDs, targets, and required evidence. Each of the four review stages requires the current approval ID and artifact digest. The API serializes workflow mutations per run and validates the exact pending approval before resuming. A stale decision returns 409. A typed resume action can continue a saved automatic transition after an interruption.
9. Before each Jira POST, the adapter claims the item in a durable operation table. It stores confirmed issue keys and retains uncertain claims for reconciliation by stable Jira labels and the expected parent. An uncertain claim can be checked again as Jira search catches up. Architecture recovery starts at the architecture node and preserves confirmed Jira issues.
10. Architecture approval gates the sequential coding queue. The coding node ranks workspace candidates before reading and can refine the selection with local vectors. A model that needs missing context can request up to three existing files for one bounded follow-up. Existing files are editable only with their full contents in context. Each task stages its complete change set and file hashes in a durable journal. A retry reconciles staged changes before calling the model again.
11. The operator explicitly starts verification. Command checks and source review use the same captured workspace. Approved runtime criteria match exact check IDs. A source criterion can go to a model for interpretation and requires a quote from a named file. Missing, stale, or unbound evidence stays not verified. The report records the snapshot digest, and an interrupted run can resume the verification action.
12. **Planned** GitHub repository publication, branch, PR, and checks.
13. **Planned** Deployment approval, provider execution, health checks, and hosted URL.

The UI polls for progress. In local mode the browser remembers the active run ID, and a one-time `/api/runs/import` endpoint can migrate an explicitly approved Milestone 3 response. Bearer mode restores runs by URL after authentication and disables this legacy import. Native API runs default to a permission-restricted SQLite checkpoint. Docker Compose uses PostgreSQL.

## 3. LangGraph state contract

The implementation starts with `backend/app/workflow/state.py`. It is intentionally normalized and typed so nodes can update only their output fields.

| Field group | State content |
|---|---|
| Identity/input | `run_id`, `idea`, `constraints`, `created_at`, `idempotency_key` |
| Product | `clarification_questions`, `clarification_answers`, `clarification_round`, `requirements`, `requirements_approved`, `requirements_feedback`, `requirements_revision_count`, `approval_decision` |
| Design/architecture | `design_spec`, `design_approved`, `architecture`, `architecture_approved` |
| Planning | `jira_project_key`, `jira_plan`, `jira_plan_feedback`, `jira_plan_revision_count`, `jira_issue_map`, `jira_partial_issue_map`, Jira approval request and decision history |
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
| `prepare_jira_approval` / `approve_jira_plan` | Deterministic + LangGraph interrupt | Bind each decision to the current approval ID and Jira plan digest |
| `create_jira_issues` | Deterministic Jira REST tool node | Claim each item, create the hierarchy, and reconcile uncertain results using labels and parent keys |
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
| GitHub publication and deployment | Planned | Publication, release approval, provider execution, and health checks |

Conditional edges route based on missing answers and approval decisions. Requirements, design, and Jira plan generation each retry at most once after a model error; clarification rounds and human-requested revisions are capped at two per artifact. A persistent checkpointer enables resume using `run_id` as the thread ID. Local development uses `SqliteSaver`; Docker Compose uses `PostgresSaver`. `MemorySaver` is reserved for tests and explicit ephemeral development. API state reads come from the graph checkpoint, not a separate process-local run map.

## 5. Integrations and tool policy

- **LLM.** Provider calls return Pydantic-validated structured output. The OpenAI client has a configurable per-request timeout and output token ceiling, with SDK retries disabled. The benchmark measures coding-call usage where the provider returns it.
- **Jira:** The REST v3 adapter uses stable item labels, durable claims, and parent checks. An ambiguous create stays in reconciliation until the existing key is confirmed or an operator investigates. Runs approved before the operation ledger also reconcile existing issue labels and pause when the next item is missing. Recovery responses carry typed `available_actions` for the actual pending stage.
- **GitHub (planned):** Repository, branch, commit, PR, and check operations with human-gated publication.
- **Coding RAG:** Qdrant embedded persistent storage scoped by run ID; FastEmbed CPU inference using an open model; no embedding API key or remote vector database required. The index stays on the local disk and is mounted on the Docker persistent volume. Indexing skips hidden/secret paths, dependency/build directories, lockfiles, and high-confidence credential-like files. Context is bounded and source metadata is attached to each result.
- **Execution:** Fixed command selection, per-job containers with no network or host mounts, CPU, memory, process and time limits, and bounded streamed log tails.
- **Deployment (planned):** Provider adapter with approval, status polling, and health checks.
- **MCP:** not needed for the first version. Internal typed service interfaces are simpler and safer for fixed integrations. Add an MCP server only when these capabilities must be exposed interoperably to multiple independent clients/agents; it should reuse the same service layer and authorization checks.

## 6. Reliability, security, and observability

- SQLite or PostgreSQL stores workflow checkpoints and Jira item operations in separate transactions. The coding workspace journal records file changes independently of either database transaction.
- Jira stores the operation claim before sending a create and the confirmed key afterward. Workspace recovery resumes the exact staged task after an interrupted batch.
- Resume uses the same thread ID and public run ID. The four approval gates record requests and decisions in an append-only history with actor, timestamp, scope, and artifact hash.
- API and provider credentials come from server configuration. Known credential patterns in a captured workspace block verification and transmission to the runner or source reviewer.
- Coding calls record provider status, latency, and available token usage. Workflow failures surface stage-specific messages and a recovery action when one is available.

## 7. Milestones

1. **Architecture + repository skeleton** — docs, typed state, FastAPI and React shells, integration interfaces, Docker Compose, smoke checks. (Complete)
2. **Idea → requirements** — OpenAI structured-output adapter, no-key fallback, clarification loop, validated requirements, approval interrupt, resumable run APIs. (Complete)
3. **Requirements → design** — structured design, page previews, states/responsive specs, separate approval interrupt, and bounded revisions. (Complete)
4. **Design → Jira** — structured plan, review gate, Jira Cloud REST adapter, configurable project, issue dedupe, epic/story/subtask hierarchy, mocked integration tests. (Complete)
5. **Jira task → generated code** — architecture plan, workspace journal, repository-aware task loop. (Complete)
6. **Testing + acceptance review** — configured checks, source-based Jira criteria review, secret-pattern scan, checkpointed results, bounded human-triggered reruns. (Complete)
7. **GitHub** — repository/branch/commit/PR/check integration and approval gates.
8. **Deployment** — provider adapter, deploy approval, status/health checks and failure handling.
9. **Complete UI + observability** — event stream, review screens, run history, trace/cost views, polish.

Verification is an explicit user action. Supply project dependencies in the workspace before verifying checks that need them. A missing runner produces a blocked check. Retests reuse the saved workspace and report results for the new run of checks.
