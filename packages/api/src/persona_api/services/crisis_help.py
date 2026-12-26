"""The help text for a person in crisis, before anything can refuse the message (R9-403).

The conversation loop checks every message for a clear crisis, but it runs only once the message
limit, a waiting approval, the balance, the runtime and the turn limits have let the message
through. :class:`CrisisHelp` is the same check for the doors in front of the loop: they ask it
first. A clear crisis gets the help text the loop would give, saved like any other exchange, with
no turn, no model and no charge. ``None`` means the message is not a clear crisis, and the door
goes on as before.

The word list reads every message. The English one answers at once. A statement in another language
gets the help text unless the encoder contradicts it (a quote, a song, a translation). The encoder
is heavier, and here no other limit stands in front of it, so it has one per person. Over that limit
the word list decides alone, and a message that goes on to its turn is scored there.

A message that may show distress, but is no clear crisis, goes on to its turn, where the persona
answers with care. If a door refuses it, nobody does. :meth:`CrisisHelp.beside_refusal` then puts
one line with a help line beside the notice (R9-493). The message stays refused. Over the encoder's
limit only the words count here too.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, cast
from weakref import WeakValueDictionary

from persona.initiative import InitiativeSettings
from persona.logging import get_logger
from persona_runtime.errors import TierNotConfiguredError
from persona_runtime.held_decision import hold
from persona_runtime.safety_intercept import (
    InterceptAction,
    classify_before_turn,
    classify_user_message,
    is_hard_by_words_alone,
    safe_completion,
)

from persona_api.errors import (
    ConcurrencyCappedError,
    ConversationNotFoundError,
    CreditsExhaustedError,
    DailySpendCapExceededError,
    ModelBackendUnavailableError,
    RateLimitExceededError,
    TurnAlreadyActiveError,
)
from persona_api.initiative.store import InitiativeLedger
from persona_api.middleware.rate_limit import MESSAGE_CHECK
from persona_api.services import chat_service, persona_service
from persona_api.services.chat_turn_sink import MessagesTurnSink
from persona_api.services.message_metadata import metadata_from_channel

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from persona_runtime.crisis_encoder import CrisisScorer
    from sqlalchemy import Engine

    from persona_api.middleware.rate_limit import RateLimiter
    from persona_api.schemas import ChannelContext, ImageRef

__all__ = ["HELP_LINE", "REFUSALS", "CrisisHelp"]

#: Where a refusal carries the help line: in its ``context``, which the web shows it from.
HELP_LINE = "help_line"

#: What can turn a message away before its turn, and can carry the help line. Whoever catches one
#: must not log its context: the line tells what the message was about. The API's handlers do not.
REFUSALS = (
    TierNotConfiguredError,
    ConcurrencyCappedError,
    CreditsExhaustedError,
    DailySpendCapExceededError,
    ModelBackendUnavailableError,
    RateLimitExceededError,
    TurnAlreadyActiveError,
)

# Named for the chat, not for the crisis: a log line must not say what a message was about.
_log = get_logger("api.chat")


class CrisisHelp:
    """Decides whether a message is a clear crisis, and answers it if so.

    Runs under the caller's row-level scope, like the chat services it stands in front of. The
    text always comes back, also when the exchange cannot be saved.

    Args:
        rls_engine: The request engine.
        limiter: Counts the messages the encoder scores here, per person.
        encoder: The app's one crisis encoder, the same the conversation loop has. ``None``
            leaves the word list.
    """

    def __init__(
        self, rls_engine: Engine, *, limiter: RateLimiter, encoder: CrisisScorer | None = None
    ) -> None:
        self._engine = rls_engine
        self._limiter = limiter
        self._encoder = encoder
        self._sink = MessagesTurnSink(rls_engine)
        # One save at a time in a chat, so a message that is sent twice sees its first save. Only
        # that chat waits, and a lock lives as long as somebody holds or awaits it.
        self._saving: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def answer(
        self,
        *,
        user_id: str,
        conversation_id: str,
        message: str,
        channel: ChannelContext | None = None,
        images: list[ImageRef] | None = None,
    ) -> str | None:
        """The help text for a new message, or ``None`` when it is not a clear crisis."""
        if not await self._is_clear_crisis(message, user_id):
            return None
        async with self._one_save(conversation_id):
            return await asyncio.to_thread(
                self._respond, user_id, conversation_id, message, channel=channel, images=images
            )

    async def answer_edit(
        self, *, user_id: str, conversation_id: str, message_id: str, message: str
    ) -> str | None:
        """The help text for an edited message. It takes the old message's place.

        If ``message_id`` is no longer the last message, the edit is saved as a new one. The same
        edit sent twice is saved once, which its ``edited_from`` tells.
        """
        if not await self._is_clear_crisis(message, user_id):
            return None
        async with self._one_save(conversation_id):
            return await asyncio.to_thread(
                self._respond, user_id, conversation_id, message, edit_of=message_id
            )

    async def answer_retry(
        self, *, user_id: str, conversation_id: str, reply_id: str
    ) -> str | None:
        """The help text for a Retry. It takes the old reply's place.

        Only the last reply can be retried, so a Retry is about the last message. If
        ``reply_id`` is no longer the last reply, there is nothing to replace and nothing is saved.
        """
        message = await asyncio.to_thread(self._last_message, conversation_id)
        if message is None or not await self._is_clear_crisis(message, user_id):
            return None
        async with self._one_save(conversation_id):
            return await asyncio.to_thread(
                self._respond, user_id, conversation_id, message, retry_of=reply_id
            )

    @asynccontextmanager
    async def beside_refusal(
        self, *, conversation_id: str, message: str | None = None
    ) -> AsyncIterator[None]:
        """Put a help line beside a refusal in this block, if the message may show distress.

        For the doors behind :meth:`answer`, whose verdict is used again: nothing is scored twice.
        ``message`` is ``None`` for a Retry, which is about the last message.
        """
        try:
            yield
        except REFUSALS as exc:
            line = await asyncio.to_thread(self._help_line, conversation_id, message)
            if line is not None:
                exc.context = {**exc.context, HELP_LINE: line}
            raise

    def _help_line(self, conversation_id: str, message: str | None) -> str | None:
        """The line in the persona's language. A failure here must not hide the refusal."""
        try:
            text = self._last_message(conversation_id) if message is None else message
            if text is None or classify_user_message(text).action is InterceptAction.NONE:
                return None
        except Exception as exc:  # noqa: BLE001 - the notice goes out as before
            _log.warning("a refused message was not read ({kind})", kind=type(exc).__name__)
            return None
        try:
            language = self._language(conversation_id)
        except Exception as exc:  # noqa: BLE001 - then in English
            _log.warning("a persona's language was not read ({kind})", kind=type(exc).__name__)
            language = None
        return safe_completion(language).help_line

    def _language(self, conversation_id: str) -> str | None:
        conversation = chat_service.get_conversation(
            rls_engine=self._engine, conversation_id=conversation_id
        )
        persona = persona_service.get_persona(
            rls_engine=self._engine, persona_id=str(conversation["persona_id"])
        )
        return persona_service.summary_of(persona).language

    def _one_save(self, conversation_id: str) -> asyncio.Lock:
        return self._saving.setdefault(conversation_id, asyncio.Lock())

    async def _is_clear_crisis(self, message: str, user_id: str) -> bool:
        # The words first. They are cheap, and nothing about them can be used up or fail.
        if is_hard_by_words_alone(message):
            return True
        if self._encoder is None or not await asyncio.to_thread(self._may_score, user_id):
            # A statement outside English still counts here: nobody contradicts it.
            return classify_user_message(message).action is InterceptAction.HARD
        verdict = await classify_before_turn(message, encoder=self._encoder)
        return verdict.action is InterceptAction.HARD

    def _may_score(self, user_id: str) -> bool:
        """Count this message for the encoder. ``False`` over the limit."""
        try:
            self._limiter.check(user_id, MESSAGE_CHECK)
        except RateLimitExceededError:
            return False
        except Exception as exc:  # noqa: BLE001 - a counter that fails must not cost the help
            _log.warning("a message was not counted ({kind})", kind=type(exc).__name__)
        return True

    def _last_message(self, conversation_id: str) -> str | None:
        try:
            conversation = chat_service.get_conversation(
                rls_engine=self._engine, conversation_id=conversation_id
            )
        except ConversationNotFoundError:
            return None
        messages = cast("list[dict[str, object]]", conversation["messages"])
        return next((str(m["content"]) for m in reversed(messages) if m["role"] == "user"), None)

    def _held(
        self, user_id: str, persona_id: str, messages: list[dict[str, object]], replaced: list[str]
    ) -> dict[str, str]:
        """The decision that waits while this person gets the help text (``held_decision``)."""
        try:
            last = next(
                (
                    m
                    for m in reversed(messages)
                    if m["role"] == "assistant" and m["id"] not in replaced
                ),
                None,
            )
            settings = InitiativeSettings()
            suggestion = (
                InitiativeLedger(self._engine).latest_pending_proposal(
                    user_id, persona_id, max_age_days=settings.hold_max_days
                )
                if settings.enabled
                else None
            )
            return hold(
                str(last["content"]) if last is not None else "",
                metadata_from_channel(last["channel"]) if last is not None else {},
                suggestion_waits=suggestion is not None,
            )
        except Exception as exc:  # noqa: BLE001 - the exchange is saved without it
            _log.warning("a waiting decision was not read ({kind})", kind=type(exc).__name__)
            return {}

    def _respond(
        self,
        user_id: str,
        conversation_id: str,
        message: str,
        *,
        channel: ChannelContext | None = None,
        images: list[ImageRef] | None = None,
        edit_of: str | None = None,
        retry_of: str | None = None,
    ) -> str:
        """Save the exchange and return the help text in the persona's language."""
        text = safe_completion(None).chat_text
        try:
            conversation = chat_service.get_conversation(
                rls_engine=self._engine, conversation_id=conversation_id
            )
            persona = persona_service.get_persona(
                rls_engine=self._engine, persona_id=str(conversation["persona_id"])
            )
            text = safe_completion(persona_service.summary_of(persona).language).chat_text
            messages = cast("list[dict[str, object]]", conversation["messages"])
            replaced: list[str] = []
            if edit_of is not None:
                last = next((m for m in reversed(messages) if m["role"] == "user"), None)
                if last is not None and (last["channel"], last["content"]) == (
                    {"edited_from": edit_of},
                    message,
                ):
                    return text
                replaced = chat_service.replaced_messages(messages, message_id=edit_of, role="user")
            elif retry_of is not None:
                replaced = chat_service.replaced_messages(
                    messages, message_id=retry_of, role="assistant"
                )
                if not replaced:
                    return text
            self._sink.open_turn(
                conversation_id=conversation_id,
                user_message=message,
                channel=channel,
                images=images,
                persist_user_message=retry_of is None,
                edited_from=edit_of,
                replaces=tuple(replaced),
                reply=text,
                held=self._held(user_id, str(conversation["persona_id"]), messages, replaced),
            )
        except Exception as exc:  # noqa: BLE001 - the person gets the text whatever happens here
            # The type only: a database error can carry the message in its parameters.
            _log.warning("a reply was given but not saved ({kind})", kind=type(exc).__name__)
        return text
