"""Tests for before/after ArchivistAgent behavior and circuit breaker guards."""

from __future__ import annotations

import unittest
from typing import Any

from page_one_loop.agent import ArchivistAgent
from page_one_loop.config import RunConfig
from page_one_loop.dataset import generate_release_notes
from page_one_loop.llm import LocalDeterministicPlanner, PlannerDecision
from page_one_loop.tool_api import ReleaseNotesAPI, ToolResult
from page_one_loop.tracing import AgentTracer


class BrokenIgnoringCursorAPI(ReleaseNotesAPI):
    """Server stub that accepts valid `cursor` args but always returns Page 1."""

    def list_release_notes(
        self,
        *,
        strict_validation: bool = False,
        **kwargs: Any,
    ) -> ToolResult:
        # Force offset 0 even when a valid cursor was supplied.
        first_page = self._entries[:5]
        return ToolResult(
            items=[entry.to_dict() for entry in first_page],
            next_cursor="c:5",
            ignored_args=(),
            cursor_sent=kwargs.get("cursor"),
            limit=int(kwargs.get("limit", 5)),
            total_count=len(self._entries),
        )


class BadArgPlanner(LocalDeterministicPlanner):
    """Planner that persistently emits unknown `page_token` arg in after mode."""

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
        return super().decide(
            messages,
            mode="before",
            next_cursor="c:5",
            has_fetched_once=has_fetched_once,
            tool_schema=tool_schema,
            unique_count=unique_count,
        )


class TestAgentModes(unittest.TestCase):
    def setUp(self) -> None:
        self.entries = generate_release_notes(size=30, seed=42)

    def test_before_mode_reproduces_page_one_loop(self) -> None:
        cfg = RunConfig(mode="before", seed=42, dataset_size=30, page_size=5, max_steps=20)
        tracer = AgentTracer(dsn=None, record_spans=True)
        agent = ArchivistAgent(
            config=cfg,
            api=ReleaseNotesAPI(self.entries, default_page_size=5),
            tracer=tracer,
        )
        metrics = agent.run()

        self.assertFalse(metrics.completed)
        self.assertEqual(metrics.stop_reason, "max_steps_exceeded")
        self.assertEqual(metrics.tool_calls, 20)
        self.assertEqual(metrics.model_calls, 20)
        self.assertEqual(metrics.unique_entries, 5)
        self.assertEqual(metrics.duplicate_entries, 95)
        self.assertEqual(metrics.ignored_arg_calls, 19)
        self.assertEqual(metrics.provider_name, "local-simulated")
        self.assertEqual(metrics.model_name, "local-deterministic-planner-v1")
        self.assertGreater(metrics.input_tokens, 100_000)

    def test_after_mode_completes_cleanly_with_compaction(self) -> None:
        cfg = RunConfig(mode="after", seed=42, dataset_size=30, page_size=5, max_steps=20)
        tracer = AgentTracer(dsn=None, record_spans=True)
        agent = ArchivistAgent(
            config=cfg,
            api=ReleaseNotesAPI(self.entries, default_page_size=5),
            tracer=tracer,
        )
        metrics = agent.run()

        self.assertTrue(metrics.completed)
        self.assertEqual(metrics.stop_reason, "completed")
        self.assertEqual(metrics.tool_calls, 6)
        self.assertEqual(metrics.model_calls, 7)
        self.assertEqual(metrics.unique_entries, 30)
        self.assertEqual(metrics.duplicate_entries, 0)
        self.assertEqual(metrics.ignored_arg_calls, 0)
        self.assertEqual(metrics.circuit_breaker_trips, 0)
        self.assertLess(metrics.input_tokens, 10_000)
        self.assertIn("30 unique release notes", metrics.summary)

    def test_circuit_breaker_halts_on_broken_server_ignoring_cursor(self) -> None:
        cfg = RunConfig(
            mode="after",
            seed=42,
            dataset_size=30,
            page_size=5,
            max_steps=20,
            circuit_breaker_threshold=2,
        )
        tracer = AgentTracer(dsn=None, record_spans=True)
        agent = ArchivistAgent(
            config=cfg,
            api=BrokenIgnoringCursorAPI(self.entries, default_page_size=5),
            tracer=tracer,
        )
        metrics = agent.run()

        self.assertFalse(metrics.completed)
        self.assertEqual(metrics.stop_reason, "circuit_breaker_tripped")
        self.assertEqual(metrics.circuit_breaker_trips, 1)
        # 1 initial fetch (cursor=None) + 2 stalled retries (circuit_breaker_threshold=2)
        self.assertLessEqual(metrics.tool_calls, 1 + cfg.circuit_breaker_threshold)
        self.assertEqual(metrics.unique_entries, 5)

        root_spans = [s for s in tracer.recorded_spans if s.op == "gen_ai.invoke_agent"]
        self.assertEqual(len(root_spans), 1)
        self.assertEqual(root_spans[0].status, "error")
        self.assertEqual(root_spans[0].attributes["error.type"], "circuit_breaker_tripped")

        tripped_tools = [
            s
            for s in tracer.recorded_spans
            if s.op == "gen_ai.execute_tool" and s.attributes.get("archivist.guard_tripped")
        ]
        self.assertEqual(len(tripped_tools), cfg.circuit_breaker_threshold)

    def test_circuit_breaker_halts_on_repeated_validation_errors(self) -> None:
        cfg = RunConfig(
            mode="after",
            seed=42,
            dataset_size=30,
            page_size=5,
            max_steps=20,
            circuit_breaker_threshold=2,
        )
        tracer = AgentTracer(dsn=None, record_spans=True)
        agent = ArchivistAgent(
            config=cfg,
            api=ReleaseNotesAPI(self.entries, default_page_size=5),
            planner=BadArgPlanner(page_size=5),
            tracer=tracer,
        )
        metrics = agent.run()

        self.assertFalse(metrics.completed)
        self.assertEqual(metrics.stop_reason, "circuit_breaker_tripped")
        self.assertEqual(metrics.tool_calls, 2)
        self.assertEqual(metrics.circuit_breaker_trips, 1)


if __name__ == "__main__":
    unittest.main()
