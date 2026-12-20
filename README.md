# Page-One Loop: Release-Notes Archivist Agent

A minimal, reproducible Python 3.12 benchmark demonstrating how a silent tool-argument mismatch (`page_token` vs. `cursor`) turns a paginated archivist agent into a quadratic token burner—and how **Sentry AI Agent Tracing** (`sentry-sdk` 3.x) exposes the root cause and verifies the fix.

- **Single runtime dependency:** `sentry-sdk>=3.0.0,<4.0.0` (verified on `sentry-sdk 3.1.0`)
- **Zero hardcoded credentials:** `SENTRY_DSN` and optional LLM keys are read strictly from environment variables (or a local `.env` file)
- **Deterministic by default:** seeded 30-entry corpus (`seed=42`), local deterministic planner (`local-deterministic-planner-v1`)

---

## Setup

Create a Python 3.12 virtual environment and install dependencies:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Or run directly without installing the package (after installing `sentry-sdk>=3.0.0,<4.0.0` into `.venv`):

```bash
PYTHONPATH=src .venv/bin/python -m page_one_loop
```

---

## Optional: Getting a Sentry DSN

The benchmark runs cleanly in local no-op tracing mode when `SENTRY_DSN` is unset. To send live `gen_ai.*` traces to Sentry:

1. Sign up for Sentry's free **Developer** plan at <https://sentry.io>.
2. Create a new **Python** project.
3. Copy the project's **DSN** (Client Keys).
4. Copy `.env.example` to `.env` and set `SENTRY_DSN`:

```bash
cp .env.example .env
# Edit .env and paste your DSN:
# SENTRY_DSN=https://<key>@<org>.ingest.sentry.io/<project_id>
# SENTRY_ENVIRONMENT=development
```

Or export it directly in your shell:

```bash
export SENTRY_DSN="https://<key>@<org>.ingest.sentry.io/<project_id>"
```

> **Note on `sentry-sdk 3.1.0`:** In `sentry-sdk 3.1.0`, the legacy `send_default_pii` init option was removed and replaced by `data_collection`. This project initializes Sentry with `data_collection={"gen_ai": {"inputs": True, "outputs": True}}` (and guards optional options against `sentry_sdk.consts.DEFAULT_OPTIONS` and optional helpers like `sentry_sdk.ai.set_conversation_id`).

---

## Running the Benchmark

Run both `before` and `after` modes, print the side-by-side table, and write `results.json`:

```bash
PYTHONPATH=src .venv/bin/python -m page_one_loop
```

Run a single mode:

```bash
PYTHONPATH=src .venv/bin/python -m page_one_loop --mode before
PYTHONPATH=src .venv/bin/python -m page_one_loop --mode after
```

Optional CLI flags:

- `--seed INT` (default: `42`)
- `--dataset-size INT` (default: `30`)
- `--page-size INT` (default: `5`)
- `--max-steps INT` (default: `20`)
- `--output PATH` (default: `results.json`)

### Verified Output (Local Deterministic Planner)

Measured from an actual run of `PYTHONPATH=src .venv/bin/python -m page_one_loop` (seed `42`, `30` entries, `page_size=5`, `max_steps=20`, written to `results.json`):

| Metric | Before (Page-One Loop) | After (Fixed Archivist) | Delta |
| :--- | :---: | :---: | :---: |
| Completion | False (max_steps_exceeded) | True (completed) | Fixed |
| Unique Entries | 5 / 30 | 30 / 30 | +25 |
| Tool Calls | 20 | 6 | -70.0% |
| Model Calls | 20 | 7 | -65.0% |
| Duplicates Ingested | 95 | 0 | -100.0% |
| Input Tokens | 335,156 | 7,218 | -97.8% |
| Output Tokens | 1,664 | 536 | -67.8% |
| Total Tokens | 336,820 | 7,754 | -97.7% |
| Max Context (chars) | 104,457 | 4,651 | -95.5% |
| Ignored-Arg Calls | 19 | 0 | -100.0% |
| Wall Time (ms) | 76.45 | 2.46 | -96.8% |
| Conversation ID | `page-one-loop-before-802471b2` | `page-one-loop-after-256c18e0` | distinct |

*(Wall-time numbers are uninflated `time.perf_counter()` measurements with no artificial sleeps. Exact conversation IDs and wall times vary per run.)*

---

## Finding Traces in Sentry

When `SENTRY_DSN` is set, the CLI flushes envelopes in a `finally` block (`timeout=5.0s`). Open your Sentry project and navigate to:

