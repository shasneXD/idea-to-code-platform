# Coding model benchmark

The benchmark compares path selection, vector retrieval, and vector retrieval with one optional context-repair call. Each variant starts from the same five synthetic workspaces and gets the same initial task instructions, architecture, and file inventory. The harness checks that these inputs match across the three variants. Retrieval determines the source context supplied with those instructions.

| Task | What the fixture checks |
|---|---|
| Shipping quote | The free-shipping boundary and the rush-shipping exception |
| Contact opt-in | A new module that normalizes values and rejects unrecognized input |
| Refund policy | The eligibility window and the shared order-status catalog across two files |
| Order history route | Member and admin access through the JSON route map, with prior rules preserved |
| Retry limits | Priority-specific limits and behavior at zero and beyond the allowed attempts |

Completion requires passing the task’s deterministic checks. The checks parse JSON or interpret a bounded subset of Python syntax over fixed inputs. They can classify a solution as unmeasured when its syntax falls outside that subset. Unrelated edits are changed files outside the fixture’s defined scope. Elapsed time includes retrieval, model calls, and workspace application. Token totals come from the provider’s reported usage.

## Live results from December 1, 2026

All 15 requests to `gpt-4.1-mini` returned a code proposal. Each task ran once per variant.

| Variant | Passed source checks | Existing edit targets selected | Applied unrelated edits | Calls | Input / output tokens | Median task time |
|---|---:|---:|---:|---:|---:|---:|
| Path, one call | 3/5 | 3/5 | 0 | 5 | 4,750 / 1,387 | 6.87 s |
| Vector, one call | 5/5 | 5/5 | 0 | 5 | 4,881 / 1,282 | 6.80 s |
| Vector with optional repair | 5/5 | 5/5 | 0 | 5 | 4,881 / 1,210 | 5.07 s |

Path selection missed the shared status catalog for the refund task, so the patch changed the refund window and left a required status out. The retry-limit case stopped before a patch was applied, with its target absent from the initial editable context. Both vector variants selected the relevant files and passed those checks. The live run never triggered repair and predates the explicit context-request response contract. It provides no measurement of an extra call’s impact. API response times vary across trials, and the two vector variants made separate initial requests.

In the credential-free retrieval run, median time was 3.2 ms for path selection and 251 ms for vector selection with cached embeddings. One task creates a new file, so existing-file coverage excludes that target. In the scripted smoke run, the initial vector selection deliberately withholds two existing targets. The scripted model explicitly requests the missing file for each task. The follow-up supplies it, applies the patch, and passes the source checks.

## Reproduce

From `backend/`, run `./.venv/bin/python -m scripts.compare_retrieval --with-code-model` with an OpenAI key in the environment. The command emits JSON Lines for each task and each variant. Use `--offline-smoke` to exercise the paths with scripted responses or omit the flag to measure retrieval without model calls. [Benchmark script](../backend/scripts/compare_retrieval.py) · [Fixture definitions](../backend/scripts/coding_benchmark_fixtures.py)
