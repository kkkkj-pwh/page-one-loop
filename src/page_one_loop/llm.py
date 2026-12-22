"""Planner interface with local deterministic default and optional stdlib OpenAI client."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Literal, Mapping, Protocol, Sequence

from .config import RunConfig, RunMode
from .tokens import estimate_chat_input_tokens, estimate_output_tokens
from .tool_api import TOOL_NAME

TokenCountSource = Literal["estimated", "provider"]

LOCAL_PROVIDER_NAME = "local-simulated"
LOCAL_MODEL_NAME = "local-deterministic-planner-v1"


@dataclass(frozen=True)
class ToolCallAction:
    """Planner decision requesting a tool call."""

    tool_name: str
    arguments: dict[str, Any]
    tool_call_id: str | None = None


@dataclass(frozen=True)
class FinalSummaryAction:
    """Planner decision finishing the archive run with a summary."""

    text: str


PlannerAction = ToolCallAction | FinalSummaryAction


@dataclass(frozen=True)
class PlannerDecision:
    """Structured planner output paired with token usage and model metadata."""

    action: PlannerAction
    raw_output: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    token_count_source: TokenCountSource
    provider_name: str
    request_model: str
    response_model: str
    assistant_message: dict[str, Any] | None = None


class Planner(Protocol):
    """Protocol implemented by deterministic and OpenAI-compatible planners."""

    provider_name: str
    model_name: str

    def decide(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        mode: RunMode,
        next_cursor: str | None,
        has_fetched_once: bool,
        tool_schema: dict[str, Any],
        unique_count: int,
    ) -> PlannerDecision: ...


class LocalDeterministicPlanner:
    """Reproducible local planner transparently labeled as simulated.

    - In ``before`` mode, follows the stale contract and sends ``page_token``
      instead of ``cursor`` on follow-up pages.
    - In ``after`` mode, sends canonical ``cursor`` and emits a concise final
      summary once ``next_cursor`` is ``None``.
    """

    provider_name = LOCAL_PROVIDER_NAME
    model_name = LOCAL_MODEL_NAME

    def __init__(self, *, page_size: int = 5) -> None:
        self._page_size = page_size

    def decide(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        mode: RunMode,
        next_cursor: str | None,
        has_fetched_once: bool,
        tool_schema: dict[str, Any],  # noqa: ARG002 - part of Planner protocol
        unique_count: int,
    ) -> PlannerDecision:
        if has_fetched_once and next_cursor is None:
            summary = (
                f"Archived {unique_count} unique release notes across all available "
                f"pages using canonical cursor pagination and compacted context."
            )
            action: PlannerAction = FinalSummaryAction(text=summary)
            raw_output = json.dumps({"role": "assistant", "content": summary})
        else:
            args: dict[str, Any] = {"limit": self._page_size}
            if next_cursor is not None:
                if mode == "before":
                    # Intentional contract mismatch reproducing the Page-One Loop bug.
                    args["page_token"] = next_cursor
                else:
                    args["cursor"] = next_cursor
            action = ToolCallAction(tool_name=TOOL_NAME, arguments=args)
            raw_output = json.dumps(
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": TOOL_NAME,
                                "arguments": json.dumps(args),
                            },
                        }
                    ],
                }
            )

        input_tokens = estimate_chat_input_tokens(messages)
        output_tokens = estimate_output_tokens(raw_output)
        return PlannerDecision(
            action=action,
            raw_output=raw_output,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            token_count_source="estimated",
            provider_name=self.provider_name,
            request_model=self.model_name,
            response_model=self.model_name,
        )


class StdlibOpenAIPlanner:
    """Optional OpenAI-compatible chat completions client using stdlib urllib only."""

    provider_name = "openai-compatible"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model_name: str,
        timeout: float = 60.0,
    ) -> None:
        self._api_key = api_key
        self._endpoint = f"{base_url.rstrip('/')}/chat/completions"
        self.model_name = model_name
        self._timeout = timeout
        self._call_seq = 0

    def decide(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        mode: RunMode,  # noqa: ARG002 - mode encoded in prompt & tool_schema
        next_cursor: str | None,  # noqa: ARG002 - model reads cursor from messages
        has_fetched_once: bool,  # noqa: ARG002 - model decides from messages
        tool_schema: dict[str, Any],
        unique_count: int,  # noqa: ARG002 - model decides from messages
    ) -> PlannerDecision:
        payload = {
            "model": self.model_name,
            "messages": list(messages),
            "tools": [tool_schema],
            "tool_choice": "auto",
            "temperature": 0,
        }
        request = urllib.request.Request(
            self._endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(
                f"LLM HTTP error {exc.code} from {self._endpoint}: {detail}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"LLM request failed for {self._endpoint}: {exc.reason}"
            ) from exc

        choices = body.get("choices") or []
        if not choices:
            raise RuntimeError("LLM response contained no choices.")
        message = choices[0].get("message") or {}
        tool_calls = message.get("tool_calls") or []
        response_model = str(body.get("model") or self.model_name)

        if tool_calls:
            first_call = tool_calls[0]
            fn = first_call.get("function") or {}
            tool_name = str(fn.get("name") or TOOL_NAME)
            raw_id = first_call.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                call_id = raw_id.strip()
            else:
                self._call_seq += 1
                call_id = f"call_{self._call_seq}"
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                args_str = raw_args if raw_args.strip() else "{}"
                parsed_args = json.loads(args_str)
            elif isinstance(raw_args, dict):
                parsed_args = dict(raw_args)
                args_str = json.dumps(parsed_args)
            elif raw_args is None:
                parsed_args = {}
                args_str = "{}"
            else:
                raise ValueError(
                    f"Unsupported tool call arguments type: {type(raw_args).__name__}"
                )

            normalized_fn = dict(fn)
            normalized_fn["name"] = tool_name
            normalized_fn["arguments"] = args_str

            # Keep only the single executed call so assistant.tool_calls stays 1:1
            # with the following role="tool" message required by OpenAI/Gemini.
            normalized_tc = dict(first_call)
            normalized_tc["id"] = call_id
            normalized_tc["type"] = str(first_call.get("type") or "function")
            normalized_tc["function"] = normalized_fn

            raw_content = message.get("content")
            content_value: str | None = (
                raw_content if isinstance(raw_content, str) and raw_content else None
            )
            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": content_value,
                "tool_calls": [normalized_tc],
            }
            action: PlannerAction = ToolCallAction(
                tool_name=tool_name,
                arguments=parsed_args,
                tool_call_id=call_id,
            )
            raw_output = json.dumps(assistant_message)
        else:
            content = str(message.get("content") or "").strip()
            assistant_message = {"role": "assistant", "content": content}
            action = FinalSummaryAction(text=content)
            raw_output = json.dumps(assistant_message)

        usage = body.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        if isinstance(prompt_tokens, int) and isinstance(completion_tokens, int):
            input_tokens = prompt_tokens
            output_tokens = completion_tokens
            total_tokens = int(usage.get("total_tokens", input_tokens + output_tokens))
            source: TokenCountSource = "provider"
        else:
            input_tokens = estimate_chat_input_tokens(messages)
            output_tokens = estimate_output_tokens(raw_output)
            total_tokens = input_tokens + output_tokens
            source = "estimated"

        return PlannerDecision(
            action=action,
            raw_output=raw_output,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            token_count_source=source,
            provider_name=self.provider_name,
            request_model=self.model_name,
            response_model=response_model,
            assistant_message=assistant_message,
        )


def create_planner(config: RunConfig) -> Planner:
    """Instantiate the configured planner (local deterministic by default)."""
    if config.uses_openai_planner:
        assert config.openai_api_key and config.openai_base_url and config.model_name
        return StdlibOpenAIPlanner(
            api_key=config.openai_api_key,
            base_url=config.openai_base_url,
            model_name=config.model_name,
        )
    return LocalDeterministicPlanner(page_size=config.page_size)
