"""Strict local mock-server tests for StdlibOpenAIPlanner OpenAI/Gemini compatibility."""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from page_one_loop.agent import ArchivistAgent
from page_one_loop.config import RunConfig
from page_one_loop.dataset import generate_release_notes
from page_one_loop.llm import StdlibOpenAIPlanner
from page_one_loop.tokens import estimate_chat_input_tokens, estimate_text_tokens
from page_one_loop.tool_api import TOOL_NAME, ReleaseNotesAPI
from page_one_loop.tracing import AgentTracer


def _validate_openai_messages(messages: list[dict[str, Any]]) -> str | None:
    """Validate chat message history against strict OpenAI/Gemini tool-calling rules."""
    pending_calls: dict[str, str] = {}

    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            return f"messages[{idx}] is not a JSON object"
        role = msg.get("role")
        if role not in {"system", "user", "assistant", "tool"}:
            return f"messages[{idx}] has invalid role {role!r}"

        if role == "assistant":
            if pending_calls:
                return f"messages[{idx}] arrived before tool responses for {sorted(pending_calls)}"
            content = msg.get("content")
            if isinstance(content, str) and '"tool_calls"' in content:
                return f"messages[{idx}] serialized tool_calls inside content string"
            tool_calls = msg.get("tool_calls")
            if tool_calls is not None:
                if not isinstance(tool_calls, list) or not tool_calls:
                    return f"messages[{idx}].tool_calls must be a non-empty list"
                if content is not None and not isinstance(content, str):
                    return f"messages[{idx}].content must be str or null"
                for tc_idx, tc in enumerate(tool_calls):
                    if not isinstance(tc, dict):
                        return f"messages[{idx}].tool_calls[{tc_idx}] must be an object"
                    tc_id = tc.get("id")
                    if not isinstance(tc_id, str) or not tc_id.strip():
                        return f"messages[{idx}].tool_calls[{tc_idx}].id missing or empty"
                    if tc.get("type") != "function":
                        return f"messages[{idx}].tool_calls[{tc_idx}].type must be 'function'"
                    fn = tc.get("function")
                    if not isinstance(fn, dict):
                        return f"messages[{idx}].tool_calls[{tc_idx}].function must be an object"
                    fn_name = fn.get("name")
                    if not isinstance(fn_name, str) or not fn_name.strip():
                        return f"messages[{idx}].tool_calls[{tc_idx}].function.name missing"
                    fn_args = fn.get("arguments")
                    if not isinstance(fn_args, str):
                        return f"messages[{idx}].tool_calls[{tc_idx}].function.arguments must be JSON string"
                    try:
                        parsed = json.loads(fn_args)
                    except json.JSONDecodeError as exc:
                        return f"messages[{idx}].tool_calls[{tc_idx}].function.arguments invalid JSON: {exc}"
                    if not isinstance(parsed, dict):
                        return f"messages[{idx}].tool_calls[{tc_idx}].function.arguments must decode to object"
                    if tc_id in pending_calls:
                        return f"duplicate tool_call id {tc_id!r}"
                    pending_calls[tc_id] = fn_name
            elif not isinstance(content, str):
                return f"messages[{idx}].content must be a string when tool_calls absent"
        elif role == "tool":
            tc_id = msg.get("tool_call_id")
            if not isinstance(tc_id, str) or not tc_id.strip():
                return f"messages[{idx}] missing required tool_call_id"
            name = msg.get("name")
            if not isinstance(name, str) or not name.strip():
                return f"messages[{idx}] missing required name"
            if tc_id not in pending_calls:
                return f"messages[{idx}] tool_call_id {tc_id!r} has no matching assistant tool_call"
            if pending_calls[tc_id] != name:
                return (
                    f"messages[{idx}] name {name!r} does not match "
                    f"tool_call name {pending_calls[tc_id]!r}"
                )
            if not isinstance(msg.get("content"), str):
                return f"messages[{idx}].content must be a string"
            del pending_calls[tc_id]
        else:
            if pending_calls:
                return f"messages[{idx}] ({role}) arrived before tool responses for {sorted(pending_calls)}"
            if not isinstance(msg.get("content"), str):
                return f"messages[{idx}].content must be a string"

    if pending_calls:
        return f"request ended with unanswered tool_calls: {sorted(pending_calls)}"
    return None


