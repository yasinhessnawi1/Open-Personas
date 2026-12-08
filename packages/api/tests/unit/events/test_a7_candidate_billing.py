"""An event suggestion is charged like the initiative scan (R9-317 item 5).

Door (b) of A7 makes up to two mid-tier model calls per fire: the producer that scores
the event, and the grounding judge the A5 pipeline runs inside ``submit``. Both share the
metered initiative backend, but the handler opened no usage sink, so the meter recorded
into nothing and every fire was free. These tests pin the scan handler's billing rules
onto this handler:

* one fire's calls (producer AND judge) are summed and billed ONCE, to the persona owner,
  under ``evtcand:{event_id}:{trigger_id}``, the same identity the job declares, so a
  retried job lands on the same ledger key and is never charged twice;
* a PAID owner is charged the scan's price WITHOUT its minimum (D-ORCH-12-08-b): a zero or
  unpriced cost writes no ledger row, and a nonzero cost still pays at least 1 credit;
* a FREE-plan owner is charged nothing (D-OWNER-12-08-b: their calls run on free models,
  and fires can reach 60 an hour), but the calls still count on the free-model daily meter.
  "Free" is the model gate's own plan read, never inferred from cost;
* a paused owner, or a persona whose initiative dial is OFF, never reaches a model, even
  for a job queued before the pause;
* a fire whose calls fail before any usage charges nothing, and so does a gated fire;
* a trigger the dispatcher coalesces, pauses or drops never becomes a job, so it never
  reaches the meter.

The DB-level "a retried key charges once" half runs against the real ledger in
``tests/integration/test_event_candidate_billing.py``.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends.types import BackendAttempt, ChatResponse, ServedCall, TokenUsage
from persona.events import (
    ConnectorMessageReceived,
    EnqueueInitiativeCandidate,
    EventKind,
    MessageFilter,
)
from persona.initiative import DEFAULT_INITIATIVE_DIAL, InitiativeDial, InitiativeSettings
from persona.jobs import JobRegistry
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import subscription as subscription_t
from persona_api.events import (
    EVENT_CANDIDATE_JOB_TYPE,
    DispatchDisposition,
    EventCandidateHandler,
    EventCandidatePayload,
    EventDispatcher,
    EventTriggerRecord,
    SmallTierEventCandidateProducer,
    register_event_candidate_handler,
)
from persona_api.initiative.handler import InitiativeScanHandler, InitiativeScanPayload
from persona_api.services import model_tiers
from persona_api.services.free_model_usage import FreeModelDailyCounter
from persona_api.services.llm_usage_collector import UsageCollectingBackend
from persona_runtime.initiative.grounding import GroundingChecker
from sqlalchemy import delete, insert

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from persona.initiative import InitiativeCandidate
    from persona.schema.conversation import ConversationMessage
    from sqlalchemy import Engine

#: The owner-scoped engine the handlers bill on. Replaced per test by ``plan_engine``: a real
#: SQLite ``subscription`` table, so the plan is read the way production reads it.
_ENGINE: Any = None
_OWNER = "own-1"
_NOW = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
_KEY = "evtcand:evt-1:trg-1"

_PAYLOAD = EventCandidatePayload(
    persona_id="pers-1",
    event_kind="connector.message_received",
    event_id="evt-1",
    trigger_id="trg-1",
    human="a message from the landlord arrived",
    causal_chain=("trg-1",),
    grounding_kind="conversation",
    grounding_ref="conv-9",
)

_GROUNDING = "Landlord: please send the signed lease back when you can."

#: Plain wording on purpose: no dates, no numbers, so the pipeline's mechanical layers
#: admit it and the entailment judge (the second model call) is really reached.
_PRODUCER_REPLY = """{"candidate": {
  "observation": "The landlord asked for the signed lease back.",
  "trigger": "approaching_commitment",
  "why_now": "The landlord asked for the signed lease back.",
  "plan": [{"description": "draft a reply about the signed lease", "categories": ["observe"]}],
  "next_step": "Draft a reply to the landlord about the signed lease.",
  "value": 0.8, "acceptance": 0.7, "urgency": "interrupt"}}"""

_JUDGE_REPLY = '{"entailed": true, "quote": "please send the signed lease back"}'


# --- the owner's plan, read for real -----------------------------------------


def _set_plan(engine: Engine, plan_code: str | None, *, status: str = "active") -> None:
    """Give the owner this subscription row (``None``: no row at all)."""
    with engine.begin() as conn:
        conn.execute(delete(subscription_t).where(subscription_t.c.user_id == _OWNER))
        if plan_code is not None:
            conn.execute(
                insert(subscription_t).values(user_id=_OWNER, plan_code=plan_code, status=status)
            )


@pytest.fixture(autouse=True)
def plan_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Engine:
    """Every test's owner is on a paid plan unless the test says otherwise."""
    engine = make_community_engine(tmp_path / "plans.db")
    create_community_schema(engine)
    ensure_owner(engine, owner_id=_OWNER, email="owner@example.com")
    _set_plan(engine, "pro")
    monkeypatch.setattr(sys.modules[__name__], "_ENGINE", engine)
    return engine