1. **Dashboards → AI Agents**: compare token usage, tool call counts, error rate, and run duration across `before` vs. `after`.
2. **AI Spans**: inspect the strictly non-overlapping sibling hierarchy under `invoke_agent release-notes-archivist`:
   - `gen_ai.invoke_agent`: root summary with `archivist.mode`, `archivist.completed`, `archivist.stop_reason`, `archivist.unique_entries`, `archivist.duplicate_entries`, and summed token usage.
   - `gen_ai.chat`: per-turn model span with `gen_ai.usage.*`, `archivist.context_chars`, `archivist.token_count_source`, and `gen_ai.input.messages` / `gen_ai.output.messages` (capped at 32 KB with `...[truncated]` marker when oversized, while token counts are always computed on the full untruncated context).
   - `gen_ai.execute_tool`: per-call tool span showing `gen_ai.tool.call.arguments`, `archivist.cursor_sent`, `archivist.cursor_next`, `archivist.items_returned`, `archivist.new_unique_items`, `archivist.duplicate_items`, `archivist.guard_tripped`, and **`archivist.ignored_args="page_token"`** in `before` mode.
3. **Conversations**: each run sets a distinct `gen_ai.conversation.id` (`page-one-loop-before-<id>` vs. `page-one-loop-after-<id>`) via both `sentry_sdk.ai.set_conversation_id()` and explicit span attributes.

---

## Honesty Note: Simulated Planner & Token Estimator

- **Planner:** By default, this project uses `LocalDeterministicPlanner`, explicitly reported in stdout, `results.json`, and Sentry spans as model `local-deterministic-planner-v1` with provider `local-simulated`. It deterministically reproduces the stale `page_token` contract bug in `before` mode and canonical `cursor` pagination in `after` mode so anyone can reproduce the benchmark offline at zero cost.
- **Token counts:** When using the local planner (or when an LLM endpoint omits `usage`), tokens are **estimated** (`archivist.token_count_source="estimated"`) directly from the **actual serialized message array and assistant output** using the chunk heuristic in `src/page_one_loop/tokens.py`:
  1. Split with `re.findall(r"\w+|[^\w\s]", text)`.
  2. Chunks of length `<= 4` count as `1` token; longer chunks count as `ceil(len(chunk) / 4)`.
  3. Add `4` framing tokens per chat message plus `role` and `content` tokens, and `2` assistant reply primer tokens per request.
  - Because JSON punctuation (`{`, `}`, `"`, `:`, `,`) counts as 1 token per character under this regex, absolute counts on JSON-heavy prompts run higher than `cl100k_base` (which merges common JSON token pairs), while still faithfully capturing the quadratic context growth (`335,156` vs. `7,218`, `-97.8%`).

---

## Optional: Using a Real OpenAI-Compatible LLM

To switch from `local-deterministic-planner-v1` to a real model (using Python's stdlib `urllib.request` only), set all three environment variables:

```bash
export OPENAI_API_KEY="sk-..."
export OPENAI_BASE_URL="https://api.openai.com/v1"
export MODEL_NAME="gpt-4o-mini"

PYTHONPATH=src .venv/bin/python -m page_one_loop
```

When the provider returns `usage.prompt_tokens` and `usage.completion_tokens`, those exact counts are recorded and tagged `archivist.token_count_source="provider"`. Note that frontier LLMs in `before` mode may occasionally notice duplicate Page 1 results and stop earlier than `max_steps=20`, so `LocalDeterministicPlanner` remains the reproducible baseline.

---

## Running Tests

```bash
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

The test suite covers:
- Deterministic dataset generation and entry size budget (`test_dataset_and_tool.py`)
- Permissive (`page_token` silently ignored) vs. strict (`ToolArgumentError`) pagination (`test_dataset_and_tool.py`)
- Token estimator monotonicity, framing overhead, and compaction ratio (`test_tokens.py`)
- `before` failure (`max_steps_exceeded`, 20 tool calls, 5/30 unique, 95 dupes) and `after` completion (6 tool calls, 30/30 unique, 0 dupes) (`test_agent_modes.py`)
- Cursor-progress guard + circuit breaker halting against a broken server that ignores valid `cursor` values and against repeated strict validation errors (`test_agent_modes.py`)
- Span hierarchy, non-overlapping sibling timestamps, `gen_ai.*` attributes, `ignored_args`, 32 KB truncation marker, no-DSN no-op, and real `sentry-sdk 3.1.0` span envelope serialization (`test_tracing.py`)
