"""A delegated voice turn is charged the way the chat turn it is would be (R9-315).

A confirmed spoken ask runs as a ``delegated_turn`` job: a full chat loop on the
frontier (or, for a standing ask, a turn that ends at the recognizer's echo). The loop
priced every such turn and nothing charged it. The handler now charges through the
chat worker's own charge (:class:`~persona_api.services.turn_charge.TurnCharger`),
keyed on the durable job's id so the job's retries charge once and a later job for
the same ask is a new charge. It is charged only when its outcome is not a failure, has
no per-turn minimum (D-ORCH-12-08-a), and a charge crossing the low-balance line enqueues
the auto-top-up job. A free-plan owner is never refused nor charged: the owner approved
the charge on the basis that free plans are unaffected.

Each case drives the REAL handler with a scripted loop and a ledger double that keeps
the ledger's one-row-per-key rule. Where a rule is "as chat does", the same loop is
also put through the chat worker and the two amounts are compared, so the test pins
parity rather than a hand-computed number.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.errors import CreditsExhaustedError, DailySpendCapExceededError
from persona.jobs import AUTO_TOPUP_JOB_TYPE, DELEGATED_TURN_JOB_TYPE, JobRegistry
from persona.jobs.delegation import DelegatedTurnPayload
from persona.schema.conversation import Conversation
from persona_api.background.chat_turn_worker import ChatTurnHandle, ChatTurnRegistry
from persona_api.billing.messages import CREDITS_EXHAUSTED_DETAIL
from persona_api.billing.topup_trigger import queue_topup_trigger
from persona_api.config import APIConfig, Edition
from persona_api.editions.credits_policy import MeteredCreditsPolicy
from persona_api.jobs.handlers import delegated_turn as delegated_turn_module
from persona_api.jobs.handlers.delegated_turn import (
    DelegatedTurnHandler,
    DelegatedTurnOutcome,
)
from persona_api.services.origination_service import OriginationStatus
from persona_api.services.turn_charge import (
    CHAT_TURN_REASON,
    DELEGATED_TURN_REASON,
    TurnCharger,
    build_turn_charger,
    delegated_turn_billing_key,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_OWNER = "user-deleg"
_CONV = "conv-call"
_PERSONA = "astrid"
_ENGINE = object()
_JOB = "job_1"

#: The ``subscription`` row each owner reads as, by owner id (absent ⇒ no row ⇒ free).
_PLANS: dict[str, dict[str, str] | Exception] = {}
_PAID = {"plan_code": "plus", "status": "active"}


@pytest.fixture(autouse=True)
def _subscriptions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every owner is on a paid plan unless a test says otherwise (the plan gate's read)."""
    from persona_api.services import subscription_service

    _PLANS.clear()
    _PLANS[_OWNER] = _PAID

    def get_subscription(_engine: object, *, user_id: str) -> dict[str, str] | None:
        row = _PLANS.get(user_id)
        if isinstance(row, Exception):
            raise row
        return row

    monkeypatch.setattr(subscription_service, "get_subscription", get_subscription)


# --------------------------------------------------------------------------- doubles