# --- fakes ------------------------------------------------------------------


class _ScriptedBackend:
    """A chat backend that answers in order and reports each call's usage."""

    provider_name = "openrouter"
    model_name = "mid"
    supports_native_tools = False
    supports_vision = False

    def __init__(self, replies: list[tuple[str, TokenUsage]], *, raises: bool = False) -> None:
        self._replies = list(replies)
        self._raises = raises
        self.calls = 0

    async def chat(self, messages: list[ConversationMessage], **_kw: object) -> ChatResponse:  # noqa: ARG002
        self.calls += 1
        if self._raises:
            msg = "provider down"
            raise RuntimeError(msg)
        content, usage = self._replies.pop(0)
        return ChatResponse(
            content=content, usage=usage, model="mid", provider="openrouter", latency_ms=1.0
        )


def _usage(prompt: int, completion: int, cost_usd: float | None) -> TokenUsage:
    return TokenUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        cost_usd=cost_usd,
    )


class _Source:
    """The grounding source both the producer and the judge read (one conversation)."""

    def conversation_content(self, owner_id: str, conversation_id: str) -> str | None:  # noqa: ARG002
        return _GROUNDING

    def task_content(self, owner_id: str, task_id: str) -> str | None:  # noqa: ARG002
        return None

    def node_content(self, owner_id: str, node_id: str) -> str | None:  # noqa: ARG002
        return None

    def node_context(self, owner_id: str, node_id: str, *, limit: int) -> list[object]:  # noqa: ARG002
        return []


class _JudgingSink:
    """The pipeline's grounding stage over the SAME backend, as ``pipeline.submit`` runs it."""

    def __init__(self, backend: object, *, raises: bool = False) -> None:
        self._checker = GroundingChecker(source=_Source(), backend=backend)  # type: ignore[arg-type]
        self._raises = raises
        self.admitted: list[bool] = []

    async def submit(self, candidates: tuple[InitiativeCandidate, ...]) -> None:
        for candidate in candidates:
            verdict = await self._checker.check(candidate)
            self.admitted.append(verdict.admitted)
        if self._raises:
            msg = "ledger write failed"
            raise RuntimeError(msg)


class _NoSink:
    async def submit(self, candidates: tuple[InitiativeCandidate, ...]) -> None:  # noqa: ARG002
        return None


class _Wellbeing:
    def __init__(self, *, gated: bool = False) -> None:
        self._gated = gated

    def is_gated_subject(self, owner_id: str, grounding_kind: str, grounding_ref: str) -> bool:  # noqa: ARG002
        return self._gated


def _audit(owner: str, action: str, target: str, meta: Mapping[str, str] | None = None) -> None:  # noqa: ARG001
    return None


class _RecordingAudit:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str, Mapping[str, str] | None]] = []

    def __call__(
        self, owner: str, action: str, target: str, meta: Mapping[str, str] | None = None
    ) -> None:
        self.rows.append((owner, action, target, meta))


