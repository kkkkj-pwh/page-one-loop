"""Tests for the deterministic token estimator."""

from __future__ import annotations

import json
import unittest

from page_one_loop.dataset import generate_release_notes
from page_one_loop.tokens import (
    estimate_chat_input_tokens,
    estimate_message_tokens,
    estimate_output_tokens,
    estimate_text_tokens,
)


class TestTokenEstimator(unittest.TestCase):
    def test_empty_and_short_text(self) -> None:
        self.assertEqual(estimate_text_tokens(""), 0)
        self.assertEqual(estimate_text_tokens("hi"), 1)
        self.assertEqual(estimate_text_tokens("test"), 1)
        self.assertEqual(estimate_text_tokens("testing"), 2)

    def test_monotonic_with_content_length(self) -> None:
        notes = generate_release_notes(size=6, seed=42)
        small = json.dumps([n.compact() for n in notes[:2]])
        medium = json.dumps([n.compact() for n in notes[:5]])
        large = json.dumps([n.to_dict() for n in notes[:5]])

        self.assertLess(estimate_text_tokens(small), estimate_text_tokens(medium))
        self.assertLess(estimate_text_tokens(medium), estimate_text_tokens(large))

    def test_compaction_achieves_large_reduction(self) -> None:
        notes = generate_release_notes(size=5, seed=42)
        raw_tokens = estimate_text_tokens(json.dumps([n.to_dict() for n in notes]))
        compact_tokens = estimate_text_tokens(json.dumps([n.compact() for n in notes]))
        ratio = raw_tokens / compact_tokens
        self.assertGreater(ratio, 8.0)

    def test_chat_framing_overhead(self) -> None:
        msg = {"role": "user", "content": "hello world"}
        expected_msg = 4 + estimate_text_tokens("user") + estimate_text_tokens("hello world")
        self.assertEqual(estimate_message_tokens(msg), expected_msg)
        self.assertEqual(estimate_chat_input_tokens([msg]), expected_msg + 2)
        self.assertEqual(estimate_chat_input_tokens([]), 2)
        self.assertEqual(estimate_output_tokens("done."), estimate_text_tokens("done."))


if __name__ == "__main__":
    unittest.main()
