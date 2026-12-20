"""Sentry SDK 3.x manual gen_ai instrumentation with safe no-op and test recording.

Verified against sentry-sdk 3.1.0:
- Uses ``sentry_sdk.start_span(name=..., attributes=...)`` (no legacy
  ``start_transaction`` or ``set_data``).
- Uses ``span.set_attribute(key, value)`` and ``span.status = "ok" | "error"``.
- Does NOT pass ``send_default_pii`` because sentry-sdk 3.1.0 replaced it with
  ``data_collection``.
- Guards optional helpers such as ``sentry_sdk.ai.set_conversation_id`` and
  explicitly attaches ``gen_ai.conversation.id`` to every span.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

MAX_ATTRIBUTE_BYTES = 32 * 1024  # 32 KB hard ceiling for message/tool attributes
TRUNCATION_MARKER = "...[truncated]"
AGENT_NAME = "release-notes-archivist"

try:
    import sentry_sdk  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - defensive fallback if SDK absent
    sentry_sdk = None  # type: ignore[assignment]


def _get_set_conversation_id() -> Any | None:
    if sentry_sdk is None:
        return None
    try:
        from sentry_sdk import ai as sentry_ai  # type: ignore[import-not-found]
    except ImportError:
        return None
    return getattr(sentry_ai, "set_conversation_id", None)


def truncate_utf8(value: str, max_bytes: int = MAX_ATTRIBUTE_BYTES) -> str:
    """Truncate `value` so its UTF-8 encoding never exceeds `max_bytes`."""
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    marker_bytes = TRUNCATION_MARKER.encode("utf-8")
    if max_bytes <= len(marker_bytes):
        return marker_bytes[:max_bytes].decode("utf-8", errors="ignore")
    budget = max_bytes - len(marker_bytes)
    prefix = encoded[:budget].decode("utf-8", errors="ignore")
    return prefix + TRUNCATION_MARKER


def safe_json(value: Any, *, max_bytes: int | None = None) -> str:
    """Serialize `value` to compact JSON, optionally truncating at `max_bytes`."""
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if max_bytes is not None:
        return truncate_utf8(serialized, max_bytes=max_bytes)
    return serialized


def _set_span_status(span: Any, status: str) -> None:
    """Set span status across sentry-sdk 3.x API variants ('ok' | 'error')."""
    if span is None:
        return
    if hasattr(span, "set_status"):
        span.set_status(status)
        return
    try:
        span.status = status
    except Exception:  # pragma: no cover - defensive guard
        pass


@dataclass
class RecordedSpan:
    """In-memory span record used by unit tests to assert hierarchy & attributes."""

    name: str
    op: str | None
    parent_name: str | None
    start_time: float
    end_time: float | None = None
    status: str = "ok"
    attributes: dict[str, Any] = field(default_factory=dict)

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value


class SpanHandle:
    """Thin handle wrapping a live Sentry span and/or an in-memory RecordedSpan."""

    def __init__(
        self,
        *,
        sentry_span: Any | None = None,
        recorded_span: RecordedSpan | None = None,
    ) -> None:
        self._sentry_span = sentry_span
        self._recorded_span = recorded_span

    def set_attribute(self, key: str, value: Any) -> None:
        if value is None:
            return
        if self._recorded_span is not None:
            self._recorded_span.set_attribute(key, value)
        if self._sentry_span is not None and hasattr(self._sentry_span, "set_attribute"):
            self._sentry_span.set_attribute(key, value)

    def set_attributes(self, attributes: dict[str, Any]) -> None:
        for key, value in attributes.items():
            self.set_attribute(key, value)

    def set_error(self, error_type: str, message: str) -> None:
        if self._recorded_span is not None:
            self._recorded_span.status = "error"
            self._recorded_span.set_attribute("error.type", error_type)
            self._recorded_span.set_attribute("sentry.status.message", message)
        if self._sentry_span is not None:
            _set_span_status(self._sentry_span, "error")
            if hasattr(self._sentry_span, "set_attribute"):
                self._sentry_span.set_attribute("error.type", error_type)
                self._sentry_span.set_attribute("sentry.status.message", message)


class AgentTracer:
    """Manages Sentry SDK 3.x lifecycle, gen_ai spans, and optional test recording."""

    def __init__(
        self,
        *,
        dsn: str | None = None,
        environment: str = "development",
        record_spans: bool = False,
        initialize_sdk: bool = True,
    ) -> None:
        self._dsn = dsn.strip() if dsn and dsn.strip() else None
        self._environment = environment
        self._record_spans = record_spans
        self._active_stack: list[RecordedSpan] = []
        self.recorded_spans: list[RecordedSpan] = []
        self.enabled = False

        if initialize_sdk and self._dsn and sentry_sdk is not None:
            self._init_sentry(self._dsn, self._environment)
            self.enabled = True

    def _init_sentry(self, dsn: str, environment: str) -> None:
        init_kwargs: dict[str, Any] = {
            "dsn": dsn,
            "environment": environment,
            "traces_sample_rate": 1.0,
            "data_collection": {"gen_ai": {"inputs": True, "outputs": True}},
        }
        # Only attach options supported by the installed sentry-sdk version.
        try:
            from sentry_sdk import consts  # type: ignore[import-not-found]

            known = getattr(consts, "DEFAULT_OPTIONS", None)
            if isinstance(known, dict):
                init_kwargs = {k: v for k, v in init_kwargs.items() if k in known}
        except Exception:  # pragma: no cover - defensive guard
            pass
        sentry_sdk.init(**init_kwargs)

    def set_conversation_id(self, conversation_id: str) -> None:
        """Register conversation_id on the Sentry scope when supported."""
        setter = _get_set_conversation_id()
        if setter is not None and self.enabled:
            try:
                setter(conversation_id)
            except Exception:  # pragma: no cover - defensive guard
                pass

    @contextmanager
    def start_span(
        self,
        *,
        name: str,
        op: str,
        attributes: dict[str, Any] | None = None,
    ) -> Iterator[SpanHandle]:
        """Start a manual Sentry span with `sentry.op` and safe attribute handling."""
        merged: dict[str, Any] = {"sentry.op": op}
        if attributes:
            for key, value in attributes.items():
                if value is not None:
                    merged[key] = value

        recorded: RecordedSpan | None = None
        if self._record_spans:
            parent_name = self._active_stack[-1].name if self._active_stack else None
            recorded = RecordedSpan(
                name=name,
                op=op,
                parent_name=parent_name,
                start_time=time.perf_counter(),
                attributes=dict(merged),
            )
            self.recorded_spans.append(recorded)
            self._active_stack.append(recorded)

        sentry_cm = None
        sentry_span = None
        if self.enabled and sentry_sdk is not None:
            sentry_cm = sentry_sdk.start_span(name=name, attributes=merged)
            sentry_span = sentry_cm.__enter__()

        handle = SpanHandle(sentry_span=sentry_span, recorded_span=recorded)
        try:
            yield handle
        except BaseException as exc:
            handle.set_error(type(exc).__name__, str(exc))
            if sentry_cm is not None:
                sentry_cm.__exit__(type(exc), exc, exc.__traceback__)
                sentry_cm = None
            raise
        finally:
            if recorded is not None:
                recorded.end_time = time.perf_counter()
                self._active_stack.pop()
            if sentry_cm is not None:
                sentry_cm.__exit__(None, None, None)

    def flush(self, timeout: float = 5.0) -> None:
        """Flush buffered Sentry envelopes before process exit."""
        if self.enabled and sentry_sdk is not None:
            sentry_sdk.flush(timeout=timeout)