class _FreeMeter:
    """Stands in for the free-model daily counter: records what it was told was served."""

    def __init__(self) -> None:
        self.served: list[tuple[str, str]] = []

    def record_served(self, *, provider: str, model: str, when: object = None) -> None:  # noqa: ARG002
        self.served.append((provider, model))


@pytest.fixture
def free_meter(monkeypatch: pytest.MonkeyPatch) -> _FreeMeter:
    meter = _FreeMeter()
    monkeypatch.setattr(FreeModelDailyCounter, "from_env", classmethod(lambda _cls, _e: meter))
    return meter


class _RecordingPolicy:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def capture_up_to_idempotent(self, **kw: object) -> tuple[int, int]:
        self.calls.append(kw)
        return int(kw["amount"]), 0  # type: ignore[call-overload]


def _handler(
    backend: object,
    policy: _RecordingPolicy | None,
    *,
    sink: object | None = None,
    gated: bool = False,
    audit: _RecordingAudit | None = None,
    paused: bool = False,
    dial: InitiativeDial | None = None,
) -> EventCandidateHandler:
    producer = SmallTierEventCandidateProducer(
        backend=backend,  # type: ignore[arg-type]
        grounding=_Source(),
        settings=InitiativeSettings(),
    )
    return EventCandidateHandler(
        producer=producer,
        sink=sink if sink is not None else _JudgingSink(backend),  # type: ignore[arg-type]
        wellbeing=_Wellbeing(gated=gated),
        audit=audit if audit is not None else _audit,
        credits_policy=policy,  # type: ignore[arg-type]
        rls_engine=_ENGINE if policy is not None else None,
        cost_source=None,
        pause_check=lambda _o: paused,
        dial_reader=None if dial is None else (lambda _o, _p: dial),
    )


def _ctx(owner: str = _OWNER) -> Any:  # noqa: ANN401, a duck-typed JobContext
    return SimpleNamespace(owner_id=owner, job_id="j1", meter=lambda **_k: None)


def _two_call_backend() -> UsageCollectingBackend:
    return UsageCollectingBackend(
        _ScriptedBackend(  # type: ignore[arg-type]
            [(_PRODUCER_REPLY, _usage(100, 400, 0.012)), (_JUDGE_REPLY, _usage(300, 100, 0.009))]
        )
    )


# --- one fire, both calls, one charge ---------------------------------------


@pytest.mark.asyncio
async def test_a_fire_bills_the_producer_and_the_judge_once_under_the_event_key() -> None:
    policy = _RecordingPolicy()
    inner = _ScriptedBackend(
        [(_PRODUCER_REPLY, _usage(100, 400, 0.012)), (_JUDGE_REPLY, _usage(300, 100, 0.009))]
    )
    backend = UsageCollectingBackend(inner)  # type: ignore[arg-type]
    sink = _JudgingSink(backend)
    await _handler(backend, policy, sink=sink).handle(_PAYLOAD, _ctx())

    assert inner.calls == 2, "both the producer and the grounding judge must have run"
    assert sink.admitted == [True]
    assert len(policy.calls) == 1, "one fire is one charge"
    kw = policy.calls[0]
    assert kw["user_id"] == _OWNER  # the persona owner pays (D-M3-8)
    assert kw["billing_key"] == _KEY
    assert kw["cost_cents"] == pytest.approx(2.1)  # 1.2 cents + 0.9 cents, summed
    assert kw["amount"] == 3  # ceil(2.1) at markup 1.0
    assert kw["reason"] == "initiative_event_candidate:actual_openrouter"
    assert kw["cost_basis"] == "actual_openrouter"


@pytest.mark.asyncio
async def test_the_billing_key_is_the_jobs_own_idempotency_key() -> None:
    """Job dedupe and charge dedupe are one identity, so a retry lands on the same key."""
    registry = JobRegistry()
    register_event_candidate_handler(
        registry,
        producer=SmallTierEventCandidateProducer(
            backend=_two_call_backend(),  # type: ignore[arg-type]
            grounding=_Source(),
            settings=InitiativeSettings(),
        ),
        sink=_NoSink(),  # type: ignore[arg-type]
        wellbeing=_Wellbeing(),
        audit=_audit,
    )
    spec = registry.get(EVENT_CANDIDATE_JOB_TYPE)
    assert spec.idempotency_key(_PAYLOAD) == _KEY