class _Ledger:
    """A credits-policy double with the ledger's rules that matter here.

    One row per ``billing_key`` (a re-delivery charges nothing), an all-or-nothing
    deduct that refuses an unaffordable amount, and a floored capture.
    """

    def __init__(self, balance: int = 1_000, *, day_cap_hit: bool = False) -> None:
        self.balance = balance
        self.day_cap_hit = day_cap_hit
        self.broken = False
        self.rows: list[dict[str, Any]] = []
        self.prechecks: list[str] = []
        self.calls: list[str] = []

    def _keyed(self, key: str | None) -> bool:
        return key is not None and any(r["billing_key"] == key for r in self.rows)

    def _gate(self) -> None:
        if self.broken:
            raise RuntimeError("the ledger is down")
        if self.day_cap_hit:
            raise DailySpendCapExceededError("cap", context={"cap": "1"})

    def require_credits(self, *, rls_engine: object, user_id: str) -> int:  # noqa: ARG002
        self.prechecks.append(user_id)
        if self.balance <= 0:
            raise CreditsExhaustedError("out of credits")
        return self.balance

    def _take(self, *, amount: int, key: str | None, **row: object) -> int:
        self._gate()
        if amount > self.balance:
            raise CreditsExhaustedError("cannot afford")
        self.balance -= amount
        self.rows.append({"delta": -amount, "billing_key": key, **row})
        return self.balance

    def _capture(self, *, amount: int, key: str | None, **row: object) -> tuple[int, int]:
        self._gate()
        captured = min(amount, self.balance)
        self.balance -= captured
        self.rows.append({"delta": -captured, "billing_key": key, **row})
        return captured, self.balance

    def deduct(
        self,
        *,
        rls_engine: object,  # noqa: ARG002
        user_id: str,
        amount: int,
        reason: str,
        **kw: object,
    ) -> int:
        self.calls.append("deduct")
        return self._take(amount=amount, key=None, reason=reason, user_id=user_id, **kw)

    def deduct_idempotent(
        self,
        *,
        rls_engine: object,  # noqa: ARG002
        user_id: str,
        amount: int,
        reason: str,
        billing_key: str,
        **kw: object,
    ) -> int:
        self.calls.append("deduct_idempotent")
        if self._keyed(billing_key):
            return self.balance
        return self._take(amount=amount, key=billing_key, reason=reason, user_id=user_id, **kw)

    def capture_up_to(
        self,
        *,
        rls_engine: object,  # noqa: ARG002
        user_id: str,
        amount: int,
        reason: str,
        **kw: object,
    ) -> tuple[int, int]:
        self.calls.append("capture_up_to")
        return self._capture(amount=amount, key=None, reason=reason, user_id=user_id, **kw)

    def capture_up_to_idempotent(
        self,
        *,
        rls_engine: object,  # noqa: ARG002
        user_id: str,
        amount: int,
        reason: str,
        billing_key: str,
        **kw: object,
    ) -> tuple[int, int]:
        self.calls.append("capture_up_to_idempotent")
        if self._keyed(billing_key):
            return 0, self.balance
        return self._capture(amount=amount, key=billing_key, reason=reason, user_id=user_id, **kw)

    @property
    def charged(self) -> int:
        return -sum(int(r["delta"]) for r in self.rows)


class _Loop:
    """A scripted ``ConversationLoop`` with the real loop's priced-turn surface.

    Like the real loop it clears ``last_turn_cost_*`` / ``last_turn_served`` at the
    start of every turn and sets them once the answer is served and priced.
    """

    def __init__(
        self,
        *,
        cost: float | None,
        basis: str | None,
        reply: str = "Done. I booked the table for seven.",
        raise_at: str | None = None,
        exc: BaseException | None = None,
        events: tuple[dict[str, object], ...] = (),
        served: object = None,
    ) -> None:
        self._served = served
        self._cost = cost
        self._basis = basis
        self._reply = reply
        self._raise_at = raise_at
        self._exc = exc or RuntimeError("the provider broke")
        self._events = events
        self.turns = 0
        self.last_turn_cost_cents: float | None = None
        self.last_turn_cost_basis: str | None = None
        self.last_turn_served = False

    async def turn(
        self,
        conversation: Conversation,  # noqa: ARG002
        user_message: str,  # noqa: ARG002
        on_event: Any = None,  # noqa: ANN401
        **_k: object,
    ) -> AsyncIterator[object]:
        self.turns += 1
        self.last_turn_cost_cents = None
        self.last_turn_cost_basis = None
        self.last_turn_served = False
        for event in self._events:
            await on_event(SimpleNamespace(model_dump=lambda mode, e=event: dict(e)))  # noqa: ARG005
        if self._raise_at == "before":
            raise self._exc
        if self._reply:
            yield SimpleNamespace(delta=self._reply, served=self._served)
        self.last_turn_cost_cents = self._cost
        self.last_turn_cost_basis = self._basis
        self.last_turn_served = True
        if self._raise_at == "after":
            raise self._exc
        yield SimpleNamespace(delta=None)


class _Factory:
    def __init__(self, loop: object, *, broken: bool = False) -> None:
        self._loop = loop
        self._broken = broken
        self.builds = 0

    async def build_conversation_loop(self, _persona_id: str, **_kwargs: object) -> object:
        self.builds += 1
        if self._broken:
            raise RuntimeError("no model configured")
        return self._loop


def _payload() -> DelegatedTurnPayload:
    return DelegatedTurnPayload(
        conversation_id=_CONV, verbatim_ask="book a table for seven", persona_id=_PERSONA
    )


def _key(job_id: str = _JOB) -> str:
    return delegated_turn_billing_key(job_id)


def _charger(ledger: _Ledger) -> TurnCharger:
    """The delegated charger as the worker builds it: no per-turn floor (D-ORCH-12-08-a)."""
    return TurnCharger(
        credits_policy=ledger,  # type: ignore[arg-type]
        rls_engine=_ENGINE,  # type: ignore[arg-type]
        reason=DELEGATED_TURN_REASON,
        floored=False,
    )


