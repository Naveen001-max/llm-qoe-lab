"""Conservative, auditable context budgeting for OpenAI-compatible providers."""
from __future__ import annotations

import math
from typing import Any


def estimate_input_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate prompt tokens without a provider-specific tokenizer.

    English/ASCII content is budgeted at four characters per token. Text with
    substantial multibyte content uses a more conservative UTF-8 byte estimate.
    A fixed per-message allowance accounts for role and framing overhead.
    This is deliberately an estimate, not a substitute for provider usage data.
    """
    chars = 0
    utf8_bytes = 0
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else ""
        if isinstance(content, str):
            chars += len(content)
            utf8_bytes += len(content.encode("utf-8"))
    if utf8_bytes > chars * 1.15:
        content_tokens = math.ceil(utf8_bytes / 3)
    else:
        content_tokens = math.ceil(chars / 4)
    return content_tokens + (12 * len(messages))


def compact_messages_for_budget(
    messages: list[dict[str, Any]], max_estimated_input_tokens: int
) -> tuple[list[dict[str, Any]], dict[str, int | bool]]:
    """Drop oldest complete conversation turns while preserving instructions/current input.

    All system messages and the final user message are protected. The only
    removable material is older user/assistant history. If protected content
    alone exceeds the budget, fail closed rather than silently truncate study
    instructions or the participant's current response.
    """
    if max_estimated_input_tokens < 64:
        raise ValueError("INFERENCE_CONTEXT_BUDGET_INVALID")

    working = [dict(message) for message in messages]
    original_count = len(working)
    original_chars = sum(
        len(str(message.get("content") or "")) for message in working
    )
    original_estimate = estimate_input_tokens(working)
    dropped_count = 0
    dropped_chars = 0

    def over_budget() -> bool:
        return estimate_input_tokens(working) > max_estimated_input_tokens

    # The final user message is the participant's current input (or begin signal).
    current_user_index = next(
        (i for i in range(len(working) - 1, -1, -1)
         if working[i].get("role") == "user"),
        None,
    )

    while over_budget():
        # Find the oldest historical user turn. Remove it and its immediately
        # following assistant reply, stopping before the next user turn.
        historical_user_index = next(
            (i for i, item in enumerate(working)
             if item.get("role") == "user" and i != current_user_index),
            None,
        )
        if historical_user_index is None:
            break

        remove_indices = [historical_user_index]
        next_index = historical_user_index + 1
        if (next_index < len(working)
                and working[next_index].get("role") == "assistant"):
            remove_indices.append(next_index)

        for index in reversed(remove_indices):
            removed = working.pop(index)
            dropped_count += 1
            dropped_chars += len(str(removed.get("content") or ""))
        if current_user_index is not None:
            current_user_index = next(
                (i for i in range(len(working) - 1, -1, -1)
                 if working[i].get("role") == "user"),
                None,
            )

    final_estimate = estimate_input_tokens(working)
    if final_estimate > max_estimated_input_tokens:
        raise ValueError("INFERENCE_CONTEXT_TOO_LARGE")

    final_chars = sum(
        len(str(message.get("content") or "")) for message in working
    )
    return working, {
        "original_message_count": original_count,
        "final_message_count": len(working),
        "original_content_chars": original_chars,
        "final_content_chars": final_chars,
        "dropped_message_count": dropped_count,
        "dropped_content_chars": dropped_chars,
        "original_estimated_input_tokens": original_estimate,
        "final_estimated_input_tokens": final_estimate,
        "max_estimated_input_tokens": max_estimated_input_tokens,
        "compacted": dropped_count > 0,
    }