@pytest.mark.asyncio
async def test_every_attempt_of_one_fire_presents_the_same_billing_key() -> None:
    """Key determinism only. That the ledger then charges the retry nothing is proven on
    Postgres in ``tests/integration/test_event_candidate_billing.py``."""
    policy = _RecordingPolicy()
    await _handler(_two_call_backend(), policy).handle(_PAYLOAD, _ctx())
    await _handler(_two_call_backend(), policy).handle(_PAYLOAD, _ctx())
    assert [c["billing_key"] for c in policy.calls] == [_KEY, _KEY]


@pytest.mark.asyncio
async def test_a_fire_that_spends_and_then_fails_is_still_charged_and_still_retries() -> None:
    """The pipeline raising after the calls ran must not make the spend free.

    The error still propagates (the job retries, as before); the retry carries the same
    key, so the owner pays for this fire once whichever attempt lands first.
    """
    policy = _RecordingPolicy()
    backend = _two_call_backend()
    sink = _JudgingSink(backend, raises=True)
    with pytest.raises(RuntimeError, match="ledger write failed"):
        await _handler(backend, policy, sink=sink).handle(_PAYLOAD, _ctx())
    assert [c["billing_key"] for c in policy.calls] == [_KEY]
    assert policy.calls[0]["cost_cents"] == pytest.approx(2.1)


# --- nothing spent, nothing charged -----------------------------------------


@pytest.mark.asyncio
async def test_a_fire_whose_model_calls_fail_with_no_usage_charges_nothing() -> None:
    policy = _RecordingPolicy()
    inner = _ScriptedBackend([], raises=True)
    backend = UsageCollectingBackend(inner)  # type: ignore[arg-type]
    await _handler(backend, policy).handle(_PAYLOAD, _ctx())
    assert inner.calls == 1  # the producer did try
    assert policy.calls == []


@pytest.mark.asyncio
async def test_a_wellbeing_gated_fire_never_calls_a_model_and_charges_nothing() -> None:
    policy = _RecordingPolicy()
    inner = _ScriptedBackend([(_PRODUCER_REPLY, _usage(100, 400, 0.012))])
    backend = UsageCollectingBackend(inner)  # type: ignore[arg-type]
    await _handler(backend, policy, gated=True).handle(_PAYLOAD, _ctx())
    assert inner.calls == 0
    assert policy.calls == []


@pytest.mark.asyncio
async def test_unwired_billing_is_a_noop() -> None:
    """No engine (community's shape): the fire runs and charges nothing, as the scan does.

    A recording policy IS wired, so a charge would be seen; only the engine is missing.
    """
    policy = _RecordingPolicy()
    backend = _two_call_backend()
    sink = _JudgingSink(backend)
    handler = EventCandidateHandler(
        producer=SmallTierEventCandidateProducer(
            backend=backend,  # type: ignore[arg-type]
            grounding=_Source(),
            settings=InitiativeSettings(),
        ),
        sink=sink,  # type: ignore[arg-type]
        wellbeing=_Wellbeing(),
        audit=_audit,
        credits_policy=policy,  # type: ignore[arg-type]
        rls_engine=None,
    )
    await handler.handle(_PAYLOAD, _ctx())
    assert sink.admitted == [True]  # the fire really ran both calls
    assert policy.calls == []


# --- paid owners pay the scan's rule; free owners pay nothing ---------------


class _OneCallScanner:
    def __init__(self, backend: object) -> None:
        self._backend = backend

    async def scan(self, owner_id: str, persona_id: str, *, fire_time: object) -> tuple[()]:  # noqa: ARG002
        await self._backend.chat([])  # type: ignore[attr-defined]
        return ()