class _Run:
    """One delegated handler over the doubles, recording the outcome it writes."""

    def __init__(
        self,
        loop: object,
        ledger: _Ledger,
        *,
        factory: _Factory | None = None,
        job_id: str = _JOB,
        origination: object = None,
        real_resolve: bool = False,
    ) -> None:
        self.factory = factory or _Factory(loop)
        self.job_id = job_id
        self.outcomes: list[tuple[DelegatedTurnOutcome, str]] = []
        self.topups: list[dict[str, object]] = []
        self.fail_record_once = False

        def topup(**k: object) -> None:
            self.topups.append(dict(k))

        self.handler = DelegatedTurnHandler(
            runtime_factory=self.factory,  # type: ignore[arg-type]
            origination_service=origination,  # type: ignore[arg-type]
            steering_service=None,  # type: ignore[arg-type]
            rls_engine=_ENGINE,  # type: ignore[arg-type]
            turn_charger=_charger(ledger),
            topup_trigger=topup,
        )
        self.handler._persona_name = lambda _pid: "Astrid"  # type: ignore[method-assign]  # noqa: SLF001
        # The owner-scoped ledger read, answered by the double's own rows.
        self.handler._already_charged = ledger._keyed  # type: ignore[method-assign]  # noqa: SLF001
        self.handler._load_conversation = lambda cid, pid: Conversation(  # type: ignore[method-assign]  # noqa: SLF001
            conversation_id=cid, persona_id=pid, messages=[]
        )

        async def resolved(**k: Any) -> tuple[DelegatedTurnOutcome, str]:  # noqa: ANN401
            return DelegatedTurnOutcome.SUCCEEDED, str(k["reply_text"]) or "Done."

        if not real_resolve:
            self.handler._resolve_outcome = resolved  # type: ignore[method-assign]  # noqa: SLF001

        def record(**k: Any) -> None:  # noqa: ANN401
            if self.fail_record_once:
                self.fail_record_once = False
                raise RuntimeError("the outcome write failed")
            self.outcomes.append((k["outcome"], k["grounded"]))

        self.handler._record_outcome = record  # type: ignore[method-assign]  # noqa: SLF001

    async def go(self) -> None:
        context = SimpleNamespace(owner_id=_OWNER, job_id=self.job_id)
        await self.handler.handle(_payload(), context)  # type: ignore[arg-type]


def _chat_charge(loop: _Loop, *, balance: int = 1_000, served_failure: bool = False) -> int:
    """What the chat worker charges for this same (already run) loop."""

    class _Sink:
        def checkpoint(self, **_k: object) -> None: ...
        def finalize(self, **_k: object) -> None: ...

    ledger = _Ledger(balance)
    registry = ChatTurnRegistry(
        sink=_Sink(),
        rls_engine=_ENGINE,  # type: ignore[arg-type]
        credits_policy=ledger,  # type: ignore[arg-type]
        delivers_streamed_text_on_error=False,  # a delegated turn keeps no streamed text
    )
    handle = ChatTurnHandle(_CONV, _OWNER, "msg_parity")
    if served_failure:
        registry._bill_served_failure(handle, loop)  # type: ignore[arg-type]  # noqa: SLF001
    else:
        registry._deduct(handle, loop)  # type: ignore[arg-type]  # noqa: SLF001
    return ledger.charged


async def _drain(loop: _Loop) -> None:
    conversation = Conversation(conversation_id=_CONV, persona_id=_PERSONA, messages=[])
    async for _ in loop.turn(conversation, "x", None):
        pass


# --------------------------------------------------------------------------- the charge


@pytest.mark.asyncio
async def test_a_delegated_now_turn_charges_its_priced_cost_once() -> None:
    ledger = _Ledger()
    run = _Run(_Loop(cost=7.2, basis="actual_openrouter"), ledger)
    await run.go()

    assert ledger.rows == [
        {
            "delta": -8,
            "billing_key": _key(),
            "reason": f"{DELEGATED_TURN_REASON}:actual_openrouter",
            "user_id": _OWNER,
            "cost_cents": 7.2,
            "cost_basis": "actual_openrouter",
        }
    ]
    assert ledger.calls == ["deduct_idempotent"], "idempotent, never the plain deduct"
    assert run.outcomes == [(DelegatedTurnOutcome.SUCCEEDED, "Done. I booked the table for seven.")]


@pytest.mark.asyncio
async def test_a_retry_of_the_same_job_charges_once() -> None:
    """The first try's outcome write fails, so the queue retries the job: one charge."""
    ledger = _Ledger()
    loop = _Loop(cost=7.2, basis="actual_openrouter")
    run = _Run(loop, ledger)
    run.fail_record_once = True
    with pytest.raises(RuntimeError, match="outcome write failed"):
        await run.go()
    await run.go()
    await run.go()

    assert loop.turns == 3, "every try runs the loop again"
    assert ledger.charged == 8
    assert [r["billing_key"] for r in ledger.rows] == [_key()]


