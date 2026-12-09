"""The side-call scope: where a call made beside a turn's answer is recorded (R9-317).

A side call is a model call a chat turn or an agentic run makes because it ran, beside
its own answer rounds: the task-origination interpreters, the initiative dial-verb
interpreter and the ``text_summarize`` tool. The metering wrapper around their
backends hands each call to :func:`record_side_call`; these tests pin where it lands.
"""

from __future__ import annotations

from persona.backends.types import BackendAttempt, ServedCall, TokenUsage
from persona_runtime.cost import PricedRound
from persona_runtime.side_calls import (
    outside_side_call_scope,
    record_side_call,
    side_call_scope,
)


class _Backend:
    provider_name = "vendor"
    model_name = "primary"


def _usage(prompt: int = 100, completion: int = 20, cost_usd: float | None = None) -> TokenUsage:
    return TokenUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        cost_usd=cost_usd,
    )


def test_a_call_outside_any_scope_is_not_claimed() -> None:
    assert record_side_call(_Backend(), _usage(), None) is False  # type: ignore[arg-type]


def test_a_call_inside_a_scope_is_recorded_as_one_round() -> None:
    with side_call_scope() as scope:
        claimed = record_side_call(_Backend(), _usage(cost_usd=0.0004), None)  # type: ignore[arg-type]

    assert claimed is True
    assert scope.rounds == (
        PricedRound(
            prompt_tokens=100,
            completion_tokens=20,
            cost_usd=0.0004,
            provider="vendor",
            model="primary",
        ),
    )


def test_the_round_names_the_model_that_served_the_call() -> None:
    """A chain's own names are its primary; the served trace names the real model."""
    served = ServedCall(
        provider="vendor",
        model="fallback",
        attempts=(
            BackendAttempt(
                index=0, provider="vendor", model="primary", error_class="RateLimitError"
            ),
            BackendAttempt(index=1, provider="vendor", model="fallback"),
        ),
    )
    with side_call_scope() as scope:
        record_side_call(_Backend(), _usage(), served)  # type: ignore[arg-type]

    assert [(r.provider, r.model) for r in scope.rounds] == [("vendor", "fallback")]


def test_a_call_with_no_usage_records_nothing() -> None:
    with side_call_scope() as scope:
        assert record_side_call(_Backend(), None, None) is False  # type: ignore[arg-type]
    assert scope.rounds == ()


def test_the_innermost_scope_wins() -> None:
    with side_call_scope() as outer:
        with side_call_scope() as inner:
            record_side_call(_Backend(), _usage(), None)  # type: ignore[arg-type]
        record_side_call(_Backend(), _usage(prompt=7), None)  # type: ignore[arg-type]

    assert [r.prompt_tokens for r in inner.rounds] == [100]
    assert [r.prompt_tokens for r in outer.rounds] == [7]


def test_an_op_of_its_own_masks_the_scope_around_it() -> None:
    """An op that bills its own calls (``collect_llm_usage``) masks the scope, so a call
    inside it is never priced twice: once with the op and once with the turn."""
    with side_call_scope() as scope:
        with outside_side_call_scope():
            assert record_side_call(_Backend(), _usage(), None) is False  # type: ignore[arg-type]
        record_side_call(_Backend(), _usage(prompt=9), None)  # type: ignore[arg-type]

    assert [r.prompt_tokens for r in scope.rounds] == [9]


def test_a_scope_ends_with_its_block() -> None:
    with side_call_scope():
        pass
    assert record_side_call(_Backend(), _usage(), None) is False  # type: ignore[arg-type]


def test_a_call_seen_through_a_copied_context_after_the_scope_ended_is_not_claimed() -> None:
    """A task spawned inside the scope keeps a copy of the context. A call it makes after
    the loop has read the scope's rounds would never be priced there, so it falls back."""
    import contextvars

    with side_call_scope() as scope:
        copied = contextvars.copy_context()

    assert scope.closed is True
    assert copied.run(record_side_call, _Backend(), _usage(), None) is False
    assert scope.rounds == ()
