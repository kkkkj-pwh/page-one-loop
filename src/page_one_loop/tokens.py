"""Deterministic, dependency-free token estimator for serialized chat contexts.

Algorithm (BPE proxy):
1. Split text with ``re.findall(r"\\w+|[^\\w\\s]", text)``.
   - Chunks with length <= 4 count as 1 token.
   - Chunks with length > 4 count as ``math.ceil(len(chunk) / 4)`` tokens.
2. For each chat message ``{"role", "content"}``, add 4 framing tokens plus
   the estimated tokens for ``role`` and ``content``.
3. Add 2 assistant reply primer tokens per chat completion request.
"""

from __future__ import annotations

import math
import re
from typing import Mapping, Sequence

_CHUNK_PATTERN = re.compile(r"\w+|[^\w\s]")
_MESSAGE_FRAMING_TOKENS = 4
_ASSISTANT_PRIMER_TOKENS = 2


def estimate_text_tokens(text: str) -> int:
    """Estimate token count for a single string using the documented chunk heuristic."""
    if not text:
        return 0
    total = 0
    for chunk in _CHUNK_PATTERN.findall(text):
        length = len(chunk)
        if length <= 4:
            total += 1
        else:
            total += math.ceil(length / 4)
    return total


def estimate_message_tokens(message: Mapping[str, str]) -> int:
    """Estimate token count for one chat message including framing overhead."""
    role = str(message.get("role", ""))
    content = str(message.get("content", ""))
    return (
        _MESSAGE_FRAMING_TOKENS
        + estimate_text_tokens(role)
        + estimate_text_tokens(content)
    )


def estimate_chat_input_tokens(messages: Sequence[Mapping[str, str]]) -> int:
    """Estimate prompt tokens for a serialized sequence of chat messages."""
    return sum(estimate_message_tokens(m) for m in messages) + _ASSISTANT_PRIMER_TOKENS


def estimate_output_tokens(text: str) -> int:
    """Estimate completion tokens for the model's serialized response."""
    return estimate_text_tokens(text)
