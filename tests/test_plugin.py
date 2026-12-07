"""Tests for Philip's Bub plugin registration, state injection, and prompt hint."""

from __future__ import annotations

from importlib import metadata

import pytest
import republic
from bub.channels.message import ChannelMessage, MediaItem
from bub.core.events import LLMCallRequest
from bub.hooks.agent import AgentPlugins
from bub.turn import TurnState

from philip.plugins.plugin import (
    INVALID_TOOL_NAME,
    TOOL_RESULT_CHAR_LIMIT,
    PhilipPlugin,
)


def test_philip_registers_bub_plugin_entry_point():
    entry_points = metadata.entry_points(group="bub")
    assert any(ep.name == "philip" for ep in entry_points)


def test_provide_tools_exposes_vision_tool_through_agent_plugins():
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    plugins = AgentPlugins(plugins=[plugin])

    tools = plugins.framework.get_tools()

    assert [tool.name for tool in tools] == ["vision.inspect_current_images"]
    assert tools[0].context is True


async def test_load_state_exposes_current_image_media():
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    message = ChannelMessage(
        session_id="feishu:123",
        channel="feishu",
        chat_id="123",
        content="look at this",
        media=[
            MediaItem(
                type="image", mime_type="image/png", url="data:image/png;base64,abc"
            )
        ],
    )
    state = await plugin.load_state(message=message, session_id="feishu:123")
    assert len(state["vision_current_media"]) == 1
    assert state["vision_current_image_count"] == 1


async def test_load_state_empty_media():
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    message = ChannelMessage(
        session_id="feishu:123",
        channel="feishu",
        chat_id="123",
        content="hello",
    )
    state = await plugin.load_state(message=message, session_id="feishu:123")
    assert state["vision_current_media"] == []
    assert state["vision_current_image_count"] == 0


def test_system_prompt_advertises_tool_when_images_exist():
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    state: TurnState = {
        "vision_current_media": [{"type": "image"}],
        "vision_current_image_count": 1,
    }
    prompt = plugin.system_prompt(prompt="ignored", state=state)
    assert "vision.inspect_current_images" in prompt
    assert "1 image" in prompt.lower()


def test_system_prompt_multiple_images():
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    state: TurnState = {
        "vision_current_media": [{"type": "image"}, {"type": "image"}],
        "vision_current_image_count": 2,
    }
    prompt = plugin.system_prompt(prompt="ignored", state=state)
    assert "2 images" in prompt


def test_system_prompt_omits_hint_when_no_images():
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    state: TurnState = {
        "vision_current_media": [],
        "vision_current_image_count": 0,
    }
    prompt = plugin.system_prompt(prompt="ignored", state=state)
    assert "vision.inspect_current_images" not in prompt


# ---------------------------------------------------------------------------
# build_prompt regression: main model must never see image_url parts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_prompt_returns_str_for_image_message():
    """Regression: messages with images must produce a plain text prompt,
    not a multimodal list with image_url parts."""
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    message = ChannelMessage(
        session_id="feishu:123",
        channel="feishu",
        chat_id="123",
        content="看看这张图",
        media=[
            MediaItem(
                type="image", mime_type="image/png", url="data:image/png;base64,abc"
            )
        ],
    )
    prompt = await plugin.build_prompt(message=message, session_id="s", state={})
    # Must be a plain string — NOT a list with image_url parts
    assert isinstance(prompt, str)
    assert "看看这张图" in prompt
    assert "image_url" not in prompt


@pytest.mark.asyncio
async def test_build_prompt_returns_str_for_text_message():
    """Text-only messages should still produce a plain text prompt."""
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    message = ChannelMessage(
        session_id="feishu:123",
        channel="feishu",
        chat_id="123",
        content="hello world",
    )
    prompt = await plugin.build_prompt(message=message, session_id="s", state={})
    assert isinstance(prompt, str)
    assert "hello world" in prompt


@pytest.mark.asyncio
async def test_build_prompt_strips_images_but_preserves_text():
    """The text content must be preserved even when images are stripped."""
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    message = ChannelMessage(
        session_id="feishu:123",
        channel="feishu",
        chat_id="123",
        content="分析这两张截图",
        media=[
            MediaItem(
                type="image", mime_type="image/png", url="data:image/png;base64,aaa"
            ),
            MediaItem(
                type="image", mime_type="image/jpeg", url="data:image/jpeg;base64,bbb"
            ),
        ],
    )
    prompt = await plugin.build_prompt(message=message, session_id="s", state={})
    assert isinstance(prompt, str)
    assert "分析这两张截图" in prompt
    # No trace of multimodal content
    assert "image_url" not in prompt
    assert "data:image" not in prompt


