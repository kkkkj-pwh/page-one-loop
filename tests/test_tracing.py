"""Tests for Sentry SDK 3.x manual gen_ai instrumentation and safety guards."""

from __future__ import annotations

import json
import unittest

import sentry_sdk

from page_one_loop.agent import ArchivistAgent
from page_one_loop.config import RunConfig
from page_one_loop.dataset import generate_release_notes
from page_one_loop.tool_api import ReleaseNotesAPI
from page_one_loop.tracing import (
    MAX_ATTRIBUTE_BYTES,
    TRUNCATION_MARKER,
    AgentTracer,
    truncate_utf8,
)


class TestTracing(unittest.TestCase):
    def test_no_dsn_runs_as_clean_noop(self) -> None:
        tracer = AgentTracer(dsn=None, record_spans=False)
        self.assertFalse(tracer.enabled)
        with tracer.start_span(name="invoke_agent x", op="gen_ai.invoke_agent") as span:
            span.set_attribute("k", "v")
        tracer.flush(timeout=0.1)
        self.assertEqual(tracer.recorded_spans, [])

    def test_truncation_caps_at_32kb_with_marker(self) -> None:
        huge = "é" * 25_000  # 50,000 bytes in UTF-8
        truncated = truncate_utf8(huge, max_bytes=MAX_ATTRIBUTE_BYTES)
        self.assertTrue(truncated.endswith(TRUNCATION_MARKER))
        self.assertLessEqual(len(truncated.encode("utf-8")), MAX_ATTRIBUTE_BYTES)

    def test_span_hierarchy_non_overlapping_and_attributes_before(self) -> None:
        entries = generate_release_notes(size=30, seed=42)
        cfg = RunConfig(
            mode="before",
            seed=42,
            dataset_size=30,
            page_size=5,
            max_steps=20,
            run_id="testb1",
        )
        tracer = AgentTracer(dsn=None, record_spans=True)
        ArchivistAgent(
            config=cfg,
            api=ReleaseNotesAPI(entries, default_page_size=5),
            tracer=tracer,
        ).run()

        spans = tracer.recorded_spans
        root = spans[0]
        children = spans[1:]

        self.assertEqual(root.op, "gen_ai.invoke_agent")
        self.assertEqual(root.name, "invoke_agent release-notes-archivist")
        self.assertEqual(root.status, "error")
        self.assertEqual(root.attributes["gen_ai.conversation.id"], "page-one-loop-before-testb1")
        self.assertEqual(root.attributes["archivist.mode"], "before")
        self.assertEqual(root.attributes["error.type"], "max_steps_exceeded")
        self.assertEqual(root.attributes["archivist.tool_calls"], 20)
        self.assertEqual(root.attributes["archivist.model_calls"], 20)

        # Strictly non-overlapping siblings under root
        prev_end = -1.0
        for child in children:
            self.assertEqual(child.parent_name, root.name)
            self.assertGreaterEqual(child.start_time, prev_end)
            self.assertIsNotNone(child.end_time)
            prev_end = child.end_time or 0.0
            self.assertEqual(
                child.attributes["gen_ai.conversation.id"],
                "page-one-loop-before-testb1",
            )

        # Confirm chat and execute_tool alternate cleanly
        ops = [c.op for c in children]
        self.assertEqual(ops, ["gen_ai.chat", "gen_ai.execute_tool"] * 20)

        # Confirm ignored_args is recorded on follow-up tool calls in before mode
        tool_spans = [c for c in children if c.op == "gen_ai.execute_tool"]
        self.assertEqual(tool_spans[0].attributes["archivist.ignored_args"], "")
        for ts in tool_spans[1:]:
            self.assertEqual(ts.attributes["archivist.ignored_args"], "page_token")

        # Confirm large input messages are truncated at <= 32KB with marker
        chat_spans = [c for c in children if c.op == "gen_ai.chat"]
        last_input = chat_spans[-1].attributes["gen_ai.input.messages"]
        self.assertLessEqual(len(last_input.encode("utf-8")), MAX_ATTRIBUTE_BYTES)
        self.assertTrue(last_input.endswith(TRUNCATION_MARKER))
        self.assertGreater(chat_spans[-1].attributes["archivist.context_chars"], MAX_ATTRIBUTE_BYTES)

    def test_span_hierarchy_after_mode_and_distinct_conversation_ids(self) -> None:
        entries = generate_release_notes(size=30, seed=42)
        tracer = AgentTracer(dsn=None, record_spans=True)
        cfg_b = RunConfig(mode="before", run_id="run001")
        cfg_a = RunConfig(mode="after", run_id="run002")

        ArchivistAgent(config=cfg_b, api=ReleaseNotesAPI(entries), tracer=tracer).run()
        after_start = len(tracer.recorded_spans)
        ArchivistAgent(config=cfg_a, api=ReleaseNotesAPI(entries), tracer=tracer).run()
        after_spans = tracer.recorded_spans[after_start:]

        root = after_spans[0]
        children = after_spans[1:]
        self.assertEqual(root.status, "ok")
        self.assertEqual(root.attributes["archivist.completed"], True)
        self.assertEqual(root.attributes["gen_ai.conversation.id"], "page-one-loop-after-run002")
        self.assertNotEqual(cfg_b.conversation_id, cfg_a.conversation_id)

        ops = [c.op for c in children]
        self.assertEqual(ops, ["gen_ai.chat", "gen_ai.execute_tool"] * 6 + ["gen_ai.chat"])

    def test_sentry_sdk_3x_emits_real_span_envelope(self) -> None:
        captured = []

        class _DummyTransport(sentry_sdk.Transport):
            def capture_envelope(self, envelope):  # type: ignore[override]
                captured.append(envelope)

        sentry_sdk.init(
            dsn="https://public@example.invalid/1",
            environment="test",
            traces_sample_rate=1.0,
            data_collection={"gen_ai": {"inputs": True, "outputs": True}},
            transport=_DummyTransport(),
        )
        tracer = AgentTracer(dsn="https://public@example.invalid/1", initialize_sdk=False)
        tracer.enabled = True

        entries = generate_release_notes(size=30, seed=42)
        cfg = RunConfig(mode="after", run_id="sdk3test")
        ArchivistAgent(config=cfg, api=ReleaseNotesAPI(entries), tracer=tracer).run()
        tracer.flush(timeout=2.0)

        self.assertGreaterEqual(len(captured), 1)
        envelope_payload = json.loads(captured[0].items[0].get_bytes().decode("utf-8"))
        items = envelope_payload["items"]
        self.assertEqual(len(items), 14)  # 1 root + 7 chat + 6 tool
        conv_ids = {
            item["attributes"]["gen_ai.conversation.id"]["value"] for item in items
        }
        self.assertEqual(conv_ids, {"page-one-loop-after-sdk3test"})


if __name__ == "__main__":
    unittest.main()