async def _scan_charge(usage: TokenUsage) -> list[dict[str, object]]:
    """What the initiative scan charges this owner for one call of ``usage``."""
    policy = _RecordingPolicy()
    backend = UsageCollectingBackend(_ScriptedBackend([("{}", usage)]))  # type: ignore[arg-type]
    scan = InitiativeScanHandler(
        scanner=_OneCallScanner(backend),  # type: ignore[arg-type]
        dial_reader=lambda _o, _p: DEFAULT_INITIATIVE_DIAL,
        credits_policy=policy,  # type: ignore[arg-type]
        rls_engine=_ENGINE,
    )
    await scan.handle(
        InitiativeScanPayload(persona_id="pers-1", schedule_id="initsched:pers-1", fire_time=_NOW),
        _ctx(),
    )
    return policy.calls


@pytest.mark.asyncio
async def test_a_paid_owner_is_charged_the_scans_price_for_a_priced_fire() -> None:
    """Above one credit the floor never bites, so a paid owner pays what the scan would."""
    usage = _usage(400, 500, 0.021)
    scan_calls = await _scan_charge(usage)
    event_policy = _RecordingPolicy()
    backend = UsageCollectingBackend(
        _ScriptedBackend([('{"candidate": null}', usage)])  # type: ignore[arg-type]
    )
    await _handler(backend, event_policy).handle(_PAYLOAD, _ctx())

    assert len(scan_calls) == len(event_policy.calls) == 1
    scan_kw, event_kw = scan_calls[0], event_policy.calls[0]
    for field in ("user_id", "amount", "cost_cents", "cost_basis"):
        assert event_kw[field] == scan_kw[field], field
    assert event_kw["amount"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("usage", "basis"),
    [(_usage(400, 500, 0.0), "actual_openrouter"), (_usage(400, 500, None), "unpriced")],
    ids=["zero-cost", "unpriced"],
)
async def test_a_paid_fire_that_costs_nothing_writes_no_ledger_row(
    usage: TokenUsage, basis: str
) -> None:
    """No new minimum (D-ORCH-12-08-b): where the scan charges its floor, this charges nothing.

    The scan's charge for the same usage is the control: it proves the usage is really
    zero-cost (or really unpriced) and that a floored surface WOULD have written a row.
    """
    scan_calls = await _scan_charge(usage)
    assert [(c["amount"], c["cost_basis"]) for c in scan_calls] == [(1, basis)]

    event_policy = _RecordingPolicy()
    inner = _ScriptedBackend([('{"candidate": null}', usage)])
    await _handler(UsageCollectingBackend(inner), event_policy).handle(_PAYLOAD, _ctx())  # type: ignore[arg-type]
    assert inner.calls == 1
    assert event_policy.calls == [], "no zero-amount row, and the key stays unconsumed"


@pytest.mark.asyncio
async def test_a_paid_fire_with_any_nonzero_cost_still_pays_at_least_one_credit() -> None:
    policy = _RecordingPolicy()
    backend = UsageCollectingBackend(
        _ScriptedBackend([('{"candidate": null}', _usage(10, 10, 0.0001))])  # type: ignore[arg-type]
    )
    await _handler(backend, policy).handle(_PAYLOAD, _ctx())
    assert [c["amount"] for c in policy.calls] == [1]
    assert policy.calls[0]["cost_cents"] == pytest.approx(0.01)


