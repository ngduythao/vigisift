from types import SimpleNamespace

import httpx2
import pytest

from tests.fakes.anthropic import Block, FakeAnthropicClient, Hop, Message, Usage, say
from vigisift.domain.usage import cost_usd
from vigisift.infra.llm.anthropic_chat import AnthropicChatModel
from vigisift.ports.llm import ChatUnavailableError, ModelTurn

_TOOLS = [{"name": "noop", "description": "does nothing", "input_schema": {"type": "object"}}]


async def _drain(llm: FakeAnthropicClient) -> None:
    async for _ in AnthropicChatModel(llm).stream("system", ["hello"], _TOOLS):
        pass


async def test_the_default_model_opts_into_server_side_fallback() -> None:
    llm = FakeAnthropicClient(say("ok"))

    await _drain(llm)

    assert llm.used_beta == [True]
    assert llm.requests[0]["fallbacks"] == "default"


async def test_tools_and_system_are_cached_together() -> None:
    llm = FakeAnthropicClient(say("ok"))

    await _drain(llm)

    [system] = llm.requests[0]["system"]
    assert system["cache_control"] == {"type": "ephemeral"}


async def _turn(llm: FakeAnthropicClient) -> ModelTurn:
    items = [item async for item in AnthropicChatModel(llm).stream("system", ["hi"], _TOOLS)]
    turn = items[-1]
    assert isinstance(turn, ModelTurn)
    return turn


async def test_each_model_in_a_fallback_is_billed_at_its_own_price() -> None:
    """Top-level usage covers only the attempt that answered; the iterations are the bill."""
    reply = say("ok")
    reply.model = "claude-opus-4-8"
    reply.usage = Usage(
        iterations=[
            Hop("message", "claude-opus-5", input_tokens=900, output_tokens=30),
            Hop("fallback_message", "claude-opus-4-8-20260415", input_tokens=950, output_tokens=60),
        ]
    )

    turn = await _turn(FakeAnthropicClient(reply))

    assert [(u.model, u.input_tokens, u.output_tokens) for u in turn.usage] == [
        ("claude-opus-5", 900, 30),
        ("claude-opus-4-8", 950, 60),
    ]
    assert all(cost_usd(u) > 0 for u in turn.usage), "every hop has a known price"


async def test_a_tool_call_from_the_model_that_declined_is_not_run() -> None:
    """After a mid-answer fallback the declined model's tool call is void; its text is what the
    fallback model carried on from, so it stays."""
    reply = Message(
        [
            Block("text", text="Let me check "),
            Block("tool_use", id="t-declined", name="list_devices", input={}),
            Block("fallback"),
            Block("text", text="the devices."),
            Block("tool_use", id="t-kept", name="list_devices", input={}),
        ],
        "tool_use",
    )

    turn = await _turn(FakeAnthropicClient(reply))

    assert [call.id for call in turn.tool_calls] == ["t-kept"]
    assert turn.text == "Let me check the devices."
    assert [b.type for b in turn.raw] == ["text", "fallback", "text", "tool_use"]


async def test_a_network_error_mid_stream_means_unavailable() -> None:
    llm = FakeAnthropicClient(say("ok"))
    llm.fail_with = httpx2.ReadTimeout("slow")

    with pytest.raises(ChatUnavailableError):
        await _turn(llm)


async def test_a_decline_before_any_output_is_billed_only_in_billed_categories() -> None:
    """Anthropic bills it only for some refusal categories (docs: "How refusals are billed")."""

    def reply(category: str) -> Message:
        message = Message(
            [
                Block("fallback", trigger=SimpleNamespace(category=category)),
                Block("text", text="ok"),
            ]
        )
        message.model = "claude-opus-4-8"
        message.usage = Usage(
            iterations=[
                Hop("message", "claude-opus-5", input_tokens=900, output_tokens=0),
                Hop("fallback_message", "claude-opus-4-8", input_tokens=950, output_tokens=60),
            ]
        )
        return message

    cyber = await _turn(FakeAnthropicClient(reply("cyber")))
    bio = await _turn(FakeAnthropicClient(reply("bio")))

    assert [u.model for u in cyber.usage] == ["claude-opus-4-8"]
    assert [u.model for u in bio.usage] == ["claude-opus-5", "claude-opus-4-8"]
