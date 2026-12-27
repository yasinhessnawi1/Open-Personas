"""The shared inbound-flow skeleton (Spec C3 amendment #2, D-C3-X-flow-skeleton).

The platform-agnostic inbound sequence every text adapter runs — lifted from the
C2 Telegram orchestrator (``telegram/flow.py``) into the framework's owned surface
so Telegram / Discord / Slack share ONE flow and reimplement only their transport
I/O + their auth carrier. The third platform makes the thin-adapter promise literal
(criterion 10): once C1 owns the flow, each adapter is glue.

**The boundary — where surface-specific auth stays in the surface:**

- SHARED (here, :class:`SharedInboundFlow.handle_text`): resolve an *arrived*
  identity → its owner (or a link-instruction + zero access); load the owner's
  personas; the ``/new`` boundary; a greeting → list-and-instructions; route
  (:func:`~persona_connectors.domain.routing.decide_route` over
  :func:`~persona_connectors.domain.addressing.parse_addressed_persona` +
  :meth:`~persona_connectors.domain.conversation_model.ConversationStateStore.current_foreground`);
  drive the turn (foreground + the no-streaming typing window + ``run_turn`` + send).
  **The shared flow READS bindings (resolve), it NEVER creates them.**
- SURFACE-SIDE (each adapter, around/behind this): inbound ``classify`` + the
  DM-only enforcement; the non-text decline; **all linking/auth carrier** —
  Telegram's ``/start <token>`` deep-link redeem (prepended before delegating) and
  Discord/Slack's OAuth redeem (entirely out-of-band on the callback route, never in
  this flow); and the platform I/O behind :class:`FlowTransport` (``send_system`` /
  ``send_persona`` / ``typing``).

So no token / OAuth / bind concept ever crosses into this module — the auth *write*
is the surface's, the identity *read* is the framework's. The command vocabulary
(:class:`FlowCommands`) is injected, so a surface declares its own greeting word
(Telegram ``/start``; Discord/Slack none) without the flow hard-coding one platform's
convention. Owned surface — api-free.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable  # noqa: TC003 - in a class body
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from persona.delivery import DeliveryOutcome, DeliveryResult
from persona.errors import PersonaError
from persona.logging import get_logger, redact_secrets
from persona.schema.origination import PersonaIdentityTag
from pydantic import BaseModel, ConfigDict, Field

from persona_connectors.domain.addressing import (
    Addressed,
    AddressingResult,
    NoName,
    parse_addressed_persona,
    resolve_persona_tag,
)
from persona_connectors.domain.isolation import apologise_on_fault, error_label, send_notice
from persona_connectors.domain.normalise import NormalisedOutbound
from persona_connectors.domain.resolution import UnlinkedIdentity
from persona_connectors.domain.routing import ListAndInstructions, decide_route
from persona_connectors.domain.system_replies import (
    ANSWER_NOT_DELIVERED_MESSAGE,
    NEW_CONVERSATION_MESSAGE,
    NO_ACTIVE_TO_RESET_MESSAGE,
    NO_PERSONAS_MESSAGE,
    TURN_FAILED_MESSAGE,
    render_list_and_instructions,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager

    from persona_connectors.domain.conversation_model import ConversationStateStore
    from persona_connectors.domain.normalise import NormalisedInbound
    from persona_connectors.domain.resolution import InboundIdentityResolver

__all__ = [
    "FlowCommands",
    "FlowTransport",
    "NotedReply",
    "SharedInboundFlow",
    "TurnRequest",
]

_log = get_logger("connectors.flow")

#: How long a stop waits for the platform to take the line that says where the answer is.
LAST_LINE_SECONDS = 1.0


class TurnRequest(BaseModel):
    """What the injected turn-runner needs to drive one persona turn (collected whole)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_id: str
    conversation_id: str
    persona_id: str
    text: str
    #: When the message came. A yes counts only for a question that was delivered before.
    received_at: datetime | None = None


