"""R9-339: the tool and capability recommenders run on the caller's plan and pay its real cost.

Before: both routes resolved the authoring tier from the PAID registry for every
plan and charged only the authoring floor (``cost=None``). So a free-plan user
reached a paid frontier model the house paid for, and a paid user was charged the
floor instead of the call's cost.

After: the model list is chosen by the caller's plan through the one shared gate
(:func:`~persona_api.services.model_tiers.select_plan_tier_registry`): a free plan
resolves only the free registry and pays the bare floor, as before; a paid plan
pays the call's real cost from its usage, never less than the floor. The routes are
called directly with a minimal request: no Postgres, no provider, no Stripe.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.backends.types import ChatResponse, TokenUsage
from persona.billing import BillingConfig, credits_charged
from persona_api.auth import AuthenticatedUser
from persona_api.middleware.rls_context import current_user_id
from persona_api.routes import personas as personas_route
from persona_api.schemas import AuthorPersonaRequest
from persona_api.services import audit_service, subscription_service

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterator

    _Route = Callable[..., Coroutine[Any, Any, Any]]

_USER = "user_recs"
_FLOOR = 2
_GOOD_REPLY = json.dumps(
    [{"tool_name": "web_search", "rationale": "Looks things up.", "confidence": 0.9}]
)
_GOOD_CAPABILITY_REPLY = json.dumps(
    [{"name": "web_search", "rationale": "Looks things up.", "confidence": 0.9}]
)


class _Backend:
    """A scripted tier backend that records each call and reports usage."""

    def __init__(
        self,
        *,
        name: str,
        replies: list[str],
        cost_usd: float | None = None,
        provider: str = "openrouter",
    ) -> None:
        self.provider_name = provider
        self.model_name = name
        self.supports_native_tools = False
        self.supports_vision = False
        self._replies = list(replies)
        self._cost_usd = cost_usd
        self.calls = 0

    async def chat(self, messages: list[Any], **_kwargs: object) -> ChatResponse:  # noqa: ARG002
        self.calls += 1
        content = self._replies.pop(0)
        return ChatResponse(
            content=content,
            usage=TokenUsage(
                prompt_tokens=100, completion_tokens=20, total_tokens=120, cost_usd=self._cost_usd
            ),
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=0.0,
        )


class _Registry:
    def __init__(self, backend: _Backend) -> None:
        self.backend = backend
        self.requested: list[str] = []

    def get(self, tier: str) -> _Backend:
        self.requested.append(tier)
        return self.backend


class _Credits:
    def __init__(self) -> None:
        self.deducts: list[dict[str, Any]] = []

    def require_credits(self, **_kwargs: object) -> None:
        return None

    def deduct(self, **kwargs: object) -> int:
        self.deducts.append(dict(kwargs))
        return 0


@pytest.fixture(autouse=True)
def _bound_owner(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(audit_service, "record", lambda **_kwargs: None)
    token = current_user_id.set(_USER)
    try:
        yield
    finally:
        current_user_id.reset(token)


def _on_plan(monkeypatch: pytest.MonkeyPatch, plan_code: str) -> None:
    def _subscription(_engine: object, *, user_id: str) -> dict[str, str]:
        assert user_id == _USER
        return {"plan_code": plan_code, "status": "active"}

    monkeypatch.setattr(subscription_service, "get_subscription", _subscription)


def _request(*, paid: _Registry, free: _Registry | None, ledger: _Credits) -> Any:  # noqa: ANN401
    state = SimpleNamespace(
        rls_engine=object(),
        tier_registry=paid,
        free_tier_registry=free,
        authoring_tier="frontier",
        credits_policy=ledger,
        config=SimpleNamespace(authoring_credit_floor=_FLOOR),
        metadata_resolver=None,
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


def _user() -> AuthenticatedUser:
    return AuthenticatedUser(id=_USER, email="r@example.com")


def _call(route: _Route, request: object) -> Any:  # noqa: ANN401
    body = AuthorPersonaRequest(description="A research assistant for tenancy law.")
    return asyncio.run(route(body, request, _user()))


_ROUTES = [
    pytest.param(personas_route.recommend_tools, _GOOD_REPLY, "persona_tool_recommend", id="tools"),
    pytest.param(
        personas_route.recommend_capabilities,
        _GOOD_CAPABILITY_REPLY,
        "persona_capability_recommend",
        id="capabilities",
    ),
]


@pytest.mark.parametrize(("route", "reply", "reason"), _ROUTES)
def test_a_free_plan_reaches_only_free_models_and_pays_the_floor(
    monkeypatch: pytest.MonkeyPatch, route: _Route, reply: str, reason: str
) -> None:
    _on_plan(monkeypatch, "free")
    paid = _Registry(_Backend(name="paid/frontier", replies=[]))
    free = _Registry(_Backend(name="free/frontier:free", replies=[reply], cost_usd=0.0))
    ledger = _Credits()

    result = _call(route, _request(paid=paid, free=free, ledger=ledger))

    assert paid.requested == []
    assert paid.backend.calls == 0
    assert free.requested == ["frontier"]
    assert free.backend.calls == 1
    assert [r.tool_name for r in result.recommendations] == ["web_search"]
    # What a free plan paid before R9-339: the bare floor, the bare reason.
    assert ledger.deducts == [
        {
            "rls_engine": ledger.deducts[0]["rls_engine"],
            "user_id": _USER,
            "amount": _FLOOR,
            "reason": reason,
            "cost_cents": None,
            "cost_basis": None,
        }
    ]


@pytest.mark.parametrize(("route", "reply", "reason"), _ROUTES)
def test_a_paid_plan_is_charged_the_calls_real_cost(
    monkeypatch: pytest.MonkeyPatch, route: _Route, reply: str, reason: str
) -> None:
    _on_plan(monkeypatch, "pro")
    # 5 cents of provider cost: well above the floor.
    paid = _Registry(_Backend(name="paid/frontier", replies=[reply], cost_usd=0.05))
    free = _Registry(_Backend(name="free/frontier:free", replies=[]))
    ledger = _Credits()

    _call(route, _request(paid=paid, free=free, ledger=ledger))

    assert free.requested == []
    assert paid.requested == ["frontier"]
    expected = credits_charged(
        provider_cents=5.0,
        infra_flat_cents=0.0,
        markup=BillingConfig().credit_markup,
        floor=_FLOOR,
    )
    assert expected > _FLOOR
    (deduct,) = ledger.deducts
    assert deduct["amount"] == expected
    assert deduct["reason"] == f"{reason}:actual_openrouter"
    assert deduct["cost_cents"] == pytest.approx(5.0)
    assert deduct["cost_basis"] == "actual_openrouter"


def test_a_paid_plan_pays_for_the_retry_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _on_plan(monkeypatch, "plus")
    # The first reply is not JSON, so the recommender asks once more: two paid calls.
    paid = _Registry(
        _Backend(name="paid/frontier", replies=["sorry, prose", _GOOD_REPLY], cost_usd=0.03)
    )
    ledger = _Credits()

    _call(personas_route.recommend_tools, _request(paid=paid, free=None, ledger=ledger))

    assert paid.backend.calls == 2
    (deduct,) = ledger.deducts
    assert deduct["cost_cents"] == pytest.approx(6.0)
    assert deduct["amount"] == credits_charged(
        provider_cents=6.0, infra_flat_cents=0.0, markup=BillingConfig().credit_markup, floor=_FLOOR
    )


def test_a_cheap_paid_call_still_pays_the_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    _on_plan(monkeypatch, "pro")
    paid = _Registry(_Backend(name="paid/frontier", replies=[_GOOD_REPLY], cost_usd=0.00001))
    ledger = _Credits()

    _call(personas_route.recommend_tools, _request(paid=paid, free=None, ledger=ledger))

    (deduct,) = ledger.deducts
    assert deduct["amount"] == _FLOOR
    assert deduct["reason"] == "persona_tool_recommend:actual_openrouter"


def test_an_unpriced_paid_call_pays_the_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    _on_plan(monkeypatch, "pro")
    # A model no price source knows, and no reported actual: never guessed at.
    paid = _Registry(
        _Backend(name="nobody-prices-this", replies=[_GOOD_REPLY], provider="scripted")
    )
    ledger = _Credits()

    _call(personas_route.recommend_tools, _request(paid=paid, free=None, ledger=ledger))

    (deduct,) = ledger.deducts
    assert deduct["amount"] == _FLOOR
    assert deduct["reason"] == "persona_tool_recommend"


def test_a_free_plan_with_no_free_model_gets_the_unavailable_error_not_a_paid_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from persona_api.errors import ModelBackendUnavailableError
    from persona_runtime.errors import TierNotConfiguredError

    _on_plan(monkeypatch, "free")
    paid = _Registry(_Backend(name="paid/frontier", replies=[_GOOD_REPLY]))

    class _EmptyFree:
        def get(self, tier: str) -> _Backend:
            raise TierNotConfiguredError(f"no free {tier} models")

    ledger = _Credits()
    request = _request(paid=paid, free=_EmptyFree(), ledger=ledger)  # type: ignore[arg-type]

    with pytest.raises(ModelBackendUnavailableError):
        _call(personas_route.recommend_tools, request)
    assert paid.requested == []
    assert ledger.deducts == []


# ----- PR #73 review M2: the token-priced path and the failed-try charge -------

_PRICED_PROVIDER = "anthropic"
_PRICED_MODEL = "claude-sonnet-4-6"  # in the static price table


def _served_backend(*, attempts: tuple[Any, ...] = ()) -> _Backend:
    """A chain-shaped backend whose replies carry the served identity and its tries."""
    from persona.backends.types import ServedCall

    backend = _Backend(name="chain-primary", replies=[_GOOD_REPLY], provider="chain")
    served = ServedCall(provider=_PRICED_PROVIDER, model=_PRICED_MODEL, attempts=attempts)

    async def _chat(messages: list[Any], **_kwargs: object) -> ChatResponse:  # noqa: ARG001
        backend.calls += 1
        return ChatResponse(
            content=_GOOD_REPLY,
            usage=TokenUsage(prompt_tokens=3000, completion_tokens=400, total_tokens=3400),
            model=_PRICED_MODEL,
            provider=_PRICED_PROVIDER,
            latency_ms=0.0,
            served=served,
        )

    backend.chat = _chat  # type: ignore[method-assign]
    return backend


def _static_cents(prompt: int, completion: int) -> float:
    from persona_runtime.cost import compute_turn_cost

    cents, basis = compute_turn_cost(
        provider=_PRICED_PROVIDER,
        model=_PRICED_MODEL,
        prompt_tokens=prompt,
        completion_tokens=completion,
    )
    assert basis == "estimate_static"
    return cents


def test_a_paid_call_with_no_reported_actual_is_priced_from_its_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _on_plan(monkeypatch, "pro")
    ledger = _Credits()

    _call(
        personas_route.recommend_tools,
        _request(paid=_Registry(_served_backend()), free=None, ledger=ledger),
    )

    (deduct,) = ledger.deducts
    expected = _static_cents(3000, 400)
    assert expected > 0
    assert deduct["cost_cents"] == pytest.approx(expected)
    assert deduct["cost_basis"] == "estimate_static"
    assert deduct["reason"] == "persona_tool_recommend:estimate_static"
    assert deduct["amount"] == credits_charged(
        provider_cents=expected,
        infra_flat_cents=0.0,
        markup=BillingConfig().credit_markup,
        floor=_FLOOR,
    )


def test_a_failed_try_that_reported_tokens_is_charged_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from persona.backends.types import BackendAttempt

    _on_plan(monkeypatch, "pro")
    failed = BackendAttempt(
        index=0,
        provider=_PRICED_PROVIDER,
        model=_PRICED_MODEL,
        error_class="EmptyCompletionError",
        usage=TokenUsage(prompt_tokens=2000, completion_tokens=100, total_tokens=2100),
    )
    serving = BackendAttempt(index=1, provider=_PRICED_PROVIDER, model=_PRICED_MODEL)
    ledger = _Credits()

    _call(
        personas_route.recommend_tools,
        _request(
            paid=_Registry(_served_backend(attempts=(failed, serving))), free=None, ledger=ledger
        ),
    )

    (deduct,) = ledger.deducts
    expected = _static_cents(3000, 400) + _static_cents(2000, 100)
    assert deduct["cost_cents"] == pytest.approx(expected)
    assert deduct["cost_cents"] > _static_cents(3000, 400)