class _MockOpenAIServer:
    """In-process strict OpenAI/Gemini-compatible chat completions server."""

    def __init__(self, handler_fn: Any) -> None:
        self.requests: list[dict[str, Any]] = []
        self.validation_errors: list[str] = []
        self._handler_fn = handler_fn

        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                if self.path != "/v1beta/openai/chat/completions":
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                server_ref.requests.append(payload)

                err = _validate_openai_messages(payload.get("messages") or [])
                if err is not None:
                    server_ref.validation_errors.append(err)
                    body = json.dumps({"error": {"message": err}}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                response_payload = server_ref._handler_fn(
                    len(server_ref.requests),
                    payload,
                )
                body = json.dumps(response_payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1beta/openai"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _MockOpenAIServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


class TestStdlibOpenAIPlannerCompat(unittest.TestCase):
    def setUp(self) -> None:
        self.entries = generate_release_notes(size=30, seed=42)

    def _run_mode_with_mock(self, mode: str) -> tuple[Any, list[dict[str, Any]], list[str]]:
        def handle(call_num: int, payload: dict[str, Any]) -> dict[str, Any]:
            messages = payload["messages"]
            last_tool = next(
                (m for m in reversed(messages) if m.get("role") == "tool"),
                None,
            )
            prompt_tokens = 100 + call_num * 10
            completion_tokens = 20

            if last_tool is None:
                args: dict[str, Any] = {"limit": 5}
            else:
                tool_data = json.loads(last_tool["content"])
                next_cursor = tool_data.get("next_cursor")
                if mode == "after" and next_cursor is None:
                    return {
                        "id": f"resp-{call_num}",
                        "model": "mock-gemini-2.5-flash",
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": "Archived 30 unique release notes.",
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": completion_tokens,
                            "total_tokens": prompt_tokens + completion_tokens,
                        },
                    }
                key = "page_token" if mode == "before" else "cursor"
                args = {"limit": 5, key: next_cursor}

            return {
                "id": f"resp-{call_num}",
                "model": "mock-gemini-2.5-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": f"call_{mode}_{call_num}",
                                    "type": "function",
                                    "function": {
                                        "name": TOOL_NAME,
                                        "arguments": json.dumps(args),
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            }

        with _MockOpenAIServer(handle) as server:
            planner = StdlibOpenAIPlanner(
                api_key="test-key-not-real",
                base_url=server.base_url,
                model_name="mock-gemini-2.5-flash",
            )
            cfg = RunConfig(
                mode=mode,  # type: ignore[arg-type]
                seed=42,
                dataset_size=30,
                page_size=5,
                max_steps=20,
                run_id=f"mock{mode}",
            )
            tracer = AgentTracer(dsn=None, record_spans=True)
            metrics = ArchivistAgent(
                config=cfg,
                api=ReleaseNotesAPI(self.entries, default_page_size=5),
                planner=planner,
                tracer=tracer,
            ).run()
            return metrics, server.requests, server.validation_errors

    def test_before_mode_strict_openai_format_and_provider_usage(self) -> None:
        metrics, requests, errors = self._run_mode_with_mock("before")

        self.assertEqual(errors, [])
        self.assertEqual(len(requests), 20)
        self.assertFalse(metrics.completed)
        self.assertEqual(metrics.stop_reason, "max_steps_exceeded")
        self.assertEqual(metrics.tool_calls, 20)
        self.assertEqual(metrics.model_calls, 20)
        self.assertEqual(metrics.unique_entries, 5)
        self.assertEqual(metrics.duplicate_entries, 95)
        self.assertEqual(metrics.ignored_arg_calls, 19)
        self.assertEqual(metrics.provider_name, "openai-compatible")
        self.assertEqual(metrics.token_count_source, "provider")
        expected_in = sum(100 + i * 10 for i in range(1, 21))
        expected_out = 20 * 20
        self.assertEqual(metrics.input_tokens, expected_in)
        self.assertEqual(metrics.output_tokens, expected_out)
        self.assertEqual(metrics.total_tokens, expected_in + expected_out)

        last_messages = requests[-1]["messages"]
        assistant_msg = next(m for m in last_messages if m["role"] == "assistant")
        tool_msg = next(m for m in last_messages if m["role"] == "tool")
        self.assertIsNone(assistant_msg["content"])
        self.assertEqual(assistant_msg["tool_calls"][0]["id"], "call_before_1")
        self.assertEqual(assistant_msg["tool_calls"][0]["type"], "function")
        self.assertEqual(assistant_msg["tool_calls"][0]["function"]["name"], TOOL_NAME)
        self.assertEqual(tool_msg["tool_call_id"], "call_before_1")
        self.assertEqual(tool_msg["name"], TOOL_NAME)

    def test_after_mode_strict_openai_format_and_provider_usage(self) -> None:
        metrics, requests, errors = self._run_mode_with_mock("after")

        self.assertEqual(errors, [])
        self.assertEqual(len(requests), 7)
        self.assertTrue(metrics.completed)
        self.assertEqual(metrics.stop_reason, "completed")
        self.assertEqual(metrics.tool_calls, 6)
        self.assertEqual(metrics.model_calls, 7)
        self.assertEqual(metrics.unique_entries, 30)
        self.assertEqual(metrics.duplicate_entries, 0)
        self.assertEqual(metrics.ignored_arg_calls, 0)
        self.assertEqual(metrics.provider_name, "openai-compatible")
        self.assertEqual(metrics.token_count_source, "provider")
        expected_in = sum(100 + i * 10 for i in range(1, 8))
        expected_out = 7 * 20
        self.assertEqual(metrics.input_tokens, expected_in)
        self.assertEqual(metrics.output_tokens, expected_out)
        self.assertEqual(metrics.total_tokens, expected_in + expected_out)

        last_messages = requests[-1]["messages"]
        tool_messages = [m for m in last_messages if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 6)
        for idx, tm in enumerate(tool_messages, start=1):
            self.assertEqual(tm["tool_call_id"], f"call_after_{idx}")
            self.assertEqual(tm["name"], TOOL_NAME)

    def test_missing_id_extra_content_multi_call_and_error_tool_msg(self) -> None:
        def handle(call_num: int, payload: dict[str, Any]) -> dict[str, Any]:
            if call_num <= 2:
                # Omit id, include Gemini-style extra_content, and emit 2 tool_calls
                # plus an invalid page_token arg in after mode to exercise ToolArgumentError.
                return {
                    "model": "mock-gemini-thinking",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "Checking next page.",
                                "tool_calls": [
                                    {
                                        "type": "function",
                                        "function": {
                                            "name": TOOL_NAME,
                                            "arguments": {"limit": 5, "page_token": "c:5"},
                                        },
                                        "extra_content": {
                                            "google": {"thought_signature": f"sig_{call_num}"}
                                        },
                                    },
                                    {
                                        "id": f"ignored_second_{call_num}",
                                        "type": "function",
                                        "function": {
                                            "name": TOOL_NAME,
                                            "arguments": json.dumps({"limit": 5}),
                                        },
                                    },
                                ],
                            },
                        }
                    ],
                }
            raise AssertionError("circuit breaker should stop after 2 invalid calls")

        with _MockOpenAIServer(handle) as server:
            planner = StdlibOpenAIPlanner(
                api_key="test-key-not-real",
                base_url=server.base_url,
                model_name="mock-gemini-thinking",
            )
            cfg = RunConfig(
                mode="after",
                seed=42,
                dataset_size=30,
                page_size=5,
                max_steps=5,
                circuit_breaker_threshold=2,
            )
            metrics = ArchivistAgent(
                config=cfg,
                api=ReleaseNotesAPI(self.entries, default_page_size=5),
                planner=planner,
                tracer=AgentTracer(dsn=None, record_spans=True),
            ).run()

            self.assertEqual(server.validation_errors, [])
            self.assertEqual(metrics.stop_reason, "circuit_breaker_tripped")
            self.assertEqual(metrics.tool_calls, 2)
            self.assertEqual(metrics.token_count_source, "estimated")

            second_req_messages = server.requests[1]["messages"]
            assistant_msg = second_req_messages[2]
            tool_msg = second_req_messages[3]
            self.assertEqual(assistant_msg["content"], "Checking next page.")
            self.assertEqual(len(assistant_msg["tool_calls"]), 1)
            self.assertEqual(assistant_msg["tool_calls"][0]["id"], "call_1")
            self.assertEqual(
                assistant_msg["tool_calls"][0]["extra_content"],
                {"google": {"thought_signature": "sig_1"}},
            )
            self.assertIsInstance(assistant_msg["tool_calls"][0]["function"]["arguments"], str)
            self.assertEqual(tool_msg["tool_call_id"], "call_1")
            self.assertEqual(tool_msg["name"], TOOL_NAME)
            self.assertIn("page_token", tool_msg["content"])

    def test_token_estimator_counts_openai_tool_calls_without_stringifying_none(self) -> None:
        tc = [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": TOOL_NAME, "arguments": '{"limit":5}'},
            }
        ]
        msg_none = {"role": "assistant", "content": None, "tool_calls": tc}
        msg_empty = {"role": "assistant", "content": "", "tool_calls": tc}
        self.assertEqual(
            estimate_chat_input_tokens([msg_none]),
            estimate_chat_input_tokens([msg_empty]),
        )
        base = estimate_chat_input_tokens([{"role": "assistant", "content": ""}])
        self.assertGreater(
            estimate_chat_input_tokens([msg_none]),
            base + estimate_text_tokens(TOOL_NAME),
        )


if __name__ == "__main__":
    unittest.main()