class NotedReply(str):
    """A reply whose sender wants to know when it is out.

    ``sent`` is called once after the send: ``True`` when the platform has taken the reply,
    ``False`` when it has not or that is not known.
    """

    __slots__ = ("sent",)
    sent: Callable[[bool], None]

    def __new__(cls, text: str, sent: Callable[[bool], None]) -> NotedReply:
        reply = super().__new__(cls, text)
        reply.sent = sent
        return reply


class FlowCommands(BaseModel):
    """The leading text commands the shared flow recognises — injected per surface.

    ``/new`` (the C1-D-3 conversation boundary) is universal; the greeting commands
    differ per platform (Telegram's bare ``/start``; Discord/Slack have none in v1).
    Keeping the vocabulary as injected data means the shared flow never hard-codes one
    platform's convention.

    Attributes:
        new_command: The leading token that resets the active conversation (``/new``).
        greeting_commands: Leading tokens that reply with the list-and-instructions
            (a manual "who can I talk to?" — empty by default).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    new_command: str = "/new"
    greeting_commands: frozenset[str] = Field(default_factory=frozenset)


@runtime_checkable
class FlowTransport(Protocol):
    """The per-platform I/O the shared flow needs — **no auth** (see the module docstring).

    Each adapter implements this over its client/connector: ``send_system`` for plain
    system replies (link-instruction, no-personas, ``/new`` confirmations, the list),
    ``send_persona`` for the rendered persona reply (= the connector's ``send``), and
    ``typing`` for the no-streaming working indicator (a no-op where the platform has
    none, e.g. Slack DMs). ``@runtime_checkable`` so a composition root can assert the
    injected transport satisfies the port.
    """

    async def send_system(self, *, conversation_key: str, text: str) -> None:
        """Send a plain-text system reply (the bot speaking — no persona tag)."""
        ...

    async def send_persona(self, outbound: NormalisedOutbound) -> DeliveryResult:
        """Send a rendered persona reply (the connector lowers the name tag + splits).

        Returns:
            Whether the platform took all of it, and if not, why.
        """
        ...

    def typing(self, conversation_key: str) -> AbstractAsyncContextManager[None]:
        """Show a working indicator while the body runs (a no-op where unsupported)."""
        ...


def _parse_command(text: str, commands: FlowCommands) -> str | None:
    """The leading recognised command (``@bot`` suffix stripped), else ``None``.

    Stripping an ``@bot`` mention suffix is a harmless normalisation everywhere (a
    Discord/Slack command carries no ``@`` to strip); it matches Telegram's
    ``/new@botname`` form. Returns the command only if it is the ``new_command`` or a
    known greeting — a normal message returns ``None``.
    """
    parts = text.strip().split(maxsplit=1)
    if not parts:
        return None
    base = parts[0].split("@", 1)[0]
    if base == commands.new_command or base in commands.greeting_commands:
        return base
    return None


class SharedInboundFlow:
    """Drives one *resolved-or-resolvable* text inbound through the C1 framework.

    All dependencies are injected (DI; no globals). The api-coupled callables
    (``run_turn`` drives ``ConversationLoop.turn``; ``list_persona_names`` reads the
    owner's personas) are owner-scoped by the composition root, keeping this module
    api-free. The surface calls :meth:`handle_text` only after its own
    classification + any auth-carrier step (Telegram's ``/start`` redeem; Discord/Slack
    do their OAuth bind out-of-band), so this flow only ever READS the binding.
    """

    def __init__(
        self,
        *,
        resolver: InboundIdentityResolver,
        conversation_store: ConversationStateStore,
        list_persona_names: Callable[[str], Mapping[str, Sequence[str]]],
        run_turn: Callable[[TurnRequest], Awaitable[str]],
        commands: FlowCommands | None = None,
        emit_message_received: Callable[..., None] | None = None,
    ) -> None:
        self._resolver = resolver
        self._store = conversation_store
        self._list_persona_names = list_persona_names
        self._run_turn = run_turn
        self._commands = commands if commands is not None else FlowCommands()
        # Spec A7 (T6): the connector.message_received emit callback (default None → byte-identical
        # today). Injected by the composition root closing over a real dispatcher; this api-free
        # module only knows primitives. Best-effort — never fails the delivered turn.
        self._emit_message_received = emit_message_received

    async def handle_text(
        self,
        inbound: NormalisedInbound,
        *,
        transport: FlowTransport,
        envelope_persona_tag: str | None = None,
    ) -> None:
        """Run a normalised text inbound through resolve → route → turn → send.

        Ownership holds exactly as on the web: an unlinked identity gets a
        link-instruction and ZERO access (the C1 resolution gate); a resolved owner
        only ever touches their own personas (the injected callables + the store run
        RLS-scoped to that owner). ``inbound.platform`` keys the store (never branched
        on — D-08-3); the transport owns presentation.

        ``envelope_persona_tag`` (Spec C5, D-C5-3) lets a platform that selects the
        persona in the **envelope** (email plus-addressing — the ESP's ``MailboxHash``)
        supply that selection: a UNIQUE, owner-scoped tag resolution wins over the text
        parse; anything else (no tag / unknown / ambiguous) falls back to parsing the
        body. ``None`` (every non-email adapter) is byte-for-byte today's routing.

        Nothing but a cancel comes out of here (R9-409): a fault is logged and answered
        with the fixed apology, and the caller goes on to the next message.
        """
        async with apologise_on_fault(transport, inbound):
            await self._handle_text(
                inbound, transport=transport, envelope_persona_tag=envelope_persona_tag
            )

    async def _handle_text(
        self,
        inbound: NormalisedInbound,
        *,
        transport: FlowTransport,
        envelope_persona_tag: str | None,
    ) -> None:
        # The earlier of the two clocks. Ours is when the message reached this runner; the
        # platform's can be off, so alone it could make a reply look later than it was. But a
        # message also waits at the platform while a turn runs here, and only its own time tells
        # that it was written before the question. If they differ, the persona asks once more.
        received_at = min(inbound.received_at, datetime.now(UTC))
        platform = inbound.platform
        chat = inbound.conversation_key

        # 1. Ownership gate (C1): resolve the identity to its owner, or zero access.
        resolution = self._resolver.resolve(inbound)
        if isinstance(resolution, UnlinkedIdentity):
            await send_notice(
                transport, platform=platform, conversation_key=chat, text=resolution.instruction
            )
            return
        owner_id = resolution.owner_id

        # 2. The owner's personas (RLS-scoped read via the injected lister).
        names = self._list_persona_names(owner_id)
        if not names:
            await send_notice(
                transport, platform=platform, conversation_key=chat, text=NO_PERSONAS_MESSAGE
            )
            return

        # 3. Boundary / greeting commands (injected vocabulary).
        command = _parse_command(inbound.text, self._commands)
        if command == self._commands.new_command:
            new_conversation = self._store.apply_new(
                owner_id=owner_id, platform=platform, channel_key=chat
            )
            message = (
                NEW_CONVERSATION_MESSAGE
                if new_conversation is not None
                else NO_ACTIVE_TO_RESET_MESSAGE
            )
            await send_notice(transport, platform=platform, conversation_key=chat, text=message)
            return
        if command is not None:  # a greeting command → list-and-instructions
            await send_notice(
                transport,
                platform=platform,
                conversation_key=chat,
                text=render_list_and_instructions(names),
            )
            return

        # 4. Route (C1's decision) → drive a persona, or list-and-instructions.
        #    A unique envelope tag (D-C5-3, email plus-address) selects the persona
        #    deterministically; else fall back to parsing the body. Resolution is
        #    owner-scoped — `names` is this owner's personas only (never cross-owner).
        addressing: AddressingResult = NoName()
        if envelope_persona_tag is not None:
            tag_result = resolve_persona_tag(envelope_persona_tag, persona_names=names)
            if isinstance(tag_result, Addressed):
                addressing = tag_result
        if isinstance(addressing, NoName):
            addressing = parse_addressed_persona(inbound.text, persona_names=names)
        active = self._store.current_foreground(
            owner_id=owner_id, platform=platform, channel_key=chat
        )
        decision = decide_route(
            addressing,
            active_persona_id=active.persona_id if active is not None else None,
            owner_persona_ids=list(names),
        )
        if isinstance(decision, ListAndInstructions):
            await send_notice(
                transport,
                platform=platform,
                conversation_key=chat,
                text=render_list_and_instructions(names),
            )
            return

        # 5. Drive the turn: foreground (flip-or-continue) → collect the reply with a
        #    typing indicator (no-streaming). Step 6 renders + sends it whole.
        #
        # R9-073b: ANY failure from here on (a store fault, a provider error, a model the
        # account can't serve, a credits rejection, a timeout — anything) must never escape
        # this call. Before this guard, a provider exception (observed in production,
        # 2026-07-29: Cloudflare rejecting a model the account's plan can't serve) propagated
        # out of `handle_text`, out of the platform's own inbound handler, and permanently
        # ended THAT platform's inbound loop — every later message on the same platform was
        # silently dropped for the rest of the process's life. This is the ONE seam every
        # text adapter shares (Telegram/Discord/Slack/email/WhatsApp/SMS all call
        # `handle_text`), so catching it here fixes it once instead of five times: log the
        # failure (platform + persona + the exception CLASS + its redacted message — never
        # the conversation text), tell the user honestly through the SAME system-reply
        # transport every adapter already has (never a persona reply — no persona said
        # this), and return so the caller's loop moves on to the next message.
        # `asyncio.CancelledError` is a `BaseException`, not `Exception`, so a clean
        # shutdown propagates through this untouched, unless the answer is already there.
        reply: str | None = None
        try:
            foreground = self._store.foreground(
                owner_id=owner_id,
                platform=platform,
                channel_key=chat,
                persona_id=decision.persona_id,
            )
            addressable = names.get(decision.persona_id)
            display_name = addressable[0] if addressable else decision.persona_id
            tag = PersonaIdentityTag(
                persona_id=decision.persona_id, display_name=display_name, visual_ref=None
            )
            async with transport.typing(chat):
                reply = await self._run_turn(
                    TurnRequest(
                        owner_id=owner_id,
                        conversation_id=foreground.conversation_id,
                        persona_id=decision.persona_id,
                        text=inbound.text,
                        received_at=received_at,
                    )
                )
        except Exception as exc:  # noqa: BLE001 — a turn fault must never kill the platform loop
            _log.error(
                "turn failed (platform={platform} persona={persona_id} "
                "error_class={error_class} error={error}) — replying honestly, "
                "continuing the loop",
                platform=platform,
                persona_id=decision.persona_id,
                error_class=type(exc).__name__,
                # Our own errors say in our own words what happened. Any other error is only
                # named: a database error quotes the message it could not store.
                error=(
                    redact_secrets(str(exc)) if isinstance(exc, PersonaError) else error_label(exc)
                ),
            )
            await send_notice(
                transport, platform=platform, conversation_key=chat, text=_failure_text(exc)
            )
            return
        except asyncio.CancelledError:
            if reply is None:
                raise  # nothing was answered: the message is handled again, or asked for again
            _note_sent(reply, taken=False)
            await _stopped_with_an_answer(transport, inbound)
            return

        # 6. Send the answer. It is outside the block above on purpose: from here on it is
        #    finished, saved and paid for, so no fault may ask the person to try again, and
        #    a stop may not hand the message back: it would be answered and paid for twice.
        answer = NormalisedOutbound(persona=tag, text=reply, conversation_key=chat)
        delivered = False
        try:
            if _is_stopped():
                raise asyncio.CancelledError
            delivered = await _send_answer(answer, transport=transport, inbound=inbound)
        except asyncio.CancelledError:
            await _stopped_with_an_answer(transport, inbound)
            return
        finally:
            _note_sent(reply, taken=delivered)
        if not delivered:
            return

        # Spec A7 (T6): a delivered turn is a connector.message_received event — emit it (best-
        # effort; the reply already went out, so a hiccup must never surface). Only a DELIVERED turn
        # emits (the early-return branches above are not "a message reached the persona").
        if self._emit_message_received is not None:
            try:
                self._emit_message_received(
                    owner_id=owner_id,
                    persona_id=decision.persona_id,
                    conversation_id=foreground.conversation_id,
                    platform=platform,
                    sender_id=inbound.sender_id,
                    thread_id=inbound.thread_id,
                    subject=inbound.raw.get("subject"),
                    body=inbound.text,
                    message_id=inbound.message_id,
                    occurred_at=inbound.received_at,
                )
            except Exception:  # noqa: BLE001 — emission is additive; never fail the delivered turn
                _log.warning("connector.message_received emit failed", platform=platform)


def _note_sent(reply: str, *, taken: bool) -> None:
    """Tell the sender of the reply what became of it, if it wants to know.

    The send is over by now, so a failure here is logged and nothing more.
    """
    if not isinstance(reply, NotedReply):
        return
    try:
        reply.sent(taken)
    except Exception as exc:  # noqa: BLE001 - the reply went out; never an apology after it
        _log.warning("noting a sent reply failed: {error}", error=type(exc).__name__)


def _is_stopped() -> bool:
    """Whether this message was cancelled, also when something below has absorbed it."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


async def _stopped_with_an_answer(transport: FlowTransport, inbound: NormalisedInbound) -> None:
    """End normally after a stop: the message is answered, and the answer is in the web app.

    The person is told so once, without waiting for a platform that asks for a slower pace.
    """
    _log.warning(
        "stopped before a finished answer was sent; the message counts as answered "
        "(platform={platform} message={ref})",
        platform=inbound.platform,
        ref=inbound.message_id,
    )
    try:
        async with asyncio.timeout(LAST_LINE_SECONDS):
            await transport.send_system(
                conversation_key=inbound.conversation_key, text=ANSWER_NOT_DELIVERED_MESSAGE
            )
    except asyncio.CancelledError:
        pass  # stopped once more: the message is answered all the same
    except Exception as exc:  # noqa: BLE001 - the process stops, and the answer is saved
        _log.warning(
            "a short reply was not sent (platform={platform} error={error})",
            platform=inbound.platform,
            error=error_label(exc),
        )


async def _send_answer(
    answer: NormalisedOutbound, *, transport: FlowTransport, inbound: NormalisedInbound
) -> bool:
    """Send a finished answer; when not all of it arrives, say where all of it is (R9-413).

    Returns:
        Whether the platform took the whole answer.
    """
    try:
        result = await transport.send_persona(answer)
    except Exception as exc:  # noqa: BLE001 - the answer exists, so this is a failed delivery
        result = DeliveryResult(
            outcome=DeliveryOutcome.FAILED, channel=inbound.platform, detail=error_label(exc)
        )
    if result.outcome is DeliveryOutcome.DELIVERED:
        return True
    _log.warning(
        "an answer was not delivered in full (platform={platform} persona={persona_id} "
        "message={ref} outcome={outcome} detail={detail})",
        platform=inbound.platform,
        persona_id=answer.persona.persona_id,
        ref=inbound.message_id,
        outcome=result.outcome.value,
        detail=result.detail,
    )
    await send_notice(
        transport,
        platform=inbound.platform,
        conversation_key=inbound.conversation_key,
        text=ANSWER_NOT_DELIVERED_MESSAGE,
    )
    return False


def _failure_text(exc: Exception) -> str:
    """The apology to send, preferring the worker's own sanitised sentence (R9-097).

    The api marks a failure message it has already made safe to show a person, and
    that message is strictly better than the generic line: "the models are busy,
    give it a minute" tells the user the fault is transient and that retrying
    works, where "something went wrong on my end" reads as the product being
    broken. The web app has said the specific thing since R9-097; a connector user
    hitting the identical blip got the vague one.

    Anything NOT marked keeps the generic text, because an unmarked detail is the
    raw exception, whose whole problem is that it names our providers and models.
    """
    context = getattr(exc, "context", None)
    if not isinstance(context, dict) or context.get("user_facing") != "true":
        return TURN_FAILED_MESSAGE
    detail = str(context.get("detail") or "").strip() or TURN_FAILED_MESSAGE
    help_line = getattr(exc, "help_line", None)
    return f"{detail}\n\n{help_line}" if help_line else detail
