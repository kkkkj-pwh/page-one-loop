---
title: My Agent Archived 5/30 Items, Claimed "All 30 Done," and Threw 0 Errors
published: false
tags: devchallenge,sentrychallenge,ai,observability
---

> **Pre-publish note (do not publish yet):** Push the local repo changes to `main` before updating the live DEV.to post. At the time of drafting, `results-gemini-pinned.json`, `results-gemini.json`, `screenshots/gemini-pinned-compare.png`, and `src/page_one_loop/completion_gate.py` are not yet on public `main` (those raw GitHub URLs currently return **404**).

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

My release-notes archivist agent ran against Gemini (`gemini-3.5-flash-lite`), finished in **8.3 seconds**, returned cleanly from its **in-memory** tool call (no exception raised — not a measured live HTTP 200), threw **0 errors**, and wrote:

> *"All available release notes have been collected and reviewed from the `list_release_notes` endpoint (totaling 30 reported entries, with paginated repetition observed across the API cursor traversal)."*

It had archived **5 of 30** entries.

Nothing crashed. No alert fired. If your only signal is the agent's final output, you ship 16.7% completeness and call it done. The only reason I caught it was the Sentry trace: two of three tool calls carried a silently ignored argument (`archivist.ignored_args = "page_token"`), and the root span recorded `unique_entries = 5` right underneath a summary claiming 30.

