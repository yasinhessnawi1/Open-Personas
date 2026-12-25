"""The hold on a persona picture against the real ledger (R9-400).

The unit tests use an in-memory ledger; this checks the SQL: the read by key prefix, two
requests that want the last credits, and the sweep that gives a stranded hold back.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona.credits import deduct_idempotent, keyed_entries
from persona.errors import CreditsExhaustedError
from persona_api.editions.credits_policy import MeteredCreditsPolicy
from persona_api.services.avatar_billing import AvatarHoldSweep, AvatarPayment
from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_USER = "u_avatar_payment"
_BACKEND: Any = SimpleNamespace(provider_name="fake", model_name="fake-1")


@pytest.fixture
def ledger(pg_engine: Engine) -> Engine:
    with pg_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:i, :e) ON CONFLICT DO NOTHING"),
            {"i": _USER, "e": f"{_USER}@x.test"},
        )
    return pg_engine


def _set_balance(engine: Engine, balance: int) -> None:
    """Dated this month, or the monthly refresh of the free plan replaces it."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO credits (user_id, balance, allowance_period) "
                "VALUES (:u, :b, to_char((now() AT TIME ZONE 'UTC'), 'YYYY-MM')) "
                "ON CONFLICT (user_id) DO UPDATE SET balance = EXCLUDED.balance, "
                "allowance_period = EXCLUDED.allowance_period"
            ),
            {"u": _USER, "b": balance},
        )


def _balance(engine: Engine) -> int:
    with engine.begin() as conn:
        row = conn.execute(text("SELECT balance FROM credits WHERE user_id = :u"), {"u": _USER})
        return int(row.scalar_one())


def _payment(engine: Engine, persona_id: str) -> AvatarPayment:
    return AvatarPayment(
        credits_policy=MeteredCreditsPolicy(),
        rls_engine=engine,
        cost_source=None,
        owner_id=_USER,
        billing_key=f"avatar:{persona_id}",
        image_credit_floor=1,
    )


def _price(engine: Engine) -> int:
    """What one picture holds, measured."""
    _set_balance(engine, 1000)
    payment = _payment(engine, "measured")
    payment.hold(_BACKEND)
    held = 1000 - _balance(engine)
    payment.release()
    assert held > 0
    assert _balance(engine) == 1000
    return held


def test_the_rows_of_one_key_are_read_and_no_others(ledger: Engine) -> None:
    _set_balance(ledger, 100)
    for key in ("avatar:a_1", "avatar:a_1:hold:1", "avatar:ax1:hold:1"):  # "_" is no wildcard
        deduct_idempotent(
            rls_engine=ledger, user_id=_USER, amount=2, reason="avatar_gen_pre", billing_key=key
        )

    rows = keyed_entries(rls_engine=ledger, user_id=_USER, key_prefix="avatar:a_1")

    assert rows == {"avatar:a_1": -2, "avatar:a_1:hold:1": -2}
    assert keyed_entries(rls_engine=ledger, user_id="someone_else", key_prefix="avatar:") == {}


def test_credits_for_one_picture_hold_one_of_two_personas(ledger: Engine) -> None:
    _set_balance(ledger, _price(ledger))

    def _hold(persona_id: str) -> bool:
        try:
            _payment(ledger, persona_id).hold(_BACKEND)
        except CreditsExhaustedError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        held = list(pool.map(_hold, ["one", "two"]))

    assert sorted(held) == [False, True]
    assert _balance(ledger) == 0


def test_a_stranded_hold_goes_back_once(ledger: Engine) -> None:
    price = _price(ledger)
    _set_balance(ledger, price)
    _payment(ledger, "stranded").hold(_BACKEND)  # and the process is gone
    assert _balance(ledger) == 0

    def _sweep(at: datetime) -> int:
        return AvatarHoldSweep(
            platform_engine=ledger,
            rls_engine=ledger,
            credits_policy=MeteredCreditsPolicy(),
            clock=lambda: at,
        )()

    now = datetime.now(UTC)
    assert _sweep(now) == 0
    assert _sweep(now + timedelta(hours=2)) == 1
    assert _sweep(now + timedelta(hours=4)) == 0
    assert _balance(ledger) == price
