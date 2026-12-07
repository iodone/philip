"""Philip Bub plugin — vision tool, image-state injection, and JSON-RPC channel."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import republic
from bub.channels.base import Channel
from bub.core.events import LLMCallRequest
from bub.envelope import content_of, field_of
from bub.framework import BubFramework
from bub.hooks import hookimpl
from bub.turn import TurnState
from loguru import logger

if TYPE_CHECKING:
    from bub.core.tools import Tool

INVALID_TOOL_NAME = "__invalid_tool_call__"
"""Placeholder for a recorded tool call whose function name was empty.

Some providers stream a phantom tool-call delta with no name. Bub records it,
and the next request is rejected with ``tool_calls[N] is missing a function
name``. The name is unknown and unrecoverable, so the call keeps its identity
and result but gets a name the provider accepts.
"""

TOOL_RESULT_CHAR_LIMIT = int(os.environ.get("BUB_TOOL_RESULT_CHAR_LIMIT", "8000"))
"""Maximum characters of any single tool result replayed to the model.

Tool results are replayed verbatim from the tape on every turn. One oversized
result — a binary blob captured in an error detail, a full page dump — inflates
the prompt past the provider's context limit, and the provider then rejects the
whole request with a generic HTTP 400. Capping each result keeps a single bad
turn from poisoning the session's history for good.
"""

TRUNCATION_NOTE = "\n...[truncated {dropped} characters]"
"""Appended to a capped tool result so the model can tell it is incomplete."""


def _sanitize_message(message: republic.Message) -> republic.Message:
    calls = tuple(
        call if call.name else replace(call, name=INVALID_TOOL_NAME)
        for call in message.tool_calls
    )
    tool_call = message.tool_call
    if tool_call is not None and not tool_call.name:
        tool_call = replace(tool_call, name=INVALID_TOOL_NAME)
    if calls == message.tool_calls and tool_call is message.tool_call:
        return message
    return replace(message, tool_calls=calls, tool_call=tool_call)


def _cap_tool_result(message: republic.Message) -> republic.Message:
    """Truncate an oversized tool result so it cannot blow the context limit."""
    if message.role != "tool" or TOOL_RESULT_CHAR_LIMIT <= 0:
        return message
    parts = message.parts
    if not parts or not all(isinstance(part, republic.Text) for part in parts):
        return message
    text = message.text
    if len(text) <= TOOL_RESULT_CHAR_LIMIT:
        return message
    kept = text[:TOOL_RESULT_CHAR_LIMIT]
    note = TRUNCATION_NOTE.format(dropped=len(text) - len(kept))
    logger.warning(
        "philip.tool_result_truncated chars={} kept={}", len(text), len(kept)
    )
    return replace(message, parts=(republic.Text(kept + note),))


class PhilipPlugin:
    """Plugin that injects current-message image state and a vision tool hint."""

    def __init__(self, framework: BubFramework) -> None:
        self.framework = framework

    @hookimpl
    def provide_tools(self) -> list[Tool]:
        from philip.tools.vision_tools import inspect_current_images

        return [inspect_current_images]

    @hookimpl
    async def build_prompt(
        self, message: Any, session_id: str, state: TurnState
    ) -> str:
        """Build a text-only prompt — images go through vision tool, not main model."""
        content = content_of(message)
        if content.startswith(","):
            message.kind = "command"
            return content
        context = field_of(message, "context_str")
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        context_prefix = f"{context}\n---Date: {now}---\n" if context else ""
        return str(f"{context_prefix}{content}")

    @hookimpl
    def before_llm_call(
        self, request: LLMCallRequest, state: TurnState
    ) -> LLMCallRequest | None:
        """Repair history entries that providers reject, and cap oversized results.

        Both repairs address provider rejections that surface as an opaque
        HTTP 400: malformed tool calls and tool results too large for the
        context window. A provider error here loses the whole turn, so the
        history is repaired rather than the request being allowed to fail.
        """
        messages = list(request.messages)
        repaired = [_cap_tool_result(_sanitize_message(m)) for m in messages]
        if all(new is old for new, old in zip(repaired, messages, strict=True)):
            return None
        return replace(request, messages=repaired)

    @hookimpl
    async def load_state(self, message: Any, session_id: str) -> TurnState:
        images = _image_media(message)
        # Store the actual message content (not metadata) for the vision tool
        content = getattr(message, "content", "") or ""
        return {
            "vision_current_media": images,
            "vision_current_image_count": len(images),
            "vision_current_text": content,
        }

    @hookimpl
    def system_prompt(
        self, prompt: str | list[dict[str, Any]], state: TurnState
    ) -> str:
        count = int(state.get("vision_current_image_count", 0) or 0)
        if count <= 0:
            return ""
        s = "s" if count > 1 else ""
        return (
            "<vision_tool_hint>\n"
            f"The current message contains {count} image{s}.\n"
            "If image content is relevant to the user's request, call the "
            "vision.inspect_current_images tool. It reads images from the current "
            "inbound message and returns a concise textual observation.\n"
            "</vision_tool_hint>"
        )

    @hookimpl
    def provide_channels(self, message_handler: Any) -> list[Channel]:
        from philip.channels.jsonrpc_channel import JsonRpcChannel

        return [JsonRpcChannel(on_receive=message_handler)]


def _image_media(message: Any) -> list[dict[str, Any]]:
    """Extract image-type media items from a ChannelMessage."""
    images: list[dict[str, Any]] = []
    for item in getattr(message, "media", None) or []:
        if getattr(item, "type", None) != "image":
            continue
        images.append(
            {
                "type": item.type,
                "mime_type": item.mime_type,
                "filename": item.filename,
                "url": item.url,
                "media_item": item,
            }
        )
    return images
