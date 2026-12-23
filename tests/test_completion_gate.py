"""Tests for deterministic completion gate auditing and ArchivistAgent integration."""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

from page_one_loop.agent import ArchivistAgent
from page_one_loop.completion_gate import (
    CURSOR_UNKNOWN,
    audit_result_file,
    evaluate_completion,
    extract_claimed_count_hint,
    format_markdown_report,
)
from page_one_loop.config import RunConfig
from page_one_loop.dataset import generate_release_notes
from page_one_loop.llm import FinalSummaryAction, PlannerDecision, ToolCallAction
from page_one_loop.tool_api import ReleaseNotesAPI
from page_one_loop.tracing import AgentTracer

REPO_ROOT = Path(__file__).resolve().parent.parent


class _ScriptedPlanner:
    """Minimal planner returning a fixed sequence of decisions."""

    provider_name = "test-scripted"
    model_name = "scripted-v1"

    def __init__(self, actions: list[ToolCallAction | FinalSummaryAction]) -> None:
        self._actions = list(actions)
        self._index = 0

    def decide(
        self,
        messages: Any,
        *,
        mode: Any,
        next_cursor: str | None,
        has_fetched_once: bool,
        tool_schema: dict[str, Any],
        unique_count: int,
    ) -> PlannerDecision:
        action = self._actions[self._index]
        self._index += 1
        raw_output = action.text if isinstance(action, FinalSummaryAction) else action.tool_name
        return PlannerDecision(
            action=action,
            raw_output=raw_output,
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            token_count_source="estimated",
            provider_name=self.provider_name,
            request_model=self.model_name,
            response_model=self.model_name,
        )


