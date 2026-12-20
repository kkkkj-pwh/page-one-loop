"""Single-command benchmark runner: runs before/after, prints table, writes results.json."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from .agent import ArchivistAgent, RunMetrics
from .config import BenchmarkConfig, RunMode
from .dataset import generate_release_notes
from .tool_api import ReleaseNotesAPI
from .tracing import AgentTracer


def _pct_delta(before: float, after: float) -> str:
    if before == 0:
        return "n/a"
    pct = ((after - before) / before) * 100.0
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.1f}%"


def format_comparison_table(results: dict[str, RunMetrics]) -> str:
    """Render a Markdown-compatible comparison table from executed mode metrics."""
    if "before" in results and "after" in results:
        b = results["before"]
        a = results["after"]
        rows = [
            (
                "Completion",
                f"{b.completed} ({b.stop_reason})",
                f"{a.completed} ({a.stop_reason})",
                "Fixed" if (not b.completed and a.completed) else "—",
            ),
            (
                "Unique Entries",
                f"{b.unique_entries} / {b.dataset_size}",
                f"{a.unique_entries} / {a.dataset_size}",
                f"{a.unique_entries - b.unique_entries:+d}",
            ),
            (
                "Tool Calls",
                str(b.tool_calls),
                str(a.tool_calls),
                _pct_delta(b.tool_calls, a.tool_calls),
            ),
            (
                "Model Calls",
                str(b.model_calls),
                str(a.model_calls),
                _pct_delta(b.model_calls, a.model_calls),
            ),
            (
                "Duplicates Ingested",
                str(b.duplicate_entries),
                str(a.duplicate_entries),
                _pct_delta(b.duplicate_entries, a.duplicate_entries),
            ),
            (
                "Input Tokens",
                f"{b.input_tokens:,}",
                f"{a.input_tokens:,}",
                _pct_delta(b.input_tokens, a.input_tokens),
            ),
            (
                "Output Tokens",
                f"{b.output_tokens:,}",
                f"{a.output_tokens:,}",
                _pct_delta(b.output_tokens, a.output_tokens),
            ),
            (
                "Total Tokens",
                f"{b.total_tokens:,}",
                f"{a.total_tokens:,}",
                _pct_delta(b.total_tokens, a.total_tokens),
            ),
            (
                "Max Context (chars)",
                f"{b.max_context_chars:,}",
                f"{a.max_context_chars:,}",
                _pct_delta(b.max_context_chars, a.max_context_chars),
            ),
            (
                "Ignored-Arg Calls",
                str(b.ignored_arg_calls),
                str(a.ignored_arg_calls),
                _pct_delta(b.ignored_arg_calls, a.ignored_arg_calls),
            ),
            (
                "Wall Time (ms)",
                f"{b.wall_time_ms:.2f}",
                f"{a.wall_time_ms:.2f}",
                _pct_delta(b.wall_time_ms, a.wall_time_ms),
            ),
            (
                "Conversation ID",
                b.conversation_id,
                a.conversation_id,
                "distinct",
            ),
        ]
        lines = [
            "| Metric | Before (Page-One Loop) | After (Fixed Archivist) | Delta |",
            "| :--- | :---: | :---: | :---: |",
        ]
        for label, before_val, after_val, delta_val in rows:
            lines.append(f"| {label} | {before_val} | {after_val} | {delta_val} |")
        return "\n".join(lines)

    mode, m = next(iter(results.items()))
    title = "Before (Page-One Loop)" if mode == "before" else "After (Fixed Archivist)"
    rows_single = [
        ("Completion", f"{m.completed} ({m.stop_reason})"),
        ("Unique Entries", f"{m.unique_entries} / {m.dataset_size}"),
        ("Tool Calls", str(m.tool_calls)),
        ("Model Calls", str(m.model_calls)),
        ("Duplicates Ingested", str(m.duplicate_entries)),
        ("Input Tokens", f"{m.input_tokens:,}"),
        ("Output Tokens", f"{m.output_tokens:,}"),
        ("Total Tokens", f"{m.total_tokens:,}"),
        ("Max Context (chars)", f"{m.max_context_chars:,}"),
        ("Ignored-Arg Calls", str(m.ignored_arg_calls)),
        ("Wall Time (ms)", f"{m.wall_time_ms:.2f}"),
        ("Conversation ID", m.conversation_id),
    ]
    lines = [f"| Metric | {title} |", "| :--- | :---: |"]
    for label, val in rows_single:
        lines.append(f"| {label} | {val} |")
    return "\n".join(lines)


def run_benchmark(config: BenchmarkConfig) -> dict[str, Any]:
    """Execute requested benchmark mode(s), write results JSON, and flush Sentry."""
    entries = generate_release_notes(size=config.dataset_size, seed=config.seed)
    modes: list[RunMode] = (
        ["before", "after"] if config.mode == "both" else [config.mode]
    )

    tracer = AgentTracer(
        dsn=config.sentry_dsn,
        environment=config.sentry_environment,
    )
    results: dict[str, RunMetrics] = {}

    try:
        for mode in modes:
            run_config = config.to_run_config(mode)
            api = ReleaseNotesAPI(entries, default_page_size=config.page_size)
            agent = ArchivistAgent(config=run_config, api=api, tracer=tracer)
            results[mode] = agent.run()
    finally:
        tracer.flush(timeout=5.0)

    sample = next(iter(results.values()))
    payload: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "parameters": {
            "mode": config.mode,
            "seed": config.seed,
            "dataset_size": config.dataset_size,
            "page_size": config.page_size,
            "max_steps": config.max_steps,
            "circuit_breaker_threshold": config.circuit_breaker_threshold,
        },
        "planner": {
            "provider_name": sample.provider_name,
            "model_name": sample.model_name,
            "token_count_source": sample.token_count_source,
        },
        "sentry_enabled": tracer.enabled,
        "runs": {mode: metrics.to_dict() for mode, metrics in results.items()},
    }

    config.output_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    print(
        f"Planner: {sample.model_name} (provider: {sample.provider_name}, "
        f"tokens: {sample.token_count_source})"
    )
    print(
        f"Dataset: {config.dataset_size} entries | page_size={config.page_size} | "
        f"max_steps={config.max_steps} | seed={config.seed}"
    )
    print()
    print(format_comparison_table(results))
    print()
    print(f"Wrote results to {config.output_path}")
    if tracer.enabled:
        print("Sentry tracing active: flushed envelopes (timeout=5.0s).")
    else:
        print("Sentry tracing inactive (SENTRY_DSN not set): ran in no-op mode.")

    return payload