def test_the_billing_key_is_the_job_id_under_the_reason() -> None:
    assert delegated_turn_billing_key("job_42") == f"{DELEGATED_TURN_REASON}:job_42"


@pytest.mark.asyncio
async def test_the_same_ask_in_a_later_job_is_a_new_charge_and_is_refused_when_empty() -> None:
    """R9-315 review H1: the delegation key is the conversation plus a hash of the ask, and a
    voice conversation spans calls. A later job for the same ask must not ride the first
    job's charge: it is charged on its own key, and refused once the balance is empty."""
    ledger = _Ledger(8)
    loop = _Loop(cost=7.2, basis="actual_openrouter")
    await _Run(loop, ledger, job_id="job_call_1").go()
    assert ledger.balance == 0

    later = _Run(loop, ledger, job_id="job_call_2")
    await later.go()
    assert loop.turns == 1, "the later job never runs a model"
    assert [o for o, _ in later.outcomes] == [DelegatedTurnOutcome.FAILED]
    assert CREDITS_EXHAUSTED_DETAIL in later.outcomes[0][1]
    assert [r["billing_key"] for r in ledger.rows] == [_key("job_call_1")]


@pytest.mark.asyncio
async def test_the_same_ask_in_a_later_job_with_credit_is_charged_again() -> None:
    ledger = _Ledger()
    loop = _Loop(cost=7.2, basis="actual_openrouter")
    await _Run(loop, ledger, job_id="job_call_1").go()
    await _Run(loop, ledger, job_id="job_call_2").go()
    assert ledger.charged == 16
    assert [r["billing_key"] for r in ledger.rows] == [_key("job_call_1"), _key("job_call_2")]


@pytest.mark.parametrize(
    ("cost", "basis"),
    [
        (7.2, "actual_openrouter"),  # a do-it-now frontier turn
        (1.000001, "estimate_static"),  # a genuinely fractional cost rounds up
        (99_999.0, "estimate_static"),  # past the per-turn sanity ceiling
    ],
    ids=["frontier", "fractional", "clamped"],
)
@pytest.mark.asyncio
async def test_a_priced_turn_pays_what_chat_pays(cost: float, basis: str) -> None:
    """Above the floor the two agree: the same formula, markup, ceil and ceiling."""
    ledger = _Ledger(1_000_000)
    loop = _Loop(cost=cost, basis=basis)
    await _Run(loop, ledger).go()
    assert ledger.charged == _chat_charge(loop, balance=1_000_000)


@pytest.mark.parametrize(
    ("cost", "basis"),
    [
        (None, None),  # a standing ask that ended at the echo with no priced call
        (0.0, "actual_openrouter"),  # a paid owner whose turn a free model served
        (3.0, "unpriced"),  # a turn the loop could not price
    ],
    ids=["echo-no-cost", "zero-cost", "unpriced"],
)
@pytest.mark.asyncio
async def test_a_turn_with_no_priced_cost_pays_nothing(
    cost: float | None, basis: str | None
) -> None:
    """D-ORCH-12-08-a: no new minimum charge. Chat would charge its 1-credit floor here."""
    ledger = _Ledger()
    loop = _Loop(cost=cost, basis=basis)
    run = _Run(loop, ledger)
    await run.go()
    assert ledger.rows == []
    assert ledger.calls == [], "no zero-credit row is written"
    assert _chat_charge(loop) == 1
    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.SUCCEEDED]


@pytest.mark.asyncio
async def test_an_echo_only_standing_ask_with_a_small_cost_pays_one_credit() -> None:
    """A nonzero cost still rounds up to a whole credit (here the echo turn's compaction)."""
    ledger = _Ledger()
    await _Run(
        _Loop(
            cost=0.04,
            basis="actual_openrouter",
            reply="Every Monday at nine: a summary. Right?",
        ),
        ledger,
    ).go()
    assert [(r["delta"], r["reason"]) for r in ledger.rows] == [
        (-1, f"{DELEGATED_TURN_REASON}:actual_openrouter")
    ]


