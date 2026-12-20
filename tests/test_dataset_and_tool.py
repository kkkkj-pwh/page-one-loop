"""Tests for deterministic dataset generation and paginated tool API."""

from __future__ import annotations

import json
import unittest

from page_one_loop.dataset import generate_release_notes
from page_one_loop.tool_api import ReleaseNotesAPI, ToolArgumentError


class TestDataset(unittest.TestCase):
    def test_seed_determinism(self) -> None:
        a = generate_release_notes(size=30, seed=42)
        b = generate_release_notes(size=30, seed=42)
        c = generate_release_notes(size=30, seed=99)

        self.assertEqual(len(a), 30)
        self.assertEqual([n.to_dict() for n in a], [n.to_dict() for n in b])
        self.assertNotEqual([n.to_dict() for n in a], [n.to_dict() for n in c])

    def test_entry_size_budget(self) -> None:
        notes = generate_release_notes(size=30, seed=42)
        sizes = [len(json.dumps(n.to_dict())) for n in notes]
        avg_size = sum(sizes) / len(sizes)
        # Target ~850-900 chars/entry so raw pages meaningfully bloat context.
        self.assertGreaterEqual(avg_size, 750)
        self.assertLessEqual(avg_size, 1100)


class TestReleaseNotesAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.entries = generate_release_notes(size=30, seed=42)
        self.api = ReleaseNotesAPI(self.entries, default_page_size=5)

    def test_strict_pagination_traverses_all_pages(self) -> None:
        collected: list[str] = []
        cursor: str | None = None
        pages = 0

        while True:
            kwargs = {"limit": 5}
            if cursor is not None:
                kwargs["cursor"] = cursor
            result = self.api.list_release_notes(strict_validation=True, **kwargs)
            pages += 1
            self.assertEqual(result.ignored_args, ())
            collected.extend(item["id"] for item in result.items)
            cursor = result.next_cursor
            if cursor is None:
                break

        self.assertEqual(pages, 6)
        self.assertEqual(len(collected), 30)
        self.assertEqual(len(set(collected)), 30)

    def test_permissive_ignores_page_token_and_repeats_page_one(self) -> None:
        first = self.api.list_release_notes(strict_validation=False, limit=5)
        second = self.api.list_release_notes(
            strict_validation=False,
            limit=5,
            page_token=first.next_cursor,
        )

        self.assertEqual(first.next_cursor, "c:5")
        self.assertEqual(second.next_cursor, "c:5")
        self.assertEqual(second.ignored_args, ("page_token",))
        self.assertEqual(
            [item["id"] for item in first.items],
            [item["id"] for item in second.items],
        )

    def test_strict_rejects_unknown_and_mistyped_args(self) -> None:
        with self.assertRaises(ToolArgumentError) as ctx:
            self.api.list_release_notes(
                strict_validation=True,
                limit=5,
                page_token="c:5",
            )
        self.assertIn("page_token", ctx.exception.invalid_args)

        with self.assertRaises(ToolArgumentError):
            self.api.list_release_notes(strict_validation=True, limit=True)

        with self.assertRaises(ToolArgumentError):
            self.api.list_release_notes(strict_validation=True, limit=5, cursor="bad")

        with self.assertRaises(ToolArgumentError):
            self.api.list_release_notes(strict_validation=True, limit=5, cursor=123)


if __name__ == "__main__":
    unittest.main()
