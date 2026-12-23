"""Deterministic completion gate for release-notes archival runs.

This module enforces hard post-conditions before an agent is allowed to declare
a run ``completed``. It is intentionally decoupled from the LLM's narrative
summary: numeric claims parsed from summary text are exposed only as an
informational hint (``claimed_count_hint``) and never cause a failure by
themselves.

CLI usage::

    PYTHONPATH=src python -m page_one_loop.completion_gate \\
        results-gemini-pinned.json results-gemini.json
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

# Sentinel distinguishing "cursor state was not recorded" from "cursor is None (exhausted)".
CURSOR_UNKNOWN: Any = object()

_SUMMARY_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    # e.g. "totaling 30 reported entries", "totaling 30 items"
    re.compile(r"\btotaling\s+(\d+)\b", re.IGNORECASE),
    # e.g. "**Total Count:** 30", "Total Collected: 30", "Total: 30 items"
    re.compile(
        r"\btotal(?:\s+(?:count|collected|archived|retrieved|entries|items|notes))?\s*[:\-]\s*(\d+)\b",
        re.IGNORECASE,
    ),
    # e.g. "All 30 release notes", "archived 30 unique release notes"
    re.compile(
        r"\b(?:all|archived|collected|retrieved|fetched|synced|inspected)\s+(\d+)\s+"
        r"(?:available\s+|reported\s+|unique\s+|open\s+)?(?:release\s+notes?|entries|items|rows|tickets?|configs?)\b",
        re.IGNORECASE,
    ),
    # e.g. "30 release notes archived", "30 entries collected"
    re.compile(
        r"\b(\d+)\s+(?:unique\s+|reported\s+)?(?:release\s+notes?|entries|items)\b",
        re.IGNORECASE,
    ),
)


@dataclass(frozen=True)
class CompletionVerdict:
    """Outcome of evaluating deterministic completion invariants."""

    passed: bool
    violations: tuple[str, ...]
    coverage_ratio: float
    claimed_count_hint: int | None


def extract_claimed_count_hint(summary_text: str) -> int | None:
    """Best-effort regex extraction of a claimed item count from summary prose.

    Used strictly as a diagnostic hint; never used alone to pass or fail a run.
    """
    if not summary_text:
        return None
    for pattern in _SUMMARY_CLAIM_PATTERNS:
        match = pattern.search(summary_text)
        if match:
            return int(match.group(1))
    return None


def evaluate_completion(
    unique_entries: int,
    expected_total: int,
    last_next_cursor: str | None | object = None,
    ignored_arg_calls: int = 0,
    tool_calls: int = 0,
    summary_text: str = "",
    *,
    cursor_known: bool = True,
) -> CompletionVerdict:
    """Evaluate hard completion rules and return a structured ``CompletionVerdict``.

    Hard violations:
    - No successful fetch (``tool_calls <= 0``)
    - Cursor state is known AND not exhausted (``cursor_known and last_next_cursor is not None``)
    - Coverage below expected total (``unique_entries < expected_total``)
    - At least one silently ignored tool argument call (``ignored_arg_calls > 0``)

    When ``cursor_known`` is ``False`` (or ``last_next_cursor is CURSOR_UNKNOWN``),
    the cursor invariant is skipped and must not be reported as exhausted.
    """
    effective_cursor_known = cursor_known and (last_next_cursor is not CURSOR_UNKNOWN)
    cursor_value: str | None = (
        None if not effective_cursor_known else last_next_cursor  # type: ignore[assignment]
    )

    violations: list[str] = []

    if tool_calls <= 0:
        violations.append("no_successful_fetch:tool_calls=0")

    if effective_cursor_known and cursor_value is not None:
        violations.append(f"cursor_not_exhausted:{cursor_value}")

    if unique_entries < expected_total:
        violations.append(f"incomplete_coverage:{unique_entries}/{expected_total}")

    if ignored_arg_calls > 0:
        violations.append(f"ignored_args:{ignored_arg_calls}")

    if expected_total > 0:
        coverage_ratio = unique_entries / expected_total
    else:
        coverage_ratio = 1.0 if unique_entries >= 0 else 0.0

    claimed_hint = extract_claimed_count_hint(summary_text)

    return CompletionVerdict(
        passed=len(violations) == 0,
        violations=tuple(violations),
        coverage_ratio=coverage_ratio,
        claimed_count_hint=claimed_hint,
    )


def audit_result_file(path: Path) -> list[dict[str, Any]]:
    """Audit every run recorded inside a benchmark results JSON file."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    runs = payload.get("runs", {})
    rows: list[dict[str, Any]] = []

    for run_key, run in runs.items():
        if "last_next_cursor" in run:
            cursor_known = True
            last_next_cursor: str | None = run["last_next_cursor"]
        elif "next_cursor" in run:
            cursor_known = True
            last_next_cursor = run["next_cursor"]
        else:
            cursor_known = False
            last_next_cursor = None

        unique_entries = int(run["unique_entries"])
        expected_total = int(run["dataset_size"])
        ignored_arg_calls = int(run.get("ignored_arg_calls", 0))
        tool_calls = int(run.get("tool_calls", 0))
        summary_text = str(run.get("summary", ""))

        verdict = evaluate_completion(
            unique_entries=unique_entries,
            expected_total=expected_total,
            last_next_cursor=last_next_cursor,
            ignored_arg_calls=ignored_arg_calls,
            tool_calls=tool_calls,
            summary_text=summary_text,
            cursor_known=cursor_known,
        )

        rows.append(
            {
                "file": path.name,
                "mode": str(run.get("mode", run_key)),
                "conversation_id": str(run.get("conversation_id", "")),
                "unique_entries": unique_entries,
                "expected_total": expected_total,
                "tool_calls": tool_calls,
                "ignored_arg_calls": ignored_arg_calls,
                "cursor_known": cursor_known,
                "last_next_cursor": last_next_cursor,
                "verdict": verdict,
            }
        )

    return rows