@pytest.mark.parametrize(
    "row",
    [
        None,  # no subscription row: the free plan (D-M4-9)
        {"plan_code": "free", "status": "active"},
        {"plan_code": "plus", "status": "past_due"},  # not paid for: runs the free models
    ],
    ids=["no-row", "free", "past-due-plus"],
)
@pytest.mark.parametrize(
    ("cost", "basis"),
    [(0.0, "actual_openrouter"), (None, None), (7.2, "actual_openrouter")],
    ids=["free-model", "echo-only", "priced"],
)
@pytest.mark.asyncio
async def test_a_free_plan_owner_is_never_charged(
    row: dict[str, str] | None, cost: float | None, basis: str | None
) -> None:
    """The owner's condition: free plans are unaffected (chat would charge the floor)."""
    if row is None:
        del _PLANS[_OWNER]
    else:
        _PLANS[_OWNER] = row
    ledger = _Ledger()
    loop = _Loop(cost=cost, basis=basis)
    run = _Run(loop, ledger)
    await run.go()
    assert ledger.rows == []
    assert ledger.calls == []
    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.SUCCEEDED]


@pytest.mark.asyncio
async def test_a_free_plan_owner_with_an_empty_allowance_is_not_refused() -> None:
    """Free plans are unaffected, so no credit check either: the turn runs as before."""
    del _PLANS[_OWNER]
    ledger = _Ledger(0)
    loop = _Loop(cost=0.0, basis="actual_openrouter")
    run = _Run(loop, ledger)
    await run.go()
    assert loop.turns == 1
    assert ledger.prechecks == []
    assert ledger.rows == []
    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.SUCCEEDED]


@pytest.mark.asyncio
async def test_a_paid_owner_is_checked_for_credits_first() -> None:
    ledger = _Ledger(300)
    await _Run(_Loop(cost=7.2, basis="actual_openrouter"), ledger).go()
    assert ledger.prechecks == [_OWNER]


@pytest.mark.asyncio
async def test_a_plan_that_cannot_be_read_is_not_charged() -> None:
    """The fail-safe leans toward the user: a free owner must never be charged."""
    _PLANS[_OWNER] = RuntimeError("the database blinked")
    ledger = _Ledger()
    run = _Run(_Loop(cost=7.2, basis="actual_openrouter"), ledger)
    await run.go()
    assert ledger.rows == []
    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.SUCCEEDED]


# --------------------------------------------------------------------------- failures


@pytest.mark.asyncio
async def test_a_turn_that_fails_before_any_served_call_is_not_charged() -> None:
    ledger = _Ledger()
    run = _Run(_Loop(cost=7.2, basis="actual_openrouter", raise_at="before"), ledger)
    await run.go()
    assert ledger.rows == []
    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.FAILED]


@pytest.mark.asyncio
async def test_a_turn_whose_loop_cannot_be_built_is_not_charged() -> None:
    ledger = _Ledger()
    loop = _Loop(cost=7.2, basis="actual_openrouter")
    run = _Run(loop, ledger, factory=_Factory(loop, broken=True))
    await run.go()
    assert ledger.rows == []
    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.FAILED]


@pytest.mark.asyncio
async def test_a_failure_after_served_tokens_follows_the_chat_rule() -> None:
    """Served, then the write-back failed: the outcome is the failure line, not the answer.

    Chat charges that turn only on a surface that keeps the streamed text (R9-316); a
    surface that sends only the failure line delivered nothing and charges nothing
    (D-ORCH-11-18-y). A delegated turn is the second kind.
    """
    ledger = _Ledger()
    loop = _Loop(cost=7.2, basis="actual_openrouter", raise_at="after")
    run = _Run(loop, ledger)
    await run.go()
    assert loop.last_turn_served is True
    assert ledger.rows == []
    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.FAILED]
    assert _chat_charge(loop, served_failure=True) == 0


@pytest.mark.asyncio
async def test_a_cancelled_turn_is_not_charged() -> None:
    ledger = _Ledger()
    loop = _Loop(
        cost=7.2, basis="actual_openrouter", raise_at="after", exc=asyncio.CancelledError()
    )
    with pytest.raises(asyncio.CancelledError):
        await _Run(loop, ledger).go()
    assert ledger.rows == []


class _Origination:
    """The A4 create door, answering with a fixed status (or raising)."""

    def __init__(self, status: OriginationStatus | None) -> None:
        self._status = status
        self.calls = 0

    async def originate(self, _data: dict[str, object]) -> SimpleNamespace:
        self.calls += 1
        if self._status is None:
            raise RuntimeError("the task store is down")
        return SimpleNamespace(status=self._status, task=None)


@pytest.fixture
def _standing_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    """The frontier echoed a standing intent, so the REAL ``_resolve_outcome`` creates it."""
    monkeypatch.setattr(
        delegated_turn_module,
        "_pending_contract_proposal",
        lambda _conv: SimpleNamespace(goal="a weekly summary"),
    )
    monkeypatch.setattr(
        delegated_turn_module, "build_task_originated_event", lambda **_k: SimpleNamespace(data={})
    )


