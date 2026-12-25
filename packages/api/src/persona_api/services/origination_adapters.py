"""The real store / C0 plugs for the A4 origination seam (Spec A4, composition-root wiring).

:class:`OriginationService` (T6) and :class:`TaskSteeringService` (T9b) depend on narrow
Protocols so their invariants are fake-tested; this module supplies the **production** plugs that
back those Protocols with the real owner-scoped stores and the real C0 delivery composition:

- :class:`TaskCreatorAdapter` / :class:`ScheduleCreatorAdapter` — wrap the owner-scoped
  ``TaskStore`` / ``ScheduleStore`` with the idempotent ``create_if_absent`` + ``get_optional``
  the service needs. Idempotency is belt-and-braces: the service probes ``get_optional`` first,
  and ``create_if_absent`` additionally swallows a unique-violation, so a racing replay converges
  on exactly one row (A4-D-X).
- :class:`OriginatorFailureNotifier` — the un-suppressible failure channel: it originates the
  :class:`FailureAccount` as a persona-voiced C0 message on the confirm turn's conversation via the
  real :class:`Originator` (recorder + :class:`DeliveryRouter`), so a confirmed-but-failed contract
  is **durably visible** in the conversation regardless of any digest/cadence setting.

``render_failure_account`` is the shared account→text rendering (headline + honest cause + the
concrete next options), reused by the cancel-failure path.

R9-081 / R9-120: this module no longer decides WHICH channels exist. It used to build its own
``DeliveryRouter`` over ``{"web": web}``, which is why a persona could answer on Telegram and
never speak first there, and why two other modules built the same object with the same hardcoded
set. The router now comes from the one construction site,
:func:`~persona_api.services.origination_delivery.build_origination_router`, and the channels come
from the :class:`~persona_api.services.origination_delivery.ChannelDeliverers` its composition root
bound. What reaches a reader is therefore the same code on every surface holding a different set,
which is the condition attached to the 2026-09-21 ruling.
"""

from __future__ import annotations