@pytest.mark.asyncio
async def test_a_failed_try_that_cost_tokens_is_in_the_fires_charge() -> None:
    """``failed_tries`` reaches the biller (D-ORCH-11-18-s): drop it and the charge falls.

    The producer's call is answered on a fallback after a first try that cost 1.0 cent; the
    fire is charged 2.1 cents of answers plus that try, so 3.1 cents, 4 credits (3 without).
    """
    wasted = BackendAttempt(
        index=0,
        provider="openrouter",
        model="primary",
        error_class="EmptyCompletionError",
        usage=TokenUsage(prompt_tokens=500, completion_tokens=0, total_tokens=500, cost_usd=0.01),
    )
    served = ServedCall(
        provider="openrouter",
        model="mid",
        attempts=(wasted, BackendAttempt(index=1, provider="openrouter", model="mid")),
    )

    class _FellBack(_ScriptedBackend):
        async def chat(self, messages: list[ConversationMessage], **kw: object) -> ChatResponse:
            response = await super().chat(messages, **kw)
            first = self.calls == 1
            return response.model_copy(update={"served": served}) if first else response

    policy = _RecordingPolicy()
    backend = UsageCollectingBackend(
        _FellBack(  # type: ignore[arg-type]
            [(_PRODUCER_REPLY, _usage(100, 400, 0.012)), (_JUDGE_REPLY, _usage(300, 100, 0.009))]
        )
    )
    await _handler(backend, policy).handle(_PAYLOAD, _ctx())
    assert [c["amount"] for c in policy.calls] == [4]
    assert policy.calls[0]["cost_cents"] == pytest.approx(3.1)


def _free_model_backend() -> tuple[_ScriptedBackend, UsageCollectingBackend]:
    """Both calls served by a free model: real tokens, a zero actual."""
    inner = _ScriptedBackend(
        [(_PRODUCER_REPLY, _usage(100, 400, 0.0)), (_JUDGE_REPLY, _usage(300, 100, 0.0))]
    )
    return inner, UsageCollectingBackend(inner)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plan_code", "status"),
    [("free", "active"), (None, "active"), ("pro", "past_due")],
    ids=["free-plan", "no-subscription-row", "lapsed-paid-plan"],
)
async def test_a_free_owner_is_charged_nothing_for_a_fire_that_spent_on_free_models(
    plan_engine: Engine, free_meter: _FreeMeter, plan_code: str | None, status: str
) -> None:
    """A free owner's fire really ran both calls, costs them nothing, and is still metered.

    "Free" is the model gate's own read (no row and a lapsed paid plan are free too, the
    owners it routes to free models), not inferred from cost: the PRICED fire below costs
    a free owner nothing too. The calls still spend the account's free-model daily cap,
    exactly as ``bill_background_llm`` would have recorded them.
    """
    _set_plan(plan_engine, plan_code, status=status)
    policy = _RecordingPolicy()
    inner = _ScriptedBackend(
        [(_PRODUCER_REPLY, _usage(100, 400, 0.012)), (_JUDGE_REPLY, _usage(300, 100, 0.009))]
    )
    backend = UsageCollectingBackend(inner)  # type: ignore[arg-type]
    sink = _JudgingSink(backend)
    await _handler(backend, policy, sink=sink).handle(_PAYLOAD, _ctx())

    assert inner.calls == 2, "the fire must really have spent usage on both calls"
    assert sink.admitted == [True]
    assert policy.calls == []
    assert free_meter.served == [("openrouter", "mid")], "one op, metered once"


@pytest.mark.asyncio
async def test_a_free_owners_fire_with_no_usage_is_not_metered(
    plan_engine: Engine, free_meter: _FreeMeter
) -> None:
    _set_plan(plan_engine, "free")
    inner = _ScriptedBackend([], raises=True)
    await _handler(UsageCollectingBackend(inner), _RecordingPolicy()).handle(_PAYLOAD, _ctx())  # type: ignore[arg-type]
    assert inner.calls == 1
    assert free_meter.served == []


@pytest.mark.asyncio
async def test_a_paid_owners_fire_is_metered_once_as_well(free_meter: _FreeMeter) -> None:
    """The control: the paid path meters through ``bill_background_llm``, also exactly once."""
    policy = _RecordingPolicy()
    await _handler(_two_call_backend(), policy).handle(_PAYLOAD, _ctx())
    assert len(policy.calls) == 1
    assert free_meter.served == [("openrouter", "mid")]