@pytest.mark.parametrize(
    ("status", "charged"),
    [
        (OriginationStatus.CREATED, 8),
        (OriginationStatus.FAILED, 0),  # the hand-back says nothing was scheduled
        (None, 0),  # resolving the outcome raised
    ],
    ids=["created", "create-failed", "resolve-raised"],
)
@pytest.mark.usefixtures("_standing_echo")
@pytest.mark.asyncio
async def test_only_an_outcome_that_is_not_a_failure_is_charged(
    status: OriginationStatus | None, charged: int
) -> None:
    """R9-315 review M1: the charge comes after the real ``_resolve_outcome``; a FAILED
    outcome (or a raise there) is spoken as a failure, so nothing was delivered."""
    ledger = _Ledger()
    origination = _Origination(status)
    run = _Run(
        _Loop(cost=7.2, basis="actual_openrouter", reply="Every Monday at nine. Right?"),
        ledger,
        origination=origination,
        real_resolve=True,
    )
    await run.go()
    assert origination.calls == 1
    assert ledger.charged == charged
    expected = DelegatedTurnOutcome.SUCCEEDED if charged else DelegatedTurnOutcome.FAILED
    assert [o for o, _ in run.outcomes] == [expected]


@pytest.mark.asyncio
async def test_a_turn_blocked_on_approval_is_charged_as_chat_charges_it() -> None:
    ledger = _Ledger()
    loop = _Loop(cost=7.2, basis="actual_openrouter", events=({"type": "asking_user"},))
    run = _Run(loop, ledger, real_resolve=True)
    await run.go()
    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.BLOCKED_ON_APPROVAL]
    assert ledger.charged == 8


@pytest.mark.asyncio
async def test_an_empty_reply_with_no_tool_work_is_not_charged() -> None:
    """Chat finalizes an empty, tool-less reply as an error and charges nothing (R9-033)."""
    ledger = _Ledger()
    await _Run(_Loop(cost=7.2, basis="actual_openrouter", reply=""), ledger).go()
    assert ledger.rows == []


@pytest.mark.asyncio
async def test_an_empty_reply_after_tool_work_is_charged() -> None:
    ledger = _Ledger()
    loop = _Loop(
        cost=7.2,
        basis="actual_openrouter",
        reply="",
        events=({"type": "tool_calling", "data": {"name": "calendar"}},),
    )
    run = _Run(loop, ledger)

    def _tool_turn(cid: str, pid: str) -> Conversation:
        from datetime import UTC, datetime

        from persona.schema.conversation import ConversationMessage

        return Conversation(
            conversation_id=cid,
            persona_id=pid,
            messages=[
                ConversationMessage(
                    role="assistant", content="(booked it)", created_at=datetime.now(UTC)
                )
            ],
        )

    run.handler._load_conversation = _tool_turn  # type: ignore[method-assign]  # noqa: SLF001
    await run.go()
    assert ledger.charged == 8


# --------------------------------------------------------------------------- the balance


@pytest.mark.asyncio
async def test_no_credits_refuses_the_turn_before_any_model_runs() -> None:
    """Chat answers 402 before the turn starts; the delegated turn does not run either."""
    ledger = _Ledger(0)
    loop = _Loop(cost=7.2, basis="actual_openrouter")
    run = _Run(loop, ledger)
    await run.go()

    assert run.factory.builds == 0
    assert loop.turns == 0
    assert ledger.rows == []
    assert len(run.outcomes) == 1
    outcome, grounded = run.outcomes[0]
    assert outcome is DelegatedTurnOutcome.FAILED
    assert CREDITS_EXHAUSTED_DETAIL in grounded


@pytest.mark.asyncio
async def test_a_retry_after_the_charge_emptied_the_balance_is_not_refused() -> None:
    """The first try did the work and its charge took the last credits; its outcome write
    failed, so the job retries. The retry must not record "nothing was changed"."""
    ledger = _Ledger(8)
    run = _Run(_Loop(cost=7.2, basis="actual_openrouter"), ledger)
    run.fail_record_once = True
    with pytest.raises(RuntimeError, match="outcome write failed"):
        await run.go()
    assert ledger.balance == 0
    await run.go()

    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.SUCCEEDED]
    assert ledger.charged == 8
    assert [r["billing_key"] for r in ledger.rows] == [_key()]


@pytest.mark.asyncio
async def test_a_balance_short_of_the_charge_captures_what_is_left_as_chat_does() -> None:
    ledger = _Ledger(3)
    await _Run(_Loop(cost=7.2, basis="actual_openrouter"), ledger).go()
    assert ledger.charged == 3
    assert ledger.calls == ["deduct_idempotent", "capture_up_to_idempotent"]
    assert ledger.rows[0]["billing_key"] == _key()