def format_markdown_report(rows: Sequence[dict[str, Any]]) -> str:
    """Render audit rows as a Markdown table with an explicit cursor-unknown caveat."""
    lines = [
        "| File | Mode | Conversation ID | Coverage | Tool Calls | Ignored Args | Cursor State | Claimed Hint | Verdict | Violations |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | :--- | ---: | :--- | :--- |",
    ]

    failures = 0
    passes = 0
    any_cursor_unknown = False

    for row in rows:
        verdict: CompletionVerdict = row["verdict"]
        if verdict.passed:
            passes += 1
            verdict_label = "PASS"
        else:
            failures += 1
            verdict_label = "BLOCK"

        if not row["cursor_known"]:
            any_cursor_unknown = True
            cursor_state = "unknown (not in JSON)"
        elif row["last_next_cursor"] is None:
            cursor_state = "exhausted (null)"
        else:
            cursor_state = f"remaining ({row['last_next_cursor']})"

        coverage_pct = verdict.coverage_ratio * 100.0
        coverage_str = f"{row['unique_entries']}/{row['expected_total']} ({coverage_pct:.1f}%)"
        hint_str = (
            str(verdict.claimed_count_hint)
            if verdict.claimed_count_hint is not None
            else "n/a"
        )
        violations_str = ", ".join(verdict.violations) if verdict.violations else "none"

        lines.append(
            f"| `{row['file']}` | `{row['mode']}` | `{row['conversation_id']}` | "
            f"{coverage_str} | {row['tool_calls']} | {row['ignored_arg_calls']} | "
            f"{cursor_state} | {hint_str} | **{verdict_label}** | {violations_str} |"
        )

    lines.append("")
    if failures == 1 and passes == 3:
        conclusion = "1 clear failure, 3 full-count runs"
    else:
        failure_word = "clear failure" if failures == 1 else "clear failures"
        pass_word = "full-count run" if passes == 1 else "full-count runs"
        conclusion = f"{failures} {failure_word}, {passes} {pass_word}"

    lines.append(f"**Audit summary:** {conclusion}.")
    if any_cursor_unknown:
        lines.append(
            "_Note: Cursor state is not recorded in these JSON exports "
            "(`cursor_known=False`), so cursor exhaustion is not assumed or claimed._"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(
            "Usage: python -m page_one_loop.completion_gate <results1.json> [results2.json ...]",
            file=sys.stderr,
        )
        return 2

    all_rows: list[dict[str, Any]] = []
    for raw_path in args:
        all_rows.extend(audit_result_file(Path(raw_path)))

    print(format_markdown_report(all_rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
