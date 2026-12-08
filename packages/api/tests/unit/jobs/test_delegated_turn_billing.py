"""A delegated voice turn is charged the way the chat turn it is would be (R9-315).

A confirmed spoken ask runs as a ``delegated_turn`` job: a full chat loop on the
frontier (or, for a standing ask, a turn that ends at the recognizer's echo). The loop
priced every such turn and nothing charged it. The handler now charges through the
chat worker's own charge (:class:`~persona_api.services.turn_charge.TurnCharger`),
keyed on the job's ``delegation_key`` so the job's retries charge once. A free-plan
owner is the one exception: the owner approved the charge on the basis that free plans
are unaffected, so a free owner's delegated turn is neither refused nor charged.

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
from persona.jobs import DELEGATED_TURN_JOB_TYPE, JobRegistry
from persona.jobs.delegation import DelegatedTurnPayload, delegated_turn_idempotency_key
from persona.schema.conversation import Conversation
from persona_api.background.chat_turn_worker import ChatTurnHandle, ChatTurnRegistry
from persona_api.billing.messages import CREDITS_EXHAUSTED_DETAIL
from persona_api.config import APIConfig, Edition
from persona_api.editions.credits_policy import MeteredCreditsPolicy
from persona_api.jobs.handlers.delegated_turn import DelegatedTurnHandler, DelegatedTurnOutcome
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
    ) -> None:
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
            yield SimpleNamespace(delta=self._reply)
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

    async def build_conversation_loop(self, _persona_id: str) -> object:
        self.builds += 1
        if self._broken:
            raise RuntimeError("no model configured")
        return self._loop


def _payload() -> DelegatedTurnPayload:
    return DelegatedTurnPayload(
        conversation_id=_CONV, verbatim_ask="book a table for seven", persona_id=_PERSONA
    )


def _key() -> str:
    return delegated_turn_billing_key(delegated_turn_idempotency_key(_payload()))


def _charger(ledger: _Ledger, **kw: Any) -> TurnCharger:  # noqa: ANN401
    return TurnCharger(
        credits_policy=ledger,  # type: ignore[arg-type]
        rls_engine=_ENGINE,  # type: ignore[arg-type]
        reason=DELEGATED_TURN_REASON,
        **kw,
    )


class _Run:
    """One delegated handler over the doubles, recording the outcome it writes."""

    def __init__(self, loop: object, ledger: _Ledger, *, factory: _Factory | None = None) -> None:
        self.factory = factory or _Factory(loop)
        self.outcomes: list[tuple[DelegatedTurnOutcome, str]] = []
        self.fail_record_once = False
        self.handler = DelegatedTurnHandler(
            runtime_factory=self.factory,  # type: ignore[arg-type]
            origination_service=None,  # type: ignore[arg-type]
            steering_service=None,  # type: ignore[arg-type]
            rls_engine=_ENGINE,  # type: ignore[arg-type]
            turn_charger=_charger(ledger),
        )
        # The owner-scoped ledger read, answered by the double's own rows.
        self.handler._already_charged = ledger._keyed  # type: ignore[method-assign]  # noqa: SLF001
        self.handler._load_conversation = lambda cid, pid: Conversation(  # type: ignore[method-assign]  # noqa: SLF001
            conversation_id=cid, persona_id=pid, messages=[]
        )

        async def resolved(**k: Any) -> tuple[DelegatedTurnOutcome, str]:  # noqa: ANN401
            return DelegatedTurnOutcome.SUCCEEDED, str(k["reply_text"]) or "Done."

        self.handler._resolve_outcome = resolved  # type: ignore[method-assign]  # noqa: SLF001

        def record(**k: Any) -> None:  # noqa: ANN401
            if self.fail_record_once:
                self.fail_record_once = False
                raise RuntimeError("the outcome write failed")
            self.outcomes.append((k["outcome"], k["grounded"]))

        self.handler._record_outcome = record  # type: ignore[method-assign]  # noqa: SLF001

    async def go(self) -> None:
        await self.handler.handle(_payload(), SimpleNamespace(owner_id=_OWNER))  # type: ignore[arg-type]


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


def test_the_billing_key_is_the_delegation_key_under_the_reason() -> None:
    delegation_key = delegated_turn_idempotency_key(_payload())
    assert delegated_turn_billing_key(delegation_key) == f"{DELEGATED_TURN_REASON}:{delegation_key}"


@pytest.mark.parametrize(
    ("cost", "basis"),
    [
        (None, None),  # a standing ask that ended at the recognizer's echo (no TurnLog)
        (0.0, "actual_openrouter"),  # a paid owner whose turn a free model served
        (7.2, "actual_openrouter"),  # a do-it-now frontier turn
        (3.0, "unpriced"),  # a turn the loop could not price
        (99_999.0, "estimate_static"),  # past the per-turn sanity ceiling
    ],
    ids=["echo-only", "paid-owner-free-model", "frontier", "unpriced", "clamped"],
)
@pytest.mark.asyncio
async def test_the_delegated_charge_equals_the_chat_charge(
    cost: float | None, basis: str | None
) -> None:
    ledger = _Ledger(1_000_000)
    loop = _Loop(cost=cost, basis=basis)
    await _Run(loop, ledger).go()
    assert ledger.charged == _chat_charge(loop, balance=1_000_000)


@pytest.mark.asyncio
async def test_an_echo_only_standing_ask_pays_the_floor() -> None:
    """The turn ended at the echo (no answer round, no TurnLog): the flat floor, as chat."""
    ledger = _Ledger()
    await _Run(
        _Loop(cost=None, basis=None, reply="Every Monday at nine: a summary. Right?"), ledger
    ).go()
    assert [(r["delta"], r["reason"]) for r in ledger.rows] == [(-1, DELEGATED_TURN_REASON)]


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
async def test_a_paid_owner_on_a_free_model_pays_the_floor_as_in_chat() -> None:
    ledger = _Ledger(300)
    loop = _Loop(cost=0.0, basis="actual_openrouter")
    await _Run(loop, ledger).go()
    assert ledger.charged == 1 == _chat_charge(loop)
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


# --------------------------------------------------------------------------- wiring


def test_the_charger_reads_the_same_config_as_the_chat_worker() -> None:
    config = APIConfig(  # type: ignore[call-arg]
        database_url="postgresql+psycopg://x@localhost/x",
        edition=Edition.cloud,
        credits_per_turn=2,
        proportional_credits=True,
        max_turn_credits=40,
    )
    charger = build_turn_charger(
        config=config,
        credits_policy=MeteredCreditsPolicy(),
        rls_engine=_ENGINE,  # type: ignore[arg-type]
        reason=DELEGATED_TURN_REASON,
    )
    assert charger.price(_Loop(cost=None, basis=None)).amount == 2
    loop = _Loop(cost=99_999.0, basis="estimate_static")
    loop.last_turn_cost_cents, loop.last_turn_cost_basis = 99_999.0, "estimate_static"
    assert charger.price(loop).amount == 40


def test_the_worker_registers_the_delegated_turn_with_the_editions_billing(
    monkeypatch: pytest.MonkeyPatch,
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
    )
    charger = registry.get(DELEGATED_TURN_JOB_TYPE).handler._charger  # noqa: SLF001
    assert isinstance(charger, TurnCharger)
    assert isinstance(charger.credits_policy, MeteredCreditsPolicy)
    assert charger.reason == DELEGATED_TURN_REASON
    assert DELEGATED_TURN_REASON.startswith(CHAT_TURN_REASON), "filed under chat on the usage page"