@pytest.mark.asyncio
async def test_the_daily_cap_leaves_the_outcome_alone() -> None:
    ledger = _Ledger(day_cap_hit=True)
    run = _Run(_Loop(cost=7.2, basis="actual_openrouter"), ledger)
    await run.go()
    assert ledger.rows == []
    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.SUCCEEDED]


@pytest.mark.asyncio
async def test_a_broken_ledger_never_turns_a_done_task_into_a_failure() -> None:
    ledger = _Ledger()
    ledger.broken = True
    run = _Run(_Loop(cost=7.2, basis="actual_openrouter"), ledger)
    await run.go()
    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.SUCCEEDED]


# --------------------------------------------------------------------------- auto top-up


@pytest.mark.asyncio
async def test_a_charge_that_crosses_the_low_balance_line_enqueues_the_auto_top_up() -> None:
    """R9-315 review M2: a later deduct never crosses again, so this one must enqueue."""
    ledger = _Ledger(250)
    run = _Run(_Loop(cost=59.5, basis="actual_openrouter"), ledger)
    await run.go()
    assert ledger.balance == 190
    assert run.topups == [
        {"owner_id": _OWNER, "job_id": _JOB, "old_balance": 250, "new_balance": 190}
    ]


@pytest.mark.parametrize(
    ("balance", "cost"),
    [(1_000, 7.2), (190, 7.2), (260, 59.5)],
    ids=["well-above", "already-below", "lands-on-the-line"],
)
@pytest.mark.asyncio
async def test_a_charge_that_does_not_cross_enqueues_nothing(balance: int, cost: float) -> None:
    ledger = _Ledger(balance)
    run = _Run(_Loop(cost=cost, basis="actual_openrouter"), ledger)
    await run.go()
    assert ledger.charged > 0
    assert run.topups == []


@pytest.mark.asyncio
async def test_a_retry_after_a_crossing_charge_enqueues_one_job() -> None:
    """A retry replays the same trigger (the ledger replay reports the same balances), and
    its key, ``autotopup:<job id>:0``, makes the second insert a no-op, as voice's is."""
    ledger = _Ledger(250)
    run = _Run(_Loop(cost=59.5, basis="actual_openrouter"), ledger)
    run.fail_record_once = True
    with pytest.raises(RuntimeError, match="outcome write failed"):
        await run.go()
    await run.go()
    assert ledger.charged == 60

    jobs: dict[str, dict[str, object]] = {}

    class _Queue:  # the jobs table's ON CONFLICT (owner_id, idempotency_key) DO NOTHING
        def enqueue(self, **k: object) -> None:
            jobs.setdefault(str(k["idempotency_key"]), k)

    trigger = queue_topup_trigger(_Queue())  # type: ignore[arg-type]
    for call in run.topups:
        trigger(**call)  # type: ignore[arg-type]
    assert list(jobs) == [f"autotopup:{_JOB}:0"]


def test_the_queue_trigger_writes_voices_auto_top_up_job() -> None:
    """The same canonical payload and key voice's writer uses; the job id stands in for
    voice's call id. No Stripe call: the api worker's tenant evaluates the job."""
    enqueued: list[dict[str, object]] = []

    class _Queue:
        def enqueue(self, **k: object) -> None:
            enqueued.append(k)

    queue_topup_trigger(_Queue())(  # type: ignore[arg-type]
        owner_id=_OWNER, job_id="job_9", old_balance=250, new_balance=190
    )
    assert enqueued == [
        {
            "type": AUTO_TOPUP_JOB_TYPE,
            "owner_id": _OWNER,
            "payload": {
                "old_balance": 250,
                "new_balance": 190,
                "source": "delegated_turn",
                "call_id": "job_9",
                "turn_seq": 0,
            },
            "idempotency_key": "autotopup:job_9:0",
        }
    ]


# --------------------------------------------------------------------------- logs


@pytest.fixture
def logged() -> Any:  # noqa: ANN401
    from loguru import logger

    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="INFO")
    yield lines
    logger.remove(sink)


@pytest.mark.parametrize(
    ("cost", "basis", "expected_basis"),
    [(None, None, "missing"), (3.0, "unpriced", "unpriced")],
    ids=["cost-missing", "unpriced"],
)
@pytest.mark.asyncio
async def test_a_paid_turn_priced_to_zero_for_want_of_a_price_is_logged(
    logged: list[str], cost: float | None, basis: str | None, expected_basis: str
) -> None:
    """R9-315 review L5: with no floor, a pricing gap would be silent; it is an INFO line
    naming the served provider and model, and no user text."""
    served = SimpleNamespace(provider="openrouter", model="vendor/new-model")
    loop = _Loop(cost=cost, basis=basis, served=served)
    await _Run(loop, _Ledger()).go()
    gaps = [m for m in logged if "for want of a price" in m]
    assert len(gaps) == 1
    assert f"basis={expected_basis}" in gaps[0]
    assert "provider=openrouter model=vendor/new-model" in gaps[0]
    assert "table for seven" not in gaps[0]
    assert "booked" not in gaps[0]


