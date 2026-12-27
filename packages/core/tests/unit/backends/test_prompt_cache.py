"""What a backend sends and reads for a provider's prompt cache, with scripted payloads."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from persona.backends.config import BackendConfig
from persona.backends.openai_compat import OpenAICompatibleBackend
from persona.backends.prompt_cache import PromptCacheHints, read_cache_hints
from persona.backends.types import ToolSpec
from persona.schema.conversation import ConversationMessage
from pydantic import SecretStr

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from persona.backends.types import TokenUsage

pytestmark = pytest.mark.asyncio

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_STABLE, _REST = "You are Astrid.", "\n\nWhat you carry about this person."
_CLAUDE = "anthropic/claude-sonnet-5"
_TOOL = ToolSpec(name="echo", description="Echo.", parameters={"type": "object", "properties": {}})
_MARK = {"cache_control": {"type": "ephemeral"}}


def _prompt(session_id: str | None = "s-1", rest: str = _REST) -> list[ConversationMessage]:
    metadata = (
        PromptCacheHints(stable_chars=len(_STABLE), session_id=session_id).as_metadata()
        if session_id is not None
        else {}
    )
    return [
        ConversationMessage(
            role="system", content=_STABLE + rest, created_at=_NOW, metadata=metadata
        ),
        ConversationMessage(role="user", content="hi", created_at=_NOW),
    ]


def _backend(
    provider: str,
    model: str = "vendor/some-model",
    **config: Any,  # noqa: ANN401
) -> OpenAICompatibleBackend:
    return OpenAICompatibleBackend(
        BackendConfig(provider=provider, model=model, api_key=SecretStr("k"), **config)  # type: ignore[arg-type]
    )


async def _chunks(items: list[object]) -> AsyncIterator[object]:
    for item in items:
        yield item


async def _ask(
    backend: OpenAICompatibleBackend,
    messages: list[ConversationMessage],
    *,
    stream: bool,
    usage: object | None = None,
    tools: list[ToolSpec] | None = None,
) -> tuple[dict[str, Any], TokenUsage]:
    """One call through the real serialiser: the request it made and the usage it read."""
    usage = usage or SimpleNamespace(prompt_tokens=10, completion_tokens=5)
    if stream:
        text = SimpleNamespace(delta=SimpleNamespace(content="ok", tool_calls=None))
        reply: object = _chunks(
            [
                SimpleNamespace(usage=None, choices=[text]),
                SimpleNamespace(usage=usage, choices=[]),
            ]
        )
    else:
        said = SimpleNamespace(content="ok", tool_calls=[])
        choice = SimpleNamespace(message=said, finish_reason="stop")
        reply = SimpleNamespace(choices=[choice], model="m", usage=usage)
    create = AsyncMock(return_value=reply)
    client = backend._openai  # noqa: SLF001
    assert client is not None
    with patch.object(client.chat.completions, "create", new=create):
        if stream:
            *_, last = [c async for c in backend.chat_stream(messages, tools=tools)]
            assert last.usage is not None
            read = last.usage
        else:
            read = (await backend.chat(messages, tools=tools)).usage
    return dict(create.await_args.kwargs), read  # type: ignore[union-attr]


async def _ask_anthropic(
    messages: list[ConversationMessage], *, stream: bool, **usage: int
) -> tuple[dict[str, Any], TokenUsage]:
    backend = _backend("anthropic", "claude-sonnet-5")
    message = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="ok")],
        model="m",
        usage=SimpleNamespace(**({"input_tokens": 10, "output_tokens": 5} | usage)),
    )
    if not stream:
        create = AsyncMock(return_value=message)
        with patch.object(backend._anthropic.messages, "create", new=create):  # noqa: SLF001
            read = (await backend.chat(messages)).usage
        return dict(create.await_args.kwargs), read  # type: ignore[union-attr]
    events = MagicMock()
    events.__aenter__ = AsyncMock(return_value=events)
    events.__aexit__ = AsyncMock(return_value=None)
    events.__aiter__ = lambda _self: _chunks([])
    events.get_final_message = AsyncMock(return_value=message)
    opened = MagicMock(return_value=events)
    with patch.object(backend._anthropic.messages, "stream", new=opened):  # noqa: SLF001
        *_, last = [c async for c in backend.chat_stream(messages)]
    assert last.usage is not None
    return dict(opened.call_args.kwargs), last.usage


both_paths = pytest.mark.parametrize("stream", [True, False])


# ----- the session ---------------------------------------------------------------------


@both_paths
async def test_openrouter_gets_the_session_of_the_call(stream: bool) -> None:
    request, _ = await _ask(_backend("openrouter"), _prompt("s-7"), stream=stream)
    assert request["extra_body"] == {"usage": {"include": True}, "session_id": "s-7"}


@both_paths
async def test_one_backend_keeps_no_session_between_calls(stream: bool) -> None:
    backend = _backend("openrouter")
    await _ask(backend, _prompt("s-7"), stream=stream)
    request, _ = await _ask(backend, _prompt(None), stream=stream)
    assert request["extra_body"] == {"usage": {"include": True}}


@both_paths
async def test_what_the_operator_configured_wins(stream: bool) -> None:
    backend = _backend("openrouter", extra_body={"session_id": "theirs"})
    request, _ = await _ask(backend, _prompt("s-7"), stream=stream)
    assert request["extra_body"]["session_id"] == "theirs"


@both_paths
@pytest.mark.parametrize("provider", ["openai", "deepseek", "groq", "together", "nvidia"])
async def test_other_providers_get_the_request_they_always_got(provider: str, stream: bool) -> None:
    hinted, _ = await _ask(_backend(provider), _prompt(), stream=stream)
    plain, _ = await _ask(_backend(provider), _prompt(None), stream=stream)
    assert hinted == plain


async def test_hints_are_read_from_the_leading_system_message_only() -> None:
    system, user = _prompt()
    assert read_cache_hints([system, user]) == PromptCacheHints(len(_STABLE), "s-1")
    assert read_cache_hints([user, system]) is None
    assert read_cache_hints([user.model_copy(update={"metadata": system.metadata})]) is None
    assert read_cache_hints([]) is None


# ----- the cache marker of Claude models -------------------------------------------------


@both_paths
async def test_a_claude_model_on_openrouter_gets_one_marker_after_the_stable_part(
    stream: bool,
) -> None:
    request, _ = await _ask(_backend("openrouter", _CLAUDE), _prompt(), stream=stream)
    assert request["messages"] == [
        {
            "role": "system",
            "content": [
                {"type": "text", "text": _STABLE, **_MARK},
                {"type": "text", "text": _REST},
            ],
        },
        {"role": "user", "content": "hi"},
    ]


async def test_nothing_after_the_stable_part_makes_no_empty_block() -> None:
    request, _ = await _ask(_backend("openrouter", _CLAUDE), _prompt(rest=""), stream=True)
    assert request["messages"][0]["content"] == [{"type": "text", "text": _STABLE, **_MARK}]


async def test_tools_written_into_the_system_message_stay_after_the_marker() -> None:
    backend = _backend("openrouter", f"{_CLAUDE}:free")  # no native tools: they go in as text
    request, _ = await _ask(backend, _prompt(), stream=True, tools=[_TOOL])
    first, second = request["messages"][0]["content"]
    assert first == {"type": "text", "text": _STABLE, **_MARK}
    assert second["text"].startswith(_REST)
    assert "echo" in second["text"]


@both_paths
async def test_another_model_on_openrouter_gets_plain_text(stream: bool) -> None:
    request, _ = await _ask(_backend("openrouter"), _prompt(), stream=stream)
    assert request["messages"][0] == {"role": "system", "content": _STABLE + _REST}


@both_paths
async def test_anthropic_itself_gets_no_marker_as_its_price_is_not_known(stream: bool) -> None:
    marked, _ = await _ask_anthropic(_prompt(), stream=stream)
    plain, _ = await _ask_anthropic(_prompt(None), stream=stream)
    assert marked == plain
    assert marked["system"] == _STABLE + _REST


def _chat(standing: int, last: object = "answer 2") -> list[ConversationMessage]:
    """A system message, two turns, the current message, and a round with a tool after it."""
    system, _ = _prompt()
    hints = PromptCacheHints(len(_STABLE), "s-1", standing_messages=standing)
    said: list[tuple[str, object]] = [
        ("user", "message 1"),
        ("assistant", "answer 1"),
        ("user", "message 2"),
        ("assistant", last),
        ("user", "now"),
    ]
    return [
        system.model_copy(update={"metadata": hints.as_metadata()}),
        *(
            ConversationMessage(role=role, content=content, created_at=_NOW)  # type: ignore[arg-type]
            for role, content in said
        ),
    ]


@both_paths
async def test_the_messages_that_stand_are_marked_at_their_end(stream: bool) -> None:
    request, _ = await _ask(_backend("openrouter", _CLAUDE), _chat(5), stream=stream)
    messages = request["messages"]
    assert str(messages).count("cache_control") == 2
    assert messages[4]["content"] == [{"type": "text", "text": "answer 2", **_MARK}]
    assert messages[5] == {"role": "user", "content": "now"}
    assert messages[1]["content"] == "message 1"


async def test_an_empty_last_answer_cannot_hold_the_marker_so_the_one_before_does() -> None:
    request, _ = await _ask(_backend("openrouter", _CLAUDE), _chat(5, ""), stream=True)
    assert request["messages"][3]["content"] == [{"type": "text", "text": "message 2", **_MARK}]
    assert request["messages"][4]["content"] == ""


async def test_the_marker_is_on_the_text_of_a_message_with_a_picture() -> None:
    from persona.backends.openai_compat import _with_cache_marker

    text = {"type": "text", "text": "look"}
    picture = {"type": "image_url", "image_url": {"url": "data:,"}}
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": [text, picture]},
        {"role": "user", "content": "now"},
    ]
    marked = _with_cache_marker(messages, PromptCacheHints(5, "s-1", standing_messages=2))
    assert marked[1]["content"] == [{**text, **_MARK}, picture]
    assert messages[1]["content"] == [text, picture]


async def test_at_the_first_message_only_the_system_message_is_marked() -> None:
    system, *_, now = _chat(1)
    request, _ = await _ask(_backend("openrouter", _CLAUDE), [system, now], stream=True)
    assert str(request["messages"]).count("cache_control") == 1


@pytest.mark.parametrize("provider", ["openrouter", "openai", "anthropic"])
async def test_nobody_else_sees_the_place_of_the_messages_that_stand(provider: str) -> None:
    if provider == "anthropic":
        request, _ = await _ask_anthropic(_chat(5), stream=True)
    else:
        request, _ = await _ask(_backend(provider), _chat(5), stream=True)
    assert "cache_control" not in str(request)


# ----- the counts ------------------------------------------------------------------------


@both_paths
@pytest.mark.parametrize("as_dict", [True, False])
async def test_cached_and_written_tokens_are_read(stream: bool, as_dict: bool) -> None:
    counts = {"cached_tokens": 8, "cache_write_tokens": 2}
    usage = SimpleNamespace(
        prompt_tokens=10,
        completion_tokens=5,
        prompt_tokens_details=counts if as_dict else SimpleNamespace(**counts),
    )
    _, read = await _ask(_backend("openrouter"), _prompt(None), stream=stream, usage=usage)
    assert (read.prompt_tokens, read.cached_tokens, read.cache_write_tokens) == (10, 8, 2)


@both_paths
@pytest.mark.parametrize("bad", [None, "8", -1, True, 1.5])
async def test_a_count_that_is_none_is_left_open(stream: bool, bad: object) -> None:
    usage = SimpleNamespace(
        prompt_tokens=10, completion_tokens=5, prompt_tokens_details={"cached_tokens": bad}
    )
    _, read = await _ask(_backend("openrouter"), _prompt(None), stream=stream, usage=usage)
    assert (read.prompt_tokens, read.cached_tokens, read.cache_write_tokens) == (10, None, None)


@both_paths
async def test_anthropic_leaves_the_cache_out_of_its_input_so_it_is_added(stream: bool) -> None:
    _, read = await _ask_anthropic(
        _prompt(), stream=stream, cache_read_input_tokens=100, cache_creation_input_tokens=20
    )
    assert (read.prompt_tokens, read.cached_tokens, read.cache_write_tokens) == (130, 100, 20)
    assert read.total_tokens == 135
