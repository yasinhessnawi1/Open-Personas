"""A background charge that crosses the auto-top-up line starts the top-up (R9-418).

A chat or a picture looks at the balance after its own charge. Work in the background had
nobody looking: the balance went below 2 dollars, and no later charge counted as the crossing.
"""

from __future__ import annotations

from typing import Any

import pytest
from persona.errors import DailySpendCapExceededError
from persona.jobs import AUTO_TOPUP_JOB_TYPE, AutoTopupPayload
from persona_api.billing.autotopup import AutoTopupOutcome
from persona_api.config import APIConfig, Edition
from persona_api.editions import build_background_credits_policy, credits_policy
from persona_api.editions.credits_policy import (
    MeteredCreditsPolicy,
    ReportingCreditsPolicy,
    UnlimitedCreditsPolicy,
)
from persona_api.jobs.handlers import auto_topup as handler_module
from persona_api.jobs.handlers.auto_topup import AutoTopupHandler
from persona_api.jobs.queue import JobQueue
from persona_api.services.background_billing import bill_background_llm

_ENGINE: Any = object()


def _config(**over: object) -> APIConfig:
    values: dict[str, object] = {
        "edition": Edition.cloud,
        "background_limit_enabled": True,
        "billing_stripe_enabled": True,
        "stripe_secret_key": "not-a-key",
    }
    return APIConfig(**{**values, **over})  # type: ignore[arg-type]


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    monkeypatch.setattr(JobQueue, "enqueue", lambda _self, **kw: jobs.append(kw))
    monkeypatch.setattr(credits_policy, "_refresh_free_allowance_lazy", lambda **_kw: None)
    return jobs


def _ledger_answers(monkeypatch: pytest.MonkeyPatch, answer: tuple[int, int] | Exception) -> None:
    def capture(**_kw: object) -> tuple[int, int]:
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(credits_policy, "_capture_up_to_idempotent", capture)


def _charge(*, reason: str = "synthesis:actual_openrouter") -> tuple[int, int]:
    return build_background_credits_policy(_config(), rls_engine=_ENGINE).capture_up_to_idempotent(
        rls_engine=_ENGINE, user_id="u1", amount=5, reason=reason, billing_key="task_1:leg:3"
    )


@pytest.mark.parametrize(
    ("reason", "source"),
    [
        ("synthesis:actual_openrouter", "background"),
        ("task_leg_background:estimate_static", "background"),
        ("task_leg:estimate_static", "asked_for"),
        ("file_extract:actual_openrouter", "asked_for"),
    ],
)
def test_the_charge_that_crosses_the_line_queues_one_trigger(
    monkeypatch: pytest.MonkeyPatch, queued: list[dict[str, Any]], reason: str, source: str
) -> None:
    _ledger_answers(monkeypatch, (5, 196))
    assert _charge(reason=reason) == (5, 196)
    (job,) = queued
    assert job["type"] == AUTO_TOPUP_JOB_TYPE
    assert job["owner_id"] == "u1"
    assert job["idempotency_key"] == "autotopup:task_1:leg:3:0"
    assert job["payload"] == {
        "old_balance": 201,
        "new_balance": 196,
        "source": source,
        "call_id": "task_1:leg:3",
        "turn_seq": 0,
    }


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param((5, 200), id="still-on-the-line"),
        pytest.param((5, 190), id="already-below-before"),
        pytest.param((0, 196), id="delivered-twice"),
    ],
)
def test_any_other_charge_queues_nothing(
    monkeypatch: pytest.MonkeyPatch, queued: list[dict[str, Any]], answer: tuple[int, int]
) -> None:
    _ledger_answers(monkeypatch, answer)
    assert _charge() == answer
    assert queued == []


def test_a_refused_charge_queues_nothing(
    monkeypatch: pytest.MonkeyPatch, queued: list[dict[str, Any]]
) -> None:
    _ledger_answers(monkeypatch, DailySpendCapExceededError("cap", context={"cap": "1"}))
    monkeypatch.setattr(MeteredCreditsPolicy, "_audit_daily_cap_refusal", lambda *_a, **_k: None)
    with pytest.raises(DailySpendCapExceededError):
        _charge()
    assert queued == []


def test_a_queue_that_is_down_leaves_the_charge_standing(
    monkeypatch: pytest.MonkeyPatch, queued: list[dict[str, Any]]
) -> None:
    def down(_self: object, **_kw: object) -> None:
        raise RuntimeError("no database")

    _ledger_answers(monkeypatch, (5, 196))
    monkeypatch.setattr(JobQueue, "enqueue", down)
    assert _charge() == (5, 196)
    assert queued == []


def test_a_memory_job_reports_through_the_shared_billing_helper(
    monkeypatch: pytest.MonkeyPatch, queued: list[dict[str, Any]]
) -> None:
    _ledger_answers(monkeypatch, (5, 196))
    bill_background_llm(
        credits_policy=build_background_credits_policy(_config(), rls_engine=_ENGINE),
        # The free-model meter is fail-soft, so an engine that is none is enough here.
        rls_engine=_ENGINE,
        owner_id="u1",
        provider="openrouter",
        model="x",
        prompt_tokens=100,
        completion_tokens=100,
        cost_usd=0.025,
        surface="synthesis",
        billing_key="synthesis:1",
    )
    assert [job["payload"]["source"] for job in queued] == ["background"]


def test_it_reports_only_with_payments_and_the_limit_on() -> None:
    """D-OWNER-12-27-d: only while the limit for background work is live."""

    def built(**over: object) -> object:
        return build_background_credits_policy(_config(**over), rls_engine=_ENGINE)

    assert type(built()) is ReportingCreditsPolicy
    assert type(built(background_limit_enabled=False)) is MeteredCreditsPolicy
    assert type(built(billing_stripe_enabled=False)) is MeteredCreditsPolicy
    assert type(built(edition=Edition.community)) is UnlimitedCreditsPolicy


class _Context:
    owner_id = "u1"
    job_id = "job-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "lifted", "evaluated"),
    [
        ("background", False, True),
        ("background", True, False),
        ("asked_for", True, True),
        ("voice", True, True),
    ],
)
async def test_background_work_without_a_limit_buys_no_credits(
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    lifted: bool,  # noqa: FBT001
    evaluated: bool,  # noqa: FBT001
) -> None:
    """Nothing would bound the purchases of somebody who lifted the limit."""
    seen: list[object] = []

    def decide(**kwargs: object) -> AutoTopupOutcome:
        seen.append(kwargs["user_id"])
        return AutoTopupOutcome.CHARGED

    monkeypatch.setattr(handler_module, "maybe_auto_topup", decide)
    monkeypatch.setattr(handler_module, "has_lifted_limit", lambda *_a, **_k: lifted)
    await AutoTopupHandler(rls_engine=_ENGINE, gateway=_ENGINE).handle(
        AutoTopupPayload(old_balance=201, new_balance=196, source=source, call_id="c", turn_seq=0),
        _Context(),  # type: ignore[arg-type]
    )
    assert seen == (["u1"] if evaluated else [])