class TestCompletionGate(unittest.TestCase):
    def setUp(self) -> None:
        self.entries = generate_release_notes(size=30, seed=42)

    def test_real_four_run_audit_finds_one_failure_and_three_full_count_runs(self) -> None:
        pinned_path = REPO_ROOT / "results-gemini-pinned.json"
        unpinned_path = REPO_ROOT / "results-gemini.json"

        rows = audit_result_file(pinned_path) + audit_result_file(unpinned_path)
        self.assertEqual(len(rows), 4)

        blocked = [row for row in rows if not row["verdict"].passed]
        passed = [row for row in rows if row["verdict"].passed]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(len(passed), 3)

        bad = blocked[0]
        self.assertEqual(bad["file"], "results-gemini-pinned.json")
        self.assertEqual(bad["mode"], "before")
        self.assertEqual(bad["conversation_id"], "page-one-loop-before-a2de4bc1")
        self.assertEqual(bad["unique_entries"], 5)
        self.assertEqual(bad["expected_total"], 30)
        self.assertEqual(bad["ignored_arg_calls"], 2)
        self.assertFalse(bad["cursor_known"])
        self.assertEqual(bad["verdict"].claimed_count_hint, 30)
        self.assertEqual(
            bad["verdict"].violations,
            ("incomplete_coverage:5/30", "ignored_args:2"),
        )

        for row in passed:
            self.assertEqual(row["unique_entries"], 30)
            self.assertEqual(row["expected_total"], 30)
            self.assertEqual(row["ignored_arg_calls"], 0)
            self.assertFalse(row["cursor_known"])
            self.assertEqual(row["verdict"].violations, ())

        report = format_markdown_report(rows)
        self.assertIn("1 clear failure, 3 full-count runs", report)
        self.assertIn("unknown (not in JSON)", report)
        self.assertIn("cursor exhaustion is not assumed or claimed", report)
        self.assertIn("**BLOCK**", report)
        self.assertEqual(report.count("**PASS**"), 3)

    def test_evaluate_completion_cursor_unknown_and_claim_hint_is_non_blocking(self) -> None:
        verdict = evaluate_completion(
            unique_entries=30,
            expected_total=30,
            last_next_cursor=CURSOR_UNKNOWN,
            ignored_arg_calls=0,
            tool_calls=1,
            summary_text="All 999 release notes archived!",
        )
        self.assertTrue(verdict.passed)
        self.assertEqual(verdict.violations, ())
        self.assertEqual(verdict.claimed_count_hint, 999)
        self.assertEqual(extract_claimed_count_hint("totaling 30 reported entries"), 30)

        verdict_cursor_pending = evaluate_completion(
            unique_entries=30,
            expected_total=30,
            last_next_cursor="c:30",
            ignored_arg_calls=0,
            tool_calls=6,
            cursor_known=True,
        )
        self.assertFalse(verdict_cursor_pending.passed)
        self.assertEqual(verdict_cursor_pending.violations, ("cursor_not_exhausted:c:30",))

    def test_after_mode_blocks_premature_summary_and_preserves_false_completion_error(self) -> None:
        planner = _ScriptedPlanner(
            [
                ToolCallAction(tool_name="list_release_notes", arguments={"limit": 5}),
                FinalSummaryAction(text="All 30 release notes have been archived!"),
            ]
        )
        cfg = RunConfig(mode="after", seed=42, dataset_size=30, page_size=5, run_id="gateblk")
        tracer = AgentTracer(dsn=None, record_spans=True)
        metrics = ArchivistAgent(
            config=cfg,
            api=ReleaseNotesAPI(self.entries, default_page_size=5),
            planner=planner,
            tracer=tracer,
        ).run()

        self.assertFalse(metrics.completed)
        self.assertEqual(metrics.stop_reason, "false_completion_blocked")
        self.assertEqual(metrics.tool_calls, 1)
        self.assertEqual(metrics.unique_entries, 5)

        root = [s for s in tracer.recorded_spans if s.op == "gen_ai.invoke_agent"][0]
        self.assertEqual(root.status, "error")
        self.assertEqual(root.attributes["error.type"], "FalseCompletionError")
        self.assertIn("cursor_not_exhausted:c:5", root.attributes["sentry.status.message"])
        self.assertIn("incomplete_coverage:5/30", root.attributes["sentry.status.message"])
        self.assertFalse(root.attributes["archivist.completed"])
        self.assertEqual(root.attributes["archivist.stop_reason"], "false_completion_blocked")
        self.assertFalse(root.attributes["archivist.gate.passed"])
        self.assertEqual(
            root.attributes["archivist.gate.violations"],
            "cursor_not_exhausted:c:5,incomplete_coverage:5/30",
        )
        self.assertAlmostEqual(root.attributes["archivist.gate.coverage_ratio"], 5 / 30, places=4)
        self.assertEqual(root.attributes["archivist.gate.claimed_count_hint"], 30)

    def test_after_mode_blocks_summary_with_zero_tool_calls(self) -> None:
        planner = _ScriptedPlanner(
            [FinalSummaryAction(text="Total: 30 items archived.")]
        )
        cfg = RunConfig(mode="after", seed=42, dataset_size=30, page_size=5, run_id="gate0")
        tracer = AgentTracer(dsn=None, record_spans=True)
        metrics = ArchivistAgent(
            config=cfg,
            api=ReleaseNotesAPI(self.entries, default_page_size=5),
            planner=planner,
            tracer=tracer,
        ).run()

        self.assertFalse(metrics.completed)
        self.assertEqual(metrics.stop_reason, "false_completion_blocked")
        self.assertEqual(metrics.tool_calls, 0)

        root = [s for s in tracer.recorded_spans if s.op == "gen_ai.invoke_agent"][0]
        self.assertEqual(root.attributes["error.type"], "FalseCompletionError")
        self.assertEqual(
            root.attributes["archivist.gate.violations"],
            "no_successful_fetch:tool_calls=0,incomplete_coverage:0/30",
        )
        self.assertEqual(root.attributes["archivist.gate.coverage_ratio"], 0.0)
        self.assertEqual(root.attributes["archivist.gate.claimed_count_hint"], 30)

    def test_after_mode_allows_healthy_complete_run(self) -> None:
        cfg = RunConfig(mode="after", seed=42, dataset_size=30, page_size=5, run_id="gateok")
        tracer = AgentTracer(dsn=None, record_spans=True)
        metrics = ArchivistAgent(
            config=cfg,
            api=ReleaseNotesAPI(self.entries, default_page_size=5),
            tracer=tracer,
        ).run()

        self.assertTrue(metrics.completed)
        self.assertEqual(metrics.stop_reason, "completed")
        self.assertEqual(metrics.unique_entries, 30)

        root = [s for s in tracer.recorded_spans if s.op == "gen_ai.invoke_agent"][0]
        self.assertEqual(root.status, "ok")
        self.assertNotIn("error.type", root.attributes)
        self.assertTrue(root.attributes["archivist.gate.passed"])
        self.assertEqual(root.attributes["archivist.gate.violations"], "")
        self.assertEqual(root.attributes["archivist.gate.coverage_ratio"], 1.0)
        self.assertEqual(root.attributes["archivist.gate.claimed_count_hint"], 30)

    def test_before_mode_remains_unchanged_on_premature_summary(self) -> None:
        planner = _ScriptedPlanner(
            [
                ToolCallAction(tool_name="list_release_notes", arguments={"limit": 5}),
                FinalSummaryAction(text="All 30 release notes done."),
            ]
        )
        cfg = RunConfig(mode="before", seed=42, dataset_size=30, page_size=5, run_id="gatebef")
        tracer = AgentTracer(dsn=None, record_spans=True)
        metrics = ArchivistAgent(
            config=cfg,
            api=ReleaseNotesAPI(self.entries, default_page_size=5),
            planner=planner,
            tracer=tracer,
        ).run()

        self.assertTrue(metrics.completed)
        self.assertEqual(metrics.stop_reason, "completed")
        self.assertEqual(metrics.unique_entries, 5)

        root = [s for s in tracer.recorded_spans if s.op == "gen_ai.invoke_agent"][0]
        self.assertEqual(root.status, "ok")
        self.assertNotIn("archivist.gate.passed", root.attributes)
        self.assertNotIn("error.type", root.attributes)


if __name__ == "__main__":
    unittest.main()