@pytest.mark.parametrize(
    ("cost", "basis"),
    [(0.0, "actual_openrouter"), (7.2, "actual_openrouter")],
    ids=["free-model", "priced"],
)
@pytest.mark.asyncio
async def test_a_real_zero_or_a_priced_turn_logs_no_pricing_gap(
    logged: list[str], cost: float, basis: str
) -> None:
    await _Run(_Loop(cost=cost, basis=basis), _Ledger()).go()
    assert not [m for m in logged if "for want of a price" in m]


@pytest.mark.asyncio
async def test_a_failed_top_up_enqueue_is_logged_as_such_not_as_a_failed_charge(
    logged: list[str],
) -> None:
    """R9-315 review L6: the charge already landed; only the enqueue failed."""
    ledger = _Ledger(250)
    run = _Run(_Loop(cost=59.5, basis="actual_openrouter"), ledger)

    def broken(**_k: object) -> None:
        raise RuntimeError("the jobs table is locked")

    run.handler._topup_trigger = broken  # noqa: SLF001
    await run.go()
    assert ledger.charged == 60
    assert [o for o, _ in run.outcomes] == [DelegatedTurnOutcome.SUCCEEDED]
    assert any("enqueueing the auto-top-up" in m for m in logged)
    assert not any("charging a delegated turn did not complete" in m for m in logged)


# --------------------------------------------------------------------------- wiring


def test_the_charger_reads_the_same_config_as_the_chat_worker() -> None:
    config = APIConfig(  # type: ignore[call-arg]
        database_url="postgresql+psycopg://x@localhost/x",
        edition=Edition.cloud,
        credits_per_turn=2,
        proportional_credits=True,
        max_turn_credits=40,
    )
    floored, unfloored = (
        build_turn_charger(
            config=config,
            credits_policy=MeteredCreditsPolicy(),
            rls_engine=_ENGINE,  # type: ignore[arg-type]
            reason=DELEGATED_TURN_REASON,
            floored=flag,
        )
        for flag in (True, False)
    )
    assert floored.price(_Loop(cost=None, basis=None)).amount == 2
    assert unfloored.price(_Loop(cost=None, basis=None)).amount == 0
    loop = _Loop(cost=99_999.0, basis="estimate_static")
    loop.last_turn_cost_cents, loop.last_turn_cost_basis = 99_999.0, "estimate_static"
    assert floored.price(loop).amount == unfloored.price(loop).amount == 40


@pytest.mark.parametrize("auto_topup_enabled", [True, False])
def test_the_worker_registers_the_delegated_turn_with_the_editions_billing(
    monkeypatch: pytest.MonkeyPatch, auto_topup_enabled: bool
) -> None:
    from persona_api.background import worker_root
    from persona_api.services import task_origination_composition

    monkeypatch.setattr(
        task_origination_composition,
        "compose_task_origination_services",
        lambda **_k: SimpleNamespace(origination=object(), steering=object()),
    )
    registry = JobRegistry()
    config = APIConfig(  # type: ignore[call-arg]
        database_url="postgresql+psycopg://x@localhost/x", edition=Edition.cloud
    )
    worker_root._register_delegated_turn_tenant(  # noqa: SLF001
        registry,
        rls_engine=_ENGINE,  # type: ignore[arg-type]
        runtime_factory=object(),  # type: ignore[arg-type]
        memory_backend=object(),  # type: ignore[arg-type]
        edition=Edition.cloud,
        audit_root=__import__("pathlib").Path("."),
        config=config,
        auto_topup_enabled=auto_topup_enabled,
    )
    handler = registry.get(DELEGATED_TURN_JOB_TYPE).handler
    charger = handler._charger  # noqa: SLF001
    assert isinstance(charger, TurnCharger)
    assert isinstance(charger.credits_policy, MeteredCreditsPolicy)
    assert charger.reason == DELEGATED_TURN_REASON
    assert charger.price(_Loop(cost=None, basis=None)).amount == 0, "no floor (D-ORCH-12-08-a)"
    assert (handler._topup_trigger is not None) is auto_topup_enabled  # noqa: SLF001
    assert DELEGATED_TURN_REASON.startswith(CHAT_TURN_REASON), "filed under chat on the usage page"