@pytest.mark.asyncio
async def test_an_unreadable_plan_charges_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The plan read raising inside the billing ``finally`` is a missed charge, never a crash."""

    def _down(_engine: object, _user: str) -> str:
        msg = "db down"
        raise RuntimeError(msg)

    monkeypatch.setattr(model_tiers, "owner_entitled_plan_code", _down)
    policy = _RecordingPolicy()
    backend = _two_call_backend()
    sink = _JudgingSink(backend)
    await _handler(backend, policy, sink=sink).handle(_PAYLOAD, _ctx())
    assert sink.admitted == [True]  # the fire ran; only the charge was skipped
    assert policy.calls == []


@pytest.mark.asyncio
async def test_the_scan_handler_itself_still_charges_a_free_owner(plan_engine: Engine) -> None:
    """The exemption is the event door's alone: the scan's own rule is unchanged."""
    _set_plan(plan_engine, "free")
    calls = await _scan_charge(_usage(400, 500, 0.0))
    assert [c["amount"] for c in calls] == [1]


# --- paused owners and dial-OFF personas never reach a model ----------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("paused", "dial", "reason"),
    [
        (False, InitiativeDial.OFF, "dial_off"),
        (True, DEFAULT_INITIATIVE_DIAL, "paused"),
        (True, InitiativeDial.OFF, "paused"),
    ],
    ids=["dial-off", "paused", "paused-and-dial-off"],
)
async def test_a_paused_owner_or_a_dial_off_persona_spends_and_pays_nothing(
    paused: bool, dial: InitiativeDial, reason: str
) -> None:
    """The scan's gates, before any model call; audited like the wellbeing drop."""
    policy, audit = _RecordingPolicy(), _RecordingAudit()
    inner = _ScriptedBackend(
        [(_PRODUCER_REPLY, _usage(100, 400, 0.012)), (_JUDGE_REPLY, _usage(300, 100, 0.009))]
    )
    backend = UsageCollectingBackend(inner)  # type: ignore[arg-type]
    await _handler(backend, policy, audit=audit, paused=paused, dial=dial).handle(_PAYLOAD, _ctx())
    assert inner.calls == 0
    assert policy.calls == []
    assert audit.rows == [
        (
            _OWNER,
            f"event_trigger.candidate_{reason}_dropped",
            "trg-1",
            {"event_id": "evt-1", "persona_id": "pers-1"},
        )
    ]


@pytest.mark.asyncio
async def test_a_dial_that_is_on_runs_and_is_charged() -> None:
    """The control: the gates pass a persona whose dial is on and an owner not paused."""
    policy, audit = _RecordingPolicy(), _RecordingAudit()
    await _handler(
        _two_call_backend(), policy, audit=audit, paused=False, dial=DEFAULT_INITIATIVE_DIAL
    ).handle(_PAYLOAD, _ctx())
    assert [c["billing_key"] for c in policy.calls] == [_KEY]
    assert audit.rows == []


@pytest.mark.asyncio
async def test_a_job_queued_before_the_owner_paused_spends_and_pays_nothing() -> None:
    """The dispatcher's pause check ran at enqueue; the pause landed after. The run still stops."""
    queue = _Queue()
    dispatcher = EventDispatcher(
        store=_Store(_trigger(), fired=True),  # type: ignore[arg-type]
        queue=queue,  # type: ignore[arg-type]
        task_store=SimpleNamespace(),  # type: ignore[arg-type]
        settings_cooldown_seconds=300,
        settings_max_chain_depth=3,
        audit=lambda *_a: None,
        surface_drop=lambda *_a: None,
        pause_check=lambda _o: False,  # not paused when the event arrived
    )
    [outcome] = dispatcher.dispatch(_event(), now=_NOW)
    assert outcome.disposition is DispatchDisposition.FIRED
    [job] = queue.enqueued

    policy = _RecordingPolicy()
    inner = _ScriptedBackend(
        [(_PRODUCER_REPLY, _usage(100, 400, 0.012)), (_JUDGE_REPLY, _usage(300, 100, 0.009))]
    )
    handler = _handler(UsageCollectingBackend(inner), policy, paused=True)  # type: ignore[arg-type]
    await handler.handle(EventCandidatePayload.model_validate(job["payload"]), _ctx())
    assert inner.calls == 0
    assert policy.calls == []


# --- the dispatcher's no-fire paths never reach the meter -------------------


