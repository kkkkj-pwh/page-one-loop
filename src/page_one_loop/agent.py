"""Release-Notes Archivist Agent implementing 'before' and 'after' modes."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from typing import Any

from .completion_gate import CompletionVerdict, evaluate_completion
from .config import RunConfig, RunMode
from .llm import (
    FinalSummaryAction,
    Planner,
    ToolCallAction,
    create_planner,
)
from .tool_api import TOOL_NAME, ReleaseNotesAPI, ToolArgumentError, get_tool_schema
from .tracing import (
    AGENT_NAME,
    MAX_ATTRIBUTE_BYTES,
    AgentTracer,
    safe_json,
)

_BEFORE_SYSTEM_PROMPT = (
    "You are the Release-Notes Archivist. Retrieve every release note using "
    "`list_release_notes`. When a response includes `next_cursor`, pass it back "
    "as `page_token` on the next call. Stop and summarize once `next_cursor` is null."
)

_AFTER_SYSTEM_PROMPT = (
    "You are the Release-Notes Archivist. Retrieve every release note using "
    "`list_release_notes`. When a response includes `next_cursor`, pass it back "
    "as `cursor` on the next call. Observations are compacted to `{id, title}` to "
    "keep context bounded. Stop and summarize once `next_cursor` is null."
)

_USER_PROMPT = (
    "Archive every available release note and provide a concise summary once "
    "all pages have been collected."
)


def _make_tool_message(
    content: str,
    *,
    name: str,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """Build a tool observation message, adding OpenAI ID/name when available."""
    message: dict[str, Any] = {"role": "tool", "content": content}
    if tool_call_id is not None:
        message["tool_call_id"] = tool_call_id
        message["name"] = name
    return message


@dataclass(frozen=True)
class RunMetrics:
    """Measured telemetry and outcome metrics for a single agent run."""

    mode: RunMode
    conversation_id: str
    provider_name: str
    model_name: str
    token_count_source: str
    dataset_size: int
    page_size: int
    max_steps: int
    completed: bool
    stop_reason: str
    tool_calls: int
    model_calls: int
    unique_entries: int
    duplicate_entries: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    max_context_chars: int
    ignored_arg_calls: int
    circuit_breaker_trips: int
    wall_time_ms: float
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ArchivistAgent:
    """Executes the paginated release-notes archival loop in before or after mode."""

    def __init__(
        self,
        *,
        config: RunConfig,
        api: ReleaseNotesAPI,
        planner: Planner | None = None,
        tracer: AgentTracer | None = None,
    ) -> None:
        self.config = config
        self.api = api
        self.planner = planner or create_planner(config)
        self.tracer = tracer or AgentTracer(
            dsn=config.sentry_dsn,
            environment=config.sentry_environment,
        )

    def run(self) -> RunMetrics:
        cfg = self.config
        mode = cfg.mode
        is_after = mode == "after"
        tool_schema = get_tool_schema(mode)
        conversation_id = cfg.conversation_id
        self.tracer.set_conversation_id(conversation_id)

        system_prompt = _AFTER_SYSTEM_PROMPT if is_after else _BEFORE_SYSTEM_PROMPT
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": _USER_PROMPT},
        ]

        archive: dict[str, dict[str, Any]] = {}
        seen_cursors: set[str | None] = set()
        next_cursor: str | None = None
        has_fetched_once = False
        stalled_turns = 0
        circuit_breaker_trips = 0

        tool_calls = 0
        model_calls = 0
        duplicate_entries = 0
        total_input_tokens = 0
        total_output_tokens = 0
        max_context_chars = 0
        ignored_arg_calls = 0
        token_count_source = "estimated"
        completed = False
        stop_reason = "max_steps_exceeded"
        summary = ""
        gate_verdict: CompletionVerdict | None = None

        started = time.perf_counter()

        root_attrs: dict[str, Any] = {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.conversation.id": conversation_id,
            "gen_ai.provider.name": self.planner.provider_name,
            "gen_ai.request.model": self.planner.model_name,
            "archivist.mode": mode,
            "archivist.dataset_size": self.api.total_count,
        }

        with self.tracer.start_span(
            name=f"invoke_agent {AGENT_NAME}",
            op="gen_ai.invoke_agent",
            attributes=root_attrs,
        ) as root_span:
            for step in range(1, cfg.max_steps + 1):
                serialized_messages = safe_json(messages)
                context_chars = len(serialized_messages)
                if context_chars > max_context_chars:
                    max_context_chars = context_chars

                # Model turn span closes BEFORE any tool span starts (non-overlapping siblings).
                with self.tracer.start_span(
                    name=f"chat {self.planner.model_name}",
                    op="gen_ai.chat",
                    attributes={
                        "gen_ai.operation.name": "chat",
                        "gen_ai.agent.name": AGENT_NAME,
                        "gen_ai.conversation.id": conversation_id,
                        "gen_ai.provider.name": self.planner.provider_name,
                        "gen_ai.request.model": self.planner.model_name,
                        "gen_ai.input.messages": safe_json(
                            messages, max_bytes=MAX_ATTRIBUTE_BYTES
                        ),
                        "archivist.step": step,
                        "archivist.context_messages": len(messages),
                        "archivist.context_chars": context_chars,
                    },
                ) as chat_span:
                    decision = self.planner.decide(
                        messages,
                        mode=mode,
                        next_cursor=next_cursor,
                        has_fetched_once=has_fetched_once,
                        tool_schema=tool_schema,
                        unique_count=len(archive),
                    )
                    model_calls += 1
                    total_input_tokens += decision.input_tokens
                    total_output_tokens += decision.output_tokens
                    token_count_source = decision.token_count_source

                    assistant_message = (
                        decision.assistant_message
                        if decision.assistant_message is not None
                        else {"role": "assistant", "content": decision.raw_output}
                    )

                    chat_span.set_attributes(
                        {
                            "gen_ai.response.model": decision.response_model,
                            "gen_ai.usage.input_tokens": decision.input_tokens,
                            "gen_ai.usage.output_tokens": decision.output_tokens,
                            "gen_ai.usage.total_tokens": decision.total_tokens,
                            "gen_ai.output.messages": safe_json(
                                [assistant_message],
                                max_bytes=MAX_ATTRIBUTE_BYTES,
                            ),
                            "archivist.token_count_source": decision.token_count_source,
                        }
                    )

                messages.append(assistant_message)

                if isinstance(decision.action, FinalSummaryAction):
                    summary = decision.action.text
                    if is_after:
                        gate_verdict = evaluate_completion(
                            unique_entries=len(archive),
                            expected_total=self.api.total_count,
                            last_next_cursor=next_cursor,
                            ignored_arg_calls=ignored_arg_calls,
                            tool_calls=tool_calls,
                            summary_text=summary,
                            cursor_known=has_fetched_once,
                        )
                        if gate_verdict.passed:
                            completed = True
                            stop_reason = "completed"
                        else:
                            completed = False
                            stop_reason = "false_completion_blocked"
                    else:
                        completed = True
                        stop_reason = "completed"
                    break

                assert isinstance(decision.action, ToolCallAction)
                tool_args = decision.action.arguments
                tool_name = decision.action.tool_name or TOOL_NAME
                tool_call_id = decision.action.tool_call_id
                cursor_sent_raw = tool_args.get("cursor")
                cursor_sent = (
                    cursor_sent_raw if isinstance(cursor_sent_raw, str) else None
                )

                with self.tracer.start_span(
                    name=f"execute_tool {tool_name}",
                    op="gen_ai.execute_tool",
                    attributes={
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.agent.name": AGENT_NAME,
                        "gen_ai.conversation.id": conversation_id,
                        "gen_ai.tool.name": tool_name,
                        "gen_ai.tool.call.arguments": safe_json(tool_args),
                        "archivist.step": step,
                        "archivist.cursor_sent": (
                            cursor_sent if cursor_sent is not None else "null"
                        ),
                    },
                ) as tool_span:
                    tool_calls += 1
                    guard_tripped = False

                    try:
                        result = self.api.list_release_notes(
                            strict_validation=is_after,
                            **tool_args,
                        )
                    except ToolArgumentError as exc:
                        guard_tripped = True
                        stalled_turns += 1
                        tool_span.set_attributes(
                            {
                                "gen_ai.tool.output": safe_json(
                                    {
                                        "error": str(exc),
                                        "invalid_args": list(exc.invalid_args),
                                    },
                                    max_bytes=MAX_ATTRIBUTE_BYTES,
                                ),
                                "archivist.cursor_next": "null",
                                "archivist.items_returned": 0,
                                "archivist.new_unique_items": 0,
                                "archivist.duplicate_items": 0,
                                "archivist.ignored_args": ",".join(exc.invalid_args),
                                "archivist.guard_tripped": True,
                            }
                        )
                        tool_span.set_error("ToolArgumentError", str(exc))
                        messages.append(
                            _make_tool_message(
                                json.dumps(
                                    {
                                        "error": str(exc),
                                        "invalid_args": list(exc.invalid_args),
                                    }
                                ),
                                name=tool_name,
                                tool_call_id=tool_call_id,
                            )
                        )
                        if is_after and stalled_turns >= cfg.circuit_breaker_threshold:
                            circuit_breaker_trips += 1
                            stop_reason = "circuit_breaker_tripped"
                            break
                        continue

                    has_fetched_once = True
                    items_returned = len(result.items)
                    new_unique = 0
                    for item in result.items:
                        item_id = item["id"]
                        if item_id in archive:
                            continue
                        archive[item_id] = item
                        new_unique += 1

                    page_duplicates = items_returned - new_unique
                    duplicate_entries += page_duplicates

                    if result.ignored_args:
                        ignored_arg_calls += 1

                    if is_after:
                        cursor_stalled = (
                            result.next_cursor is not None
                            and (
                                result.next_cursor == result.cursor_sent
                                or result.next_cursor in seen_cursors
                            )
                        )
                        no_progress = new_unique == 0 and result.next_cursor is not None
                        if cursor_stalled or no_progress:
                            guard_tripped = True
                            stalled_turns += 1
                        else:
                            stalled_turns = 0
                        seen_cursors.add(result.cursor_sent)

                        compacted_payload = {
                            "items": [
                                {"id": item["id"], "title": item["title"]}
                                for item in result.items
                            ],
                            "next_cursor": result.next_cursor,
                            "count": items_returned,
                            "total_count": result.total_count,
                        }
                        tool_output_for_context = json.dumps(compacted_payload)
                        tool_output_for_span = safe_json(
                            compacted_payload, max_bytes=MAX_ATTRIBUTE_BYTES
                        )
                    else:
                        raw_payload = result.to_payload()
                        tool_output_for_context = json.dumps(raw_payload)
                        tool_output_for_span = safe_json(
                            raw_payload, max_bytes=MAX_ATTRIBUTE_BYTES
                        )

                    tool_span.set_attributes(
                        {
                            "gen_ai.tool.output": tool_output_for_span,
                            "archivist.cursor_next": (
                                result.next_cursor
                                if result.next_cursor is not None
                                else "null"
                            ),
                            "archivist.items_returned": items_returned,
                            "archivist.new_unique_items": new_unique,
                            "archivist.duplicate_items": page_duplicates,
                            "archivist.ignored_args": ",".join(result.ignored_args),
                            "archivist.guard_tripped": guard_tripped,
                        }
                    )
                    if guard_tripped:
                        tool_span.set_error(
                            "CursorProgressError",
                            (
                                f"Pagination did not advance "
                                f"(sent={result.cursor_sent!r}, "
                                f"next={result.next_cursor!r}, "
                                f"new_unique={new_unique})."
                            ),
                        )

                    next_cursor = result.next_cursor
                    messages.append(
                        _make_tool_message(
                            tool_output_for_context,
                            name=tool_name,
                            tool_call_id=tool_call_id,
                        )
                    )

                    if is_after and stalled_turns >= cfg.circuit_breaker_threshold:
                        circuit_breaker_trips += 1
                        stop_reason = "circuit_breaker_tripped"
                        break

            elapsed_ms = (time.perf_counter() - started) * 1000.0

            root_end_attrs: dict[str, Any] = {
                "gen_ai.usage.input_tokens": total_input_tokens,
                "gen_ai.usage.output_tokens": total_output_tokens,
                "archivist.completed": completed,
                "archivist.stop_reason": stop_reason,
                "archivist.tool_calls": tool_calls,
                "archivist.model_calls": model_calls,
                "archivist.unique_entries": len(archive),
                "archivist.duplicate_entries": duplicate_entries,
            }
            if gate_verdict is not None:
                root_end_attrs["archivist.gate.passed"] = gate_verdict.passed
                root_end_attrs["archivist.gate.violations"] = ",".join(
                    gate_verdict.violations
                )
                root_end_attrs["archivist.gate.coverage_ratio"] = round(
                    gate_verdict.coverage_ratio, 4
                )
                if gate_verdict.claimed_count_hint is not None:
                    root_end_attrs["archivist.gate.claimed_count_hint"] = (
                        gate_verdict.claimed_count_hint
                    )
            root_span.set_attributes(root_end_attrs)
            if gate_verdict is not None and not gate_verdict.passed:
                root_span.set_error(
                    "FalseCompletionError",
                    "Completion gate blocked premature summary: "
                    + ", ".join(gate_verdict.violations),
                )
            elif not completed:
                root_span.set_error(
                    stop_reason,
                    f"Archivist run did not complete: {stop_reason}",
                )

        return RunMetrics(
            mode=mode,
            conversation_id=conversation_id,
            provider_name=self.planner.provider_name,
            model_name=self.planner.model_name,
            token_count_source=token_count_source,
            dataset_size=self.api.total_count,
            page_size=cfg.page_size,
            max_steps=cfg.max_steps,
            completed=completed,
            stop_reason=stop_reason,
            tool_calls=tool_calls,
            model_calls=model_calls,
            unique_entries=len(archive),
            duplicate_entries=duplicate_entries,
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            total_tokens=total_input_tokens + total_output_tokens,
            max_context_chars=max_context_chars,
            ignored_arg_calls=ignored_arg_calls,
            circuit_breaker_trips=circuit_breaker_trips,
            wall_time_ms=round(elapsed_ms, 2),
            summary=summary,
        )
