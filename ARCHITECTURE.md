# Architecture Brief: Page-One Loop (Release-Notes Archivist Agent)

A minimal, reproducible Python 3.12 project for the **DEV Sentry Agent Tracing Challenge** that demonstrates how a silent tool-argument mismatch (`page_token` vs. `cursor`) turns a paginated archivist agent into an unbounded, quadratically growing token burner—and how Sentry AI Agent Tracing (`sentry-sdk` 3.x) exposes the root cause and verifies the fix.

---

## 1. File Layout

```text
sentry-agent/
├── .env.example                 # SENTRY_DSN, optional OPENAI_* / MODEL_NAME vars
├── .gitignore                   # __pycache__, .venv, .env, results.json, etc.
├── pyproject.toml               # Python >=3.12, single runtime dep: sentry-sdk>=3.0.0,<4.0.0
├── README.md                    # Setup, run instructions, before/after walkthrough, Sentry UI guide
├── src/
│   └── page_one_loop/
│       ├── __init__.py
│       ├── __main__.py          # `python -m page_one_loop` entry point
│       ├── config.py            # Dataclasses for RunConfig, BenchmarkConfig, env loading
│       ├── dataset.py           # Seeded deterministic release-notes generator
│       ├── tool_api.py          # Paginated `list_release_notes` API (legacy permissive vs. strict schema)
│       ├── tokens.py            # Documented deterministic token estimator on actual serialized context
│       ├── llm.py               # Planner interface: LocalDeterministicPlanner + StdlibOpenAIPlanner
│       ├── tracing.py           # sentry-sdk 3.x manual gen_ai instrumentation + no-op/in-memory recorder
│       ├── agent.py             # ArchivistAgent loop (before vs. after modes, compaction, guards)
│       └── benchmark.py         # Single-command runner: runs before+after, prints table, writes results.json
└── tests/
    ├── __init__.py
    ├── test_dataset_and_tool.py # Seed determinism, pagination, strict vs. permissive arg handling
    ├── test_tokens.py           # Estimator monotonicity, JSON/prose calibration, framing overhead
    ├── test_agent_modes.py      # Before fails (max_steps, dupes, token blowup); after completes cleanly; circuit breaker
    └── test_tracing.py          # Span hierarchy, gen_ai.* attributes, conversation id, no-DSN no-op
```

---

## 2. Module Responsibilities

