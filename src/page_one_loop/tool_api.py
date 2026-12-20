"""Paginated release-notes API with permissive (legacy) and strict validation modes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from .dataset import ReleaseNote

TOOL_NAME = "list_release_notes"
_ALLOWED_ARGS = frozenset({"cursor", "limit"})
_CURSOR_PREFIX = "c:"

LIST_RELEASE_NOTES_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "Return a page of release notes ordered newest-first. "
            "Pass the previous response's `next_cursor` as `cursor` to advance."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "cursor": {
                    "type": ["string", "null"],
                    "description": "Opaque pagination cursor returned as `next_cursor`.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum number of release notes to return.",
                },
            },
            "required": ["limit"],
            "additionalProperties": False,
        },
    },
}

LIST_RELEASE_NOTES_LEGACY_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "Return a page of release notes ordered newest-first. "
            "Pass the previous response's `next_cursor` as `page_token` to advance."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "page_token": {
                    "type": ["string", "null"],
                    "description": "Pagination token returned as `next_cursor`.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum number of release notes to return.",
                },
            },
            "required": ["limit"],
            "additionalProperties": True,
        },
    },
}


class ToolArgumentError(ValueError):
    """Raised when strict argument validation rejects a tool call."""

    def __init__(self, message: str, *, invalid_args: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.invalid_args = tuple(invalid_args)


@dataclass(frozen=True)
class ToolResult:
    """Structured response from `list_release_notes`."""

    items: list[dict[str, Any]]
    next_cursor: str | None
    ignored_args: tuple[str, ...]
    cursor_sent: str | None
    limit: int
    total_count: int

    def to_payload(self) -> dict[str, Any]:
        """Serializable JSON response payload returned by the tool."""
        return {
            "items": self.items,
            "next_cursor": self.next_cursor,
            "count": len(self.items),
            "total_count": self.total_count,
        }


def get_tool_schema(mode: str) -> dict[str, Any]:
    """Return the tool schema exposed to the planner for the given mode."""
    if mode == "before":
        return LIST_RELEASE_NOTES_LEGACY_SCHEMA
    return LIST_RELEASE_NOTES_SCHEMA


def _parse_cursor(cursor: str, *, total_count: int) -> int:
    if not cursor.startswith(_CURSOR_PREFIX):
        raise ToolArgumentError(
            f"Invalid cursor format {cursor!r}; expected '{_CURSOR_PREFIX}<offset>'.",
            invalid_args=("cursor",),
        )
    raw_offset = cursor[len(_CURSOR_PREFIX) :]
    try:
        offset = int(raw_offset)
    except ValueError as exc:
        raise ToolArgumentError(
            f"Invalid cursor offset {cursor!r}.",
            invalid_args=("cursor",),
        ) from exc
    if offset < 0 or offset > total_count:
        raise ToolArgumentError(
            f"Cursor offset {offset} out of range [0, {total_count}].",
            invalid_args=("cursor",),
        )
    return offset


class ReleaseNotesAPI:
    """In-memory paginated release-notes service."""

    def __init__(
        self,
        entries: Sequence[ReleaseNote],
        *,
        default_page_size: int = 5,
    ) -> None:
        self._entries = list(entries)
        self._default_page_size = default_page_size

    @property
    def total_count(self) -> int:
        return len(self._entries)

    def list_release_notes(
        self,
        *,
        strict_validation: bool = False,
        **kwargs: Any,
    ) -> ToolResult:
        """Fetch a page of release notes.

        In permissive mode (`strict_validation=False`), unknown arguments such as
        `page_token` are silently ignored and `cursor` defaults to `None` (Page 1),
        recording the ignored keys in `ToolResult.ignored_args`.
        In strict mode (`strict_validation=True`), unknown or mistyped arguments
        raise `ToolArgumentError`.
        """
        unknown = tuple(sorted(k for k in kwargs if k not in _ALLOWED_ARGS))
        if strict_validation and unknown:
            raise ToolArgumentError(
                f"Unknown tool argument(s): {', '.join(unknown)}. "
                f"Allowed arguments: {', '.join(sorted(_ALLOWED_ARGS))}.",
                invalid_args=unknown,
            )

        raw_limit = kwargs.get("limit", self._default_page_size)
        if strict_validation:
            if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
                raise ToolArgumentError(
                    "Argument 'limit' must be an integer.",
                    invalid_args=("limit",),
                )
            if raw_limit < 1 or raw_limit > 100:
                raise ToolArgumentError(
                    "Argument 'limit' must be between 1 and 100.",
                    invalid_args=("limit",),
                )
            limit = raw_limit
        else:
            if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and 1 <= raw_limit <= 100:
                limit = raw_limit
            else:
                limit = self._default_page_size

        raw_cursor = kwargs.get("cursor")
        if raw_cursor is None:
            cursor_sent: str | None = None
            offset = 0
        elif strict_validation:
            if not isinstance(raw_cursor, str):
                raise ToolArgumentError(
                    "Argument 'cursor' must be a string or null.",
                    invalid_args=("cursor",),
                )
            cursor_sent = raw_cursor
            offset = _parse_cursor(raw_cursor, total_count=len(self._entries))
        else:
            if isinstance(raw_cursor, str):
                cursor_sent = raw_cursor
                try:
                    offset = _parse_cursor(raw_cursor, total_count=len(self._entries))
                except ToolArgumentError:
                    offset = 0
            else:
                cursor_sent = None
                offset = 0

        page_entries = self._entries[offset : offset + limit]
        next_offset = offset + len(page_entries)
        next_cursor = (
            f"{_CURSOR_PREFIX}{next_offset}"
            if next_offset < len(self._entries) and page_entries
            else None
        )

        return ToolResult(
            items=[entry.to_dict() for entry in page_entries],
            next_cursor=next_cursor,
            ignored_args=unknown,
            cursor_sent=cursor_sent,
            limit=limit,
            total_count=len(self._entries),
        )