# ---------------------------------------------------------------------------
# before_llm_call: never send an empty tool-call name back to a provider
# ---------------------------------------------------------------------------


def test_before_llm_call_repairs_empty_tool_call_name():
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    phantom = republic.ToolCall("call_1", "", "{}")
    valid = republic.ToolCall("call_2", "web_search", '{"query": "x"}')
    result_call = republic.ToolCall("call_1", "", "{}")
    request = LLMCallRequest(
        run_id="run-1",
        model="openai:test",
        messages=[
            republic.Message("assistant", tool_calls=(valid, phantom)),
            republic.Message(
                "tool",
                parts=(republic.Text("Tool `` does not exist."),),
                tool_call=result_call,
            ),
        ],
    )

    updated = plugin.before_llm_call(request, {})

    assert updated is not None
    assert updated.messages[0].tool_calls[0] is valid
    assert updated.messages[0].tool_calls[1].name == INVALID_TOOL_NAME
    assert updated.messages[0].tool_calls[1].id == "call_1"
    assert updated.messages[1].tool_call is not None
    assert updated.messages[1].tool_call.name == INVALID_TOOL_NAME
    assert updated.messages[1].tool_call.id == "call_1"


def test_before_llm_call_leaves_clean_history_untouched():
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    request = LLMCallRequest(
        run_id="run-1",
        model="openai:test",
        messages=[
            republic.Message(
                "assistant",
                tool_calls=(republic.ToolCall("call_1", "web_search", "{}"),),
            )
        ],
    )

    assert plugin.before_llm_call(request, {}) is None


# ---------------------------------------------------------------------------
# before_llm_call: oversized tool results must not blow the context limit
# ---------------------------------------------------------------------------


def _tool_message(text: str) -> republic.Message:
    return republic.Message(
        "tool",
        parts=(republic.Text(text),),
        tool_call=republic.ToolCall("call_1", "web_fetch", "{}"),
    )


def test_before_llm_call_truncates_oversized_tool_result():
    """A single oversized tool result must be capped, not sent verbatim."""
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    huge = "x" * (TOOL_RESULT_CHAR_LIMIT + 5_000)
    request = LLMCallRequest(
        run_id="run-1",
        model="openai:test",
        messages=[_tool_message(huge)],
    )

    updated = plugin.before_llm_call(request, {})

    assert updated is not None
    text = updated.messages[0].text
    assert len(text) < len(huge)
    assert text.startswith("x" * TOOL_RESULT_CHAR_LIMIT)
    assert "truncated 5000 characters" in text
    assert updated.messages[0].tool_call is not None
    assert updated.messages[0].tool_call.id == "call_1"


def test_before_llm_call_keeps_small_tool_result():
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    request = LLMCallRequest(
        run_id="run-1",
        model="openai:test",
        messages=[_tool_message("small result")],
    )

    assert plugin.before_llm_call(request, {}) is None


def test_before_llm_call_leaves_user_messages_untruncated():
    """Only tool results are capped; user and assistant text is untouched."""
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    long_user_text = "y" * (TOOL_RESULT_CHAR_LIMIT + 5_000)
    request = LLMCallRequest(
        run_id="run-1",
        model="openai:test",
        messages=[republic.Message("user", parts=(republic.Text(long_user_text),))],
    )

    assert plugin.before_llm_call(request, {}) is None


def test_before_llm_call_repairs_empty_name_and_truncates_together():
    """Both repairs apply in one pass — either alone still fails the request."""
    plugin = PhilipPlugin(framework=None)  # type: ignore[arg-type]
    phantom = republic.ToolCall("call_1", "", "{}")
    huge = "z" * (TOOL_RESULT_CHAR_LIMIT + 1_000)
    request = LLMCallRequest(
        run_id="run-1",
        model="openai:test",
        messages=[
            republic.Message("assistant", tool_calls=(phantom,)),
            _tool_message(huge),
        ],
    )

    updated = plugin.before_llm_call(request, {})

    assert updated is not None
    assert updated.messages[0].tool_calls[0].name == INVALID_TOOL_NAME
    assert "truncated 1000 characters" in updated.messages[1].text