| Module | Responsibility |
| :--- | :--- |
| `config.py` | Parses env vars (`SENTRY_DSN`, `SENTRY_ENVIRONMENT`, optional `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `MODEL_NAME`) and CLI flags (`--mode`, `--seed`, `--dataset-size`, `--page-size`, `--max-steps`, `--output`). Never hardcodes credentials. |
| `dataset.py` | Generates a seeded corpus of realistic release notes (`id`, `version`, `released_at`, `category`, `title`, `summary`, `body`) via `random.Random(seed)`. Each entry is ~850–900 chars (~220–240 tokens) so raw pagination payloads meaningfully inflate context. |
| `tool_api.py` | Exposes `list_release_notes` + its JSON Schema (`cursor: str | None`, `limit: int`). Supports two modes: **permissive (`strict_validation=False`, "before")** silently ignores unknown kwargs (`page_token`) and returns Page 1 forever; **strict (`strict_validation=True`, "after")** validates arg keys/types against the schema and raises `ToolArgumentError` on unknown parameters. |
| `tokens.py` | Computes `input_tokens` and `output_tokens` directly from the exact serialized prompt messages and model response text using a documented heuristic estimator (see §5). |
| `llm.py` | Defines `Planner` protocol returning structured decisions (`call_tool(name, args)` or `final_summary(text)`) + token usage + model/provider metadata. Default `LocalDeterministicPlanner` is transparently identified as `local-deterministic-planner-v1` (provider: `local-simulated`). When `OPENAI_API_KEY` + `OPENAI_BASE_URL` + `MODEL_NAME` are all set, `StdlibOpenAIPlanner` calls `/chat/completions` using `urllib.request` only. |
| `tracing.py` | Encapsulates all `sentry-sdk` 3.x calls behind a thin `AgentTracer` wrapper. Initializes Sentry only when `SENTRY_DSN` is present; otherwise runs in clean no-op mode while still supporting an optional in-memory span recorder for `unittest`. Flushes via `sentry_sdk.flush(timeout=5.0)` in a `finally` block. |
| `agent.py` | Implements `ArchivistAgent` with explicit `before` and `after` behavior flags:<br>• **Before**: sends stale arg `page_token` instead of `cursor`; appends raw tool JSON to message history; no dedupe; no cursor-progress guard; no circuit breaker.<br>• **After**: sends canonical `cursor` validated against tool schema; deduplicates entries by `id` in an out-of-band archive store; compacts tool observations in LLM context to `[{id, title}]` only; enforces a cursor-progress guard (tracks `seen_cursors` + checks `next_cursor != sent_cursor`); trips a circuit breaker after `2` consecutive non-advancing or validation-error turns. |
| `benchmark.py` | Orchestrates one-command execution (`python -m page_one_loop`): runs `before` then `after` with identical dataset/seed, collects metrics (`tool_calls`, `model_calls`, `input_tokens`, `output_tokens`, `duplicates`, `unique_entries`, `completion`, `stop_reason`, `wall_time_ms`), renders a side-by-side Markdown/ASCII table to stdout, writes `results.json`, and flushes Sentry before exit. |

---

## 3. Sentry SDK 3.x Manual Instrumentation Spec

### Initialization & Lifecycle
- Enabled **only** if `os.getenv("SENTRY_DSN")` is non-empty:
  ```python
  sentry_sdk.init(
      dsn=dsn,
      traces_sample_rate=1.0,
      send_default_pii=False,
      data_collection={"gen_ai": {"inputs": True, "outputs": True}},
  )
  ```
- Without `SENTRY_DSN`, `sentry_sdk.init()` is not called (or gracefully no-ops) and all tracing helpers become lightweight no-ops.
- Always calls `sentry_sdk.flush(timeout=5.0)` in `benchmark.py`'s `finally` block before process exit.
- Sets conversation correlation via `sentry_sdk.ai.set_conversation_id(conversation_id)` (guarded via `getattr` fallback) **and** explicitly attaches `gen_ai.conversation.id` to spans so every run (`before` vs. `after`) gets a distinct, inspectable conversation ID (e.g., `page-one-loop-before-<run_id>` and `page-one-loop-after-<run_id>`).

### Span Hierarchy (Strictly Non-Overlapping Siblings)
Uses Sentry SDK 3.x's `sentry_sdk.start_span(name=..., attributes={...})` and `span.set_attribute(...)` (no legacy `start_transaction` or `set_data`). `gen_ai.chat` always closes **before** `gen_ai.execute_tool` opens so latencies never overlap:

```text
invoke_agent release-notes-archivist          [sentry.op = "gen_ai.invoke_agent"]
├── chat <model_name>                         [sentry.op = "gen_ai.chat"]        (step 1)
├── execute_tool list_release_notes           [sentry.op = "gen_ai.execute_tool"] (step 1)
├── chat <model_name>                         [sentry.op = "gen_ai.chat"]        (step 2)
├── execute_tool list_release_notes           [sentry.op = "gen_ai.execute_tool"] (step 2)
...
└── chat <model_name>                         [sentry.op = "gen_ai.chat"]        (final summary, after-mode only)
```

### Span & Attribute Table

| Span | `name` | `sentry.op` | Required `gen_ai.*` Attributes | Diagnostic / Challenge Attributes |
| :--- | :--- | :--- | :--- | :--- |
| **Root Agent** | `invoke_agent release-notes-archivist` | `gen_ai.invoke_agent` | `gen_ai.operation.name="invoke_agent"`, `gen_ai.agent.name="release-notes-archivist"`, `gen_ai.conversation.id`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.usage.input_tokens` (run sum), `gen_ai.usage.output_tokens` (run sum) | `archivist.mode` (`"before"`\|`"after"`), `archivist.completed` (bool), `archivist.stop_reason`, `archivist.tool_calls`, `archivist.model_calls`, `archivist.unique_entries`, `archivist.duplicate_entries`, `archivist.dataset_size` |
| **Model Turn** | `chat <model_name>` | `gen_ai.chat` | `gen_ai.operation.name="chat"`, `gen_ai.agent.name`, `gen_ai.conversation.id`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.total_tokens`, `gen_ai.input.messages` (JSON, truncated if >32 KB), `gen_ai.output.messages` (JSON) | `archivist.step`, `archivist.context_messages`, `archivist.context_chars`, `archivist.token_count_source` (`"estimated"`\|`"provider"`) |
| **Tool Call** | `execute_tool list_release_notes` | `gen_ai.execute_tool` | `gen_ai.operation.name="execute_tool"`, `gen_ai.agent.name`, `gen_ai.conversation.id`, `gen_ai.tool.name="list_release_notes"`, `gen_ai.tool.call.arguments` (JSON), `gen_ai.tool.output` (truncated JSON summary) | `archivist.step`, `archivist.cursor_sent`, `archivist.cursor_next`, `archivist.items_returned`, `archivist.new_unique_items`, `archivist.duplicate_items`, `archivist.ignored_args` (non-empty in `before`!), `archivist.guard_tripped` (bool) |

- On `before` failure (`max_steps_exceeded`) or schema/circuit-breaker error, the span records `error.type` and `sentry.status.message` (and captures a structured message/exception when appropriate) so Sentry flags the failed trace clearly.

---

## 4. Exact Before / After Parameters & Expected Quantitative Contrast

| Parameter | Value | Rationale |
| :--- | :--- | :--- |
| `seed` | `42` | Fully reproducible dataset across runs and tests |
| `dataset_size` | `30` entries | Large enough for multi-page traversal; small enough for sub-second local runs & cheap real-LLM verification |
| `page_size` | `5` entries/page | Produces exactly **6 pages** (`None` → `c:5` → `c:10` → `c:15` → `c:20` → `c:25` → `None`) |
| `max_steps` | `20` iterations | High enough that `before` clearly displays quadratic token blowup (20 steps vs. 6 needed), low enough to stay fast even with a real LLM |
| `circuit_breaker_threshold` | `2` consecutive stalled/error turns | In `after`, guarantees even an upstream pagination bug halts in ≤2 extra calls |
| `entry_size` | ~850–900 chars/entry (~1,150 tokens/raw page) | Compaction (`id` + `title` only) shrinks each page to ~90 tokens (**~12.7x** smaller per page) |

### Projected Before vs. After Metrics (Local Deterministic Planner)

| Metric | Before (Page-One Loop) | After (Fixed Archivist) | Delta |
| :--- | :---: | :---: | :---: |
| **Completion** | `False` (`max_steps_exceeded`) | `True` (`completed`) | Fixed |
| **Unique Entries Archived** | `5 / 30` (16.7%) | `30 / 30` (100%) | +25 entries |
| **Tool Calls** | `20` (all Page 1) | `6` (Pages 1–6) | **-70%** |
| **Model Calls** | `20` (aborted before summary) | `7` (6 fetch turns + 1 summary) | **-65%** |
| **Duplicate Entries Ingested** | `95` (`19 × 5`) | `0` | **-100%** |
| **Total Input Tokens** | **~220,000** ($O(N^2)$ raw-page accumulation: $\sum_{k=0}^{19} k = 190$ raw pages) | **~2,800 – 3,500** (compacted `id`+`title` only) | **~-98.5%** |
| **Wall Time** | Honest real elapsed time (higher due to 20 turns + repeated JSON serialization; amplified further with real LLM) | Significantly lower (6 tool calls, tiny context) | Faster |

*(Note: No artificial `time.sleep` inflation is added by default so wall-time metrics remain 100% honest; both modes measure `time.perf_counter()` directly.)*

---

## 5. Token Estimation Method

Implemented in `tokens.py` with zero external dependencies and always computed over the **actual serialized message array / completion string**:

1. **Chunking (BPE proxy)**: Split text with `re.findall(r"\w+|[^\w\s]", text)`.
   - Each chunk with `len(chunk) <= 4` counts as `1` token.
   - Each chunk with `len(chunk) > 4` counts as `math.ceil(len(chunk) / 4)` tokens.
2. **Chat Message Framing Overhead**: For each message `{"role", "content"}`, add `4` framing tokens + `estimate_text_tokens(role) + estimate_text_tokens(content)`, plus `2` assistant reply primer tokens per `gen_ai.chat` request.
3. **Real-LLM Precedence**: When `StdlibOpenAIPlanner` is active and the API returns `usage.prompt_tokens` / `usage.completion_tokens`, those exact provider counts are recorded and `archivist.token_count_source` is set to `"provider"`; otherwise the estimator is used and tagged `"estimated"`.
4. **Properties**: Deterministic, strictly monotonic with context size, ~±10–15% of `cl100k_base` on English + JSON text, and directly captures the $O(N^2)$ input-token explosion in `before` vs. linear compacted growth in `after`.

---

## 6. Risks & Mitigations

| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| **`sentry-sdk` 3.x API drift** (e.g., `set_conversation_id` path or `start_span` kwargs across 3.x point releases) | Runtime `AttributeError` / `TypeError` when `SENTRY_DSN` is set | Isolate all Sentry imports inside `tracing.py`; verify exact installed `sentry-sdk` 3.x signature during implementation; guard optional helpers (`sentry_sdk.ai.set_conversation_id`) with safe fallbacks and always set `gen_ai.conversation.id` explicitly on spans. |
| **Oversized `gen_ai.input.messages` payload in `before` mode** | Sentry envelope/attribute truncation or dropped spans on step 15–20 | Cap serialized `gen_ai.input.messages` span attribute at a safe ceiling (e.g., 32 KB with an explicit `"...[truncated]"` marker + `archivist.context_chars` attribute) while still computing `gen_ai.usage.input_tokens` from the **full, untruncated** context. |
| **Real LLM behaves unpredictably in `before` mode** (e.g., a smart frontier model notices duplicate Page 1 results and stops early) | `before` trace might terminate differently under real LLM vs. local planner | Keep `LocalDeterministicPlanner` as the default reproducible baseline; for `StdlibOpenAIPlanner`, pass a faithful system prompt instructing the model to paginate using the (buggy) `page_token` schema in `before` mode and canonical `cursor` schema in `after` mode, and document expected variance in `README.md`. |
| **Accidentally leaking secrets or committing `results.json` / `.env`** | Security / repo hygiene issue | Read `SENTRY_DSN` and `OPENAI_API_KEY` strictly from `os.environ`; never log raw env values; set `send_default_pii=False`; include `.env`, `results.json`, and `.venv` in `.gitignore` and provide clean `.env.example`. |
| **Unflushed traces on fast CLI exit** | Missing spans in Sentry UI | Wrap the entire benchmark run in `try ... finally: tracer.flush(timeout=5.0)` and print a confirmation line when Sentry tracing is active. |
| **Unverified circuit breaker in happy-path `after` run** | Circuit breaker code exists but is never exercised | Add a dedicated `unittest` scenario in `test_agent_modes.py` injecting a broken server that ignores valid `cursor` values, proving the cursor-progress guard + circuit breaker halts in ≤2 tool calls with `stop_reason="circuit_breaker_tripped"`. |