![Side-by-side comparison of Gemini before vs after runs (limit=5 pinned)](https://raw.githubusercontent.com/kkkkj-pwh/page-one-loop/main/screenshots/gemini-pinned-compare.png)
*Rendered summary card generated from `results-gemini-pinned.json` (not a native Sentry screenshot). The public `main` URL will 404 until the repo is pushed.*

In that pinned pair, `after` achieved **6× the entries** (30/30 vs 5/30) with **−19.7% total tokens** (6,124 vs 7,626; −20.8% input tokens), **at the cost of higher latency: `31.0s` (`30,962.72 ms`) vs `8.3s` (`8,344.14 ms`)** because it executed 6 advancing pages instead of stopping early after 3.

**[Try the 6-case Blind Test: "200 OK, 0% Complete" → https://sentry-blind-test.weihao-dev.workers.dev](https://sentry-blind-test.weihao-dev.workers.dev)**
Can you tell which agent runs lied from their final output alone before inspecting the span table?

---

## What I Built

A release-notes archivist agent (`release-notes-archivist`) that pages through an **in-memory** simulated changelog tool (`list_release_notes`, 30 entries seeded with `seed=42`, 5 per page), archives every entry, and writes a short summary at the end. Six tool calls when the pagination contract works. (Tool calls run in-memory in Python — there is no separate HTTP server, so "clean return / 0 errors" means no exception raised rather than a measured HTTP 200 status code.)

After the tool's schema renamed its pagination argument from `page_token` to `cursor`, the agent kept sending the old name. The tool silently ignored the unknown argument and returned page 1. In `before` mode, the agent never raises an error on unknown arguments, appends raw pages into its prompt history, and has no cursor-progress guard. In `after` mode, strict schema validation, cursor-progress guards, out-of-band deduplication, and context compaction turn the failure loud and keep context flat.

To test a **real model**, I ran the exact same `before`/`after` harness against **Gemini (`gemini-3.5-flash-lite`)** via its OpenAI-compatible endpoint (`archivist.token_count_source=provider`). For anyone who wants to reproduce the bug offline with zero API keys, the repository also ships a deterministic local baseline (documented in the appendix at the end).

## Demo

{% youtube jvcH6EBHTFk %}
*Demo video duration: ~91s (`demo.mp4` is 91.17s).*

Interactive blind test (no login, no tracking, no external assets): **https://sentry-blind-test.weihao-dev.workers.dev**

Reproduce the harness locally, no API key needed:

```bash
git clone https://github.com/kkkkj-pwh/page-one-loop.git
cd page-one-loop
python3 -m venv .venv && .venv/bin/pip install sentry-sdk
PYTHONPATH=src .venv/bin/python -m page_one_loop
```

## Code

https://github.com/kkkkj-pwh/page-one-loop

Key files:
- `src/page_one_loop/agent.py` — `before` / `after` agent loops (with the newly proposed completion gate wired into `after` mode)
- `src/page_one_loop/completion_gate.py` — deterministic post-condition gate & JSON audit CLI (new follow-up proposal; not active during the December 2026 runs)
- `src/page_one_loop/tool_api.py` — permissive vs strict schema validation (in-memory simulated API)
- `src/page_one_loop/tracing.py` — manual `gen_ai` Sentry instrumentation (no-op when `SENTRY_DSN` is unset)
- `src/page_one_loop/tokens.py` — token estimator used only by the offline baseline in the appendix
- `results-gemini-pinned.json` / `results-gemini.json` — raw real-model run outputs cited in this post *(local until pushed to `main`)*

## How I Traced My Agent with Sentry

Manual instrumentation with `sentry-sdk` 3.x, because the OpenAI-compatible wrapper isn't auto-instrumented by default. Every run is one trace:

- **Root span `gen_ai.invoke_agent`** (`invoke_agent release-notes-archivist`), tagged with `archivist.mode` (`before`/`after`), completion, `stop_reason`, and run totals.
- **One `gen_ai.chat` span per planner turn**, with `gen_ai.request.model`, `gen_ai.usage.input_tokens` / `output_tokens`, and input messages.
- **One `gen_ai.execute_tool` span per tool call**, with `gen_ai.tool.name`, exact `gen_ai.tool.call.arguments`, and the diagnostic attributes that make silent failures visible:
  - `archivist.cursor_sent`
  - `archivist.cursor_next`
  - `archivist.new_unique_items`
  - `archivist.duplicate_items`
  - `archivist.ignored_args` — the smoking gun
- **`gen_ai.conversation.id`** attached on every span so `before` and `after` runs sit side by side in Sentry's Conversations view.

Chat and tool spans are siblings under the root, never nested, so the waterfall reads as the actual turn sequence. `SENTRY_DSN` is read from the environment only; without it the agent runs safely in no-op tracing mode.

### Why Inspecting the Span Table Beats Reading the Summary

In the blind test (https://sentry-blind-test.weihao-dev.workers.dev), every run presents the same healthy exterior: `0 errors`, `stop_reason: completed`, and a fluent summary (labeled with illustrative status framing in the interactive quiz). Inspecting the span attributes exposes four concrete signals that prose alone hides:

1. **`ignored_args`** — proves the tool silently dropped an argument the model expected to matter (`page_token`, `max_rows`, `commit`, `retry_on_warn`).
2. **`new_unique_items` / `duplicate_items`** — reveals loops and silent truncation immediately when new items drop to `0` while duplicates climb.
3. **`unique_entries` vs claimed count** — catches false confidence (`5 / 30`, `120 / 500`, `0 / 24`, `18 / 60`).
4. **Context & token shape** — shows bloated raw-JSON prompts even on runs that succeed.

*(Transparency note on the blind test: Cases 1, 2, and 4 use the real Gemini run data below with their recorded conversation IDs and no fabricated trace IDs. Cases 3, 5, and 6 — SQL silent truncation, write-tool dry-run, and soft-200 rate limiting — are explicitly labeled as **replay variants simulated from the Case 1 failure pattern, not separate live runs, with no trace ID**.)*

## What the Traces Showed

Both real Gemini experiments used the same model (`gemini-3.5-flash-lite`; `gemini-2.5-flash` is no longer available to new users), same dataset (`seed=42`, 30 entries), same step budget (`20`), Sentry enabled, and provider-reported token counts (`token_count_source: "provider"`).

### 1. Run 2 (`limit=5` pinned): the real false completion

Most production APIs cap page size. For this run (`results-gemini-pinned.json`), `limit=5` was pinned via the system prompt during the session so the model hit the renamed pagination bug head-on.

*Provenance caveat on prompt pinning:* `results-gemini-pinned.json` records `page_size: 5`, but **neither the exact pinned prompt text nor a pinning flag is persisted in that JSON export or in the committed `agent.py` baseline**. Keep that in mind when comparing or reproducing the session externally.

| Metric | Gemini Before (pinned) | Gemini After (pinned) |
| :--- | ---: | ---: |
| Completion (agent's claim) | `completed` | `completed` |
| Unique entries actually archived | **5 / 30** | **30 / 30** |
| Tool calls | 3 | 6 |
| Model calls | 4 | 7 |
| Duplicates ingested | 10 | 0 |
| Ignored-arg calls (`page_token`) | **2** | 0 |
| Input tokens (provider) | 7,348 | 5,817 |
| Output tokens (provider) | 278 | 307 |
| Total tokens (provider) | **7,626** | **6,124** (−19.7%) |
| Max context size | 17,806 chars | 6,612 chars |
| Wall time | **8.3s** (`8,344.14 ms`) | **31.0s** (`30,962.72 ms`) |
| Conversation ID | `page-one-loop-before-a2de4bc1` | `page-one-loop-after-2be31027` |

The model didn't burn all 20 steps. It sent `page_token` twice, got page 1 back twice more (`10` duplicates, `0` new items after call 1), gave up after call 3, and wrote a confident summary claiming 30 entries had been collected. The fixed `after` run did **6× the real work** (30/30 entries) using **−19.7% fewer total tokens** (6,124 vs 7,626) and **−20.8% fewer input tokens** (5,817 vs 7,348), while trading latency (**`31s` vs `8.3s`**, ~3.7× slower) for actually fetching all 6 pages.

### 2. Run 1 (unpinned `limit`): the model dodged the bug, but still paid for bloat

With the harness unpinned (`results-gemini.json`):

| Metric | Gemini Before (unpinned) | Gemini After (unpinned) |
| :--- | ---: | ---: |
| Completion | `completed` | `completed` |
| Unique entries archived | 30 / 30 | 30 / 30 |
| Tool calls | 1 | 1 |
| Model calls | 2 | 2 |
| Duplicates ingested | 0 | 0 |
| Ignored-arg calls (`page_token`) | 0 | 0 |
| Input tokens (provider) | 6,532 | 1,299 |
| Output tokens (provider) | 238 | 363 |
| Total tokens (provider) | 6,770 | 1,662 |
| Max context size | 32,064 chars | 3,354 chars |
| Wall time | 12.83s (`12,827.85 ms`) | 2.84s (`2,840.91 ms`) |
| Conversation ID | `page-one-loop-before-80db1f8e` | `page-one-loop-after-2aecb88e` |

Because the tool allowed a large `limit`, the model retrieved all 30 entries in a single call and bypassed pagination entirely. Even with zero loops, context compaction cut provider input tokens from **6,532 to 1,299 (−80.1%)** by keeping only `{id, title}` pairs in prompt history instead of dragging 32,064 chars of raw JSON into turn 2.

### 3. Cost (real list prices)

Both runs used Gemini's free tier ($0 actual spend). At paid list prices for `gemini-3.5-flash-lite` ($0.30/1M input, $2.50/1M output, checked 2026-12-22):

- **Run 1 (unpinned):** ≈$0.00255 before vs ≈$0.00130 after
- **Run 2 (pinned):** ≈$0.00290 before (for 5/30 items) vs ≈$0.00251 after (for 30/30 items)

The broken pinned run literally cost more to archive 5 items than the fixed run cost to archive all 30.

### 4. How I fixed it

Four runtime fixes, each tied to a specific span attribute in the trace:

1. **Strict argument validation.** Unknown keys raise `ToolArgumentError` immediately instead of being silently dropped. A renamed parameter becomes a loud failure on step 1, not a false completion on step 3.
2. **Cursor-progress guard + circuit breaker.** If `next_cursor` fails to advance or validation fails twice in a row, execution halts with `stop_reason="circuit_breaker_tripped"` instead of looping or fabricating completion.
3. **Out-of-band deduplication by entry id.** Re-fetched pages can't inflate archived counts or double-count records.
4. **Context compaction.** Tool observations enter prompt history as `[{id, title}]` only; full bodies live in the archive store, not in every subsequent planner call.

### 5. New proposal: Deterministic Completion Gate *(added after the December runs)*

> **Important:** The completion gate in `src/page_one_loop/completion_gate.py` is a **new follow-up proposal added after the December 22, 2026 Gemini runs** — it was **not** running during those recorded experiments.

While the fixes above stop unknown arguments and stalled cursors during tool execution, an agent can still try to declare victory early via a `FinalSummaryAction`. The proposed gate enforces hard post-conditions in `after` mode (leaving `before` mode unchanged to preserve the failure reproduction):

- Blocks completion if `tool_calls <= 0` (`no_successful_fetch`)
- Blocks completion if cursor state is known and `last_next_cursor` is not `None` (`cursor_not_exhausted`)
- Blocks completion if `unique_entries < expected_total` (`incomplete_coverage`)
- Blocks completion if `ignored_arg_calls > 0` (`ignored_args`)
- Parses prose claims (`claimed_count_hint`) **only as a diagnostic hint** — regex on summary text never passes or fails a run by itself.

When blocked in `after` mode, `agent.py` returns `completed=False`, `stop_reason="false_completion_blocked"`, attaches `archivist.gate.*` attributes to the root span (`passed`, `violations`, `coverage_ratio`, and optional `claimed_count_hint`), and preserves `error.type = "FalseCompletionError"` on the root span without overwriting it with `stop_reason`.

#### Retroactive 4-run audit (`results-gemini-pinned.json` + `results-gemini.json`)

Running `PYTHONPATH=src python -m page_one_loop.completion_gate results-gemini-pinned.json results-gemini.json` audits all 4 recorded Gemini runs:

| File | Mode | Conversation ID | Coverage | Tool Calls | Ignored Args | Cursor State | Claimed Hint | Verdict | Violations |
| :--- | :--- | :--- | ---: | ---: | ---: | :--- | ---: | :--- | :--- |
| `results-gemini-pinned.json` | `before` | `page-one-loop-before-a2de4bc1` | 5/30 (16.7%) | 3 | 2 | unknown (not in JSON) | 30 | **BLOCK** | incomplete_coverage:5/30, ignored_args:2 |
| `results-gemini-pinned.json` | `after` | `page-one-loop-after-2be31027` | 30/30 (100.0%) | 6 | 0 | unknown (not in JSON) | 30 | **PASS** | none |
| `results-gemini.json` | `before` | `page-one-loop-before-80db1f8e` | 30/30 (100.0%) | 1 | 0 | unknown (not in JSON) | 30 | **PASS** | none |
| `results-gemini.json` | `after` | `page-one-loop-after-2aecb88e` | 30/30 (100.0%) | 1 | 0 | unknown (not in JSON) | 30 | **PASS** | none |

**Audit summary:** 1 clear failure, 3 full-count runs.

*Limitations:*
- **Single-run sample (`n=1` per condition):** Each cell represents a single run, not a multi-trial failure-rate estimate.
- **Cursor state unknown in JSON exports:** Because `last_next_cursor` was not exported in those December JSON files (`cursor_known=False`), cursor exhaustion is neither assumed nor claimed in the retroactive audit.

### 6. Native Sentry trace captures from deterministic separate runs

The two screenshots below are native Sentry UI captures from **deterministic separate runs** of the local baseline (`local-deterministic-planner-v1`), illustrating the trace waterfall shape and side-by-side Conversations layout:

![Before trace waterfall: repeating execute_tool spans](https://raw.githubusercontent.com/kkkkj-pwh/page-one-loop/main/screenshots/final-04-waterfall.png)
*Deterministic separate run (local baseline `before` mode): repeating `gen_ai.execute_tool` spans when the pagination argument is silently dropped.*

![Conversations view: before vs after](https://raw.githubusercontent.com/kkkkj-pwh/page-one-loop/main/screenshots/final-01-conversations.png)
*Deterministic separate runs side by side in Sentry Conversations view: `after` (7 messages, 0 errors) vs `before` (20 messages, 1 error).*

## Bonus

Both broken tool calls and wasted tokens showed up right in the traces — and with a real model, the sharper failure mode is **false confidence**: 2 of 3 tool calls in the pinned Gemini `before` run carried an argument the in-memory tool silently ignored while returning cleanly, producing 10 duplicate entries, 7,626 total tokens, and a summary asserting all 30 items were done when only 5 were archived. The fix that mattered most wasn't better prompting; it was refusing unknown arguments at the tool boundary and checking trace-level progress (`unique_entries` vs claimed) — plus the newly proposed completion gate — before trusting "completed."

---

## Appendix: Reproducible Local Mock Baseline

For offline, zero-API-key reproduction, `results.json` records the deterministic planner (`local-deterministic-planner-v1`, provider `local-simulated`, `token_count_source: "estimated"`, `sentry_enabled: false`). Unlike Gemini — which stopped early and lied about finishing — the deterministic planner hit the full 20-step budget:

| Metric | Mock Before | Mock After |
| :--- | ---: | ---: |
| Completion | `max_steps_exceeded` | `completed` |
| Unique entries archived | 5 / 30 | 30 / 30 |
| Tool calls | 20 | 6 |
| Model calls | 20 | 7 |
| Duplicates ingested | 95 | 0 |
| Ignored-arg calls (`page_token`) | 19 | 0 |
| Input tokens (estimated) | 335,156 | 7,218 |
| Output tokens (estimated) | 1,664 | 536 |
| Total tokens (estimated) | 336,820 | 7,754 |
| Max context size | 104,457 chars | 4,651 chars |
| Wall time | 71.52 ms | 2.30 ms |
| Conversation ID | `page-one-loop-before-e5d6b722` | `page-one-loop-after-03543a7f` |

*Caveat on the mock baseline: the local estimator counts JSON punctuation as tokens, so absolute estimated totals run hot compared to provider-reported BPE tokens. All headline claims above use the real Gemini provider-reported measurements.*