class _Claim:
    def __init__(self, *, fired: bool) -> None:
        self.fired = fired
        self.coalesced_count = 0 if fired else 2


class _Store:
    def __init__(self, trigger: EventTriggerRecord, *, fired: bool) -> None:
        self._trigger = trigger
        self._fired = fired

    def list_active(self, owner_id: str, event_kind: EventKind) -> list[EventTriggerRecord]:  # noqa: ARG002
        return [self._trigger]

    def claim_fire(self, _owner_id: str, _trigger_id: str, **_kwargs: object) -> _Claim:
        return _Claim(fired=self._fired)


class _Queue:
    def __init__(self) -> None:
        self.enqueued: list[dict[str, Any]] = []

    def enqueue(self, **kwargs: Any) -> None:  # noqa: ANN401
        self.enqueued.append(kwargs)


def _trigger() -> EventTriggerRecord:
    return EventTriggerRecord(
        id="trg-1",
        owner_id=_OWNER,
        persona_id="pers-1",
        task_id=None,
        event_kind=EventKind.CONNECTOR_MESSAGE_RECEIVED,
        platform="email",
        filter=MessageFilter(platform="email"),
        action=EnqueueInitiativeCandidate(),
        enabled=True,
        disabled_reason=None,
        last_fired_at=None,
        pending_coalesced_count=0,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _event(*, chain: tuple[str, ...] = ()) -> ConnectorMessageReceived:
    return ConnectorMessageReceived(
        event_id="evt-1",
        owner_id=_OWNER,
        occurred_at=_NOW,
        platform="email",
        sender_id="landlord@example.com",
        body="please send the signed lease back",
        conversation_id="conv-9",
        persona_id="pers-1",
        message_id="msg-1",
        causal_chain=chain,
    )


async def _dispatch_then_run(
    *, fired: bool = True, paused: bool = False, budget_ok: bool = True, chain: tuple[str, ...] = ()
) -> tuple[DispatchDisposition, _RecordingPolicy]:
    """Dispatch one event, then run every job the dispatcher enqueued through the handler."""
    queue = _Queue()
    dispatcher = EventDispatcher(
        store=_Store(_trigger(), fired=fired),  # type: ignore[arg-type]
        queue=queue,  # type: ignore[arg-type]
        task_store=SimpleNamespace(),  # type: ignore[arg-type]
        settings_cooldown_seconds=300,
        settings_max_chain_depth=3,
        audit=lambda *_a: None,
        surface_drop=lambda *_a: None,
        pause_check=lambda _o: paused,
        budget_check=lambda _o: budget_ok,
    )
    [outcome] = dispatcher.dispatch(_event(chain=chain), now=_NOW)
    policy = _RecordingPolicy()
    for job in queue.enqueued:
        assert job["type"] == EVENT_CANDIDATE_JOB_TYPE
        assert job["idempotency_key"] == _KEY  # the job dedupes on the key it bills under
        payload = EventCandidatePayload.model_validate(job["payload"])
        await _handler(_two_call_backend(), policy).handle(payload, _ctx(job["owner_id"]))
    return outcome.disposition, policy


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "disposition"),
    [
        ({"fired": False}, DispatchDisposition.COALESCED),
        ({"paused": True}, DispatchDisposition.PAUSED),
        ({"budget_ok": False}, DispatchDisposition.DROPPED_OVER_CAP),
        ({"chain": ("trg-1",)}, DispatchDisposition.LOOP_REFUSED),
    ],
)
async def test_a_fire_the_dispatcher_coalesces_or_suppresses_charges_nothing(
    kwargs: dict[str, Any], disposition: DispatchDisposition
) -> None:
    got, policy = await _dispatch_then_run(**kwargs)
    assert got is disposition
    assert policy.calls == []


@pytest.mark.asyncio
async def test_the_dispatchers_winning_fire_is_charged_once() -> None:
    """The positive control: the same harness DOES see the charge of a fire that won."""
    got, policy = await _dispatch_then_run()
    assert got is DispatchDisposition.FIRED
    assert [c["billing_key"] for c in policy.calls] == [_KEY]