import contextlib
import textwrap
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import yaml as _yaml
from persona.audit import AuditLogger, JSONLAuditLogger
from persona.delivery import DeliveryOutcome
from persona.errors import ScheduleNotFoundError, TaskNotFoundError
from persona.logging import get_logger
from persona.originator import Originator
from persona.schema.origination import PersonaIdentityTag
from persona.stores.episodic import EpisodicStore
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from persona_api.approvals.store import ApprovalStore, remember_asked_in
from persona_api.db.models import personas as personas_t
from persona_api.services.delivery_router import HOME_CHANNEL
from persona_api.services.origination import OriginationRecorder
from persona_api.services.origination_delivery import (
    APPROVING_CHANNELS,
    build_origination_router,
    takes_approvals,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from persona.approvals import ActionProposal
    from persona.delivery import DeliveryResult
    from persona.schedules import Schedule
    from persona.stores.backend import Backend
    from persona.tasks import Task
    from sqlalchemy import Connection, Engine

    from persona_api.approvals.cadence import MessagePriority
    from persona_api.approvals.failure import FailureAccount
    from persona_api.config import APIConfig, Edition
    from persona_api.schedules.store import ScheduleStore
    from persona_api.services.origination_delivery import ChannelDeliverers
    from persona_api.services.web_deliverer import LiveSessionRegistry
    from persona_api.tasks.store import TaskStore

__all__ = [
    "OriginatorApprovalNotifier",
    "OriginatorFailureNotifier",
    "OriginatorUpdateSender",
    "ScheduleCreatorAdapter",
    "TaskCreatorAdapter",
    "approvals_page_url",
    "make_persona_tag_resolver",
    "reads_like_question",
    "render_approval_message",
    "render_failure_account",
    "render_which_one",
    "resolve_persona_tag",
]

_logger = get_logger("api.origination_adapters")


async def _originate_on_conversation(
    *,
    engine: Engine,
    episodic: EpisodicStore,
    edition: Edition,
    persona: PersonaIdentityTag,
    owner_id: str,
    content: str,
    conversation_id: str,
    now: datetime,
    sessions: LiveSessionRegistry | None = None,
    channels: ChannelDeliverers | None = None,
    on_saved: Callable[[Connection, str, str], None] | None = None,
) -> DeliveryResult:
    """Originate one persona message on ``conversation_id`` via the real C0 composition.

    The shared plumbing behind the A4 failure account + digest update: an :class:`Originator`
    over the RLS-scoped :class:`OriginationRecorder` (durable conversation + episodic write) and
    the router from :func:`~persona_api.services.origination_delivery.build_origination_router`,
    which picks the one channel the reader is actually on and records the routing decision.

    ``sessions`` is the live-session registry the ``WebAppDeliverer`` consults (Spec A11): with
    the real channel-backed registry an OPEN tab receives the message live (``message.delivered``);
    ``None`` keeps the pre-A11 persist-only behaviour (saved, not pushed). The recorder
    persists the message BEFORE ``deliver`` runs, so the live event is always emitted AFTER the
    durable commit (the client's refetch finds the row, the A11 post-commit rule).

    ``channels`` carries the connector channels the composition root bound. ``None`` is web only,
    which is the pre-R9-120 behaviour and stays the behaviour of any root that binds nothing.

    ``on_saved`` writes in the message's own transaction (see :class:`OriginationRecorder`).
    """
    recorder = OriginationRecorder(
        rls_engine=engine, episodic_store=episodic, edition=edition, on_saved=on_saved
    )
    router = build_origination_router(rls_engine=engine, sessions=sessions, channels=channels)
    originator = Originator(recorder=recorder, deliverer=router)
    return await originator.originate(
        persona=persona,
        owner_user_id=owner_id,
        content=content,
        created_at=now,
        conversation_id=conversation_id or None,
    )


def resolve_persona_tag(engine: Engine, persona_id: str) -> PersonaIdentityTag | None:
    """Build a :class:`PersonaIdentityTag` from the persona row (RLS-scoped read).

    The name-tag the user sees on an originated update/failure. ``None`` when the persona row is
    absent (a deleted persona → nothing to voice). Mirrors the C0 within-runtime tag lookup.
    """
    with engine.begin() as conn:
        row = (
            conn.execute(
                select(personas_t.c.yaml, personas_t.c.avatar_url).where(
                    personas_t.c.id == persona_id
                )
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    name = persona_id
    try:
        raw = _yaml.safe_load(row["yaml"]) or {}
        identity = raw.get("identity") or {}
        name = identity.get("name") or persona_id
    except Exception:  # noqa: BLE001 — a malformed YAML must not break origination
        name = persona_id
    return PersonaIdentityTag(
        persona_id=persona_id, display_name=name, visual_ref=row["avatar_url"]
    )


def make_persona_tag_resolver(
    engine: Engine,
) -> Callable[[str], PersonaIdentityTag | None]:
    """A persona-id → tag resolver closed over ``engine`` (for the steering-service DI)."""
    return lambda persona_id: resolve_persona_tag(engine, persona_id)


class TaskCreatorAdapter:
    """Back the service's ``TaskCreator`` Protocol with the owner-scoped ``TaskStore``."""

    def __init__(self, tasks: TaskStore) -> None:
        self._tasks = tasks

    def get_optional(self, owner_id: str, task_id: str) -> Task | None:
        """The task, or ``None`` on a miss (the idempotency probe; RLS-scoped)."""
        try:
            return self._tasks.get(owner_id, task_id)
        except TaskNotFoundError:
            return None

    def create_if_absent(self, task: Task) -> None:
        """Persist ``task``; swallow a unique-violation so a racing replay is a no-op."""
        try:
            self._tasks.create(task)
        except IntegrityError:
            _logger.info(
                "task create raced to a duplicate; idempotent no-op task_id={tid}", tid=task.id
            )


class ScheduleCreatorAdapter:
    """Back the service's ``ScheduleCreator`` Protocol with the owner-scoped ``ScheduleStore``."""

    def __init__(self, schedules: ScheduleStore) -> None:
        self._schedules = schedules

    def create_if_absent(self, schedule: Schedule, *, now: datetime) -> None:
        """Persist ``schedule``; swallow a unique-violation (idempotent under replay)."""
        try:
            self._schedules.create(schedule, now=now)
        except IntegrityError:
            _logger.info(
                "schedule create raced to a duplicate; idempotent no-op schedule_id={sid}",
                sid=schedule.id,
            )

    def delete(self, owner_id: str, schedule_id: str) -> None:
        """Remove a schedule (the compensating action); a missing one is already gone."""
        with contextlib.suppress(ScheduleNotFoundError):
            self._schedules.delete(owner_id, schedule_id)


def _as_sentence(text: str) -> str:
    """Capitalise a fragment that is about to start a sentence, leaving the words alone."""
    stripped = text.strip()
    if not stripped:
        return stripped
    return stripped[0].upper() + stripped[1:]


def _as_choice(options: Sequence[str]) -> str:
    """Join the options the way a person would say them: "a", "a or b", "a, b, or c"."""
    if len(options) == 1:
        return options[0]
    if len(options) == 2:  # noqa: PLR2004 - "a or b" is not a magic number, it is English
        return f"{options[0]} or {options[1]}"
    return f"{', '.join(options[:-1])}, or {options[-1]}"


def render_failure_account(account: FailureAccount) -> str:
    """Render a :class:`FailureAccount` as a persona-voiced line: cause, then a way out.

    R9-120 made this product copy rather than status output. Since a persona can now
    speak first on a connector, this is the text that arrives unprompted in someone's
    chat app, sometimes as the first thing that persona has ever said on its own. It used
    to read ``"<headline> <cause>. You can: a; b."``, which ran a lower-case fragment on
    after a full stop and offered its options as a semicolon-separated list. The content
    is unchanged and deliberately so: the real cause goes in verbatim (never a disguised
    success) and every option survives (never a dead end).
    """
    cause = _as_sentence(account.cause)
    return f"{account.headline} {cause}. You can {_as_choice(account.options)}."


class OriginatorFailureNotifier:
    """Deliver an A4 :class:`FailureAccount` as an originated C0 message (durable + best-effort).

    Mirrors the C0 composition (:class:`Originator` over :class:`OriginationRecorder` +
    :class:`DeliveryRouter`), so the failure account is **persisted** to the confirm turn's
    conversation (the un-suppressible floor) and delivered inline if a session happens to be open.
    Owner-scoped by the recorder's ownership guard + RLS.
    """

    def __init__(
        self,
        *,
        rls_engine: Engine,
        memory_backend: Backend,
        edition: Edition,
        audit_root: Path,
        audit_logger: AuditLogger | None = None,
        sessions: LiveSessionRegistry | None = None,
        channels: ChannelDeliverers | None = None,
    ) -> None:
        self._engine = rls_engine
        self._edition = edition
        self._sessions = sessions
        self._channels = channels
        # R5-D-2: backend-selected audit when supplied (worker parity);
        # audit_root stays the byte-unchanged JSONL fallback.
        self._episodic = EpisodicStore(
            backend=memory_backend, audit_logger=audit_logger or JSONLAuditLogger(audit_root)
        )

    async def notify(
        self,
        account: FailureAccount,
        *,
        persona: PersonaIdentityTag,
        owner_id: str,
        conversation_id: str,
    ) -> None:
        """Originate the failure account on ``conversation_id`` (persisted; owner-scoped)."""
        await _originate_on_conversation(
            engine=self._engine,
            episodic=self._episodic,
            edition=self._edition,
            persona=persona,
            owner_id=owner_id,
            content=render_failure_account(account),
            conversation_id=conversation_id,
            now=datetime.now(UTC),
            sessions=self._sessions,
            channels=self._channels,
        )


#: How each question of the approval loop begins. ``reads_like_question`` looks at this alone, so
#: what follows (how to answer) can be reworded while a question is open.
_APPROVAL_QUESTIONS = {
    "ask": "I'd like to {do}",
    "reconfirm": "I've updated it. I'd now {do}",
    "clarify": "Just to be sure: should I {do}",
    "remind": "Still holding on this one: I'd like to {do}",
}

#: Once the chat has moved on, a yes there is about something else: this is the place that stays.
_ELSEWHERE = "You can also answer on the Approvals page."

#: Where only the page approves (``APPROVING_CHANNELS``).
_NOT_HERE = "I can't take a yes or no here"


def approvals_page_url(config: APIConfig) -> str:
    """The address of the Approvals page, or "" where the web address is not configured."""
    web = config.mcp_oauth_redirect_base_url.strip().rstrip("/")
    return f"{web}/activity/approvals" if web else ""


#: Between the link and the question where only the page approves.
_THEN = "\n\n"


def _to_the_page(approvals_url: str) -> str:
    """How a message begins where no yes is taken. SMS cuts long messages at the end, so the link
    stands first, with words after it that keep the dots of the cut off the link."""
    page = f"Approvals page: {approvals_url}" if approvals_url else "Approvals page"
    return f"Please answer on the {page} ({_NOT_HERE}){_THEN}"


def _in_brief(what_to_do: str) -> str:
    """Short enough that an SMS holds the link and the question. The page has the whole text."""
    return textwrap.shorten(what_to_do, width=160, placeholder="...")


def _what_to_do(proposal: ActionProposal) -> str:
    """The action as the end of a sentence that starts with "I'd like to"."""
    d = proposal.description
    return (d[0].lower() + d[1:]) if d else f"run {proposal.tool_name}"


def reads_like_question(text: str, proposal: ActionProposal) -> bool:
    """Whether ``text`` could be this proposal's question, in any of the ways it is asked.

    A reason to ask again, never to act: another proposal's question can begin with the same
    words. Which one was asked is told by the message id (``ApprovalStore.asked_by``).
    """
    do = _what_to_do(proposal)
    head, _, rest = text.partition(_THEN)
    if head.endswith(f"({_NOT_HERE})"):
        text, do = rest, _in_brief(do)
    return text.startswith(tuple(q.format(do=do) for q in _APPROVAL_QUESTIONS.values()))


def render_which_one(
    waiting: Sequence[tuple[ActionProposal, str]],
    *,
    page_only: bool = False,
    approvals_url: str = "",
) -> str:
    """What the persona says to a yes or no that it does not act on, naming all that wait for one.

    Each proposal comes with the name of the persona that asked, or "" when that is this one.
    """

    def do(proposal: ActionProposal) -> str:
        what = _what_to_do(proposal)
        return _in_brief(what) if page_only else what

    todo = "; ".join(
        do(proposal) + (f" ({name} asked)" if name else "") for proposal, name in waiting
    )
    waits = f"This is waiting for a yes or no: {todo}."
    if page_only:
        return f"{_to_the_page(approvals_url)}I haven't done anything yet. {waits}"
    return (
        "I can't tell what your answer is about, so I haven't done anything yet. "
        f"{waits} Please answer on the Approvals page."
    )


def render_approval_message(
    kind: str,
    proposal: ActionProposal,
    *,
    page_only: bool = False,
    approvals_url: str = "",
    paused: bool = False,
) -> str:
    """Render an approval-loop C0 line deterministically (no model) from the proposal (A6 T-seam).

    ``kind`` ∈ {ask, reconfirm, clarify, remind, expired}. Honest + glanceable: it names what the
    persona wants to do (``proposal.description``, verbatim) — never a paraphrase of the action.

    R9-120 made these product copy. A persona can now ask permission in someone's chat app,
    unprompted, so each line has to carry three things on its own: what the persona wants,
    how to answer it, and a way forward. Two changes earned their place. Every line now says
    how to reply in words a person would actually type, because "Reply to approve, deny, or
    tell me what to change" is interface language arriving in a conversation. And ``expired``
    stopped being a dead end: it reported the closed door and offered nothing, which is the
    one shape the failure-account rule already forbids everywhere else.

    ``page_only`` is for a channel where no yes is taken (``APPROVING_CHANNELS``): there the message
    sends the person to the Approvals page.

    ``paused`` (R9-423): the task was paused when its request expired. "Ask me again" is no
    way forward then, so the line says where the task can be started again.
    """
    do = _what_to_do(proposal)
    if kind == "expired":
        return (
            f"The request to {do} expired, so I didn't do it, and the task is paused. "
            "You can start it again on the task page."
            if paused
            else f"The request to {do} expired, so I didn't do it. Ask me again whenever you like."
        )
    how_to_answer = {
        "ask": f". Yes to go ahead, no to skip it, or tell me what to change. {_ELSEWHERE}",
        "reconfirm": f". Yes to go ahead, or no to leave it. {_ELSEWHERE}",
        "clarify": f"? Yes or no is enough. {_ELSEWHERE}",
        "remind": f". Yes or no whenever you can. {_ELSEWHERE}",
    }
    kind = kind if kind in how_to_answer else "ask"
    if page_only:
        end = "?" if kind == "clarify" else "."
        question = _APPROVAL_QUESTIONS[kind].format(do=_in_brief(do))
        return f"{_to_the_page(approvals_url)}{question}{end}"
    return _APPROVAL_QUESTIONS[kind].format(do=do) + how_to_answer[kind]


class OriginatorApprovalNotifier:
    """The C0 plug for the A3 approval loop (Spec A6, T-seam) — persona-voiced ask/reconfirm/
    clarify/remind/expired on the task's conversation, via the real :class:`Originator`.

    Satisfies the resolver's ``ApprovalNotifier`` Protocol (each method takes only the proposal),
    so it resolves the persona tag (from ``proposal.persona_id``) and the conversation (where it
    was asked before, else the task's) itself, and remembers where it asked (R9-406).
    Deterministic render (no model), the same honest-template approach as
    :class:`OriginatorFailureNotifier`. A deleted persona
    (no tag) is a graceful no-op (nothing to voice); a task with no conversation starts a fresh one
    (the :class:`Originator` handles ``conversation_id=None``).
    """

    def __init__(
        self,
        *,
        rls_engine: Engine,
        episodic: EpisodicStore,
        edition: Edition,
        tasks: TaskStore,
        channels: ChannelDeliverers | None = None,
        approvals_url: str = "",
    ) -> None:
        self._engine = rls_engine
        self._episodic = episodic
        self._edition = edition
        self._tasks = tasks
        self._channels = channels
        self._approvals_url = approvals_url

    async def ask(self, proposal: ActionProposal) -> None:
        await self._post("ask", proposal)

    async def reconfirm(self, proposal: ActionProposal) -> None:
        await self._post("reconfirm", proposal)

    async def clarify(self, proposal: ActionProposal) -> None:
        await self._post("clarify", proposal)

    async def remind(self, proposal: ActionProposal) -> None:
        await self._post("remind", proposal)

    async def expired(self, proposal: ActionProposal) -> None:
        await self._post("expired", proposal)

    async def _post(self, kind: str, proposal: ActionProposal) -> None:
        tag = resolve_persona_tag(self._engine, proposal.persona_id)
        if tag is None:  # deleted persona → nothing to voice
            _logger.info("approval notify skipped (no persona tag)", persona_id=proposal.persona_id)
            return
        approvals = ApprovalStore(self._engine)
        conversation_id = approvals.asked_in(proposal.owner_id, proposal.proposal_id)
        paused = False
        with contextlib.suppress(TaskNotFoundError):
            task = self._tasks.get(proposal.owner_id, proposal.task_id)
            conversation_id, paused = conversation_id or task.conversation_id, task.paused
        page_only = conversation_id is not None and not takes_approvals(
            self._engine, proposal.owner_id, conversation_id
        )
        question_id = ""

        def _remember(conn: Connection, conversation_id: str, message_id: str) -> None:
            nonlocal question_id
            remember_asked_in(proposal, conn, conversation_id, message_id)
            question_id = message_id

        sent = await _originate_on_conversation(
            engine=self._engine,
            episodic=self._episodic,
            edition=self._edition,
            persona=tag,
            owner_id=proposal.owner_id,
            content=render_approval_message(
                kind,
                proposal,
                page_only=page_only,
                approvals_url=self._approvals_url,
                paused=paused,
            ),
            conversation_id=conversation_id or "",
            now=datetime.now(UTC),
            channels=self._channels,
            on_saved=_remember,
        )
        # Only a chat app that has taken the message. The web tells by itself what it shows.
        if sent.outcome is DeliveryOutcome.DELIVERED and sent.channel in APPROVING_CHANNELS - {
            HOME_CHANNEL
        }:
            approvals.mark_delivered(proposal.owner_id, question_id, now=datetime.now(UTC))


class OriginatorUpdateSender:
    """Deliver an A4 digest update as an originated C0 message (the ``UpdateSender`` plug).

    The production plug for :class:`~persona_api.tasks.updates.TaskUpdatePublisher`: a task's
    milestone progress reaches the user as a persona-voiced, name-tagged message on the channel
    that task's conversation actually lives on, persisted to the task's conversation. Granularity
    gating already happened in the publisher — this only delivers.
    """

    def __init__(
        self,
        *,
        rls_engine: Engine,
        memory_backend: Backend,
        edition: Edition,
        audit_root: Path,
        audit_logger: AuditLogger | None = None,
        sessions: LiveSessionRegistry | None = None,
        channels: ChannelDeliverers | None = None,
    ) -> None:
        self._engine = rls_engine
        self._edition = edition
        self._sessions = sessions
        self._channels = channels
        # R5-D-2: backend-selected audit when supplied (worker parity);
        # audit_root stays the byte-unchanged JSONL fallback.
        self._episodic = EpisodicStore(
            backend=memory_backend, audit_logger=audit_logger or JSONLAuditLogger(audit_root)
        )

    async def send(
        self,
        *,
        persona: PersonaIdentityTag,
        owner_id: str,
        content: str,
        # R9-120: the contract's STATED channel preference is not a routing key, and that is
        # a decision rather than an oversight. Every connector's ``deliver`` resolves strictly
        # by ``conversation_id``, so a preference naming a channel this conversation is not
        # bound to would select a deliverer that can only answer ``pending`` -- it would turn
        # a live web delivery into a silent durable write. It was already inert (with only
        # ``web`` registered every other value fell back to home); this keeps it inert on
        # purpose rather than by accident. A real cross-channel preference needs an
        # owner-level channel lookup that does not exist yet.
        channel: str | None,  # noqa: ARG002 - see above; kept for the UpdateSender Protocol
        conversation_id: str | None,
        priority: MessagePriority,  # noqa: ARG002 — gating happened upstream; kept for the Protocol
        now: datetime,
    ) -> None:
        """Deliver the update on the conversation's own channel, persisted to it."""
        await _originate_on_conversation(
            engine=self._engine,
            episodic=self._episodic,
            edition=self._edition,
            persona=persona,
            owner_id=owner_id,
            content=content,
            conversation_id=conversation_id or "",
            now=now,
            sessions=self._sessions,
            channels=self._channels,
        )
